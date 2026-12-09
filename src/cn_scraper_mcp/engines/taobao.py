"""Taobao/Tmall search engine using curl_cffi + MTOP API signing.

This is the crown jewel — pure Python, NO browser required, not rate-limited.
Uses curl_cffi to impersonate Chrome TLS fingerprint + MTOP HMAC-MD5 signing
to bypass Taobao's anti-bot defenses.

Requirements:
    - curl_cffi installed
    - A valid Taobao cookie file (JSON, exported from a logged-in browser)
      → Path: $TAOBAO_COOKIES_FILE or ~/.cn-scraper-cookies/taobao.json
      → Required cookies: _m_h5_tk, _m_h5_tk_enc, _tb_token_, cookie2, ...
"""

from __future__ import annotations

import hashlib
import html as html_lib
import http.cookiejar
import json
import logging
import math
import os
import re
import threading
import time

from cn_scraper_mcp.auth import CookieFileManager, read_file_signature
from cn_scraper_mcp.errors import RateLimitError
from cn_scraper_mcp.http import HttpClient

logger = logging.getLogger("cn_scraper_mcp.engines.taobao")

APPKEY = "12574478"
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/15.0 Mobile/15E148 Safari/604.1"
DEFAULT_MIN_INTERVAL = 2.0
MAX_MIN_INTERVAL = 60.0
_MIN_INTERVAL_ENV = "TAOBAO_MIN_INTERVAL"
_RISK_CONTROL_CODES = ("RGV587", "FAIL_SYS_USER_VALIDATE")
_ROTATED_COOKIE_KEYS = ("_m_h5_tk", "_m_h5_tk_enc", "cookie2", "_tb_token_")
_COOKIE_DOMAIN_PRIORITY: dict[str, int] = {
    "h5api.m.taobao.com": 0,
    ".taobao.com": 1,
    "taobao.com": 2,
}


def _resolve_min_interval() -> float:
    """Return Taobao minimum request interval in seconds from env or default."""
    raw = os.environ.get(_MIN_INTERVAL_ENV, "").strip()
    if not raw:
        return DEFAULT_MIN_INTERVAL
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_MIN_INTERVAL
    if not math.isfinite(value) or value < 0:
        return DEFAULT_MIN_INTERVAL
    return min(value, MAX_MIN_INTERVAL)

# ── custom exceptions ──────────────────────────────────────

class TaobaoAuthError(Exception):
    """Cookie expired or invalid — needs re-login."""
    pass

class TaobaoAPIError(Exception):
    """MTOP API returned an error."""
    pass


# ── engine ──────────────────────────────────────────────────

