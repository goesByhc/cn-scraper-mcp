"""Unit tests for TaobaoEngine.search() response parsing.

ALL mocks — no real network, filesystem, or Chrome.
"""

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from cn_scraper_mcp import server
from cn_scraper_mcp.auth import (
    credential_file_lock,
    read_file_signature,
    write_private_json,
)
from cn_scraper_mcp.engines.taobao import (
    DEFAULT_MIN_INTERVAL,
    MAX_MIN_INTERVAL,
    TaobaoAPIError,
    TaobaoAuthError,
    TaobaoEngine,
)
from cn_scraper_mcp.errors import RateLimitError
from cn_scraper_mcp.http import HttpClient

# ── Fixtures ─────────────────────────────────────────────────────────────

@pytest.fixture
def engine():
    """Create a TaobaoEngine that bypasses __init__ (no cookie file needed)."""
    eng = TaobaoEngine.__new__(TaobaoEngine)
    eng.cookies = {"_m_h5_tk": "abc123_test_token"}
    eng.session = MagicMock()
    eng.http = HttpClient(max_retries=0)
    return eng


def _normal_search_ret():
    """Return a realistic MTOP response for a successful search."""
    return {
        "ret": ["SUCCESS::调用成功"],
        "data": {
            "totalResults": 428,
            "itemsArray": [
                {
                    "item_id": "789012345678",
                    "title": "华为Mate70 Pro 5G智能手机 12+256G 曜金黑",
                    "price": "6999.00",
                    "priceShowWithIcon": {
                        "price": "¥6999.00",
                        "originPrice": "¥8999.00",
                    },
                    "realSales": "2.3万+",
                    "shopInfo": {
                        "title": "华为官方旗舰店",
                        "nick": "huawei_official",
                    },
                },
                {
                    "item_id": "789012345679",
                    "title": "华为Mate70 RS 非凡大师 16+512G",
                    "price": "12999.00",
                    "priceShowWithIcon": {
                        "price": "¥12999.00",
                        "originPrice": "¥15999.00",
                    },
                    "realSales": "1.8万+",
                    "shopInfo": {"title": "华为商城自营", "nick": "vmall"},
                },
                {
                    "item_id": "789012345680",
                    "title": "华为Mate70 Pro+ 16+512G 幻影紫",
                    "price": "8999.00",
                    "priceShowWithIcon": {
                        "price": "¥8999.00",
                        "originPrice": "¥10999.00",
                    },
                    "realSales": "8900+",
                    "shopInfo": None,
                },
            ],
        },
    }


def _empty_itemsarray_ret():
    """Response where itemsArray is missing/None."""
    return {
        "ret": ["SUCCESS::调用成功"],
        "data": {"totalResults": 0},
    }


def _empty_itemsarray_zero_items_ret():
    """Response where itemsArray is present but empty."""
    return {
        "ret": ["SUCCESS::调用成功"],
        "data": {"totalResults": 0, "itemsArray": []},
    }


def _fail_token_ret():
    """Response with FAIL_SYS_TOKEN error."""
    return {
        "ret": ["FAIL_SYS_TOKEN::session expired"],
        "data": {"totalResults": 0, "itemsArray": []},
    }


def _session_expired_ret():
    """Response with SESSION_EXPIRED error."""
    return {
        "ret": ["SESSION_EXPIRED::请重新登录"],
        "data": None,
    }


def _api_error_ret():
    """Response with a generic API error."""
    return {
        "ret": ["ERR_CODE::something went wrong"],
        "data": None,
    }


def _total_results_string_ret():
    """Response where totalResults is a string, not int."""
    return {
        "ret": ["SUCCESS::调用成功"],
        "data": {
            "totalResults": "500",
            "itemsArray": [
                {
                    "item_id": "111",
                    "title": "Test Product",
                    "price": "10.00",
                    "priceShowWithIcon": {"price": "¥10.00"},
                    "realSales": "100+",
                    "shopInfo": {"title": "Test Shop"},
                }
            ],
        },
    }


# ── Tests ─────────────────────────────────────────────────────────────────


