"""Check for and install a newer nse-mcp release from GitHub.

  nse-mcp --check-update      # current vs latest release
  nse-mcp --upgrade           # download the release .zip for this platform and swap it in

The standalone build (nse-mcp.exe) is a one-folder app. On Windows a running
folder can't be replaced, so --upgrade unpacks the new version next to it and
leaves a small script that swaps the folders as soon as every nse-mcp.exe from
this folder has exited (close Claude Desktop, or it happens on its next restart
of the server). Elsewhere the swap is immediate. The old folder is kept as
nse-mcp.previous so a bad release can be rolled back by renaming it back.

A pip/uvx install is upgraded with uv instead; --upgrade prints the command.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from . import __version__

REPO = os.environ.get("NSE_MCP_REPO", "rksingh29/MCP-claude-trading-workflow")
API = f"https://api.github.com/repos/{REPO}/releases/latest"
UVX_HINT = (f"uvx --refresh --from git+https://github.com/{REPO} nse-mcp --version   "
            "(uvx installs pick up the latest commit after --refresh; restart your MCP client)")


def _ver(s: str) -> tuple:
    nums = re.findall(r"\d+", str(s or "0"))
    return tuple(int(n) for n in nums[:3]) + (0,) * (3 - len(nums[:3]))


def asset_name() -> str:
    plat = {"Windows": "windows", "Darwin": "macos"}.get(platform.system(), "linux")
    arch = platform.machine().lower().replace("amd64", "x64").replace("x86_64", "x64")
    return f"nse-mcp-{plat}-{arch}.zip"


def latest_release(opener=urllib.request.urlopen) -> dict:
    req = urllib.request.Request(API, headers={"Accept": "application/vnd.github+json", "User-Agent": "nse-mcp"})
    with opener(req, timeout=30) as r:
        return json.loads(r.read())


def check(release: dict | None = None) -> dict:
    frozen = bool(getattr(sys, "frozen", False))
    out = {"current": __version__, "install": "standalone" if frozen else "python", "repo": REPO}
    try:
        rel = release if release is not None else latest_release()
    except Exception as e:  # offline, rate-limited, no releases yet
        if getattr(e, "code", None) == 404:
            out.update(update_available=False, latest=None, result=f"no releases published yet on {REPO}")
        else:
            out.update(update_available=None, error=f"could not reach GitHub releases: {e}")
        return out
    latest = str(rel.get("tag_name", "")).lstrip("v")
    asset = next((a for a in rel.get("assets", []) if a.get("name") == asset_name()), None)
    out.update(latest=latest, update_available=_ver(latest) > _ver(__version__), release_url=rel.get("html_url"),
               notes=(rel.get("body") or "")[:1500], asset=asset and asset.get("name"),
               download_url=asset and asset.get("browser_download_url"))
    if out["update_available"]:
        out["how"] = "run `nse-mcp --upgrade` (or the upgrade_server tool), then restart Claude Desktop" if frozen \
            else UVX_HINT
    return out


def app_dir() -> Path:
    """The folder that holds nse-mcp(.exe) in a standalone build."""
    return Path(sys.executable).resolve().parent


def _download(url: str, dest: Path, opener=urllib.request.urlopen) -> Path:
    req = urllib.request.Request(url, headers={"User-Agent": "nse-mcp", "Accept": "application/octet-stream"})
    with opener(req, timeout=300) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)
    return dest


def stage(zip_path: Path, target: Path) -> Path:
    """Unpack a release zip (which holds an nse-mcp/ folder) to <target's parent>/nse-mcp.new."""
    staging = target.parent / f"{target.name}.new"
    if staging.exists():
        shutil.rmtree(staging)
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(zip_path) as z:
            for m in z.namelist():  # refuse paths that escape the folder
                if m.startswith(("/", "\\")) or ".." in Path(m).parts:
                    raise ValueError(f"unsafe path in release zip: {m}")
            z.extractall(tmp)
        inner = Path(tmp) / "nse-mcp"
        if not inner.is_dir():
            raise ValueError("release zip has no nse-mcp/ folder")
        exe = inner / ("nse-mcp.exe" if os.name == "nt" else "nse-mcp")
        if not exe.exists():
            raise ValueError(f"release zip has no {exe.name}")
        shutil.move(str(inner), str(staging))
    return staging


def swap_now(target: Path, staging: Path) -> Path:
    previous = target.parent / f"{target.name}.previous"
    if previous.exists():
        shutil.rmtree(previous)
    os.replace(target, previous)
    os.replace(staging, target)
    return previous


def swap_script(target: Path, staging: Path) -> Path:
    """Windows: a .cmd that waits until no nse-mcp.exe runs from `target`, then swaps the folders."""
    previous = target.parent / f"{target.name}.previous"
    exe = target / "nse-mcp.exe"
    script = target.parent / "nse-mcp-finish-upgrade.cmd"
    script.write_text(f"""@echo off
rem Finishes the nse-mcp upgrade once the old version has stopped. Safe to run again.
setlocal
for /l %%i in (1,1,720) do (
  powershell -NoProfile -Command "if (Get-Process nse-mcp -ErrorAction SilentlyContinue | Where-Object {{ $_.Path -eq '{exe}' }}) {{ exit 1 }} else {{ exit 0 }}" && goto swap
  timeout /t 5 /nobreak >nul
)
echo nse-mcp is still running; close Claude Desktop and run this file again.
exit /b 1
:swap
if exist "{previous}" rmdir /s /q "{previous}"
move "{target}" "{previous}" >nul || exit /b 1
move "{staging}" "{target}" >nul || (move "{previous}" "{target}" >nul & exit /b 1)
echo nse-mcp upgraded. Restart Claude Desktop if it is open.
del "%~f0"
""", encoding="utf-8")
    return script


def upgrade(release: dict | None = None, opener=urllib.request.urlopen, launch: bool = True) -> dict:
    info = check(release)
    if info.get("update_available") is None:
        return info
    if not info["update_available"]:
        info["result"] = f"already on the latest version ({__version__})"
        return info
    if info["install"] != "standalone":
        info["result"] = "not a standalone build; upgrade with: " + UVX_HINT
        return info
    if not info.get("download_url"):
        info["result"] = f"release {info['latest']} has no {asset_name()} asset"
        return info
    target = app_dir()
    with tempfile.TemporaryDirectory() as tmp:
        z = _download(info["download_url"], Path(tmp) / asset_name(), opener)
        staging = stage(z, target)
    if os.name == "nt":
        script = swap_script(target, staging)
        if launch:
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen(["cmd", "/c", str(script)], creationflags=flags, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        info["result"] = (f"downloaded {info['latest']}; it replaces this version as soon as nse-mcp stops. "
                          "Close and reopen Claude Desktop to finish.")
        info["finish_script"] = str(script)
    else:
        prev = swap_now(target, staging)
        info["result"] = f"upgraded to {info['latest']}; restart your MCP client. Previous version kept in {prev}"
    return info


def main_cli(action: str) -> int:
    res = check() if action == "check" else upgrade()
    print(json.dumps(res, indent=2))
    return 0 if res.get("update_available") is not None else 1
