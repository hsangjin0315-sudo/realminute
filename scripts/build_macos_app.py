#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ctypes
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "RealMinute.app"
BUNDLE_ID = "com.realminute.desktop"
DESKTOP_FILES = (
    "main.cjs", "mode-config.cjs", "macos.cjs", "preload.cjs", "macos-launch.cjs",
)
WEB_FILES = ("meetings-app.js", "meetings-app.css", "meetings-app.wasm", "caption-processor.js")
TOOLS = ("ffmpeg", "ffprobe", "whisper-cli")

PYTHON_PROBE = """
import sqlite3, ssl, subprocess, sys, tomllib
from importlib.metadata import version
from pathlib import Path

root = Path.cwd().parent
if sys.version_info < (3, 11) or Path(sys.prefix).resolve() != root / 'python':
    sys.exit(1)
for project in ('server', 'connect'):
    sys.path.insert(0, str(root / project / 'src'))
    with (root / project / 'pyproject.toml').open('rb') as stream:
        for requirement in tomllib.load(stream)['project']['dependencies']:
            name, expected = requirement.split('==')
            if version(name) != expected:
                sys.exit(1)

import anyio, cryptography, mcp.client.stdio, yaml
from realminute import solo
from realminute_connect import selected_folder
from realminute_connect.selected_folder import clear_conversions

for module in (anyio, cryptography, mcp.client.stdio, yaml):
    if not Path(module.__file__).resolve().is_relative_to(root / 'python'):
        sys.exit(1)
if not Path(solo.__file__).resolve().is_relative_to(root / 'server/src'):
    sys.exit(1)
if not Path(selected_folder.__file__).resolve().is_relative_to(root / 'connect/src'):
    sys.exit(1)
child = subprocess.run([sys.executable, '-I', '-B', '-c', sys.argv[1]], timeout=50, capture_output=True)
if child.returncode or child.stdout != b'connector':
    sys.exit(1)
print('ready', end='')
"""

CONNECT_PROBE = """
import sys
from pathlib import Path
source = Path.cwd().parent / 'connect/src'
sys.path.insert(0, str(source))
from realminute_connect import server
if Path(server.__file__).resolve().is_relative_to(source):
    print('connector', end='')
"""

LAUNCHER = """#!/bin/sh
set -eu
contents="$(cd "$(dirname "$0")/.." && pwd)"
if [ "${1:-}" = "--verify" ]; then
  export ELECTRON_RUN_AS_NODE=1
  exec "$contents/MacOS/runtime" "$contents/Resources/app/apps/desktop/macos-launch.cjs" --verify
fi
exec "$contents/MacOS/runtime" "$@"
"""


def info_plist() -> dict:
    return {
        "CFBundleName": "RealMinute",
        "CFBundleDisplayName": "RealMinute",
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleExecutable": "RealMinute",
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "1.0.0",
        "CFBundleShortVersionString": "1.0.0",
        "LSMinimumSystemVersion": "13.0",
        "NSPrincipalClass": "AtomApplication",
        "NSHighResolutionCapable": True,
        "NSMicrophoneUsageDescription": "회의 음성을 녹음하기 위해 마이크 접근 권한이 필요합니다.",
        "NSScreenCaptureUsageDescription": "회의 소리를 녹음할 때 화면과 소리를 공유합니다. 화면 영상은 저장하지 않습니다.",
        "NSAudioCaptureUsageDescription": "회의 중 다른 앱에서 나는 시스템 소리를 녹음하기 위해 접근 권한이 필요합니다. 화면 영상은 저장하지 않습니다.",
    }


def require_file(file: Path, *, executable=False):
    if not file.is_file() or not file.stat().st_size or (executable and not os.access(file, os.X_OK)):
        raise ValueError(f"Missing, empty or unusable file: {file}")