class TestTaobaoSearchNormal:
    """Test normal search responses with valid itemsArray."""

    def test_normal_items_array_with_price_title_sales_shop(self, engine):
        """Normal itemsArray → items list with correct fields populated."""
        engine._mtop = Mock(return_value=_normal_search_ret())

        result = engine.search("华为mate70", limit=10)

        assert result["keyword"] == "华为mate70"
        assert result["total"] == 428
        assert isinstance(result["total"], int)
        assert len(result["items"]) == 3

        # Check first item fields
        item0 = result["items"][0]
        assert item0["title"] == "华为Mate70 Pro 5G智能手机 12+256G 曜金黑"
        assert item0["price"] == "¥6999.00"  # priceShowWithIcon.price takes precedence
        assert item0["origPrice"] == "¥8999.00"
        assert item0["sales"] == "2.3万+"
        assert item0["id"] == "789012345678"
        assert item0["shop"] == "华为官方旗舰店"
        assert item0["url"] == "https://item.taobao.com/item.htm?id=789012345678"

    def test_item_shopinfo_is_none_uses_empty_string(self, engine):
        """If shopInfo is None, shop field should fall back to empty string."""
        engine._mtop = Mock(return_value=_normal_search_ret())

        result = engine.search("华为mate70", limit=10)

        # Third item has shopInfo=None → shop should be ""
        item2 = result["items"][2]
        assert item2["shop"] == ""

    def test_item_no_priceshowwithicon_falls_back_to_price_field(self, engine):
        """If priceShowWithIcon is missing, use the raw price field."""
        ret = {
            "ret": ["SUCCESS::调用成功"],
            "data": {
                "totalResults": 1,
                "itemsArray": [
                    {
                        "item_id": "222",
                        "title": "Bare Item",
                        "price": "99.99",
                        "realSales": "50+",
                    }
                ],
            },
        }
        engine._mtop = Mock(return_value=ret)

        result = engine.search("test", limit=10)
        item = result["items"][0]
        assert item["price"] == "99.99"  # falls back to raw price
        assert item["origPrice"] == ""

    def test_limit_truncates_items(self, engine):
        """limit=2 should return only 2 items from a 3-item response."""
        engine._mtop = Mock(return_value=_normal_search_ret())

        result = engine.search("华为mate70", limit=2)
        assert len(result["items"]) == 2
        assert result["items"][0]["id"] == "789012345678"
        assert result["items"][1]["id"] == "789012345679"


class TestTaobaoSearchEmpty:
    """Test empty / no-results scenarios."""

    def test_itemsarray_missing(self, engine):
        """No itemsArray key → empty items, total=0."""
        engine._mtop = Mock(return_value=_empty_itemsarray_ret())

        result = engine.search("xyz123", limit=10)
        assert result["total"] == 0
        assert result["items"] == []

    def test_itemsarray_empty_list(self, engine):
        """itemsArray present but empty list → empty items."""
        engine._mtop = Mock(return_value=_empty_itemsarray_zero_items_ret())

        result = engine.search("xyz123", limit=10)
        assert result["total"] == 0
        assert result["items"] == []

    def test_itemsarray_explicitly_none(self, engine):
        """itemsArray is None → handled gracefully as empty."""
        ret = {
            "ret": ["SUCCESS::调用成功"],
            "data": {"totalResults": 0, "itemsArray": None},
        }
        engine._mtop = Mock(return_value=ret)

        result = engine.search("test", limit=10)
        assert result["items"] == []


class TestTaobaoSearchErrors:
    """Test error / auth failure handling."""

    def test_fail_sys_token_raises_taobao_auth_error(self, engine):
        """FAIL_SYS_TOKEN in ret → TaobaoAuthError."""
        engine._mtop = Mock(return_value=_fail_token_ret())

        with pytest.raises(TaobaoAuthError) as excinfo:
            engine.search("test", limit=10)
        assert "Session expired" in str(excinfo.value)
        assert "FAIL_SYS_TOKEN" in str(excinfo.value)

    def test_session_expired_raises_taobao_auth_error(self, engine):
        """SESSION_EXPIRED in ret → TaobaoAuthError."""
        engine._mtop = Mock(return_value=_session_expired_ret())

        with pytest.raises(TaobaoAuthError) as excinfo:
            engine.search("test", limit=10)
        assert "Session expired" in str(excinfo.value)

    def test_other_api_error_raises_taobao_api_error(self, engine):
        """Non-auth error in ret → TaobaoAPIError."""
        engine._mtop = Mock(return_value=_api_error_ret())

        with pytest.raises(TaobaoAPIError) as excinfo:
            engine.search("test", limit=10)
        assert "ERR_CODE" in str(excinfo.value)

    def test_ret_is_string_not_list(self, engine):
        """If ret is a string, parsing should still handle it."""
        ret = {
            "ret": "FAIL_SYS_TOKEN::expired",
            "data": {"totalResults": 0, "itemsArray": []},
        }
        engine._mtop = Mock(return_value=ret)

        with pytest.raises(TaobaoAuthError):
            engine.search("test", limit=10)


class TestTaobaoTotalResults:
    """Test totalResults field handling."""

    def test_total_results_is_int_when_response_is_int(self, engine):
        """totalResults is int in response → total is int."""
        engine._mtop = Mock(return_value=_normal_search_ret())

        result = engine.search("test", limit=10)
        assert isinstance(result["total"], int)
        assert result["total"] == 428

    def test_total_results_is_string_converted_to_int(self, engine):
        """totalResults is string '500' → int(total) should work."""
        engine._mtop = Mock(return_value=_total_results_string_ret())

        result = engine.search("test", limit=10)
        assert isinstance(result["total"], int)
        assert result["total"] == 500

    def test_total_results_is_none_defaults_to_zero(self, engine):
        """totalResults missing → int(None) fails, but data.get default=0 saves it."""
        ret = {
            "ret": ["SUCCESS::调用成功"],
            "data": {"itemsArray": []},
        }
        engine._mtop = Mock(return_value=ret)

        result = engine.search("test", limit=10)
        assert result["total"] == 0


