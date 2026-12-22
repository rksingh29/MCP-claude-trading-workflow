#!/usr/bin/env python3
"""Build a standalone nse-mcp executable with PyInstaller (Windows .exe on Windows, a binary elsewhere).

  pip install -e . pyinstaller
  python packaging/build_exe.py            # -> dist/nse-mcp/nse-mcp(.exe) and dist/nse-mcp-<platform>.zip

One-folder build: the skill scripts run as child processes of the same exe
(`nse-mcp.exe --run-script <script>`), and a one-folder build starts them
without re-unpacking anything, so each tool call stays fast.
The skill folders ship inside as nse_core/_skills; the standard-library
modules they import are found by scanning them and passed as hidden imports.
"""
from __future__ import annotations

import ast
import os
import platform
import shutil
import sys
import sysconfig
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def stdlib_names() -> set[str]:
    names = set(getattr(sys, "stdlib_module_names", ()))
    if not names:  # Python < 3.10 fallback
        std = Path(sysconfig.get_paths()["stdlib"])
        names = {p.stem for p in std.glob("*.py")} | {p.name for p in std.iterdir() if p.is_dir()}
    return names


def script_imports(skills: Path) -> list[str]:
    """Standard-library modules imported anywhere in the skill scripts."""
    std, found = stdlib_names(), set()
    for f in skills.rglob("*.py"):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                mods = [node.module]
            else:
                continue
            for m in mods:
                if m.split(".")[0] in std:
                    found.add(m)
    return sorted(found)


def main() -> None:
    import PyInstaller.__main__
    from nse_core.skills_path import skills_dir

    skills = skills_dir()
    sep = os.pathsep
    args = [
        str(HERE / "entry.py"), "--name", "nse-mcp", "--onedir", "--console", "--noconfirm", "--clean",
        "--distpath", str(ROOT / "dist"), "--workpath", str(ROOT / "build"), "--specpath", str(ROOT / "build"),
        "--add-data", f"{skills}{sep}nse_core/_skills",
        "--collect-submodules", "nse_core", "--collect-submodules", "nse_mcp",
        "--copy-metadata", "mcp", "--exclude-module", "mcp.cli",
    ]
    for m in script_imports(skills):
        args += ["--hidden-import", m]
    PyInstaller.__main__.run(args)

    plat = {"Windows": "windows", "Darwin": "macos"}.get(platform.system(), "linux")
    arch = platform.machine().lower().replace("amd64", "x64").replace("x86_64", "x64")
    archive = shutil.make_archive(str(ROOT / "dist" / f"nse-mcp-{plat}-{arch}"), "zip", ROOT / "dist", "nse-mcp")
    print("built", archive)


if __name__ == "__main__":
    main()
