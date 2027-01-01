import os
import plistlib
import shutil
import subprocess
import sys
import tomllib
import venv
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_macos_app


def test_bundle_layout_and_plist(tmp_path):
    app = build_macos_app.build_app(build_macos_app.ROOT, tmp_path)
    contents = app / "Contents"
    with open(contents / "Info.plist", "rb") as handle:
        plist = plistlib.load(handle)
    assert plist["CFBundleIdentifier"] == "com.realminute.desktop"
    assert plist["CFBundleExecutable"] == "RealMinute"
    launcher = contents / "MacOS" / "RealMinute"
    assert launcher.is_file() and launcher.stat().st_mode & 0o111
    payload = contents / "Resources" / "app"
    assert (payload / "apps" / "desktop" / "main.cjs").is_file()
    assert (payload / "apps" / "desktop" / "macos.cjs").is_file()
    assert (payload / "scripts" / "local_server.py").is_file()
    assert (payload / "server" / "src" / "realminute" / "solo.py").is_file()
    assert (payload / "package.json").is_file()


def test_rebuilding_replaces_the_previous_bundle(tmp_path):
    app = build_macos_app.build_app(build_macos_app.ROOT, tmp_path)
    stale = app / "Contents" / "Resources" / "app" / "stale.txt"
    stale.write_text("old")
    build_macos_app.build_app(build_macos_app.ROOT, tmp_path)
    assert not stale.exists()


def test_electron_binary_is_embedded_when_given(tmp_path, inputs):
    electron = tmp_path / "Electron.app"
    shutil.copytree(inputs[1].parents[2], electron, symlinks=True)
    app = build_macos_app.build_app(build_macos_app.ROOT, tmp_path / "out", electron)
    assert "Electron" not in (app / "Contents" / "MacOS" / "RealMinute").read_text()
    assert (app / "Contents" / "Frameworks").is_dir()


FRAMEWORK = Path("Frameworks/Electron Framework.framework/Electron Framework")
HELPERS = ("Electron Helper (Renderer)", "Electron Helper (GPU)", "Electron Helper (Plugin)", "Electron Helper")


def site_packages(root):
    return next((root / "python/lib").glob("python*/site-packages"))