class TaobaoEngine:
    """Search Taobao/Tmall via MTOP appsearch API.

    Usage:
        engine = TaobaoEngine(cookies_path="taobao_cookies.json")
        result = engine.search("华为mate70", limit=10)
        # result = {"keyword": ..., "total": ..., "items": [...]}
    """

    def __init__(self, cookies_path: str | None = None):
        """Initialize the engine with a cookie file.

        Args:
            cookies_path: Path to JSON cookie file. Falls back to
                          $TAOBAO_COOKIES_FILE, then ~/.cn-scraper-cookies/taobao.json.
        """
        from curl_cffi import requests as creq

        self._cookie_mgr = CookieFileManager("taobao", cookies_path=cookies_path)
        self.cookies_path = self._cookie_mgr.resolve_path()
        self.cookies, self._cookies_file_sig = self._cookie_mgr.load_with_signature()

        if not self.cookies:
            raise self._missing_cookies_error()
        self._request_lock = threading.RLock()
        self.session = creq.Session(impersonate="chrome")
        for k, v in self.cookies.items():
            self.session.cookies.set(k, v, domain=".taobao.com")

        # Shared HTTP client with retry/backoff/rate-limit.  Every Taobao
        # request (MTOP API, retries, item-page fallback) shares one bucket so
        # the minimum interval also applies across different taobao.com hosts.
        self.http = HttpClient(
            timeout=15,
            max_retries=3,
            backoff_base=1.0,
            rate_limit_interval=_resolve_min_interval(),
            rate_limit_key="taobao",
        )

    # ── internal helpers ─────────────────────────────────

    def _get_request_lock(self) -> threading.RLock:
        lock = getattr(self, "_request_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._request_lock = lock
        return lock

    @property
    def cookies_file_sig(self) -> tuple[int, int, bytes] | None:
        """File signature ``(st_mtime_ns, st_size, sha256)`` of the loaded cookie file."""
        return getattr(self, "_cookies_file_sig", None)

    def _get_cookie(self, name: str) -> str | None:
        """Safely read a single cookie value without raising ``CookieConflict``.

        Prefers Taobao MTOP domains in priority order
        (``h5api.m.taobao.com`` -> ``.taobao.com`` -> ``taobao.com`` -> others),
        selecting the latest entry within the same priority tier.
        """
        cookies = getattr(getattr(self, "session", None), "cookies", None)
        if cookies is None:
            return None

        jar = (
            cookies
            if isinstance(cookies, http.cookiejar.CookieJar)
            else getattr(cookies, "jar", None)
        )
        if isinstance(jar, http.cookiejar.CookieJar):
            best_rank: int | None = None
            best_value: str | None = None
            default_rank = len(_COOKIE_DOMAIN_PRIORITY)
            for cookie in jar:
                if cookie.name != name:
                    continue
                val = cookie.value
                if not isinstance(val, str) or not val:
                    continue
                domain = (cookie.domain or "").lower()
                rank = _COOKIE_DOMAIN_PRIORITY.get(domain, default_rank)
                if best_rank is None or rank <= best_rank:
                    best_rank = rank
                    best_value = val
            return best_value

        try:
            val = cookies.get(name)
        except Exception:
            return None
        return val if isinstance(val, str) and val else None

    def _mark_cookies_stale(self, keys: list[str]) -> None:
        """Flag the loaded snapshot as outdated and warn once per stale event."""
        first_notice = not getattr(self, "_cookies_file_stale", False)
        self._cookies_file_stale = True
        if first_notice:
            logger.warning(
                "Skipped rotated cookie writeback for taobao: cookie file "
                "changed on disk since it was loaded (keys=%s)",
                keys,
            )

    def _persist_rotated_cookies(self) -> None:
        """Persist rotated session cookies to disk if any tracked key changed.

        Guards against a stale writeback: if the cookie file changed on disk
        since it was loaded (e.g. a re-login wrote fresh account cookies while
        this request was in flight), the rotated tokens from the old session
        are discarded and the engine reloads the newer file on its next
        request.  The signature check runs again inside
        ``CookieFileManager.update_cookies`` while the cross-process credential
        lock is held, so a re-login save can never interleave between the check
        and the replace.  The new signature comes back from that locked write —
        never from a separate re-read after releasing the lock.
        """
        with self._get_request_lock():
            mgr = getattr(self, "_cookie_mgr", None)
            session = getattr(self, "session", None)
            if mgr is None or getattr(session, "cookies", None) is None:
                return

            keys_to_check = set(_ROTATED_COOKIE_KEYS) | set(self.cookies.keys())
            updates: dict[str, str] = {}
            for key in keys_to_check:
                val = self._get_cookie(key)
                if val and val != self.cookies.get(key):
                    updates[key] = val

            if not updates:
                return

            loaded_sig = getattr(self, "_cookies_file_sig", None)
            if read_file_signature(self.cookies_path) != loaded_sig:
                # File was replaced underneath us (re-login / new account).
                # Keep the newer file intact and reload it next request.
                self._mark_cookies_stale(sorted(updates))
                return

            result = mgr.update_cookies(updates, expected_sig=loaded_sig)
            if result.stale:
                self._mark_cookies_stale(sorted(updates))
                return
            if result.updated and result.signature is not None:
                self._cookies_file_sig = result.signature
            # Update in-memory snapshot even if disk is read-only so we don't
            # repeatedly attempt failing writes for the same rotated values.
            self.cookies.update(updates)

    def _missing_cookies_error(self) -> FileNotFoundError:
        return FileNotFoundError(
            f"Cookie file not found: {self.cookies_path}\n"
            "Export your Taobao cookies from a logged-in browser as JSON.\n"
            "Required keys: _m_h5_tk, _m_h5_tk_enc, _tb_token_, cookie2, "
            "cna, unb, _nk_, ...\n"
            "See README for instructions."
        )

    def _drop_session_cookies(self) -> None:
        """Forget every in-memory cookie (file deleted/emptied = logged out)."""
        self.cookies = {}
        session = getattr(self, "session", None)
        cookies = getattr(session, "cookies", None)
        if cookies is None:
            return
        jar = cookies if isinstance(cookies, http.cookiejar.CookieJar) else getattr(cookies, "jar", None)
        if isinstance(jar, http.cookiejar.CookieJar):
            jar.clear()

    def _reload_cookies_if_stale(self) -> None:
        """Reload the cookie file when it changed on disk since it was loaded.

        Runs at the start of every MTOP/page request: a re-login is picked up
        even when no rotated-token writeback happened and therefore never set
        the stale flag.
        """
        with self._get_request_lock():
            was_stale = getattr(self, "_cookies_file_stale", False)
            cookies_path = getattr(self, "cookies_path", None)
            if cookies_path is None:
                return  # not backed by a cookie file
            sig = read_file_signature(cookies_path)
            if sig is None:
                # The cookie file was deleted (logout / account cleanup): never
                # keep sending the previous account's cookies.
                self._drop_session_cookies()
                self._cookies_file_sig = None
                self._cookies_file_stale = False
                raise self._missing_cookies_error()
            if not was_stale and sig == getattr(self, "_cookies_file_sig", None):
                return

            data, loaded_sig = self._cookie_mgr.load_with_signature()
            if not data or loaded_sig is None:
                self._drop_session_cookies()
                self._cookies_file_sig = loaded_sig
                self._cookies_file_stale = False
                raise self._missing_cookies_error()

            self.cookies = data
            session = getattr(self, "session", None)
            cookies = getattr(session, "cookies", None)
            if cookies is not None:
                jar = cookies if isinstance(cookies, http.cookiejar.CookieJar) else getattr(cookies, "jar", None)
                if isinstance(jar, http.cookiejar.CookieJar):
                    # The file may belong to a different account now; drop
                    # every cookie from the old session so nothing leaks over.
                    jar.clear()
                for key, val in data.items():
                    try:
                        cookies.set(key, val, domain=".taobao.com")
                    except Exception:
                        pass

            self._cookies_file_sig = loaded_sig
            self._cookies_file_stale = False
            if was_stale:
                logger.info("Reloaded taobao cookie file after a skipped writeback")
            else:
                logger.warning(
                    "Reloaded taobao cookie file: it changed on disk since it was loaded"
                )

    @staticmethod
    def _format_ret(ret: object) -> str:
        return "::".join(str(x) for x in ret) if isinstance(ret, list) else str(ret or "")

    @classmethod
    def _risk_control_code(cls, ret: object) -> str | None:
        ret_str = cls._format_ret(ret)
        for code in _RISK_CONTROL_CODES:
            if code in ret_str:
                return code
        return None

    @staticmethod
    def _make_rate_limit_error(risk_code: str) -> RateLimitError:
        return RateLimitError(
            f"Taobao risk control triggered ({risk_code})",
            hint=(
                "Taobao triggered anti-bot risk control / rate limiting "
                "(RGV587 / FAIL_SYS_USER_VALIDATE). Wait before retrying, "
                "reduce request frequency, or refresh cookies via guided_login('taobao')."
            ),
        )

    def _get_token(self) -> str:
        c = self._get_cookie("_m_h5_tk")
        return c.split("_")[0] if c else ""

    def _mtop(self, api: str, ver: str, data_dict: dict, tries: int = 4) -> dict:
        """Call the MTOP API with HMAC-MD5 signing.

        Uses HttpClient for transport-level retry/backoff/rate-limiting.
        Retries on TOKEN errors (MTOP-specific, not transport), but stops
        immediately on risk-control responses (RGV587 / FAIL_SYS_USER_VALIDATE).
        """
        with self._get_request_lock():
            self._reload_cookies_if_stale()
            data = json.dumps(data_dict, separators=(",", ":"), ensure_ascii=False)
            last = None

            for attempt in range(tries):
                token = self._get_token()
                t = str(int(time.time() * 1000))
                sign = hashlib.md5(f"{token}&{t}&{APPKEY}&{data}".encode()).hexdigest()

                params = {
                    "jsv": "2.7.2",
                    "appKey": APPKEY,
                    "t": t,
                    "sign": sign,
                    "api": api,
                    "v": ver,
                    "type": "originaljson",
                    "dataType": "json",
                    "H5Request": "true",
                    "data": data,
                }

                url = f"https://h5api.m.taobao.com/h5/{api.lower()}/{ver}/"

                # Use HttpClient for transport reliability (timeout, retry, backoff),
                # passing curl_cffi session for TLS fingerprint impersonation
                status, j = self.http.get_json(
                    url,
                    params=params,
                    headers={
                        "Referer": "https://h5.m.taobao.com/",
                        "Accept": "application/json",
                        "Origin": "https://h5.m.taobao.com",
                    },
                    session=self.session,
                )

                self._persist_rotated_cookies()

                # Transport error
                if status == 0:
                    error_msg = j.get("error", "Transport error")
                    if attempt < tries - 1:
                        continue
                    return {"error": error_msg}

                last = j
                ret = j.get("ret", [])

                # Risk control — never retry (retrying escalates anti-bot blocks)
                risk_code = self._risk_control_code(ret)
                if risk_code is not None:
                    raise self._make_rate_limit_error(risk_code)

                # Token refresh via Set-Cookie (MTOP-specific)
                if "TOKEN" in self._format_ret(ret):
                    if attempt < tries - 1:
                        continue  # retry with refreshed token

                return j

            return last or {"error": "All retries exhausted"}

    # ── public API ────────────────────────────────────────

    def search(self, keyword: str, limit: int = 10) -> dict:
        """Search Taobao/Tmall for products.

        Args:
            keyword: Search query (e.g. "华为mate70", "儿童学习桌")
            limit: Max items to return (default 10)

        Returns:
            {"keyword": str, "total": int, "items": [...]}
            Each item: {title, price, origPrice, sales, id, shop, url}
        """
        with self._get_request_lock():
            j = self._mtop(
                "mtop.taobao.wsearch.appsearch",
                "1.0",
                {
                    "q": keyword,
                    "search_action": "initiative",
                    "page": "1",
                    "n": "24",
                    "sversion": "9.9.9",
                },
            )

            ret = j.get("ret", [])
            ret_str = self._format_ret(ret)

            risk_code = self._risk_control_code(ret)
            if risk_code is not None:
                raise self._make_rate_limit_error(risk_code)

            if "FAIL_SYS_TOKEN" in ret_str or "SESSION_EXPIRED" in ret_str:
                raise TaobaoAuthError(
                    f"Session expired. Refresh your cookies.\nAPI ret: {ret_str}"
                )

            if "SUCCESS" not in ret_str:
                raise TaobaoAPIError(f"MTOP API error: {ret_str}")

            data = j.get("data", {})
            arr = data.get("itemsArray", []) or []  # ⚠️ NOT data["result"] — that's always []

            items = []
            for it in arr[:limit]:
                psi = it.get("priceShowWithIcon") or {}
                price = str(psi.get("price") or it.get("price") or "")
                orig = str(psi.get("originPrice") or "")
                si = it.get("shopInfo") or {}
                shop = (si.get("title") or si.get("nick") or "") if isinstance(si, dict) else ""
                item_id = str(it.get("item_id", ""))

                items.append({
                    "title": it.get("title", ""),
                    "price": price,
                    "origPrice": orig,
                    "sales": str(it.get("realSales", "")),
                    "id": item_id,
                    "shop": shop,
                    "url": f"https://item.taobao.com/item.htm?id={item_id}",
                })

            return {
                "keyword": keyword,
                "total": int(data.get("totalResults", 0)),
                "items": items,
            }

    def item_detail(self, item_id: str) -> dict:
        """Get basic detail for a single item.

        Tries MTOP getdetail first. Propagates risk-control (RateLimitError)
        and auth (TaobaoAuthError) errors immediately without extra requests;
        falls back to the item page or search-by-ID only on empty data or
        general API errors.
        """
        with self._get_request_lock():
            # Primary: MTOP detail API
            primary_api_error: TaobaoAPIError | None = None
            try:
                j = self._mtop(
                    "mtop.taobao.detail.getdetail",
                    "6.0",
                    {"id": item_id, "exParams": json.dumps({"id": item_id})},
                )
            except TaobaoAPIError as exc:
                primary_api_error = exc
                j = {}

            ret = j.get("ret", [])
            risk_code = self._risk_control_code(ret)
            if risk_code is not None:
                raise self._make_rate_limit_error(risk_code)

            ret_str = self._format_ret(ret)
            if "FAIL_SYS_TOKEN" in ret_str or "SESSION_EXPIRED" in ret_str:
                raise TaobaoAuthError(f"Session expired. API ret: {ret_str}")

            d = j.get("data") or {}
            item = d.get("item", {}) or {}
            title = item.get("title", "")
            price_data = item.get("price")
            price = price_data.get("priceMoney") if isinstance(price_data, dict) else price_data
            seller = item.get("seller") or {}
            shop = seller.get("shopName", "") if isinstance(seller, dict) else ""

            if title:
                return self._build_detail(item_id, title, price, shop)

            # Fallback 1: parse the server-rendered item page (only on empty
            # data or non-risk-control/non-auth API errors)
            page_detail = self._detail_from_page(item_id)
            if page_detail:
                return page_detail

            # Fallback 2: search for this item_id and check for exact match
            result = self.search(item_id, limit=1)
            items = result.get("items", [])
            if items and str(items[0].get("id", "")) == str(item_id):
                it = items[0]
                return self._build_detail(
                    item_id,
                    it.get("title", ""),
                    float(it.get("price", "0").replace(",", "")) if it.get("price") else None,
                    it.get("shop", ""),
                )

            if primary_api_error is not None:
                raise primary_api_error
            if ret_str and "SUCCESS" not in ret_str:
                raise TaobaoAPIError(f"MTOP detail API error: {ret_str}")
            return {"id": item_id, "error": "商品详情不可用", "url": self._item_url(item_id)}

    def _detail_from_page(self, item_id: str) -> dict | None:
        """Parse stable public fields from the server-rendered item page."""
        with self._get_request_lock():
            self._reload_cookies_if_stale()
            url = self._item_url(item_id)
            # Share the same per-host minimum-interval budget as HttpClient even
            # though this request bypasses it for native browser headers.
            self.http.rate_limit(url)
            try:
                # Let curl_cffi's Chrome impersonation supply its native browser
                # headers. HttpClient's mobile fallback UA produces a different
                # Taobao page shape that does not contain the desktop detail data.
                response = self.session.get(url, timeout=self.http.timeout)
            except Exception:
                return None
            self._persist_rotated_cookies()
            if response.status_code != 200 or not response.text:
                return None
            body = response.text

            page_id = re.search(r"var\s+itemId\s*=\s*['\"](\d+)['\"]", body)
            if page_id and page_id.group(1) != str(item_id):
                return None

            title_match = re.search(
                r'<span[^>]*class="[^"]*mainTitle--[^"]*"[^>]*title="([^"]+)"',
                body,
                re.IGNORECASE,
            )
            price_match = re.search(
                r'"sku2info"\s*:\s*\{\s*"0"\s*:\s*\{.*?"priceText"\s*:\s*"([^"]+)"',
                body,
                re.DOTALL,
            ) or re.search(
                r'<span[^>]*class="[^"]*text--[^"]*"[^>]*>([^<]+)</span>',
                body,
                re.IGNORECASE,
            )
            shop_match = re.search(
                r'<span[^>]*class="[^"]*shopName--[^"]*"[^>]*title="([^"]+)"',
                body,
                re.IGNORECASE,
            )

            title = html_lib.unescape(title_match.group(1)).strip() if title_match else ""
            if not title:
                return None
            price = html_lib.unescape(price_match.group(1)).strip() if price_match else None
            shop = html_lib.unescape(shop_match.group(1)).strip() if shop_match else ""
            return self._build_detail(item_id, title, price, shop)

    @staticmethod
    def _item_url(item_id: str) -> str:
        return f"https://item.taobao.com/item.htm?id={item_id}"

    @staticmethod
    def _build_detail(item_id: str, title: str, price: float | str | None, shop: str) -> dict:
        return {
            "id": item_id,
            "title": title,
            "price": price,
            "shop": shop,
            "url": TaobaoEngine._item_url(item_id),
        }


# ── quick test ──────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    try:
        engine = TaobaoEngine()
        kw = sys.argv[1] if len(sys.argv) > 1 else "华为mate70"
        result = engine.search(kw, limit=5)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as e:
        print(f"ERROR: {e}")
        sys.exit(1)
