#!/usr/bin/env python3
"""Build a standalone hh.pyz zipapp and optionally install it to ~/.local/bin/hh."""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import zipapp
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_PKG = ROOT / "src" / "hh_py"
DIST_PYZ = ROOT / "dist" / "hh.pyz"
PYPROJECT = ROOT / "pyproject.toml"


def _load_dependencies() -> list[str]:
    if not PYPROJECT.is_file():
        return []
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    return list(data.get("project", {}).get("dependencies", []))


def _vendor_dependencies(stage: Path, deps: list[str]) -> None:
    if not deps:
        return
    if shutil.which("uv"):
        cmd = ["uv", "pip", "install", "--target", str(stage), "--no-compile", *deps]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "--target", str(stage), "--no-compile", *deps]
    subprocess.run(cmd, check=True)
    for pattern in ("*.dist-info", "*.egg-info", "__pycache__"):
        for path in stage.rglob(pattern):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)


def build(output: Path) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    deps = _load_dependencies()
    with tempfile.TemporaryDirectory(prefix="hh_pyz_") as tmp:
        stage = Path(tmp)
        _vendor_dependencies(stage, deps)
        shutil.copytree(
            SRC_PKG,
            stage / "hh_py",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        zipapp.create_archive(
            stage,
            target=output,
            interpreter="/usr/bin/env python3",
            main="hh_py.cli:main",
            compressed=True,
        )
    mode = output.stat().st_mode
    output.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return output


def install(pyz: Path, dest_dir: Path, compat_symlinks: bool) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / "hh"
    shutil.copy2(pyz, target)
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"Installed {target}")

    if compat_symlinks:
        for name in ("hh.py",):
            link = dest_dir / name
            if link.is_symlink() or link.exists():
                link.unlink()
            link.symlink_to(target.name)
            print(f"Linked {link} -> {target.name}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build and install hh.pyz zipapp.")
    parser.add_argument(
        "-o", "--output", type=Path, default=DIST_PYZ, help="Output .pyz path"
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help="Install built zipapp to ~/.local/bin/hh (or --bin-dir)",
    )
    parser.add_argument(
        "--bin-dir",
        type=Path,
        default=Path(os.environ.get("XDG_BIN_HOME", Path.home() / ".local" / "bin")),
        help="Install directory",
    )
    parser.add_argument(
        "--compat-symlinks",
        action="store_true",
        help="Also symlink hh.py -> hh in --bin-dir",
    )
    args = parser.parse_args()

    pyz = build(args.output)
    print(f"Built {pyz} ({pyz.stat().st_size} bytes)")
    if args.install:
        install(pyz, args.bin_dir, args.compat_symlinks)


if __name__ == "__main__":
    main()