def python_input(source, root):
    venv.EnvBuilder(symlinks=True).create(root / "python")
    site = site_packages(root)
    for project in ("server", "connect"):
        metadata = shutil.copy2(source / project / "pyproject.toml", root / project)
        for requirement in tomllib.loads(Path(metadata).read_text())["project"]["dependencies"]:
            name, version = requirement.split("==")
            info = site / f"{name}-{version}.dist-info"
            info.mkdir()
            (info / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")
    for name in ("yaml.py", "anyio.py", "cryptography.py", "mcp/client/stdio.py"):
        module = site / name
        module.parent.mkdir(parents=True, exist_ok=True)
        module.touch()
    shutil.copytree(source / "server/src", root / "server/src", dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__"))
    package = root / "connect/src/realminute_connect"
    package.mkdir()
    (package / "selected_folder.py").write_text("import yaml\ndef clear_conversions(folder): pass\n")
    (package / "server.py").write_text("import mcp.client.stdio\n")


@pytest.fixture(autouse=True)
def inputs(tmp_path, monkeypatch):
    root = tmp_path / "source"
    source = build_macos_app.ROOT
    for name in ("apps/desktop", "scripts", "server/src/realminute", "connect/src", "apps/web/dist", "bin", "dist"):
        (root / name).mkdir(parents=True)
    for file in [*(f"apps/desktop/{name}" for name in build_macos_app.DESKTOP_FILES),
                 "scripts/local_server.py", "scripts/build_macos_app.py"]:
        shutil.copy2(source / file, root / file)
    python_input(source, root)
    (root / "dist/previous").write_text("unrelated")
    for name in ("meetings-app.js", "meetings-app.css", "meetings-app.wasm", "caption-processor.js"):
        (root / "apps/web/dist" / name).write_text("web")
    (root / "bin/ggml-base.bin").write_text("model")
    runtime = root / "Electron.app/Contents"
    (runtime / "MacOS").mkdir(parents=True)
    (runtime / "Frameworks").mkdir()
    (runtime / "Frameworks/marker").write_text("framework")
    framework = runtime / FRAMEWORK
    version = framework.parent / "Versions/A"
    version.mkdir(parents=True)
    (version / framework.name).write_bytes(b"library")
    (version / framework.name).chmod(0o755)
    (version.parent / "Current").symlink_to("A")
    framework.symlink_to("Versions/Current/Electron Framework")
    for name in ("Mantle", "ReactiveObjC", "Squirrel"):
        folder = runtime / "Frameworks" / f"{name}.framework"
        (folder / "Versions/A").mkdir(parents=True)
        (folder / "Versions/Current").symlink_to("A")
        shutil.copy2(version / framework.name, folder / "Versions/A" / name)
        (folder / name).symlink_to(f"Versions/Current/{name}")
    for folder in (runtime / "Frameworks").glob("*.framework"):
        (folder / "Versions/A/Resources").mkdir()
        (folder / "Resources").symlink_to("Versions/Current/Resources")
    for name in ("Helpers", "Libraries"):
        (version / name).mkdir()
        (framework.parent / name).symlink_to(f"Versions/Current/{name}")
    shutil.copy2(version / framework.name, version / "Libraries/libffmpeg.dylib")
    for name in HELPERS:
        helper = runtime / "Frameworks" / f"{name}.app/Contents"
        (helper / "MacOS").mkdir(parents=True)
        (helper / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": name}))
        shutil.copy2(version / framework.name, helper / "MacOS" / name)
    binary = runtime / "MacOS/Electron"
    for file in [binary, *(root / "bin" / name for name in ("ffmpeg", "ffprobe", "whisper-cli"))]:
        file.write_text('#!/bin/sh\nif [ "$1" = -e ]; then printf 45.8.2; else echo gui; fi\n')
        file.chmod(0o755)
    monkeypatch.setattr(build_macos_app, "ROOT", root)
    monkeypatch.setenv("REALMINUTE_ELECTRON", str(binary))
    return root, binary


@pytest.mark.parametrize("verify", [False, True])
@pytest.mark.parametrize("broken", [
    *HELPERS, "missing plist", "bad plist", "missing name", "wrong name", "empty", "permissions", "alias",
    "Helpers", "Libraries", "Resources", "Mantle", "ReactiveObjC", "Squirrel", "libffmpeg.dylib",
])
def test_incomplete_electron_cannot_replace_a_working_app(inputs, tmp_path, broken, verify):
    root, binary = inputs
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = -e ]; then printf 45.8.2; else\n'
        'echo \'{"bundle":true,"keychain":true,"accountIsolation":true,"shutdown":true}\'\nfi\n'
    )
    name = broken if broken in HELPERS else HELPERS[0]
    frameworks = binary.parents[1] / "Frameworks"
    helper = frameworks / f"{name}.app/Contents"
    metadata = helper / "Info.plist"
    executable = helper / "MacOS" / name
    app = build_macos_app.build_app(root, tmp_path, binary, verify=verify)
    marker = app / "previous"
    marker.write_text("keep")
    if broken in HELPERS:
        executable.unlink()
    elif broken == "missing plist":
        metadata.unlink()
    elif broken == "bad plist":
        metadata.write_bytes(b"invalid")
    elif broken == "missing name":
        metadata.write_bytes(plistlib.dumps({}))
    elif broken == "wrong name":
        metadata.write_bytes(plistlib.dumps({"CFBundleExecutable": "../Info.plist", "CFBundleName": name}))
    elif broken == "empty":
        executable.write_bytes(b"")
    elif broken == "permissions":
        executable.chmod(0o644)
    elif broken == "alias":
        executable.unlink()
        executable.symlink_to("../../../Electron Helper.app/Contents/MacOS/Electron Helper")
    elif broken in ("Mantle", "ReactiveObjC", "Squirrel"):
        (frameworks / f"{broken}.framework" / broken).unlink()
    elif broken == "libffmpeg.dylib":
        (frameworks / "Electron Framework.framework/Libraries" / broken).chmod(0o644)
    else:
        (frameworks / "Electron Framework.framework" / broken).unlink()
    with pytest.raises((ValueError, OSError)):
        build_macos_app.build_app(root, tmp_path, binary, verify=verify)
    assert marker.read_text() == "keep"
    assert os.access(app / "Contents" / executable.relative_to(binary.parents[1]), os.X_OK)


def test_electron_helper_with_implicit_executable_name(inputs, tmp_path):
    root, binary = inputs
    name = HELPERS[0]
    metadata = binary.parents[1] / f"Frameworks/{name}.app/Contents/Info.plist"
    metadata.write_bytes(plistlib.dumps({"CFBundlePackageType": "APPL", "CFBundleName": name}))
    assert build_macos_app.build_app(root, tmp_path, binary).is_dir()


@pytest.mark.parametrize("broken", [
    "interpreter", "yaml.py", "mcp/client/stdio.py", "anyio.py", "cryptography.py", "version", "child",
    "missing", "broken", "loop", "external", "absolute", "empty", "permissions", "loader",
])
def test_incomplete_runtime_cannot_replace_a_working_app(inputs, tmp_path, broken):
    root, binary = inputs
    app = build_macos_app.build_app(root, tmp_path, binary)
    marker = app / "previous"
    marker.write_text("keep")
    link = binary.parents[1] / FRAMEWORK
    target = link.resolve()
    site = site_packages(root)
    if broken == "interpreter":
        shutil.rmtree(root / "python")
    elif broken.endswith(".py"):
        (site / broken).unlink()
    elif broken == "version":
        next(site.glob("mcp-*.dist-info/METADATA")).write_text("Name: mcp\nVersion: 1.28.1\n")
    elif broken == "child":
        (root / "connect/src/realminute_connect/server.py").write_text("raise ImportError('private diagnostic')\n")
    elif broken == "empty":
        target.write_bytes(b"")
    elif broken == "permissions":
        target.chmod(0o644)
    elif broken == "loader":
        binary.write_text("#!/bin/sh\necho private diagnostic >&2\nexit 1\n")
    else:
        link.unlink()
        if broken != "missing":
            link.symlink_to({"broken": "absent", "loop": link.name, "absolute": target,
                             "external": "../../MacOS/runtime"}[broken])
    for verify in (False, True):
        with pytest.raises((ValueError, RuntimeError, OSError)) as failed:
            build_macos_app.build_app(root, tmp_path, binary, verify=verify)
        assert "private diagnostic" not in str(failed.value)
        assert marker.read_text() == "keep"
        assert (app / "Contents" / FRAMEWORK).is_file()
        assert (app / "Contents/MacOS/RealMinute").is_file()
        fresh = tmp_path / "fresh"
        with pytest.raises((ValueError, RuntimeError, OSError)):
            build_macos_app.build_app(root, fresh, binary, verify=verify)
        assert not (fresh / app.name).exists()


def test_default_build_and_rebuild_never_include_dist(inputs):
    root, _ = inputs
    for _ in range(2):
        result = subprocess.run([sys.executable, "scripts/build_macos_app.py"], cwd=root,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr[-300:]
        assert list((root / "dist").rglob("RealMinute.app")) == [root / "dist/macos/RealMinute.app"]


@pytest.mark.parametrize("as_binary", [False, True])
def test_server_inputs_and_frameworks_are_in_the_application(inputs, tmp_path, as_binary):
    root, binary = inputs
    app = build_macos_app.build_app(root, tmp_path, binary if as_binary else binary.parents[2])
    payload = app / "Contents/Resources/app"
    assert (app / "Contents/Frameworks/marker").is_file()
    assert not (payload / "dist/previous").exists()
    for directory in ("bin", "apps/web/dist"):
        for file in (root / directory).iterdir():
            assert (payload / directory / file.name).read_bytes() == file.read_bytes()
    assert os.access(payload / "bin/whisper-cli", os.X_OK)


@pytest.mark.parametrize("missing", ["bin/ggml-base.bin", "bin/ffprobe", "apps/web/dist/meetings-app.wasm",
                                     "apps/web/dist/meetings-app.js", "Electron.app/Contents/Frameworks"])
def test_rebuild_rejects_incomplete_input_and_preserves_previous_app(inputs, tmp_path, missing):
    root, binary = inputs
    app = build_macos_app.build_app(root, tmp_path, binary)
    marker = app / "old"
    marker.write_text("original")
    target = root / missing
    if target.is_dir():
        shutil.rmtree(target)
    elif target.name == "ffprobe":
        target.chmod(0o644)
    elif target.suffix == ".js":
        target.write_bytes(b"")
    else:
        target.unlink()
    with pytest.raises((ValueError, OSError)):
        build_macos_app.build_app(root, tmp_path, binary)
    assert marker.read_text() == "original"


def test_bad_runtime_does_not_remove_previous_executable(inputs, tmp_path):
    root, binary = inputs
    app = build_macos_app.build_app(root, tmp_path, binary)
    executable = app / "Contents/MacOS/RealMinute"
    previous = executable.read_bytes()
    with pytest.raises(ValueError):
        build_macos_app.build_app(root, tmp_path, root / "absent.app")
    assert executable.read_bytes() == previous


def test_normal_launch_uses_packaged_gui(inputs, tmp_path):
    root, _ = inputs
    app = build_macos_app.build_app(root, tmp_path)
    launcher = app / "Contents/MacOS/RealMinute"
    node = tmp_path / "node"
    node.write_text("#!/bin/sh\necho verification-only\n")
    node.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}
    env.pop("REALMINUTE_ELECTRON")
    result = subprocess.run([launcher], env=env, text=True, capture_output=True, check=True)
    assert result.stdout.strip() == "gui"


def test_failed_verification_keeps_previous_app(inputs, tmp_path):
    root, binary = inputs
    app = build_macos_app.build_app(root, tmp_path, binary)
    marker = app / "old"
    marker.write_text("original")
    failed = subprocess.run([sys.executable, "scripts/build_macos_app.py", "--out", tmp_path, "--verify"],
                            cwd=root, capture_output=True, timeout=20)
    assert failed.returncode != 0
    assert marker.read_text() == "original"


def test_bundle_verifier_does_not_quote_failed_child_output(inputs, tmp_path):
    root, binary = inputs
    app = build_macos_app.build_app(root, tmp_path, binary)
    launcher = app / "Contents/MacOS/RealMinute"
    launcher.write_text("#!/bin/sh\necho synthetic-private-value >&2\nexit 1\n")
    with pytest.raises(RuntimeError) as failed:
        build_macos_app.verify_app(app)
    assert "synthetic-private-value" not in str(failed.value)


def test_output_link_is_never_followed(inputs, tmp_path):
    root, binary = inputs
    destination = tmp_path / "RealMinute.app"
    destination.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError):
        build_macos_app.build_app(root, tmp_path, binary)
    assert destination.is_symlink()
    assert binary.is_file()


