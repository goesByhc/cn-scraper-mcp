"""Unit tests for auth.py — CookieFileManager and check_all_cookies.

ALL mocks — no real filesystem, no real cookie files.
NEVER asserts on cookie VALUES — only field names and metadata.
"""

import dataclasses
import datetime
import json
import logging
import os
import threading
from pathlib import Path
from unittest.mock import mock_open, patch

import pytest

from cn_scraper_mcp.auth import (
    AUTH_PROFILES,
    STALE_HOURS,
    AuthProfile,
    CookieFileManager,
    CredentialCacheState,
    _check_jd_profile,
    check_all_cookies,
    credential_file_lock,
    read_file_signature,
    write_private_json,
)

# ═══════════════════════════════════════════════════════════════
# CookieFileManager — path resolution
# ═══════════════════════════════════════════════════════════════

class TestCookieFileManagerPathResolution:
    """Path resolution: explicit > env var > default."""

    def test_explicit_path_wins(self, monkeypatch):
        """Explicit path passed to __init__ takes highest priority."""
        monkeypatch.setenv("TAOBAO_COOKIES_FILE", "/env/taobao.json")
        # Use a Windows-aware path to avoid drive-letter differences from .resolve()
        explicit = Path("C:/explicit/taobao.json")
        mgr = CookieFileManager("taobao", cookies_path=str(explicit))
        assert str(mgr.resolve_path()) == str(explicit.resolve())

    def test_env_var_when_no_explicit(self, monkeypatch):
        """When no explicit path, env var is used."""
        env_path = Path("C:/env/taobao.json")
        monkeypatch.setenv("TAOBAO_COOKIES_FILE", str(env_path))
        mgr = CookieFileManager("taobao")
        assert str(mgr.resolve_path()) == str(env_path.resolve())

    def test_default_path_fallback(self, monkeypatch):
        """When no explicit path and no env var, use ~/.cn-scraper-cookies/<name>.json."""
        monkeypatch.delenv("TAOBAO_COOKIES_FILE", raising=False)
        mgr = CookieFileManager("taobao")
        resolved = mgr.resolve_path()
        assert resolved.name == "taobao.json"
        assert ".cn-scraper-cookies" in str(resolved)

    def test_unknown_platform_raises(self):
        """Passing an unknown platform raises ValueError."""
        with pytest.raises(ValueError, match="Unknown platform"):
            CookieFileManager("not_a_platform")


# ═══════════════════════════════════════════════════════════════
# CookieFileManager — field validation
# ═══════════════════════════════════════════════════════════════

class TestCookieFileManagerValidation:
    """Required-field validation per platform."""

    def test_taobao_all_required_present(self):
        mgr = CookieFileManager("taobao", cookies_path="/tmp/t.json")
        missing = mgr.validate({
            "_m_h5_tk": "hidden",
            "_tb_token_": "hidden",
            "cookie2": "hidden",
        })
        assert missing == []

    def test_taobao_missing_one_field(self):
        mgr = CookieFileManager("taobao", cookies_path="/tmp/t.json")
        missing = mgr.validate({
            "_m_h5_tk": "hidden",
            "_tb_token_": "hidden",
            # cookie2 missing
        })
        assert missing == ["cookie2"]

    def test_taobao_empty_string_treated_as_missing(self):
        mgr = CookieFileManager("taobao", cookies_path="/tmp/t.json")
        missing = mgr.validate({
            "_m_h5_tk": "hidden",
            "_tb_token_": "",
            "cookie2": "hidden",
        })
        assert "_tb_token_" in missing

    def test_taobao_none_treated_as_missing(self):
        mgr = CookieFileManager("taobao", cookies_path="/tmp/t.json")
        missing = mgr.validate({
            "_m_h5_tk": None,
            "_tb_token_": "hidden",
            "cookie2": "hidden",
        })
        assert "_m_h5_tk" in missing

    def test_xiaohongshu_required_fields(self):
        mgr = CookieFileManager("xiaohongshu", cookies_path="/tmp/x.json")
        missing = mgr.validate({"web_session": "hidden", "a1": "hidden"})
        assert missing == []

        missing = mgr.validate({"web_session": "hidden"})
        assert missing == ["a1"]

    def test_zhihu_required_fields(self):
        mgr = CookieFileManager("zhihu", cookies_path="/tmp/z.json")
        missing = mgr.validate({"z_c0": "hidden"})
        assert missing == []

        missing = mgr.validate({})
        assert missing == ["z_c0"]

    def test_zsxq_required_fields(self):
        mgr = CookieFileManager("zsxq", cookies_path="/tmp/zs.json")
        missing = mgr.validate({"zsxq_access_token": "hidden"})
        assert missing == []

        missing = mgr.validate({"zsxq_access_token": ""})
        assert missing == ["zsxq_access_token"]


