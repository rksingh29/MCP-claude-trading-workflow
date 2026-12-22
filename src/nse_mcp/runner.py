"""Run a skill script in a subprocess and wrap its output with generated_at / data_delay.

Scripts run as `python <script> <args> --json` with the server's environment
(DHAN_* from the MCP client's env block). A subprocess keeps every script's
stdout away from the MCP stdio channel and keeps the scripts exactly as they
run from the command line.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, time
from pathlib import Path

from nse_core import contracts

from . import dhan_auth
from nse_core.plan import home
from nse_core.timeutil import IST, MARKET_CLOSE, MARKET_OPEN, now_ist

TIMEOUT = int(os.environ.get("NSE_MCP_TIMEOUT", "600"))
PRE_OPEN = time(9, 0)


def market_status(now: datetime | None = None) -> str:
    """open | pre_open | closed | holiday | weekend (IST, NSE cash/F&O hours)."""
    now = (now or now_ist()).astimezone(IST)
    d = now.date()
    if d.weekday() >= 5:
        return "weekend"
    try:
        if d in contracts.load_holidays():
            return "holiday"
    except Exception:
        pass
    t = now.time()
    if MARKET_OPEN <= t <= MARKET_CLOSE:
        return "open"
    if PRE_OPEN <= t < MARKET_OPEN:
        return "pre_open"
    return "closed"


def data_delay(uses_market_data: bool, now: datetime | None = None) -> str:
    """real-time while the market is open; stalled (last close / last tick) otherwise; n/a for offline tools."""
    if not uses_market_data:
        return "n/a"
    return "real-time" if market_status(now) == "open" else "stalled"


def _scrub(text: str) -> str:
    tok = os.environ.get("DHAN_ACCESS_TOKEN")
    if tok and len(tok) > 8:
        text = text.replace(tok, "***")
    return re.sub(r"(access-token['\"]?\s*[:=]\s*['\"]?)[\w.\-]+", r"\1***", text)


def report_name(name: str, now: datetime | None = None, ext: str = "json") -> str:
    now = now or now_ist()
    return f"{now.strftime('%Y-%m-%d_%H%M')}_{re.sub(r'[^A-Za-z0-9_-]+', '-', name)}.{ext}"


def save_report(name: str, payload: dict, now: datetime | None = None) -> Path:
    out = home() / "reports" / report_name(name, now)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return out


def is_frozen() -> bool:
    """True inside a PyInstaller build (nse-mcp.exe), where sys.executable is the server itself."""
    return bool(getattr(sys, "frozen", False))


def script_command(script: Path) -> list[str]:
    """How to start one skill script: python script.py, or nse-mcp.exe --run-script script.py when frozen."""
    if is_frozen():
        return [sys.executable, "--run-script", str(script)]
    return [sys.executable, str(script)]


def run_script_inline(script: str, args: list[str]) -> int:
    """Child side of --run-script: run a skill script as __main__ with its own argv and sys.path."""
    import runpy
    path = Path(script).resolve()
    sys.argv = [str(path), *args]
    sys.path.insert(0, str(path.parent))
    try:
        runpy.run_path(str(path), run_name="__main__")
    except SystemExit as e:
        code = e.code
        if isinstance(code, str):
            print(code, file=sys.stderr)
            return 1
        return int(code or 0)
    except BaseException as e:  # show the real error, not PyInstaller's "Failed to execute script"
        import traceback
        traceback.print_exc()
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


def run_script(script: Path, args: list[str] | None = None, *, json_flag: bool = True,
               uses_market_data: bool = False, name: str | None = None, save: bool = False,
               timeout: int | None = None) -> dict:
    """Run one skill script; return {tool, generated_at, data_delay, ok, result|text, ...}."""
    args = [str(a) for a in (args or [])]
    if json_flag and "--json" not in args:
        args.append("--json")
    cwd = home()
    cwd.mkdir(parents=True, exist_ok=True)
    started = now_ist()
    name = name or script.stem
    out: dict = {"tool": name, "generated_at": started.isoformat(timespec="seconds"),
                 "data_delay": data_delay(uses_market_data, started), "market": market_status(started),
                 "command": f"{script.parent.parent.name}/scripts/{script.name} " + " ".join(args)}

    def launch() -> subprocess.CompletedProcess | None:
        env = dict(os.environ)
        for k in ("DHAN_PIN", "DHAN_TOTP_SECRET"):  # skill scripts never need these
            env.pop(k, None)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if uses_market_data:
            env.update(dhan_auth.child_env_overrides())
        try:
            return subprocess.run([*script_command(script), *args], cwd=str(cwd), env=env,
                                  capture_output=True, text=True, timeout=timeout or TIMEOUT)
        except subprocess.TimeoutExpired:
            return None

    if uses_market_data:
        auth = dhan_auth.ensure_token()
        if auth.get("mode") == "totp" and (auth.get("refreshed") or not auth.get("ok")):
            out["dhan_login"] = {k: v for k, v in auth.items() if k in ("ok", "refreshed", "expires", "error")}
    proc = launch()
    if proc is not None and proc.returncode != 0 and uses_market_data and "Dhan auth failed" in (proc.stderr or ""):
        retry = dhan_auth.ensure_token(force=True)  # token rejected early (e.g. a login elsewhere): log in once more
        if retry.get("mode") == "totp":
            out["dhan_login"] = {k: v for k, v in retry.items() if k in ("ok", "refreshed", "expires", "error")}
            if retry.get("ok"):
                proc = launch()
    if proc is None:
        out.update(ok=False, error=f"timed out after {timeout or TIMEOUT}s")
        return out
    stdout, stderr = _scrub(proc.stdout or ""), _scrub(proc.stderr or "")
    out["ok"] = proc.returncode == 0
    parsed = None
    s = stdout.strip()
    if s[:1] in ("{", "["):
        try:
            parsed = json.loads(s)
        except ValueError:
            parsed = None
    if parsed is not None:
        out["result"] = parsed
    elif s:
        out["text"] = s
    if stderr.strip():
        out["stderr"] = stderr.strip()[-4000:]
    if not out["ok"]:
        out["error"] = (stderr.strip().splitlines() or [f"exit code {proc.returncode}"])[-1]
    if save:
        out["report_path"] = str(save_report(name, out, started))
    return out
