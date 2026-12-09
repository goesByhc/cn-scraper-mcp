"""Unit tests for CDP cookie harvest — CookieHarvester class.

ALL mocks — no real browser, websocket, or filesystem side effects.
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest

from cn_scraper_mcp.auth import AUTH_PROFILES
from cn_scraper_mcp.cookie_harvest import (
    CookieHarvester,
    CookieHarvestError,
)

# ── CDP mock helpers ────────────────────────────────────────────


def _mock_cdp_client(cookie_dict: dict[str, str]):
    """Patch CDPClient so connect/get_all_cookies/close return mocked data.

    Returns a context manager that patches CDPClient to return *cookie_dict*
    from get_all_cookies(domain=...).  connect() and close() are no-ops.
    """

    class MockCDPClient:
        def __init__(self, port=None, timeout=None):
            pass

        async def connect(self, url_hint=None):
            pass

        async def close(self):
            pass

        async def get_all_cookies(self, domain=None):
            return cookie_dict

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    return patch(
        "cn_scraper_mcp.cookie_harvest.CDPClient",
        new=MockCDPClient,
    )


# ── Tests: harvest success ───────────────────────────────────────


def test_harvest_taobao_cookies(tmp_path, monkeypatch):
    """Harvest taobao cookies — filters to .taobao.com, saves correctly."""
    monkeypatch.setattr("cn_scraper_mcp.cookie_harvest.COOKIE_DIR", tmp_path)

    # get_all_cookies already returns filtered dict — no CDP metadata needed
    taobao_dict = {
        "_m_h5_tk": "abc123def456",
        "_tb_token_": "token_xyz789",
        "cookie2": "val_cookie2",
        "isg": "val_isg",
    }

    with _mock_cdp_client(taobao_dict):
        harvester = CookieHarvester()
        result = harvester.harvest("taobao", port=9222)

    assert result["platform"] == "taobao"
    assert result["count"] == 4
    assert result["status"] == "ok"
    assert result["saved_to"] == str(tmp_path / "taobao.json")

    saved_path = tmp_path / "taobao.json"
    assert saved_path.exists()
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    assert set(saved.keys()) == {"_m_h5_tk", "_tb_token_", "cookie2", "isg"}
    assert isinstance(saved["_m_h5_tk"], str)
    assert isinstance(saved["_tb_token_"], str)


def test_harvest_xiaohongshu_cookies(tmp_path, monkeypatch):
    """Harvest xiaohongshu cookies with correct domain filtering."""
    monkeypatch.setattr("cn_scraper_mcp.cookie_harvest.COOKIE_DIR", tmp_path)

    xhs_dict = {"web_session": "xhs_session_value", "a1": "a1_value", "webId": "webid_val"}

    with _mock_cdp_client(xhs_dict):
        harvester = CookieHarvester()
        result = harvester.harvest("xiaohongshu", port=9251)

    assert result["platform"] == "xiaohongshu"
    assert result["count"] == 3
    assert result["status"] == "ok"
    assert result["saved_to"] == str(tmp_path / "xiaohongshu.json")

    saved = json.loads((tmp_path / "xiaohongshu.json").read_text(encoding="utf-8"))
    assert set(saved.keys()) == {"web_session", "a1", "webId"}


# ── Tests: platform validation ──────────────────────────────────


def test_platform_not_supported():
    """Raises ValueError for unsupported platform name."""
    harvester = CookieHarvester()
    with pytest.raises(ValueError, match="Unsupported platform"):
        harvester.harvest("unsupported_platform", port=9222)


def test_profile_platform_requires_guided_login(tmp_path, monkeypatch):
    """Direct harvesting must not create an unused JSON file for JD."""
    monkeypatch.setattr("cn_scraper_mcp.cookie_harvest.COOKIE_DIR", tmp_path)

    result = CookieHarvester().harvest("jd", port=9247)

    assert result["status"] == "profile_required"
    assert result["saved_to"] is None
    assert "guided_login" in result["hint"]
    assert not (tmp_path / "jd.json").exists()


def test_platform_registry_completeness():
    """All expected platforms are in AUTH_PROFILES."""
    expected = {
        "taobao",
        "xiaohongshu",
        "zhihu",
        "zsxq",
        "jd",
        "pdd",
        "weibo",
        "douyin",
        "douban",
        "dianping",
    }
    assert set(AUTH_PROFILES.keys()) == expected


def test_platform_domains_correct():
    """Each platform maps to the correct domain."""
    assert AUTH_PROFILES["taobao"].cookie_domain == ".taobao.com"
    assert AUTH_PROFILES["xiaohongshu"].cookie_domain == ".xiaohongshu.com"
    assert AUTH_PROFILES["zhihu"].cookie_domain == ".zhihu.com"
    assert AUTH_PROFILES["zsxq"].cookie_domain == ".zsxq.com"
    assert AUTH_PROFILES["jd"].cookie_domain == ".jd.com"
    assert AUTH_PROFILES["pdd"].cookie_domain == ".yangkeduo.com"


# ── Tests: CDP connection failure ───────────────────────────────


def test_cdp_connection_refused():
    """CookieHarvestError when CDP port is not listening."""
    with patch(
        "cn_scraper_mcp.cookie_harvest.CDPClient.connect",
        side_effect=Exception("Cannot reach CDP on port 9222"),
    ):
        harvester = CookieHarvester()
        with pytest.raises(CookieHarvestError, match="CDP error"):
            harvester.harvest("taobao", port=9999)


def test_no_page_targets():
    """CookieHarvestError when no page targets are available."""
    with patch(
        "cn_scraper_mcp.cookie_harvest.CDPClient.connect",
        side_effect=Exception("No page target found"),
    ):
        harvester = CookieHarvester()
        with pytest.raises(CookieHarvestError, match="CDP error"):
            harvester.harvest("taobao", port=9222)


def test_websocket_connection_failure():
    """CookieHarvestError when websocket connection fails."""
    with patch(
        "cn_scraper_mcp.cookie_harvest.CDPClient.connect",
        side_effect=Exception("Connection reset"),
    ):
        harvester = CookieHarvester()
        with pytest.raises(CookieHarvestError, match="CDP error"):
            harvester.harvest("taobao", port=9222)


# ── Tests: cookie save path ─────────────────────────────────────


def test_cookies_saved_to_correct_path(tmp_path, monkeypatch):
    """Cookies are saved to ~/.cn-scraper-cookies/<platform>.json."""
    monkeypatch.setattr("cn_scraper_mcp.cookie_harvest.COOKIE_DIR", tmp_path)

    xhs_dict = {"web_session": "xhs_session_value", "a1": "a1_value", "webId": "webid_val"}

    with _mock_cdp_client(xhs_dict):
        harvester = CookieHarvester()
        result = harvester.harvest("xiaohongshu", port=9222)

    assert result["saved_to"] == str(tmp_path / "xiaohongshu.json")
    assert (tmp_path / "xiaohongshu.json").exists()


# ── Tests: no cookies for platform ──────────────────────────────


def test_harvest_no_matching_cookies(tmp_path, monkeypatch):
    """When no cookies match the domain, count is 0 and file is not saved."""
    monkeypatch.setattr("cn_scraper_mcp.cookie_harvest.COOKIE_DIR", tmp_path)

    with _mock_cdp_client({}):
        harvester = CookieHarvester()
        result = harvester.harvest("taobao", port=9222)

    assert result["platform"] == "taobao"
    assert result["count"] == 0
    assert result["status"] == "empty"  # empty harvest, file NOT overwritten
    assert result["saved_to"] is None

    # Old file should NOT exist (never saved)
    assert not (tmp_path / "taobao.json").exists()


def test_empty_login_signal_preserves_existing_cookies(tmp_path, monkeypatch):
    """An empty login-signal value must not overwrite a valid cookie cache."""
    monkeypatch.setattr("cn_scraper_mcp.cookie_harvest.COOKIE_DIR", tmp_path)
    save_path = tmp_path / "taobao.json"
    save_path.write_text(
        json.dumps({"_m_h5_tk": "existing-token", "cookie2": "existing-cookie"}),
        encoding="utf-8",
    )

    with _mock_cdp_client({"_m_h5_tk": "", "cna": "anonymous-cookie"}):
        result = CookieHarvester().harvest("taobao", port=9222)

    assert result["status"] == "partial"
    assert result["saved_to"] is None
    assert json.loads(save_path.read_text(encoding="utf-8")) == {
        "_m_h5_tk": "existing-token",
        "cookie2": "existing-cookie",
    }


# ── Tests: HttpOnly cookies are captured ────────────────────────


def test_httponly_cookies_harvested(tmp_path, monkeypatch):
    """HttpOnly cookies (invisible to JS) are harvested via CDP."""
    monkeypatch.setattr("cn_scraper_mcp.cookie_harvest.COOKIE_DIR", tmp_path)

    cookie_dict = {
        "_m_h5_tk": "tk_signal_for_harvest",
        "httponly_secret": "secret_value",
        "js_visible": "visible_value",
    }

    with _mock_cdp_client(cookie_dict):
        harvester = CookieHarvester()
        result = harvester.harvest("taobao", port=9222)

    assert result["count"] == 3
    saved = json.loads((tmp_path / "taobao.json").read_text(encoding="utf-8"))
    # Both values are flat strings (engine-compatible)
    assert saved["_m_h5_tk"] == "tk_signal_for_harvest"
    assert saved["httponly_secret"] == "secret_value"
    assert saved["js_visible"] == "visible_value"


# ── Tests: CDP port environment override ────────────────────────


def test_harvest_taobao_respects_cdp_port_env(tmp_path, monkeypatch):
    """TAOBAO_CDP_PORT overrides default port 9222 when port is not passed."""
    monkeypatch.setattr("cn_scraper_mcp.cookie_harvest.COOKIE_DIR", tmp_path)
    monkeypatch.setenv("TAOBAO_CDP_PORT", "9333")
    seen_ports: list[int | None] = []

    class RecordingCDPClient:
        def __init__(self, port=None, timeout=None):
            seen_ports.append(port)

        async def connect(self, url_hint=None):
            pass

        async def close(self):
            pass

        async def get_all_cookies(self, domain=None):
            return {"_m_h5_tk": "tk_val", "cookie2": "c2_val"}

    with patch("cn_scraper_mcp.cookie_harvest.CDPClient", new=RecordingCDPClient):
        harvester = CookieHarvester()
        result = harvester.harvest("taobao")
        raw = harvester.harvest_raw("taobao")
        explicit = harvester.harvest("taobao", port=9444)

    assert result["status"] == "ok"
    assert raw["_m_h5_tk"] == "tk_val"
    assert explicit["status"] == "ok"
    assert seen_ports == [9333, 9333, 9444]


def test_harvest_taobao_respects_cookies_file_env(tmp_path, monkeypatch):
    """TAOBAO_COOKIES_FILE directs harvest saves to the exact path engines reload from."""
    custom_file = tmp_path / "custom" / "my_taobao.json"
    monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(custom_file))

    with _mock_cdp_client({"_m_h5_tk": "tk_custom", "cookie2": "c2_custom"}):
        result = CookieHarvester().harvest("taobao", port=9222)

    assert result["status"] == "ok"
    assert result["saved_to"] == str(custom_file.resolve())
    assert json.loads(custom_file.read_text(encoding="utf-8")) == {
        "_m_h5_tk": "tk_custom",
        "cookie2": "c2_custom",
    }


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission bits only")
def test_harvest_replaces_credential_file_with_0600_under_umask_022(tmp_path, monkeypatch):
    """Harvesting over a 0644 cookie file must leave a 0600 file (not 0644)."""
    import stat as stat_module

    monkeypatch.setattr("cn_scraper_mcp.cookie_harvest.COOKIE_DIR", tmp_path)
    save_path = tmp_path / "taobao.json"
    save_path.write_text(
        json.dumps({"_m_h5_tk": "existing-token", "cookie2": "existing-cookie"}),
        encoding="utf-8",
    )
    os.chmod(save_path, 0o644)

    old_umask = os.umask(0o022)
    try:
        with _mock_cdp_client({"_m_h5_tk": "new-token", "cookie2": "new-cookie"}):
            result = CookieHarvester().harvest("taobao", port=9222)
    finally:
        os.umask(old_umask)

    assert result["status"] == "ok"
    mode = stat_module.S_IMODE(save_path.stat().st_mode)
    assert mode == 0o600
    # The credential lock creates a sidecar <name>.lock file; it is private too.
    lock_file = save_path.with_name(f"{save_path.name}.lock")
    assert stat_module.S_IMODE(lock_file.stat().st_mode) == 0o600
    saved_files = sorted(
        p.name for p in tmp_path.iterdir() if not p.name.endswith(".lock")
    )
    assert saved_files == ["taobao.json"]

def test_relogin_harvest_save_waits_for_inflight_engine_writeback(tmp_path, monkeypatch):
    """R2: a harvest save cannot interleave with an engine's locked writeback.

    The engine's ``update_cookies`` pauses inside ``write_private_json`` while
    holding the credential lock.  The harvester must block on that same lock,
    and its fresh re-login cookies must be the file left on disk.
    """
    import threading

    from cn_scraper_mcp.auth import write_private_json
    from cn_scraper_mcp.engines.taobao import TaobaoEngine

    monkeypatch.setattr("cn_scraper_mcp.cookie_harvest.COOKIE_DIR", tmp_path)
    monkeypatch.delenv("TAOBAO_COOKIES_FILE", raising=False)
    cookie_file = tmp_path / "taobao.json"
    cookie_file.write_text(
        json.dumps({"_m_h5_tk": "old_account_1000", "cookie2": "old_c2"}),
        encoding="utf-8",
    )
    eng = TaobaoEngine(cookies_path=str(cookie_file))
    eng.session.cookies.set("_m_h5_tk", "old_rotated_2000", domain=".taobao.com")

    real_write = write_private_json
    write_started = threading.Event()
    allow_write = threading.Event()

    def paused_write(path, data):
        write_started.set()
        assert allow_write.wait(10), "engine writeback was never released"
        return real_write(path, data)

    # Only the auth module's reference is paused; the harvester keeps its own
    # direct reference to the real writer.
    monkeypatch.setattr("cn_scraper_mcp.auth.write_private_json", paused_write)

    harvest_done = threading.Event()
    harvest_result: dict = {}
    new_login = {"_m_h5_tk": "new_login_9000", "cookie2": "new_c2"}

    def harvest():
        harvest_result["value"] = CookieHarvester()._save_cookies(
            "taobao", dict(new_login), AUTH_PROFILES["taobao"]
        )
        harvest_done.set()

    engine_thread = threading.Thread(target=eng._persist_rotated_cookies)
    harvest_thread = threading.Thread(target=harvest)
    try:
        engine_thread.start()
        assert write_started.wait(10), "engine never reached the locked write"
        harvest_thread.start()
        # While the engine owns the credential lock the harvest must wait.
        assert not harvest_done.wait(0.3), "harvest save did not wait for the lock"
    finally:
        allow_write.set()
        engine_thread.join(10)
        harvest_thread.join(10)

    assert not engine_thread.is_alive()
    assert not harvest_thread.is_alive()
    assert harvest_result["value"]["status"] == "ok"
    # The re-login save ran last, so its cookies are the ones kept.
    assert json.loads(cookie_file.read_text(encoding="utf-8")) == new_login