class TestTaobaoItemDetail:
    def test_primary_mtop_detail(self, engine):
        engine._mtop = Mock(return_value={
            "ret": ["SUCCESS::调用成功"],
            "data": {
                "item": {
                    "title": "测试商品",
                    "price": {"priceMoney": "990"},
                    "seller": {"shopName": "测试店铺"},
                }
            },
        })

        result = engine.item_detail("123456")

        assert result["title"] == "测试商品"
        assert result["price"] == "990"
        assert result["shop"] == "测试店铺"

    def test_empty_or_api_error_mtop_falls_back_to_item_page(self, engine):
        engine._mtop = Mock(return_value={
            "ret": ["FAIL_SYS_HSF_INVOKE_ERROR::服务异常"],
            "data": {},
        })
        engine.http.rate_limit = Mock()
        body = """
        <script>var itemId = '123456';</script>
        <span class="mainTitle--abc" title="测试&amp;商品">测试商品</span>
        <script>"sku2info":{"0":{"price":{"priceText":"3.60"}}}</script>
        <span class="shopName--abc" title="测试店铺">测试店铺</span>
        """
        response = MagicMock(status_code=200, text=body)
        engine.session.get.return_value = response

        result = engine.item_detail("123456")

        assert result == {
            "id": "123456",
            "title": "测试&商品",
            "price": "3.60",
            "shop": "测试店铺",
            "url": "https://item.taobao.com/item.htm?id=123456",
        }
        engine.session.get.assert_called_once()
        # The page fallback bypasses HttpClient but must share its rate limiter.
        engine.http.rate_limit.assert_called_once()
        assert "item.taobao.com" in engine.http.rate_limit.call_args.args[0]

    def test_platform_error_is_not_mislabeled_as_not_found(self, engine):
        engine._mtop = Mock(return_value={
            "ret": ["FAIL_SYS_HSF_INVOKE_ERROR::服务异常"],
            "data": {},
        })
        engine.session.get.return_value = MagicMock(status_code=503, text="")
        engine.search = Mock(return_value={"items": []})

        with pytest.raises(TaobaoAPIError):
            engine.item_detail("123456")

    def test_rate_limited_mtop_propagates_immediately_without_page_or_search_fallback(self, engine):
        engine._mtop = Mock(side_effect=RateLimitError("Taobao risk control triggered (RGV587)"))
        engine.session.get.return_value = MagicMock(status_code=200, text="<span class='mainTitle--x' title='should not be read'>x</span>")
        engine.search = Mock(return_value={"items": []})

        with pytest.raises(RateLimitError) as exc_info:
            engine.item_detail("123456")

        assert exc_info.value.code == "RATE_LIMITED"
        engine.session.get.assert_not_called()
        engine.search.assert_not_called()

    def test_rate_limited_ret_payload_propagates_without_page_fallback(self, engine):
        engine._mtop = Mock(return_value={
            "ret": ["RGV587_ERROR::SM::请稍后重试"],
            "data": {},
        })
        engine.session.get.return_value = MagicMock(status_code=200, text="")
        engine.search = Mock(return_value={"items": []})

        with pytest.raises(RateLimitError) as exc_info:
            engine.item_detail("123456")

        assert exc_info.value.code == "RATE_LIMITED"
        engine.session.get.assert_not_called()
        engine.search.assert_not_called()

    def test_auth_error_mtop_propagates_without_page_or_search_fallback(self, engine):
        engine._mtop = Mock(side_effect=TaobaoAuthError("Session expired"))
        engine.session.get.return_value = MagicMock(status_code=200, text="")
        engine.search = Mock(return_value={"items": []})

        with pytest.raises(TaobaoAuthError):
            engine.item_detail("123456")

        engine.session.get.assert_not_called()
        engine.search.assert_not_called()