# ═══════════════════════════════════════════════════════════════
# CookieFileManager — check() (file exists + field validation)
# ═══════════════════════════════════════════════════════════════

class TestCookieFileManagerCheck:
    """check() method returns full status dict."""

    def test_file_not_exists(self, monkeypatch):
        """When file doesn't exist, exists=False and all required fields reported missing."""
        monkeypatch.delenv("TAOBAO_COOKIES_FILE", raising=False)
        mgr = CookieFileManager("taobao", cookies_path="/nonexistent/file.json")
        result = mgr.check()
        assert result["exists"] is False
        assert result["valid"] is False
        assert set(result["missing_fields"]) == {"_m_h5_tk", "_tb_token_", "cookie2"}
        assert result["age_hours"] is None
        assert result["stale"] is False

    def test_file_exists_all_fields_valid(self):
        """File exists with all required fields → valid=True."""
        cookie_data = {
            "_m_h5_tk": "hidden",
            "_tb_token_": "hidden",
            "cookie2": "hidden",
        }

        m_open = mock_open(read_data=json.dumps(cookie_data))

        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True), \
             patch.object(Path, "stat") as mock_stat:

            mock_stat.return_value.st_mtime = (
                datetime.datetime.now() - datetime.timedelta(hours=1)
            ).timestamp()

            mgr = CookieFileManager("taobao", cookies_path="/fake/taobao.json")
            result = mgr.check()

            assert result["exists"] is True
            assert result["valid"] is True
            assert result["missing_fields"] == []
            assert result["age_hours"] <= 1.1
            assert result["stale"] is False

    def test_file_exists_missing_fields(self):
        """File exists but missing required fields → valid=False."""
        cookie_data = {"_m_h5_tk": "hidden"}  # missing _tb_token_ and cookie2

        m_open = mock_open(read_data=json.dumps(cookie_data))

        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True), \
             patch.object(Path, "stat") as mock_stat:

            mock_stat.return_value.st_mtime = datetime.datetime.now().timestamp()

            mgr = CookieFileManager("taobao", cookies_path="/fake/taobao.json")
            result = mgr.check()

            assert result["exists"] is True
            assert result["valid"] is False
            assert set(result["missing_fields"]) == {"_tb_token_", "cookie2"}

    def test_stale_when_old(self):
        """File older than STALE_HOURS → stale=True."""
        cookie_data = {
            "_m_h5_tk": "hidden", "_tb_token_": "hidden", "cookie2": "hidden",
        }

        m_open = mock_open(read_data=json.dumps(cookie_data))
        old_time = (
            datetime.datetime.now() - datetime.timedelta(hours=STALE_HOURS + 10)
        ).timestamp()

        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True), \
             patch.object(Path, "stat") as mock_stat:

            mock_stat.return_value.st_mtime = old_time

            mgr = CookieFileManager("taobao", cookies_path="/fake/taobao.json")
            result = mgr.check()

            assert result["stale"] is True
            assert result["age_hours"] >= STALE_HOURS

    def test_unreadable_json_returns_error_status(self):
        """Invalid JSON → valid=False with error message in missing_fields."""
        m_open = mock_open(read_data="not valid json {{{")

        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True):

            mgr = CookieFileManager("taobao", cookies_path="/fake/bad.json")
            result = mgr.check()

            assert result["exists"] is True
            assert result["valid"] is False
            assert "<file unreadable" in result["missing_fields"][0]

    def test_result_never_contains_cookie_values(self):
        """CRITICAL: check() output must never contain cookie values."""
        cookie_data = {
            "_m_h5_tk": "secret_token_value",
            "_tb_token_": "another_secret",
            "cookie2": "super_secret_cookie",
        }

        m_open = mock_open(read_data=json.dumps(cookie_data))

        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True), \
             patch.object(Path, "stat") as mock_stat:

            mock_stat.return_value.st_mtime = datetime.datetime.now().timestamp()

            mgr = CookieFileManager("taobao", cookies_path="/fake/taobao.json")
            result = mgr.check()

            # Flatten all string values and verify no secret is leaked
            def flatten_strs(d):
                for v in d.values():
                    if isinstance(v, str):
                        yield v
                    elif isinstance(v, list):
                        yield from v

            all_strings = " ".join(flatten_strs(result))
            assert "secret_token_value" not in all_strings
            assert "another_secret" not in all_strings
            assert "super_secret_cookie" not in all_strings


# ═══════════════════════════════════════════════════════════════
# CookieFileManager — context manager
# ═══════════════════════════════════════════════════════════════