def assemble(root: Path, app: Path, binary: Path):
    frameworks = binary.parents[1] / "Frameworks"
    if not frameworks.is_dir():
        raise ValueError(f"Missing Electron frameworks: {frameworks}")
    contents = app / "Contents"
    macos = contents / "MacOS"
    payload = contents / "Resources/app"
    for folder in (macos, payload / "apps/desktop", payload / "apps/web/dist", payload / "bin", payload / "scripts"):
        folder.mkdir(parents=True)

    with (contents / "Info.plist").open("wb") as handle:
        plistlib.dump(info_plist(), handle)
    shutil.copy2(binary, macos / "runtime")
    shutil.copytree(frameworks, contents / "Frameworks", symlinks=True)
    launcher = macos / "RealMinute"
    launcher.write_text(LAUNCHER, encoding="utf-8")
    launcher.chmod(0o755)

    for name in DESKTOP_FILES:
        shutil.copy2(root / "apps/desktop" / name, payload / "apps/desktop")
    shutil.copy2(root / "scripts/local_server.py", payload / "scripts")
    for project in ("server", "connect"):
        shutil.copytree(root / project / "src", payload / project / "src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy2(root / project / "pyproject.toml", payload / project)
    for file in (root / "apps/web/dist").iterdir():
        if file.name in WEB_FILES or file.match("meetings-font-*.woff2") or file.name == "LICENSE-Pretendard.md":
            shutil.copy2(file, payload / "apps/web/dist")
    tools = root / "bin" if (root / "bin").is_dir() else root / "build/macos/bin"
    for name in (*TOOLS, "ggml-base.bin"):
        shutil.copy2(tools / name, payload / "bin")
    python = root / "python" if (root / "python").is_dir() else root / "build/macos/python"
    if not python.is_dir():
        raise ValueError("Prepare a Python 3.11+ venv in build/macos/python with the server and connect dependencies")
    shutil.copytree(python, payload / "python", symlinks=True)

    (payload / "package.json").write_text(json.dumps({
        "name": "realminute-desktop",
        "version": "1.0.0",
        "private": True,
        "main": "apps/desktop/main.cjs",
    }, indent=2) + "\n", encoding="utf-8")


def validate_identity(app: Path):
    metadata = app / "Contents/Info.plist"
    if app.is_symlink() or not metadata.is_file() or metadata.is_symlink() or metadata.parent.is_symlink():
        raise ValueError(f"Invalid app destination: {app}")
    with metadata.open("rb") as handle:
        plist = plistlib.load(handle)
    if plist.get("CFBundleIdentifier") != BUNDLE_ID or plist.get("CFBundleExecutable") != "RealMinute":
        raise ValueError("Invalid app metadata")


def validate_frameworks(frameworks: Path):
    for link in frameworks.rglob("*"):
        if link.is_symlink() and (link.readlink().is_absolute() or not link.resolve(strict=True).is_relative_to(frameworks)):
            raise ValueError(f"Invalid framework link: {link}")
    for name in ("Electron Framework", "Mantle", "ReactiveObjC", "Squirrel"):
        folder = frameworks / f"{name}.framework"
        current = folder / "Versions/Current"
        if not current.is_symlink() or current.resolve().parent != folder / "Versions":
            raise ValueError(f"Invalid framework version: {current}")
        directories = ("Resources", "Helpers", "Libraries") if name == "Electron Framework" else ("Resources",)
        for member in (name, *directories):
            link = folder / member
            if not link.is_symlink() or link.readlink() != Path("Versions/Current") / member:
                raise ValueError(f"Invalid framework link: {link}")
            if member == name:
                require_file(link, executable=True)
            elif not link.is_dir() or not os.access(link, os.X_OK):
                raise ValueError(f"Unusable framework directory: {link}")
    require_file(frameworks / "Electron Framework.framework/Libraries/libffmpeg.dylib", executable=True)

    for suffix in ("", " (Renderer)", " (GPU)", " (Plugin)"):
        name = f"Electron Helper{suffix}"
        contents = frameworks / f"{name}.app/Contents"
        metadata = contents / "Info.plist"
        binary = contents / "MacOS" / name
        if metadata.resolve() != metadata or binary.resolve() != binary:
            raise ValueError(f"Invalid helper path: {contents}")
        require_file(metadata)
        with metadata.open("rb") as handle:
            plist = plistlib.load(handle)
        if not isinstance(plist, dict):
            raise ValueError(f"Invalid helper metadata: {metadata}")
        implicit = plist.get("CFBundleName") if plist.get("CFBundlePackageType") == "APPL" else None
        if plist.get("CFBundleExecutable", implicit) != name:
            raise ValueError(f"Invalid helper executable name: {metadata}")
        require_file(binary, executable=True)


def validate_app(app: Path):
    validate_identity(app)
    contents = app.resolve() / "Contents"
    for name in ("RealMinute", "runtime"):
        require_file(contents / "MacOS" / name, executable=True)
    payload = contents / "Resources/app"
    for name in DESKTOP_FILES:
        require_file(payload / "apps/desktop" / name)
    for name in WEB_FILES:
        require_file(payload / "apps/web/dist" / name)
    for name in TOOLS:
        require_file(payload / "bin" / name, executable=True)
    require_file(payload / "python/bin/python3", executable=True)
    for name in ("scripts/local_server.py", "server/src/realminute/solo.py", "bin/ggml-base.bin"):
        require_file(payload / name)
    validate_frameworks(contents / "Frameworks")
    electron = subprocess.run(
        [contents / "MacOS/runtime", "-e", "process.stdout.write(process.versions.electron)"],
        env={**os.environ, "ELECTRON_RUN_AS_NODE": "1"}, stdin=subprocess.DEVNULL, capture_output=True, timeout=70)
    if electron.returncode or not re.fullmatch(rb"\d+\.\d+\.\d+(?:-[-.\w]+)?", electron.stdout):
        raise RuntimeError("Cannot load the bundled Electron runtime")
    python = subprocess.run(
        [payload / "python/bin/python3", "-I", "-B", "-X", "utf8", "-c", PYTHON_PROBE, CONNECT_PROBE],
        cwd=payload / "bin", stdin=subprocess.DEVNULL, capture_output=True, timeout=70)
    if python.returncode or python.stdout != b"ready":
        raise RuntimeError("Check the bundled Python 3.11+ venv and install the server and connect dependencies")


def verify_app(app: Path, report: Path | None = None) -> dict:
    validate_app(app)
    launcher = app / "Contents/MacOS/RealMinute"
    env = dict(os.environ)
    if report:
        env["REALMINUTE_MAC_VERIFY_RESULT"] = str(report)
    proc = subprocess.run([str(launcher), "--verify"], env=env, capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(f"Bundle verification failed ({proc.returncode})")
    result = json.loads(proc.stdout)
    if not all(result.get(key) for key in ("bundle", "keychain", "accountIsolation", "shutdown")):
        raise RuntimeError("Incomplete bundle verification")
    return result


def publish(candidate: Path, app: Path):
    if not app.exists() and not app.is_symlink():
        candidate.rename(app)
        return
    validate_identity(app)
    libc = ctypes.CDLL(None, use_errno=True)
    source, target = os.fsencode(candidate), os.fsencode(app)
    if sys.platform == "darwin":
        rename_swap = 2
        result = libc.renamex_np(source, target, rename_swap)
    else:
        at_fdcwd, rename_exchange = -100, 2
        result = libc.renameat2(at_fdcwd, source, at_fdcwd, target, rename_exchange)
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), app)


