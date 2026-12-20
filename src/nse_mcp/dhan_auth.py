"""Two ways to give nse-mcp a Dhan access token.

1. Access token: paste DHAN_CLIENT_ID and the day's DHAN_ACCESS_TOKEN (dashboard, dhan.env or env block).
2. Automatic login: DHAN_CLIENT_ID, DHAN_PIN and DHAN_TOTP_SECRET. nse-mcp computes the 6-digit TOTP
   code itself and calls Dhan's POST https://auth.dhan.co/app/generateAccessToken, which returns a token
   valid for 24 hours. The token is written to dhan.env and renewed when it is missing, expired, from an
   earlier day or rejected.

Where the PIN and TOTP secret live: env vars DHAN_PIN / DHAN_TOTP_SECRET (e.g. Claude Desktop's env
block), or the dashboard's store ~/.nse-trading/dhan_login.bin. On Windows that file is encrypted with
DPAPI for the current Windows user, so it can't be read on another account or PC. Elsewhere it is plain
JSON with owner-only permissions.

Dhan allows one live token per client and about one login every 2 minutes, so logins are throttled here.
The login is the only call to auth.dhan.co; every other Dhan call stays on the read-only allowlist.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from nse_core.timeutil import IST, now_ist

LOGIN_URL = "https://auth.dhan.co/app/generateAccessToken"
MIN_LOGIN_GAP = 125  # seconds; Dhan throttles logins to about one per 2 minutes
REFRESH_MARGIN = timedelta(minutes=10)


class DhanLoginError(RuntimeError):
    pass


# ---- files -------------------------------------------------------------------
def env_file() -> Path:
    return Path(os.environ.get("DHAN_ENV_FILE", str(Path.home() / ".nse-trading" / "dhan.env")))


def secrets_file() -> Path:
    return env_file().with_name("dhan_login.bin")


def read_env_file() -> dict:
    p, out = env_file(), {}
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def write_env_file(values: dict) -> None:
    p = env_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    body = "# Dhan API settings for nse-mcp. Keep this file private.\n" + "".join(f"{k}={v}\n" for k, v in values.items())
    tmp = p.with_suffix(".tmp")
    tmp.write_text(body, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def update_env_file(**kv) -> dict:
    cur = read_env_file()
    for k, v in kv.items():
        if v is None:
            cur.pop(k, None)
        else:
            cur[k] = str(v)
    write_env_file(cur)
    return cur


# ---- DPAPI (Windows) -----------------------------------------------------------
def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    blob_in, blob_out = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), BLOB()
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out))  # UI_FORBIDDEN
    if not ok:
        raise DhanLoginError("Windows could not " + ("encrypt" if protect else "decrypt") + " the Dhan login store")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _seal(data: bytes) -> bytes:
    return b"DPAPI1" + _dpapi(data, True) if os.name == "nt" else b"PLAIN1" + data


def _unseal(blob: bytes) -> bytes:
    if blob.startswith(b"DPAPI1"):
        return _dpapi(blob[6:], False)
    if blob.startswith(b"PLAIN1"):
        return blob[6:]
    raise DhanLoginError("unrecognised Dhan login store")


# ---- secrets -------------------------------------------------------------------
def save_login(client_id: str, pin: str, totp_secret: str) -> None:
    client_id, pin = str(client_id).strip(), str(pin).strip()
    secret = normalise_secret(totp_secret)
    if not client_id.isdigit():
        raise ValueError("the Dhan client ID is a number")
    if not (pin.isdigit() and len(pin) == 6):
        raise ValueError("the Dhan PIN is 6 digits")
    totp(secret)  # raises if the secret isn't valid base32
    p = secrets_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes(_seal(json.dumps({"client_id": client_id, "pin": pin, "totp_secret": secret}).encode()))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)
    update_env_file(DHAN_CLIENT_ID=client_id, DHAN_AUTH_MODE="totp")


def forget_login() -> None:
    try:
        secrets_file().unlink()
    except FileNotFoundError:
        pass
    update_env_file(DHAN_AUTH_MODE="token")


def load_login() -> dict | None:
    """PIN/TOTP login details: env vars first, then the local store. None when not set up."""
    cid = os.environ.get("DHAN_CLIENT_ID")
    pin, sec = os.environ.get("DHAN_PIN"), os.environ.get("DHAN_TOTP_SECRET")
    if cid and pin and sec:
        return {"client_id": cid, "pin": pin, "totp_secret": normalise_secret(sec), "source": "environment"}
    p = secrets_file()
    if p.exists() and read_env_file().get("DHAN_AUTH_MODE", "totp") == "totp":
        d = json.loads(_unseal(p.read_bytes()))
        d["source"] = "encrypted store" if os.name == "nt" else "local store"
        return d
    return None


# ---- TOTP (RFC 6238, SHA-1, 30 s, 6 digits) ------------------------------------
def normalise_secret(s: str) -> str:
    return "".join(str(s or "").split()).upper().rstrip("=")


def totp(secret: str, at: float | None = None, step: int = 30, digits: int = 6) -> str:
    s = normalise_secret(secret)
    try:
        key = base64.b32decode(s + "=" * (-len(s) % 8))
    except Exception as e:
        raise ValueError("the TOTP secret should be the base32 text Dhan shows when you set up TOTP") from e
    if not key:
        raise ValueError("the TOTP secret is empty")
    counter = int((time.time() if at is None else at) // step)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


# ---- token -------------------------------------------------------------------------
def _jwt_exp(token: str) -> datetime | None:
    try:
        payload = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return datetime.fromtimestamp(int(data["exp"]), tz=IST)
    except Exception:
        return None


def _parse_expiry(s) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=IST)  # Dhan's expiryTime is IST without an offset


def token_expiry(env: dict | None = None) -> datetime | None:
    env = env if env is not None else read_env_file()
    tok = env.get("DHAN_ACCESS_TOKEN")
    return _parse_expiry(env.get("DHAN_TOKEN_EXPIRY")) or (_jwt_exp(tok) if tok else None)


def token_needs_refresh(env: dict | None = None, now: datetime | None = None) -> bool:
    env = env if env is not None else read_env_file()
    now = now or now_ist()
    if not env.get("DHAN_ACCESS_TOKEN"):
        return True
    exp = token_expiry(env)
    if exp is not None:
        return exp - REFRESH_MARGIN <= now
    saved = env.get("DHAN_TOKEN_SAVED_AT", "")
    return saved[:10] != now.date().isoformat()


def _post(url: str, timeout: float = 30.0) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=b"", method="POST", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except urllib.error.URLError as e:
        raise DhanLoginError(f"cannot reach auth.dhan.co ({e.reason})") from e


def login(creds: dict | None = None, poster=_post, now: datetime | None = None, force: bool = False) -> dict:
    """Generate a fresh token from client ID + PIN + TOTP and save it to dhan.env."""
    creds = creds or load_login()
    if not creds:
        raise DhanLoginError("automatic login is not set up (client ID, PIN and TOTP secret)")
    env = read_env_file()
    last = env.get("DHAN_LAST_LOGIN_AT")
    if last and not force:
        gap = (now_ist() - datetime.fromisoformat(last)).total_seconds()
        if 0 <= gap < MIN_LOGIN_GAP:
            raise DhanLoginError(f"Dhan allows one login every 2 minutes; try again in {int(MIN_LOGIN_GAP - gap)} s")
    update_env_file(DHAN_LAST_LOGIN_AT=now_ist().isoformat(timespec="seconds"))
    q = urllib.parse.urlencode({"dhanClientId": creds["client_id"], "pin": creds["pin"],
                                "totp": totp(creds["totp_secret"])})
    status, data = poster(f"{LOGIN_URL}?{q}")
    tok = data.get("accessToken") or data.get("access_token") or (data.get("data") or {}).get("accessToken")
    if not (200 <= status < 300) or not tok:
        msg = data.get("errorMessage") or data.get("message") or data.get("remarks") or data or f"HTTP {status}"
        raise DhanLoginError(f"Dhan login failed: {msg}")
    exp = _parse_expiry(data.get("expiryTime")) or _jwt_exp(tok) or (now or now_ist()) + timedelta(hours=24)
    update_env_file(DHAN_CLIENT_ID=creds["client_id"], DHAN_ACCESS_TOKEN=tok,
                    DHAN_TOKEN_SAVED_AT=now_ist().isoformat(timespec="seconds"),
                    DHAN_TOKEN_EXPIRY=exp.isoformat(timespec="seconds"), DHAN_TOKEN_SOURCE="auto")
    return {"client_id": creds["client_id"], "expires": exp.isoformat(timespec="minutes"),
            "name": data.get("dhanClientName")}


def ensure_token(force: bool = False) -> dict:
    """In automatic mode, make sure dhan.env holds a usable token. Returns a status dict; never raises."""
    try:
        creds = load_login()
    except Exception as e:
        return {"mode": "totp", "ok": False, "error": str(e)}
    if not creds:
        return {"mode": "token"}
    env = read_env_file()
    if not force and not token_needs_refresh(env):
        return {"mode": "totp", "ok": True, "refreshed": False}
    try:
        info = login(creds, force=False)
        return {"mode": "totp", "ok": True, "refreshed": True, **info}
    except Exception as e:
        return {"mode": "totp", "ok": False, "error": str(e)}


def child_env_overrides() -> dict:
    """Env vars for a skill subprocess so a refreshed token wins over a stale one in Claude's env block."""
    env = read_env_file()
    if env.get("DHAN_TOKEN_SOURCE") == "auto" and env.get("DHAN_ACCESS_TOKEN"):
        return {"DHAN_CLIENT_ID": env.get("DHAN_CLIENT_ID", ""), "DHAN_ACCESS_TOKEN": env["DHAN_ACCESS_TOKEN"]}
    return {}