class TestTaobaoTokenPersistence:
    """Rotated MTOP session tokens are persisted atomically to the cookie JSON file."""

    def test_rotated_tokens_persisted_and_existing_keys_preserved(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "0")
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps(
                {
                    "_m_h5_tk": "initial_tk_1000",
                    "_m_h5_tk_enc": "initial_enc",
                    "cookie2": "keep_cookie2",
                    "_tb_token_": "keep_tb_token",
                    "cna": "keep_cna",
                }
            ),
            encoding="utf-8",
        )

        eng = TaobaoEngine(cookies_path=str(cookie_file))
        calls = {"count": 0}

        def fake_get_json(url, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                eng.session.cookies.set("_m_h5_tk", "rotated_tk_2000", domain=".taobao.com")
                eng.session.cookies.set("_m_h5_tk_enc", "rotated_enc", domain=".taobao.com")
                return (200, {"ret": ["FAIL_SYS_TOKEN_EXPIRED::令牌过期"], "data": {}})
            return (200, _normal_search_ret())

        eng.http.get_json = Mock(side_effect=fake_get_json)

        result = eng.search("测试商品", limit=2)

        assert calls["count"] == 2
        assert len(result["items"]) == 2
        persisted = json.loads(cookie_file.read_text(encoding="utf-8"))
        assert persisted == {
            "_m_h5_tk": "rotated_tk_2000",
            "_m_h5_tk_enc": "rotated_enc",
            "cookie2": "keep_cookie2",
            "_tb_token_": "keep_tb_token",
            "cna": "keep_cna",
        }
        assert eng.cookies_file_sig == read_file_signature(cookie_file)

    def test_multi_domain_same_name_cookies_avoid_cookie_conflict(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "0")
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps(
                {
                    "_m_h5_tk": "initial_1000",
                    "_tb_token_": "tb_1",
                    "cookie2": "c2_1",
                }
            ),
            encoding="utf-8",
        )

        eng = TaobaoEngine(cookies_path=str(cookie_file))
        # Set conflicting _m_h5_tk across .tmall.com and .taobao.com
        eng.session.cookies.set("_m_h5_tk", "tmallval_9999", domain=".tmall.com")
        eng.session.cookies.set("_m_h5_tk", "taobaoval_2000", domain=".taobao.com")

        # .taobao.com takes priority over .tmall.com without CookieConflict
        assert eng._get_token() == "taobaoval"
        eng._persist_rotated_cookies()
        assert json.loads(cookie_file.read_text(encoding="utf-8"))["_m_h5_tk"] == "taobaoval_2000"

        # h5api.m.taobao.com takes highest priority over .taobao.com and .tmall.com
        eng.session.cookies.set("_m_h5_tk", "h5apival_3000", domain="h5api.m.taobao.com")
        assert eng._get_token() == "h5apival"
        eng._persist_rotated_cookies()
        assert json.loads(cookie_file.read_text(encoding="utf-8"))["_m_h5_tk"] == "h5apival_3000"


class TestTaobaoStaleTokenWriteback:
    """A slow in-flight request must not overwrite cookies from a newer login."""

    def test_inflight_request_discards_rotated_tokens_when_file_changed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "0")
        cookie_file = tmp_path / "taobao.json"
        old_cookies = {
            "_m_h5_tk": "old_account_tk_1000",
            "_m_h5_tk_enc": "old_enc",
            "cookie2": "old_c2",
            "_tb_token_": "old_tb",
        }
        cookie_file.write_text(json.dumps(old_cookies), encoding="utf-8")

        eng = TaobaoEngine(cookies_path=str(cookie_file))
        request_started = threading.Event()
        release_request = threading.Event()

        def fake_get_json(url, **kwargs):
            request_started.set()
            assert release_request.wait(5), "test did not release the pending request"
            # The old session responds after the re-login completed.
            eng.session.cookies.set("_m_h5_tk", "old_rotated_tk_2000", domain=".taobao.com")
            eng.session.cookies.set("_m_h5_tk_enc", "old_rotated_enc", domain=".taobao.com")
            return (200, _normal_search_ret())

        eng.http.get_json = Mock(side_effect=fake_get_json)

        result_holder: dict = {}

        def _run():
            result_holder["result"] = eng.search("测试商品", limit=1)

        worker = threading.Thread(target=_run)
        worker.start()
        assert request_started.wait(5), "request never started"

        # Re-login writes a new account's cookies while the old request is in flight.
        new_cookies = {
            "_m_h5_tk": "new_account_tk_9000",
            "_m_h5_tk_enc": "new_enc",
            "cookie2": "new_c2",
            "_tb_token_": "new_tb",
        }
        cookie_file.write_text(json.dumps(new_cookies), encoding="utf-8")
        release_request.set()
        worker.join(5)
        assert not worker.is_alive(), "in-flight request did not finish"

        # New file must be preserved; stale rotated tokens dropped.
        assert json.loads(cookie_file.read_text(encoding="utf-8")) == new_cookies
        assert result_holder["result"]["keyword"] == "测试商品"
        assert eng._cookies_file_stale is True

        # The engine picks up the newer file on its next request.
        eng._reload_cookies_if_stale()
        assert eng.cookies == new_cookies
        assert eng._get_cookie("_m_h5_tk") == "new_account_tk_9000"
        assert eng._get_token() == "new"  # token part before the first underscore
        assert eng.cookies_file_sig == read_file_signature(cookie_file)
        assert eng._cookies_file_stale is False