class TestCookieFileManagerContextManager:
    """Context manager opens and closes file properly."""

    def test_context_manager_reads_data(self):
        cookie_data = {"_m_h5_tk": "hidden", "_tb_token_": "hidden", "cookie2": "hidden"}

        with patch("builtins.open", mock_open()), \
             patch.object(Path, "exists", return_value=True), \
             patch("json.load", return_value=cookie_data):

            with CookieFileManager("taobao", cookies_path="/fake/taobao.json") as mgr:
                assert mgr.data is not None
                assert "_m_h5_tk" in mgr.data

    def test_context_manager_nonexistent_file_data_is_none(self):
        with patch("builtins.open", mock_open()), \
             patch.object(Path, "exists", return_value=False):

            with CookieFileManager("taobao", cookies_path="/fake/taobao.json") as mgr:
                assert mgr.data is None

    def test_data_non_dict_json_root_returns_none(self):
        with patch("builtins.open", mock_open()), \
             patch.object(Path, "exists", return_value=True), \
             patch("json.load", return_value=[]):

            with CookieFileManager("taobao", cookies_path="/fake/taobao.json") as mgr:
                assert mgr.data is None


# ═══════════════════════════════════════════════════════════════
# check_all_cookies
# ═══════════════════════════════════════════════════════════════

class TestCheckAllCookies:
    """check_all_cookies() aggregates all platforms."""

    def test_returns_all_platform_keys(self):
        """Result dict must contain all platform keys."""
        with patch.object(CookieFileManager, "check", return_value={
            "exists": False, "valid": False, "missing_fields": ["x"],
            "path": "/fake", "mtime": None, "age_hours": None, "stale": False,
        }), patch("cn_scraper_mcp.auth._check_jd_profile", return_value={
            "exists": False, "valid": False, "missing_fields": [],
            "path": "/none", "mtime": None, "age_hours": None, "stale": False,
        }):
            result = check_all_cookies()

            assert "taobao" in result
            assert "xiaohongshu" in result
            assert "zhihu" in result
            assert "zsxq" in result
            assert "jd" in result
            assert "pdd" in result
            assert "weibo" in result
            assert "douyin" in result
            assert "douban" in result
            assert "dianping" in result
            assert len(result) == 10

    def test_never_leaks_values(self):
        """check_all_cookies output must never contain cookie values."""
        with patch.object(CookieFileManager, "check", return_value={
            "exists": False, "valid": False, "missing_fields": ["_m_h5_tk"],
            "path": "/fake", "mtime": None, "age_hours": None, "stale": False,
        }), patch("cn_scraper_mcp.auth._check_jd_profile", return_value={
            "exists": False, "valid": False, "missing_fields": [],
            "path": "/none", "mtime": None, "age_hours": None, "stale": False,
        }):
            result = check_all_cookies()

            # Flatten all strings and verify no secret-looking content
            def collect_strings(d, depth=0):
                if depth > 10:
                    return
                if isinstance(d, dict):
                    for v in d.values():
                        yield from collect_strings(v, depth + 1)
                elif isinstance(d, list):
                    for item in d:
                        if isinstance(item, str):
                            yield item
                elif isinstance(d, str):
                    yield d

            all_text = " ".join(collect_strings(result))
            # field names are fine; actual values like "abc123def" should not appear
            assert "secret" not in all_text.lower()


# ═══════════════════════════════════════════════════════════════
# _check_jd_profile — JD special case
# ═══════════════════════════════════════════════════════════════

class TestJDProfile:
    """JD uses Chrome profile dir, not a JSON cookie file."""

    def test_jd_profile_exists(self):
        with patch.object(Path, "exists", return_value=True), \
             patch.object(Path, "is_dir", return_value=True), \
             patch.object(Path, "stat") as mock_stat:

            mock_stat.return_value.st_mtime = (
                datetime.datetime.now() - datetime.timedelta(hours=1)
            ).timestamp()

            result = _check_jd_profile()
            assert result["exists"] is True
            assert result["valid"] is True
            assert result["type"] == "chrome_profile_dir"
            assert result["stale"] is False
            assert result["age_hours"] <= 1.1

    def test_jd_profile_missing(self):
        with patch.object(Path, "exists", return_value=False), \
             patch.object(Path, "is_dir", return_value=False):

            result = _check_jd_profile()
            assert result["exists"] is False
            assert result["valid"] is False
            assert result["age_hours"] is None

    def test_jd_profile_exists_but_not_directory(self):
        """If .jd_login_profile is a file not a dir, treat as invalid."""
        with patch.object(Path, "exists", return_value=True), \
             patch.object(Path, "is_dir", return_value=False):

            result = _check_jd_profile()
            assert result["exists"] is False  # is_dir check fails


# ═══════════════════════════════════════════════════════════════
# AuthProfile — frozen dataclass
# ═══════════════════════════════════════════════════════════════