def test_failed_exchange_leaves_previous_app_in_place(inputs, tmp_path, monkeypatch):
    root, binary = inputs
    app = build_macos_app.build_app(root, tmp_path, binary)
    marker = app / "previous"
    marker.write_text("original")

    def reject(*args):
        assert marker.read_text() == "original"
        raise OSError("swap failed")

    class FailedExchange:
        renamex_np = renameat2 = staticmethod(reject)

    monkeypatch.setattr(build_macos_app.ctypes, "CDLL", lambda *args, **kwargs: FailedExchange())
    with pytest.raises(OSError, match="swap failed"):
        build_macos_app.build_app(root, tmp_path, binary)
    assert marker.read_text() == "original"


def test_unrelated_directory_is_not_replaced(inputs, tmp_path):
    root, binary = inputs
    app = tmp_path / "RealMinute.app"
    app.mkdir()
    original = app / "unrelated"
    original.write_text("keep")
    with pytest.raises(ValueError):
        build_macos_app.build_app(root, tmp_path, binary)
    assert original.read_text() == "keep"


def test_info_plist_declares_microphone_and_system_audio_permission(inputs, tmp_path):
    root, _binary = inputs
    app = build_macos_app.build_app(root, tmp_path)
    with open(app / "Contents" / "Info.plist", "rb") as handle:
        plist = plistlib.load(handle)
    for key in ("NSMicrophoneUsageDescription", "NSScreenCaptureUsageDescription", "NSAudioCaptureUsageDescription"):
        assert isinstance(plist.get(key), str) and plist[key].strip()
    assert "시스템 소리" in plist["NSAudioCaptureUsageDescription"]