class TestTaobaoLockedWriteback:
    """R3: writeback signature must come from the locked write, not a re-read."""

    def test_r3_relogin_after_replace_is_not_adopted_as_engine_signature(self, tmp_path):
        cookie_file = tmp_path / "taobao.json"
        initial = {
            "_m_h5_tk": "old_account_1000",
            "_m_h5_tk_enc": "old_enc",
            "cookie2": "old_c2",
            "_tb_token_": "old_tb",
        }
        cookie_file.write_text(json.dumps(initial), encoding="utf-8")

        eng = TaobaoEngine(cookies_path=str(cookie_file))
        eng.session.cookies.set("_m_h5_tk", "old_rotated_2000", domain=".taobao.com")

        write_done = threading.Event()
        real_write = write_private_json

        def signaling_write(path, data):
            saved = real_write(path, data)
            write_done.set()
            return saved

        new_cookies = {
            "_m_h5_tk": "new_account_9000",
            "_m_h5_tk_enc": "new_enc",
            "cookie2": "new_c2",
            "_tb_token_": "new_tb",
        }

        def relogin():
            # Fires between the engine's os.replace and its clean-up while the
            # engine still holds the credential lock, so this must wait.
            assert write_done.wait(5), "engine never wrote the cookie file"
            with credential_file_lock(cookie_file):
                real_write(cookie_file, new_cookies)

        relogin_thread = threading.Thread(target=relogin)
        relogin_thread.start()
        with patch("cn_scraper_mcp.auth.write_private_json", signaling_write):
            eng._persist_rotated_cookies()
        relogin_thread.join(5)
        assert not relogin_thread.is_alive(), "re-login never completed"

        assert json.loads(cookie_file.read_text(encoding="utf-8")) == new_cookies

        # The engine kept the signature of its own write; it did not adopt the
        # re-login's signature by re-reading outside the lock.
        assert eng.cookies_file_sig is not None
        assert eng.cookies_file_sig != read_file_signature(cookie_file)
        assert eng.cookies["_m_h5_tk"] == "old_rotated_2000"

        # The next request start notices the newer file and reloads it.
        eng._reload_cookies_if_stale()
        assert eng.cookies == new_cookies
        assert eng._get_cookie("_m_h5_tk") == "new_account_9000"
        assert eng.cookies_file_sig == read_file_signature(cookie_file)
        assert eng._cookies_file_stale is False


class TestTaobaoCookieReload:
    """The file signature is checked at the start of every request."""

    def test_mtop_reloads_external_login_without_writeback(self, tmp_path):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps(
                {
                    "_m_h5_tk": "old_tk_1000",
                    "_tb_token_": "old_tb",
                    "cookie2": "old_c2",
                    "old_only": "only_in_old_account",
                }
            ),
            encoding="utf-8",
        )
        eng = TaobaoEngine(cookies_path=str(cookie_file))
        assert getattr(eng, "_cookies_file_stale", False) is False

        new_cookies = {
            "_m_h5_tk": "new_tk_9000",
            "_m_h5_tk_enc": "new_enc",
            "_tb_token_": "new_tb",
            "cookie2": "new_c2",
        }
        # External re-login (no token rotation happened in this engine).
        with credential_file_lock(cookie_file):
            write_private_json(cookie_file, new_cookies)

        eng.http.get_json = Mock(return_value=(200, _normal_search_ret()))

        result = eng.search("测试商品", limit=1)

        assert len(result["items"]) == 1
        assert eng.cookies == new_cookies
        assert eng._get_cookie("_m_h5_tk") == "new_tk_9000"
        assert eng._get_cookie("old_only") is None  # old account cookies dropped
        assert eng.cookies_file_sig == read_file_signature(cookie_file)
        assert getattr(eng, "_cookies_file_stale", False) is False

    def test_stale_writeback_warning_logged_once_per_call(self, tmp_path, caplog):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps(
                {"_m_h5_tk": "old_tk_1000", "_tb_token_": "old_tb", "cookie2": "old_c2"}
            ),
            encoding="utf-8",
        )
        eng = TaobaoEngine(cookies_path=str(cookie_file))

        relogin_done = False

        def fake_get_json(url, **kwargs):
            nonlocal relogin_done
            if not relogin_done:
                relogin_done = True
                eng.session.cookies.set("_m_h5_tk", "old_rotated_2000", domain=".taobao.com")
                with credential_file_lock(cookie_file):
                    write_private_json(
                        cookie_file,
                        {
                            "_m_h5_tk": "new_tk_9000",
                            "_tb_token_": "new_tb",
                            "cookie2": "new_c2",
                        },
                    )
            # TOKEN errors make _mtop retry, exercising multiple writebacks.
            return (200, {"ret": ["FAIL_SYS_TOKEN_EXPIRED::令牌过期"], "data": {}})

        eng.http.get_json = Mock(side_effect=fake_get_json)

        with caplog.at_level(logging.WARNING, logger="cn_scraper_mcp.engines.taobao"):
            eng._mtop("mtop.test.api", "1.0", {}, tries=3)

        warnings = [
            r for r in caplog.records if "Skipped rotated cookie writeback" in r.message
        ]
        assert len(warnings) == 1
        assert json.loads(cookie_file.read_text(encoding="utf-8"))["_m_h5_tk"] == "new_tk_9000"