class TestAuthProfile:
    """AuthProfile is a frozen dataclass with auth-only fields (no business fields)."""

    def test_is_frozen(self):
        """AuthProfile must be immutable."""
        profile = AuthProfile(
            platform="test",
            cookie_filename="test.json",
            env_var="TEST_COOKIES",
            required_fields=("a", "b"),
            login_url="https://test.com/login",
            cookie_domain=".test.com",
        )
        with pytest.raises(dataclasses.FrozenInstanceError):
            profile.platform = "changed"  # type: ignore[misc]

    def test_contains_no_business_fields(self):
        """AuthProfile must NOT contain API endpoint, search params, DOM selectors, etc."""
        fields = {f.name for f in dataclasses.fields(AuthProfile)}
        business_fields = {
            "api_endpoint", "search_params", "dom_selector",
            "product_fields", "hot_list_fields", "comment_structure",
            "retry_rules",
        }
        assert fields.isdisjoint(business_fields), \
            f"AuthProfile must not contain business fields: {fields & business_fields}"

    def test_all_platforms_in_auth_profiles(self):
        """All supported platforms must be in AUTH_PROFILES."""
        expected = {"taobao", "xiaohongshu", "zhihu", "zsxq", "pdd", "weibo", "douyin", "jd", "douban", "dianping"}
        assert set(AUTH_PROFILES.keys()) == expected

    def test_douyin_requires_session_cookie(self):
        assert AUTH_PROFILES["douyin"].required_fields == ("sessionid",)

    def test_non_profile_platforms_have_cookie_filename(self):
        """Non-profile platforms must have a cookie_filename."""
        for name, profile in AUTH_PROFILES.items():
            if not profile.is_profile:
                assert profile.cookie_filename, f"{name}: cookie_filename must not be empty"
                assert profile.env_var, f"{name}: env_var must not be empty"

    def test_jd_is_profile(self):
        """JD is the only profile-based platform."""
        assert AUTH_PROFILES["jd"].is_profile is True
        assert AUTH_PROFILES["jd"].cookie_filename == ""

    def test_login_signal_present_for_all(self):
        """Every platform should have at least one login signal cookie."""
        for name, profile in AUTH_PROFILES.items():
            assert len(profile.login_signal) > 0, f"{name}: must have login_signal cookies"


# ═══════════════════════════════════════════════════════════════
# CredentialCacheState enum
# ═══════════════════════════════════════════════════════════════

class TestCredentialCacheState:
    """CredentialCacheState enum covers all local cache outcomes."""

    def test_all_five_states_exist(self):
        states = set(CredentialCacheState)
        assert states == {
            CredentialCacheState.MISSING,
            CredentialCacheState.MALFORMED,
            CredentialCacheState.INCOMPLETE,
            CredentialCacheState.STALE,
            CredentialCacheState.READY,
        }

    def test_string_values_are_lowercase(self):
        for state in CredentialCacheState:
            assert state.value == state.value.lower()
            assert " " not in state.value


# ═══════════════════════════════════════════════════════════════
# cache_state in check() output
# ═══════════════════════════════════════════════════════════════

class TestCheckCacheState:
    """check() output includes the correct cache_state for each scenario."""

    def test_missing_file_returns_cache_state_missing(self, monkeypatch):
        monkeypatch.delenv("TAOBAO_COOKIES_FILE", raising=False)
        mgr = CookieFileManager("taobao", cookies_path="/nonexistent/file.json")
        result = mgr.check()
        assert result["cache_state"] == CredentialCacheState.MISSING.value

    def test_ready_file_returns_cache_state_ready(self):
        cookie_data = {"_m_h5_tk": "x", "_tb_token_": "x", "cookie2": "x"}
        m_open = mock_open(read_data=json.dumps(cookie_data))

        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True), \
             patch.object(Path, "stat") as mock_stat:
            mock_stat.return_value.st_mtime = datetime.datetime.now().timestamp()
            mgr = CookieFileManager("taobao", cookies_path="/fake/taobao.json")
            result = mgr.check()
            assert result["cache_state"] == CredentialCacheState.READY.value

    def test_incomplete_fields_returns_cache_state_incomplete(self):
        cookie_data = {"_m_h5_tk": "x"}  # missing _tb_token_, cookie2
        m_open = mock_open(read_data=json.dumps(cookie_data))

        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True), \
             patch.object(Path, "stat") as mock_stat:
            mock_stat.return_value.st_mtime = datetime.datetime.now().timestamp()
            mgr = CookieFileManager("taobao", cookies_path="/fake/taobao.json")
            result = mgr.check()
            assert result["cache_state"] == CredentialCacheState.INCOMPLETE.value

    def test_stale_file_returns_cache_state_stale(self):
        cookie_data = {"_m_h5_tk": "x", "_tb_token_": "x", "cookie2": "x"}
        m_open = mock_open(read_data=json.dumps(cookie_data))
        old_time = (
            datetime.datetime.now() - datetime.timedelta(hours=STALE_HOURS + 1)
        ).timestamp()

        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True), \
             patch.object(Path, "stat") as mock_stat:
            mock_stat.return_value.st_mtime = old_time
            mgr = CookieFileManager("taobao", cookies_path="/fake/taobao.json")
            result = mgr.check()
            assert result["cache_state"] == CredentialCacheState.STALE.value

    def test_malformed_json_returns_cache_state_malformed(self):
        m_open = mock_open(read_data="not valid json {{{")

        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True):
            mgr = CookieFileManager("taobao", cookies_path="/fake/bad.json")
            result = mgr.check()
            assert result["cache_state"] == CredentialCacheState.MALFORMED.value

    @pytest.mark.parametrize("non_dict_json", [
        "null",
        "[]",
        '"just a string"',
        "42",
        "true",
    ])
    def test_non_dict_json_root_returns_cache_state_malformed(self, non_dict_json):
        m_open = mock_open(read_data=non_dict_json)
        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True):
            mgr = CookieFileManager("taobao", cookies_path="/fake/taobao.json")
            result = mgr.check()
            assert result["cache_state"] == CredentialCacheState.MALFORMED.value


