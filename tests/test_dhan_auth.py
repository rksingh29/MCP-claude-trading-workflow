"""Automatic Dhan login from client ID + PIN + TOTP secret."""
import base64
import json
import os
from datetime import datetime, timedelta

import pytest

from nse_core.timeutil import IST, now_ist
from nse_mcp import dhan_auth as A

SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # RFC 6238 test key "12345678901234567890"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("NSE_TRADING_HOME", str(tmp_path / ".nse-trading"))
    monkeypatch.setenv("DHAN_ENV_FILE", str(tmp_path / ".nse-trading" / "dhan.env"))
    for k in ("DHAN_CLIENT_ID", "DHAN_ACCESS_TOKEN", "DHAN_PIN", "DHAN_TOTP_SECRET"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path


def jwt(exp: datetime) -> str:
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b({'alg': 'HS512'})}.{b({'exp': int(exp.timestamp()), 'dhanClientId': '1000000001'})}.sig"


def test_totp_rfc6238_vectors():
    assert A.totp(SECRET, at=59) == "287082"
    assert A.totp(SECRET, at=1111111109) == "081804"
    assert A.totp(SECRET.lower() + " ", at=59) == "287082"  # spaces and case don't matter
    with pytest.raises(ValueError):
        A.totp("not base32 !!")


def test_save_validates():
    with pytest.raises(ValueError):
        A.save_login("abc", "123456", SECRET)
    with pytest.raises(ValueError):
        A.save_login("1000000001", "12345", SECRET)
    with pytest.raises(ValueError):
        A.save_login("1000000001", "123456", "1!1")


def test_store_roundtrip_and_forget(home):
    A.save_login("1000000001", "123456", SECRET)
    raw = A.secrets_file().read_bytes()
    assert b"123456" not in raw or os.name != "nt"  # encrypted on Windows
    d = A.load_login()
    assert d["client_id"] == "1000000001" and d["pin"] == "123456" and d["totp_secret"] == SECRET
    assert A.read_env_file()["DHAN_AUTH_MODE"] == "totp"
    A.forget_login()
    assert A.load_login() is None and not A.secrets_file().exists()


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
def test_dpapi_roundtrip():
    sealed = A._seal(b"secret-pin-123456")
    assert sealed.startswith(b"DPAPI1") and b"secret-pin" not in sealed
    assert A._unseal(sealed) == b"secret-pin-123456"


def test_env_vars_win():
    os.environ.update(DHAN_CLIENT_ID="1000000002", DHAN_PIN="654321", DHAN_TOTP_SECRET=SECRET)
    try:
        d = A.load_login()
        assert d["client_id"] == "1000000002" and d["source"] == "environment"
    finally:
        for k in ("DHAN_CLIENT_ID", "DHAN_PIN", "DHAN_TOTP_SECRET"):
            os.environ.pop(k)


def test_login_saves_token_and_throttles():
    A.save_login("1000000001", "123456", SECRET)
    exp = now_ist() + timedelta(hours=24)
    seen = []

    def poster(url):
        seen.append(url)
        return 200, {"accessToken": jwt(exp), "dhanClientName": "TEST", "expiryTime": exp.strftime("%Y-%m-%dT%H:%M:%S")}
    info = A.login(poster=poster)
    assert "dhanClientId=1000000001" in seen[0] and "pin=123456" in seen[0] and "totp=" in seen[0]
    env = A.read_env_file()
    assert env["DHAN_ACCESS_TOKEN"] == jwt(exp) and env["DHAN_TOKEN_SOURCE"] == "auto"
    assert info["expires"][:16] == exp.isoformat(timespec="minutes")[:16]
    assert not A.token_needs_refresh()
    assert A.child_env_overrides()["DHAN_ACCESS_TOKEN"] == jwt(exp)
    with pytest.raises(A.DhanLoginError, match="2 minutes"):
        A.login(poster=poster)


def test_login_error_message():
    A.save_login("1000000001", "123456", SECRET)
    with pytest.raises(A.DhanLoginError, match="Invalid TOTP"):
        A.login(poster=lambda url: (400, {"errorMessage": "Invalid TOTP"}))


def test_needs_refresh_rules():
    now = now_ist()
    assert A.token_needs_refresh({}, now)
    assert A.token_needs_refresh({"DHAN_ACCESS_TOKEN": jwt(now + timedelta(minutes=5))}, now)
    assert not A.token_needs_refresh({"DHAN_ACCESS_TOKEN": jwt(now + timedelta(hours=5))}, now)
    old = (now - timedelta(days=1)).isoformat()
    assert A.token_needs_refresh({"DHAN_ACCESS_TOKEN": "x" * 30, "DHAN_TOKEN_SAVED_AT": old}, now)


def test_ensure_token_modes(monkeypatch):
    assert A.ensure_token() == {"mode": "token"}
    A.save_login("1000000001", "123456", SECRET)
    exp = now_ist() + timedelta(hours=24)
    monkeypatch.setattr(A, "_post", lambda url, timeout=30: (200, {"accessToken": jwt(exp)}))
    monkeypatch.setattr(A.login, "__defaults__", (None, lambda url: (200, {"accessToken": jwt(exp)}), None, False))
    r = A.ensure_token()
    assert r["ok"] and r["refreshed"]
    assert A.ensure_token() == {"mode": "totp", "ok": True, "refreshed": False}


def test_runner_refreshes_and_passes_token(monkeypatch, tmp_path):
    from pathlib import Path
    from nse_mcp import runner
    A.save_login("1000000001", "123456", SECRET)
    exp = now_ist() + timedelta(hours=24)
    monkeypatch.setattr(A.login, "__defaults__", (None, lambda url: (200, {"accessToken": jwt(exp)}), None, False))
    os.environ["DHAN_ACCESS_TOKEN"] = "stale-token-from-claude-config-xxxxxxxx"
    os.environ["DHAN_PIN"] = "123456"
    try:
        script = tmp_path / "skill" / "scripts" / "show.py"
        script.parent.mkdir(parents=True)
        script.write_text("import json, os\nprint(json.dumps({'tok': os.environ.get('DHAN_ACCESS_TOKEN'), "
                          "'pin': os.environ.get('DHAN_PIN')}))\n")
        out = runner.run_script(Path(script), [], json_flag=False, uses_market_data=True)
    finally:
        os.environ.pop("DHAN_ACCESS_TOKEN"); os.environ.pop("DHAN_PIN")
    assert out["result"]["tok"] == jwt(exp) and out["result"]["pin"] is None
    assert out["dhan_login"]["refreshed"] is True