class TestTaobaoSharedRateLimitBucket:
    """MTOP, retries and the item-page fallback share one minimum interval."""

    def test_engine_rate_limit_key_covers_all_taobao_hosts(self, tmp_path):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "tk_1000", "_tb_token_": "tb", "cookie2": "c2"}),
            encoding="utf-8",
        )
        eng = TaobaoEngine(cookies_path=str(cookie_file))

        buckets = {
            eng.http._bucket("h5api.m.taobao.com"),
            eng.http._bucket("item.taobao.com"),
            eng.http._bucket("detail.tmall.com"),
        }
        assert len(buckets) == 1

    def test_mtop_then_page_fallback_waits_full_interval(self, tmp_path, monkeypatch):
        min_interval = 2.0
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", str(min_interval))
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "tk_1000", "_tb_token_": "tb", "cookie2": "c2"}),
            encoding="utf-8",
        )
        eng = TaobaoEngine(cookies_path=str(cookie_file))

        clock = {"now": 1000.0}
        request_times: list[float] = []
        sleeps: list[float] = []

        def fake_monotonic() -> float:
            return clock["now"]

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock["now"] += seconds

        # Replace only http.py's view of time so the global clock is untouched.
        monkeypatch.setattr(
            "cn_scraper_mcp.http.time",
            SimpleNamespace(monotonic=fake_monotonic, sleep=fake_sleep),
        )

        def fake_request(method, url, **kwargs):
            request_times.append(clock["now"])
            return MagicMock(
                status_code=200,
                text=json.dumps(
                    {"ret": ["FAIL_SYS_HSF_INVOKE_ERROR::服务异常"], "data": {}}
                ),
                headers={"Content-Type": "application/json"},
            )

        page_body = (
            '<script>var itemId = "123456";</script>'
            '<span class="mainTitle--abc" title="测试商品">测试商品</span>'
            '<span class="shopName--abc" title="测试店铺">测试店铺</span>'
        )

        def fake_get(url, **kwargs):
            request_times.append(clock["now"])
            return MagicMock(status_code=200, text=page_body)

        eng.session = MagicMock()
        eng.session.request = Mock(side_effect=fake_request)
        eng.session.get = Mock(side_effect=fake_get)

        result = eng.item_detail("123456")

        assert result["title"] == "测试商品"
        assert len(request_times) == 2
        gap = request_times[1] - request_times[0]
        assert gap >= min_interval - 1e-9, f"fallback only waited {gap}s"
        assert any(abs(s - min_interval) < 1e-9 for s in sleeps)
        eng.session.request.assert_called_once()
        eng.session.get.assert_called_once()


class TestTaobaoRiskControlAndInterval:
    """RGV587 / FAIL_SYS_USER_VALIDATE abort immediately and request interval is configurable."""

    @pytest.mark.parametrize(
        "ret_value,expected_code",
        [
            (["RGV587_ERROR::SM::请稍后重试"], "RGV587"),
            (["FAIL_SYS_USER_VALIDATE::验证失败"], "FAIL_SYS_USER_VALIDATE"),
        ],
    )
    def test_mtop_risk_control_raises_rate_limit_without_retry(
        self, engine, ret_value, expected_code
    ):
        engine.session.cookies.get.return_value = "abc123_1000"
        engine.http.get_json = Mock(return_value=(200, {"ret": ret_value, "data": {}}))

        with pytest.raises(RateLimitError) as exc_info:
            engine.search("test", limit=5)

        assert exc_info.value.code == "RATE_LIMITED"
        assert expected_code in exc_info.value.message
        assert engine.http.get_json.call_count == 1

    def test_min_interval_defaults_to_two_seconds_and_honors_env(self, tmp_path, monkeypatch):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "tk_1", "_tb_token_": "tb", "cookie2": "c2"}),
            encoding="utf-8",
        )

        monkeypatch.delenv("TAOBAO_MIN_INTERVAL", raising=False)
        assert TaobaoEngine(cookies_path=str(cookie_file)).http.rate_limit_interval == DEFAULT_MIN_INTERVAL
        assert DEFAULT_MIN_INTERVAL == 2.0

        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "0")
        assert TaobaoEngine(cookies_path=str(cookie_file)).http.rate_limit_interval == 0.0

        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "3.5")
        assert TaobaoEngine(cookies_path=str(cookie_file)).http.rate_limit_interval == 3.5

        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "1e308")
        assert TaobaoEngine(cookies_path=str(cookie_file)).http.rate_limit_interval == MAX_MIN_INTERVAL
        assert MAX_MIN_INTERVAL == 60.0

        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "invalid")
        assert TaobaoEngine(cookies_path=str(cookie_file)).http.rate_limit_interval == 2.0

    def test_concurrent_search_serializes_and_enforces_min_interval(self, tmp_path, monkeypatch):
        min_interval = 0.08
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", str(min_interval))
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "tk_1000", "_tb_token_": "tb", "cookie2": "c2"}),
            encoding="utf-8",
        )

        eng = TaobaoEngine(cookies_path=str(cookie_file))
        start_times: list[float] = []
        in_flight = 0
        max_in_flight = 0
        probe_lock = threading.Lock()
        barrier = threading.Barrier(4)
        payload = json.dumps(_normal_search_ret())

        def fake_request(method, url, **kwargs):
            nonlocal in_flight, max_in_flight
            with probe_lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                start_times.append(time.monotonic())
            time.sleep(0.005)
            with probe_lock:
                in_flight -= 1
            return MagicMock(
                status_code=200,
                text=payload,
                headers={"Content-Type": "application/json"},
            )

        eng.session.request = Mock(side_effect=fake_request)

        def _worker(idx: int):
            barrier.wait()
            return eng.search(f"kw-{idx}", limit=1)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_worker, range(4)))

        assert len(results) == 4
        assert all(len(r["items"]) == 1 for r in results)
        assert max_in_flight == 1
        assert len(start_times) == 4
        gaps = [start_times[i + 1] - start_times[i] for i in range(3)]
        assert all(gap >= min_interval - 0.005 for gap in gaps), f"gaps too small: {gaps}"