# ═══════════════════════════════════════════════════════════════
# CookieFileManager.load() — one-shot reads
# ═══════════════════════════════════════════════════════════════

class TestCookieFileManagerLoad:
    """load() returns a dict or empty dict — never raises."""

    def test_load_returns_cookie_dict(self):
        cookie_data = {"_m_h5_tk": "x", "_tb_token_": "x", "cookie2": "x"}
        m_open = mock_open(read_data=json.dumps(cookie_data))
        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True):
            mgr = CookieFileManager("taobao", cookies_path="/fake/taobao.json")
            result = mgr.load()
            assert result == cookie_data

    def test_load_missing_file_returns_empty_dict(self):
        with patch.object(Path, "exists", return_value=False):
            mgr = CookieFileManager("taobao", cookies_path="/fake/missing.json")
            result = mgr.load()
            assert result == {}

    def test_load_invalid_json_returns_empty_dict(self):
        m_open = mock_open(read_data="not json")
        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True):
            mgr = CookieFileManager("taobao", cookies_path="/fake/bad.json")
            result = mgr.load()
            assert result == {}

    @pytest.mark.parametrize("non_dict_json", [
        "null",
        "[]",
        '"just a string"',
        "42",
        "true",
    ])
    def test_load_non_dict_json_root_returns_empty_dict(self, non_dict_json):
        m_open = mock_open(read_data=non_dict_json)
        with patch("builtins.open", m_open), \
             patch.object(Path, "exists", return_value=True):
            mgr = CookieFileManager("taobao", cookies_path="/fake/taobao.json")
            result = mgr.load()
            assert result == {}


# ═══════════════════════════════════════════════════════════════
# CookieFileManager.update_cookies() — atomic persistence
# ═══════════════════════════════════════════════════════════════