def build_app(root: Path, out: Path, electron: Path | None = None, *, verify=False, report=None) -> Path:
    runtime = electron or os.environ.get("REALMINUTE_ELECTRON") or root / "build/macos/Electron.app"
    out = out.resolve()
    app = out / APP_NAME
    binary = Path(runtime).resolve()
    if binary.is_dir():
        binary = binary / "Contents/MacOS/Electron"
    require_file(binary, executable=True)
    for source in (root / "server/src", root / "connect/src", root / "python", root / "build/macos/python",
                   binary.parents[1] / "Frameworks"):
        if out.is_relative_to(source.resolve()):
            raise ValueError(f"Output overlaps build input: {source}")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out) as stage:
        candidate = Path(stage) / APP_NAME
        assemble(root, candidate, binary)
        if verify:
            result = verify_app(candidate, report)
        else:
            validate_app(candidate)
        publish(candidate, app)
    if verify:
        print(json.dumps(result, ensure_ascii=False))
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build an unsigned RealMinute macOS application.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--electron", type=Path, help="Electron binary or Electron.app to embed")
    parser.add_argument("--verify", action="store_true", help="verify startup before replacing the previous app")
    parser.add_argument("--report", type=Path, help="write verification result JSON")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    app = build_app(root, args.out or root / "dist/macos", args.electron, verify=args.verify, report=args.report)
    print(f"built {app}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