class TestTaobaoServerCaching:
    """server.py caches TaobaoEngine; the engine itself reloads rotated cookies."""

    @pytest.fixture(autouse=True)
    def _reset_cache(self):
        server._taobao_engine = None
        yield
        server._taobao_engine = None

    @pytest.mark.parametrize("mode", ["delete", "empty"])
    def test_deleted_or_emptied_cookie_file_stops_old_account(self, tmp_path, monkeypatch, mode):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "tk_old_1", "cookie2": "c2_old", "unb": "u_old"}),
            encoding="utf-8",
        )
        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(cookie_file))
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "0")

        eng = server._get_taobao_engine()
        eng.http.get_json = Mock(return_value=(200, _normal_search_ret()))
        assert len(server.taobao_search("华为mate70", limit=1)["items"]) == 1

        if mode == "delete":
            cookie_file.unlink()
        else:
            cookie_file.write_text("{}", encoding="utf-8")
        calls_before = eng.http.get_json.call_count

        res = server.taobao_search("华为mate70", limit=1)
        assert "items" not in res
        assert "Cookie" in json.dumps(res, ensure_ascii=False)
        assert eng.http.get_json.call_count == calls_before  # nothing was sent
        assert eng.cookies == {}
        assert not any(True for _ in eng.session.cookies.jar)

        # A fresh login file is picked up again by the same engine.
        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "tk_new_1", "cookie2": "c2_new", "unb": "u_new"}),
            encoding="utf-8",
        )
        assert len(server.taobao_search("华为mate70", limit=1)["items"]) == 1
        assert server._get_taobao_engine() is eng
        assert eng.cookies["cookie2"] == "c2_new"

    def test_failed_path_swap_keeps_previous_engine(self, tmp_path, monkeypatch):
        first = tmp_path / "a.json"
        first.write_text(json.dumps({"_m_h5_tk": "tk_a_1", "cookie2": "c2_a"}), encoding="utf-8")
        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(first))
        eng1 = server._get_taobao_engine()

        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(tmp_path / "missing.json"))
        with pytest.raises(FileNotFoundError):
            server._get_taobao_engine()
        assert server._taobao_engine is eng1

    def test_reuses_engine_and_reloads_on_external_file_change(self, tmp_path, monkeypatch):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps(
                {
                    "_m_h5_tk": "tk_initial_1",
                    "_m_h5_tk_enc": "enc_1",
                    "_tb_token_": "tb_1",
                    "cookie2": "c2_1",
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(cookie_file))
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "0")

        eng1 = server._get_taobao_engine()
        eng2 = server._get_taobao_engine()
        assert eng1 is eng2

        # Self-persisted token rotation must NOT force engine recreation
        def fake_get_json(url, **kwargs):
            eng1.session.cookies.set("_m_h5_tk", "tk_rotated_2", domain=".taobao.com")
            return (200, _normal_search_ret())

        eng1.http.get_json = Mock(side_effect=fake_get_json)
        res = server.taobao_search("华为mate70", limit=1)
        assert len(res["items"]) == 1
        assert server._get_taobao_engine() is eng1

        # External same-size overwrite with identical mtime must be picked up by
        # the cached engine's own reload, without rebuilding it.
        prev_stat = os.stat(cookie_file)
        tmp_external = tmp_path / "taobao.tmp"
        tmp_external.write_text(
            json.dumps(
                {
                    "_m_h5_tk": "tk_rotated_9",
                    "_m_h5_tk_enc": "enc_1",
                    "_tb_token_": "tb_1",
                    "cookie2": "c2_1",
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(tmp_external, cookie_file)
        os.utime(cookie_file, ns=(prev_stat.st_atime_ns, prev_stat.st_mtime_ns))

        eng3 = server._get_taobao_engine()
        assert eng3 is eng1

        tokens = []

        def recording_get_json(url, **kwargs):
            tokens.append(eng1._get_cookie("_m_h5_tk"))
            return (200, _normal_search_ret())

        eng1.http.get_json = Mock(side_effect=recording_get_json)
        res = server.taobao_search("华为mate70", limit=1)
        assert len(res["items"]) == 1
        assert tokens == ["tk_rotated_9"]

    def test_engine_reused_when_probed_during_own_writeback(self, tmp_path, monkeypatch):
        """A concurrent engine lookup inside the writeback window keeps the engine.

        The engine's locked ``os.replace`` has already changed the on-disk file
        while its own signature update has not happened yet.  Rebuilding the
        engine there would start a second HttpClient/request lock that sends
        concurrently with the old one, ignoring the minimum interval.
        """
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps(
                {
                    "_m_h5_tk": "tk_initial_1",
                    "_m_h5_tk_enc": "enc_1",
                    "_tb_token_": "tb_1",
                    "cookie2": "c2_1",
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(cookie_file))
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "0")

        eng = server._get_taobao_engine()
        probed = []
        real_replace = os.replace

        def replace_then_probe(src, dst, *args, **kwargs):
            real_replace(src, dst, *args, **kwargs)
            probed.append(server._get_taobao_engine())

        monkeypatch.setattr("cn_scraper_mcp.auth.os.replace", replace_then_probe)

        eng.session.cookies.set("_m_h5_tk", "tk_self_rotated_2", domain=".taobao.com")
        eng._persist_rotated_cookies()

        assert probed == [eng]
        assert server._get_taobao_engine() is eng
        persisted = json.loads(cookie_file.read_text(encoding="utf-8"))
        assert persisted["_m_h5_tk"] == "tk_self_rotated_2"
        assert eng.cookies_file_sig == read_file_signature(cookie_file)

    def test_relogin_reuses_engine_uses_new_cookies_and_keeps_interval(
        self, tmp_path, monkeypatch
    ):
        """After a re-login the same engine is reused, with spacing preserved."""
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps(
                {
                    "_m_h5_tk": "tk_initial_1",
                    "_m_h5_tk_enc": "enc_1",
                    "_tb_token_": "tb_1",
                    "cookie2": "c2_1",
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(cookie_file))
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "1.0")

        eng = server._get_taobao_engine()
        sends: list[tuple[float, str]] = []

        def fake_request(method, url, **kwargs):
            sends.append((time.monotonic(), eng._get_cookie("_m_h5_tk")))
            return MagicMock(
                status_code=200,
                text=json.dumps(_normal_search_ret()),
                headers={"Content-Type": "application/json"},
            )

        eng.session.request = Mock(side_effect=fake_request)

        clock = {"now": 1000.0}

        def fake_sleep(seconds):
            clock["now"] += seconds

        with patch("time.sleep", side_effect=fake_sleep), patch(
            "time.monotonic", side_effect=lambda: clock["now"]
        ):
            first = eng.search("华为mate70", limit=1)

            # Re-login for another account replaces the cookie file.
            replacement = tmp_path / "taobao.relogin.json"
            replacement.write_text(
                json.dumps(
                    {
                        "_m_h5_tk": "tk_new_2",
                        "_m_h5_tk_enc": "enc_2",
                        "_tb_token_": "tb_2",
                        "cookie2": "c2_2",
                    }
                ),
                encoding="utf-8",
            )
            os.replace(replacement, cookie_file)

            eng_after = server._get_taobao_engine()
            assert eng_after is eng
            second = eng_after.search("华为mate70", limit=1)

        assert len(first["items"]) == 1
        assert len(second["items"]) == 1
        assert [token for _ts, token in sends] == ["tk_initial_1", "tk_new_2"]
        gap = sends[1][0] - sends[0][0]
        assert gap >= 1.0, f"post-relogin request gap {gap:.3f}s < 1.0s"

    def test_new_engine_when_cookie_path_changes_keeps_rate_limit_state(
        self, tmp_path, monkeypatch
    ):
        file_a = tmp_path / "a.json"
        file_b = tmp_path / "b.json"
        for path, token in ((file_a, "tk_a"), (file_b, "tk_b")):
            path.write_text(
                json.dumps({"_m_h5_tk": token, "_tb_token_": "tb", "cookie2": "c2"}),
                encoding="utf-8",
            )
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "2.0")

        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(file_a))
        eng_a = server._get_taobao_engine()
        eng_a.http._last_request_time["taobao"] = 123.0

        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(file_b))
        eng_b = server._get_taobao_engine()

        assert eng_b is not eng_a
        assert eng_b.cookies["_m_h5_tk"] == "tk_b"
        assert eng_b.http._last_request_time.get("taobao") == 123.0

    def test_engine_created_when_cookie_file_appears_later(self, tmp_path, monkeypatch):
        cookie_file = tmp_path / "taobao.json"
        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(cookie_file))
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "0")

        missing = server.taobao_search("华为mate70", limit=1)
        assert missing["ok"] is False
        assert missing["error"]["code"] == "COOKIE_MISSING"
        assert server._taobao_engine is None

        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "tk_1", "_tb_token_": "tb", "cookie2": "c2"}),
            encoding="utf-8",
        )
        eng = server._get_taobao_engine()
        assert eng.cookies["_m_h5_tk"] == "tk_1"

    def test_server_maps_risk_control_to_rate_limited_error(self, tmp_path, monkeypatch):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "tk_1", "_tb_token_": "tb", "cookie2": "c2"}),
            encoding="utf-8",
        )
        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(cookie_file))
        monkeypatch.setenv("TAOBAO_MIN_INTERVAL", "0")

        eng = server._get_taobao_engine()
        eng.http.get_json = Mock(
            return_value=(200, {"ret": ["RGV587_ERROR::SM::请稍后重试"], "data": {}})
        )

        search_res = server.taobao_search("test", limit=5)
        assert search_res["ok"] is False
        assert search_res["error"]["code"] == "RATE_LIMITED"
        assert search_res["error"]["retryable"] is True

        with patch.object(eng.session, "get") as mock_get:
            product_res = server.taobao_product("123456")
        mock_get.assert_not_called()
        assert product_res["ok"] is False
        assert product_res["error"]["code"] == "RATE_LIMITED"
        assert product_res["error"]["retryable"] is True