class TestCookieFileManagerUpdateCookies:
    """Atomic cookie merge preserving existing keys and failing silently on I/O errors."""

    def test_update_cookies_merges_atomically_and_preserves_keys(self, tmp_path):
        cookie_file = tmp_path / "taobao.json"
        original = {
            "_m_h5_tk": "old_token_111",
            "_m_h5_tk_enc": "old_enc_111",
            "cookie2": "keep_cookie2",
            "_tb_token_": "keep_tb_token",
            "cna": "keep_cna",
        }
        cookie_file.write_text(json.dumps(original), encoding="utf-8")

        mgr = CookieFileManager("taobao", cookies_path=str(cookie_file))
        chmod_calls: list[tuple[str, int]] = []
        real_chmod = os.chmod

        def _track_chmod(path, mode):
            chmod_calls.append((str(path), mode))
            return real_chmod(path, mode)

        with patch("cn_scraper_mcp.auth.os.chmod", side_effect=_track_chmod):
            result = mgr.update_cookies(
                {"_m_h5_tk": "rotated_token_222", "_m_h5_tk_enc": "rotated_enc_222"}
            )

        assert result.updated is True
        assert any(mode == 0o600 for _, mode in chmod_calls)
        saved = json.loads(cookie_file.read_text(encoding="utf-8"))
        assert saved == {
            "_m_h5_tk": "rotated_token_222",
            "_m_h5_tk_enc": "rotated_enc_222",
            "cookie2": "keep_cookie2",
            "_tb_token_": "keep_tb_token",
            "cna": "keep_cna",
        }
        # No leftover temporary files in cookie directory (the sidecar
        # ``.lock`` file is intentionally kept).
        assert set(p.name for p in tmp_path.iterdir()) == {
            "taobao.json",
            "taobao.json.lock",
        }

    def test_update_cookies_noop_when_values_unchanged(self, tmp_path):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(json.dumps({"_m_h5_tk": "same_token"}), encoding="utf-8")
        mgr = CookieFileManager("taobao", cookies_path=str(cookie_file))

        with patch("cn_scraper_mcp.auth.os.replace") as mock_replace:
            result = mgr.update_cookies({"_m_h5_tk": "same_token"})

        assert result.updated is False
        assert result.reason == "noop"
        mock_replace.assert_not_called()

    def test_update_cookies_missing_file_returns_false_silently(self, tmp_path):
        missing_file = tmp_path / "missing.json"
        mgr = CookieFileManager("taobao", cookies_path=str(missing_file))

        assert mgr.update_cookies({"_m_h5_tk": "new_token"}).updated is False
        assert not missing_file.exists()

    def test_update_cookies_readonly_oserror_returns_false_and_cleans_tmp(self, tmp_path):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(json.dumps({"_m_h5_tk": "old_token"}), encoding="utf-8")
        mgr = CookieFileManager("taobao", cookies_path=str(cookie_file))

        with patch("cn_scraper_mcp.auth.os.replace", side_effect=PermissionError("read-only")):
            result = mgr.update_cookies({"_m_h5_tk": "new_token"})

        assert result.updated is False
        assert result.reason == "error"
        assert json.loads(cookie_file.read_text(encoding="utf-8")) == {"_m_h5_tk": "old_token"}
        assert set(p.name for p in tmp_path.iterdir()) == {
            "taobao.json",
            "taobao.json.lock",
        }

    def test_update_cookies_non_dict_json_returns_false_silently(self, tmp_path):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text("[]", encoding="utf-8")
        mgr = CookieFileManager("taobao", cookies_path=str(cookie_file))

        assert mgr.update_cookies({"_m_h5_tk": "new_token"}).updated is False
        assert cookie_file.read_text(encoding="utf-8") == "[]"

    def test_update_cookies_never_logs_cookie_values(self, tmp_path, caplog):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(json.dumps({"_m_h5_tk": "old_secret_val"}), encoding="utf-8")
        mgr = CookieFileManager("taobao", cookies_path=str(cookie_file))

        with caplog.at_level(logging.DEBUG, logger="cn_scraper_mcp.auth"):
            assert mgr.update_cookies({"_m_h5_tk": "new_secret_val"}).updated is True

        assert "new_secret_val" not in caplog.text
        assert "old_secret_val" not in caplog.text
        assert "_m_h5_tk" in caplog.text

    def test_update_cookies_preserves_default_path_symlink(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TAOBAO_COOKIES_FILE", raising=False)
        real_dir = tmp_path / "real"
        link_dir = tmp_path / "default_cookies"
        real_dir.mkdir()
        link_dir.mkdir()

        target_file = real_dir / "taobao.json"
        target_file.write_text(
            json.dumps({"_m_h5_tk": "old_tk", "cookie2": "keep_c2"}),
            encoding="utf-8",
        )
        symlink_file = link_dir / "taobao.json"
        try:
            symlink_file.symlink_to(target_file)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlink creation not permitted on this platform: {exc}")
        monkeypatch.setattr("cn_scraper_mcp.auth.DEFAULT_COOKIE_DIR", link_dir)

        mgr = CookieFileManager("taobao")
        assert mgr.update_cookies({"_m_h5_tk": "rotated_tk"}).updated is True
        assert symlink_file.is_symlink() is True
        assert json.loads(target_file.read_text(encoding="utf-8")) == {
            "_m_h5_tk": "rotated_tk",
            "cookie2": "keep_c2",
        }
        assert set(p.name for p in real_dir.iterdir()) == {
            "taobao.json",
            "taobao.json.lock",
        }
        assert [p.name for p in link_dir.iterdir()] == ["taobao.json"]

    def test_update_cookies_preserves_posix_uid_gid_on_tmp_file(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(json.dumps({"_m_h5_tk": "old_tk"}), encoding="utf-8")
        resolved_target = cookie_file.resolve()

        chown_calls: list[tuple[str, int, int]] = []

        def fake_chown(path, uid, gid):
            chown_calls.append((str(path), uid, gid))

        real_stat = Path.stat

        def fake_stat(self, *args, **kwargs):
            st = real_stat(self, *args, **kwargs)
            if self == resolved_target:
                return SimpleNamespace(st_uid=1000, st_gid=1001, st_mtime_ns=st.st_mtime_ns)
            return st

        monkeypatch.setattr("cn_scraper_mcp.auth.os.chown", fake_chown, raising=False)
        monkeypatch.setattr(Path, "stat", fake_stat)

        mgr = CookieFileManager("taobao", cookies_path=str(cookie_file))
        assert mgr.update_cookies({"_m_h5_tk": "new_tk"}).updated is True
        assert len(chown_calls) == 1
        tmp_arg, uid_arg, gid_arg = chown_calls[0]
        assert Path(tmp_arg).parent == resolved_target.parent
        assert (uid_arg, gid_arg) == (1000, 1001)

    @pytest.mark.skipif(
        os.name != "posix", reason="POSIX file permission bits only"
    )
    def test_update_cookies_keeps_0600_under_umask_022(self, tmp_path):
        """Replacing a 0644 credential file must not widen it to 0644 again."""
        import stat as stat_module

        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(json.dumps({"_m_h5_tk": "old_tk"}), encoding="utf-8")
        os.chmod(cookie_file, 0o644)

        old_umask = os.umask(0o022)
        try:
            mgr = CookieFileManager("taobao", cookies_path=str(cookie_file))
            assert mgr.update_cookies({"_m_h5_tk": "new_tk"}).updated is True
        finally:
            os.umask(old_umask)

        mode = stat_module.S_IMODE(cookie_file.stat().st_mode)
        assert mode == 0o600


# ═══════════════════════════════════════════════════════════════
# credential_file_lock — cross-thread/cross-process serialization
# ═══════════════════════════════════════════════════════════════

def _hold_credential_lock_in_child(path: str, entered, release) -> None:
    """Child-process body: take the lock, write newer cookies, hold it."""
    with credential_file_lock(path):
        write_private_json(path, {"_m_h5_tk": "child_9000", "cookie2": "child_c2"})
        entered.set()
        release.wait(60)


class TestCredentialFileLock:
    """One writer at a time per credential path."""

    def test_lock_serializes_threads(self, tmp_path):
        target = tmp_path / "taobao.json"
        target.write_text(json.dumps({"_m_h5_tk": "tk"}), encoding="utf-8")
        holder_inside = threading.Event()
        release = threading.Event()
        waiter_inside = threading.Event()

        def holder():
            with credential_file_lock(target):
                holder_inside.set()
                release.wait(5)

        def waiter():
            with credential_file_lock(target):
                waiter_inside.set()

        holder_thread = threading.Thread(target=holder)
        holder_thread.start()
        assert holder_inside.wait(5)

        waiter_thread = threading.Thread(target=waiter)
        waiter_thread.start()
        # While the holder owns the lock, the second writer must not enter.
        assert not waiter_inside.wait(0.2)

        release.set()
        assert waiter_inside.wait(5)
        holder_thread.join(5)
        waiter_thread.join(5)
        assert not holder_thread.is_alive()
        assert not waiter_thread.is_alive()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
    def test_lock_file_is_created_private(self, tmp_path):
        import stat as stat_module

        target = tmp_path / "taobao.json"
        with credential_file_lock(target):
            lock_file = tmp_path / "taobao.json.lock"
            assert lock_file.exists()
            assert stat_module.S_IMODE(lock_file.stat().st_mode) == 0o600

    def test_cross_process_lock_blocks_parent_writeback(self, tmp_path):
        """A lock held by another process blocks, then stales, the parent write."""
        import multiprocessing

        target = tmp_path / "taobao.json"
        target.write_text(
            json.dumps({"_m_h5_tk": "old_account_1000", "cookie2": "old_c2"}),
            encoding="utf-8",
        )
        mgr = CookieFileManager("taobao", cookies_path=str(target))
        sig_before = read_file_signature(target)

        ctx = multiprocessing.get_context("spawn")
        entered = ctx.Event()
        release = ctx.Event()
        child = ctx.Process(
            target=_hold_credential_lock_in_child,
            args=(str(target), entered, release),
            daemon=True,
        )
        done = threading.Event()
        results: dict = {}

        def parent_write():
            results["result"] = mgr.update_cookies(
                {"_m_h5_tk": "parent_rotated_2000"}, expected_sig=sig_before
            )
            done.set()

        writer = threading.Thread(target=parent_write)
        child.start()
        try:
            assert entered.wait(60), "child never acquired the credential lock"
            writer.start()
            # The child still owns the OS lock: the parent write must wait.
            assert not done.wait(0.5), "parent write bypassed the cross-process lock"
        finally:
            release.set()
            child.join(60)
            if child.is_alive():
                child.terminate()
                child.join(10)

        assert child.exitcode == 0
        assert done.wait(20), "parent write never completed after the lock was freed"
        writer.join(20)
        assert results["result"].updated is False
        assert results["result"].stale is True
        assert json.loads(target.read_text(encoding="utf-8")) == {
            "_m_h5_tk": "child_9000",
            "cookie2": "child_c2",
        }


class TestSignatureCheckedWriteback:
    """update_cookies() refuses stale writes and reports the locked signature."""

    def test_returns_post_write_signature_computed_under_lock(self, tmp_path):
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "old_tk_1000", "cookie2": "keep"}), encoding="utf-8"
        )
        mgr = CookieFileManager("taobao", cookies_path=str(cookie_file))
        before = read_file_signature(cookie_file)

        result = mgr.update_cookies({"_m_h5_tk": "rotated_tk_2000"}, expected_sig=before)

        assert result.updated is True
        assert result.reason == "updated"
        assert result.signature == read_file_signature(cookie_file)
        assert result.signature != before

    def test_r1_relogin_before_write_is_not_clobbered(self, tmp_path):
        """R1: re-login lands between the caller's check and the write."""
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "old_account_1000", "cookie2": "old_c2"}),
            encoding="utf-8",
        )
        mgr = CookieFileManager("taobao", cookies_path=str(cookie_file))
        sig_before = read_file_signature(cookie_file)

        new_cookies = {
            "_m_h5_tk": "new_account_9000",
            "_m_h5_tk_enc": "new_enc",
            "cookie2": "new_c2",
            "_tb_token_": "new_tb",
        }
        with credential_file_lock(cookie_file):
            write_private_json(cookie_file, new_cookies)

        result = mgr.update_cookies(
            {"_m_h5_tk": "old_rotated_2000", "cookie2": "old_rotated_c2"},
            expected_sig=sig_before,
        )

        assert result.updated is False
        assert result.stale is True
        assert result.signature == read_file_signature(cookie_file)
        assert json.loads(cookie_file.read_text(encoding="utf-8")) == new_cookies

    def test_r2_relogin_save_waits_for_inflight_write(self, tmp_path, monkeypatch):
        """R2: a re-login save cannot interleave between read and os.replace."""
        cookie_file = tmp_path / "taobao.json"
        cookie_file.write_text(
            json.dumps({"_m_h5_tk": "old_account_1000", "cookie2": "old_c2"}),
            encoding="utf-8",
        )
        mgr = CookieFileManager("taobao", cookies_path=str(cookie_file))
        sig_before = read_file_signature(cookie_file)

        new_cookies = {"_m_h5_tk": "new_account_9000", "cookie2": "new_c2"}
        write_started = threading.Event()
        allow_write = threading.Event()
        relogin_done = threading.Event()
        real_write = write_private_json

        def paused_write(path, data):
            write_started.set()
            assert allow_write.wait(5), "writeback was never released"
            return real_write(path, data)

        monkeypatch.setattr("cn_scraper_mcp.auth.write_private_json", paused_write)

        results: dict = {}

        def writeback():
            results["result"] = mgr.update_cookies(
                {"_m_h5_tk": "old_rotated_2000"}, expected_sig=sig_before
            )

        def relogin():
            assert write_started.wait(5)
            # Takes the same credential lock, so it must block until the
            # writeback has fully finished (write + signature).
            with credential_file_lock(cookie_file):
                real_write(cookie_file, new_cookies)
            relogin_done.set()

        writer_thread = threading.Thread(target=writeback)
        relogin_thread = threading.Thread(target=relogin)
        writer_thread.start()
        assert write_started.wait(5)
        relogin_thread.start()
        assert not relogin_done.wait(0.2), "re-login must wait for the writeback lock"

        allow_write.set()
        writer_thread.join(5)
        assert relogin_done.wait(5)
        relogin_thread.join(5)

        assert results["result"].updated is True
        # The newer login file wins because it is written after the lock is free.
        assert json.loads(cookie_file.read_text(encoding="utf-8")) == new_cookies


# ═══════════════════════════════════════════════════════════════
# AuthProfile.resolve_login_port() — CDP port env override
# ═══════════════════════════════════════════════════════════════

class TestAuthProfileLoginPort:
    """CDP login port defaults and environment variable overrides."""

    def test_taobao_default_port_is_9222(self, monkeypatch):
        monkeypatch.delenv("TAOBAO_CDP_PORT", raising=False)
        assert AUTH_PROFILES["taobao"].resolve_login_port() == 9222

    def test_taobao_cdp_port_env_override(self, monkeypatch):
        monkeypatch.setenv("TAOBAO_CDP_PORT", "9333")
        assert AUTH_PROFILES["taobao"].resolve_login_port() == 9333

    @pytest.mark.parametrize("bad_port", ["abc", "80", "70000"])
    def test_taobao_cdp_port_invalid_raises_value_error(self, monkeypatch, bad_port):
        monkeypatch.setenv("TAOBAO_CDP_PORT", bad_port)
        with pytest.raises(ValueError, match="TAOBAO_CDP_PORT"):
            AUTH_PROFILES["taobao"].resolve_login_port()
