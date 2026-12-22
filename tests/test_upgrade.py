"""Upgrade: release check, staging the zip, and swapping the app folder."""
import io
import os
import sys
import zipfile
from pathlib import Path

import pytest

from nse_mcp import __version__, upgrade as U

EXE = "nse-mcp.exe" if os.name == "nt" else "nse-mcp"


def release(tag, with_asset=True):
    assets = [{"name": U.asset_name(), "browser_download_url": "https://example.invalid/new.zip"}] if with_asset else []
    return {"tag_name": tag, "html_url": "https://github.com/x/y/releases/tag/" + tag, "body": "notes", "assets": assets}


def make_zip(version="9.9.9", bad=None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"nse-mcp/{EXE}", "new exe " + version)
        z.writestr("nse-mcp/_internal/VERSION", version)
        if bad:
            z.writestr(bad, "x")
    return buf.getvalue()


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_version_compare():
    assert U._ver("v1.10.0") > U._ver("1.9.9") and U._ver("0.2") == (0, 2, 0)


def test_check_newer_and_same():
    r = U.check(release("v99.0.0"))
    assert r["update_available"] and r["latest"] == "99.0.0" and r["download_url"] and r["install"] == "python"
    assert "uvx --refresh" in r["how"]
    assert U.check(release("v" + __version__))["update_available"] is False


def test_check_offline(monkeypatch):
    def boom(*a, **k):
        raise OSError("no network")
    monkeypatch.setattr(U, "latest_release", boom)
    r = U.check()
    assert r["update_available"] is None and "no network" in r["error"]


def test_stage_rejects_unsafe_zip(tmp_path):
    z = tmp_path / "r.zip"
    z.write_bytes(make_zip(bad="../evil.txt"))
    (tmp_path / "nse-mcp").mkdir()
    with pytest.raises(ValueError):
        U.stage(z, tmp_path / "nse-mcp")


def test_upgrade_swaps_folder_posix(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("posix swap")
    app = tmp_path / "nse-mcp"
    app.mkdir()
    (app / EXE).write_text("old exe")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(app / EXE))
    res = U.upgrade(release("v99.0.0"), opener=lambda req, timeout=0: Resp(make_zip("99.0.0")))
    assert "upgraded to 99.0.0" in res["result"]
    assert (app / EXE).read_text() == "new exe 99.0.0"
    assert (tmp_path / "nse-mcp.previous" / EXE).read_text() == "old exe"
    assert not (tmp_path / "nse-mcp.new").exists()


def test_upgrade_noop_when_current(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert "already on the latest" in U.upgrade(release("v" + __version__))["result"]


def test_upgrade_python_install_prints_uvx():
    assert "uvx --refresh" in U.upgrade(release("v99.0.0"))["result"]


def test_windows_swap_script(tmp_path):
    app, staging = tmp_path / "nse-mcp", tmp_path / "nse-mcp.new"
    app.mkdir(); staging.mkdir()
    s = U.swap_script(app, staging).read_text()
    assert "nse-mcp.exe" in s and str(staging) in s and "nse-mcp.previous" in s and "goto swap" in s


def test_server_has_upgrade_tools():
    import asyncio
    pytest.importorskip("mcp")
    from nse_mcp import registry
    from nse_mcp.server import build_server
    names = {t.name for t in asyncio.run(build_server(registry.discover()).list_tools())}
    assert {"check_for_update", "upgrade_server"} <= names


def test_frozen_runs_scripts_through_itself(monkeypatch):
    from nse_mcp import runner
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert runner.script_command(Path("x.py"))[1:] == ["--run-script", "x.py"]
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert runner.script_command(Path("x.py"))[1:] == ["x.py"]
