import http.client
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile
import threading
import time
from types import SimpleNamespace

import pytest

from scripts.local_server import digest, serve
from scripts import package_local_server
from scripts.package_local_server import ASSETS, NOTICES, WEB, check_assets, check_notices, package


def _write_dist(dist, *, include_wasm=True):
    dist.mkdir(parents=True, exist_ok=True)
    for name in ("meetings-app.js", "meetings-app.css", "caption-processor.js",
                 "LICENSE-Pretendard.md", "SOURCE_HASH"):
        content = b"url(meetings-font-X.woff2)" if name == "meetings-app.css" else b"asset"
        (dist / name).write_bytes(content)
    (dist / "meetings-font-X.woff2").write_bytes(b"font")
    if include_wasm:
        (dist / "meetings-app.wasm").write_bytes(b"\x00asm\x01\x00\x00\x00")


def test_package_includes_wasm_and_rejects_missing_wasm(tmp_path):
    notices = tmp_path / "THIRD_PARTY_NOTICES-web.txt"
    notices.write_text("notice", encoding="utf-8")

    dist_ok = tmp_path / "dist-ok"
    _write_dist(dist_ok, include_wasm=True)
    out_ok = tmp_path / "out-ok"
    out_ok.mkdir()
    package(dist_ok, out_ok, web_notices=notices)
    archives = list(out_ok.glob("realminute-local-*.tar.gz"))
    assert len(archives) == 1
    with tarfile.open(archives[0]) as archive:
        names = archive.getnames()
        assert WEB + "meetings-app.wasm" in names
        assert "connect/src/realminute_connect/selected_folder.py" in names
        assert archive.extractfile(WEB + "meetings-app.wasm").read() == b"\x00asm\x01\x00\x00\x00"

    dist_missing = tmp_path / "dist-missing"
    _write_dist(dist_missing, include_wasm=False)
    out_missing = tmp_path / "out-missing"
    out_missing.mkdir()
    with pytest.raises(ValueError, match=r"meetings-app\.wasm"):
        package(dist_missing, out_missing, web_notices=notices)


def test_the_bundle_alone_publishes_and_withdraws_a_wiki_page(tmp_path):
    dist, out, bundle = tmp_path / "dist", tmp_path / "out", tmp_path / "bundle"
    _write_dist(dist)
    out.mkdir()
    (tmp_path / "wiki").mkdir()
    notices = tmp_path / "THIRD_PARTY_NOTICES-web.txt"
    notices.write_text("notice", encoding="utf-8")
    package(dist, out, web_notices=notices)
    with tarfile.open(next(out.glob("*.tar.gz"))) as archive:
        archive.extractall(bundle, filter="data")
    script = """
import sys
from pathlib import Path
bundle, work = map(Path, sys.argv[1:])
sys.path[:0] = [str(bundle / "server/src"), str(bundle / "connect/src")]
from realminute import markdown_context, solo_wiki
import realminute_connect
assert Path(realminute_connect.__file__).is_relative_to(bundle), realminute_connect.__file__
solo_wiki.update(work / "data", wiki_dir=str(work / "wiki"))
publisher = solo_wiki.FolderPublisher(work / "data")
adapter = publisher._adapter()
adapter.publish_minutes("Weekly sync", "# Weekly sync\\nsynthetic body", "2026-01-05")
assert publisher.unpublish("s1", [], work / "keep")["state"] != "failed"
markdown_context._build_adapter(work / "wiki")
"""
    run = subprocess.run([sys.executable, "-I", "-c", script, str(bundle.resolve()), str(tmp_path.resolve())],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr


def test_local_server_serves_wasm_with_mime_and_minimal_csp(tmp_path, capsys, monkeypatch):
    dist = tmp_path / "dist"
    _write_dist(dist, include_wasm=True)
    wasm_bytes = (dist / "meetings-app.wasm").read_bytes()
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    secret = secrets.token_hex(32)
    salt = secrets.token_hex(16)
    account = {"user": "owner", "salt": salt, "hash": digest(secret, salt)}
    args = SimpleNamespace(data=data, dist=dist, model=tmp_path / "model.bin", port=0)

    r_fd, w_fd = os.pipe()
    reader = os.fdopen(r_fd, "rb")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=reader))

    thread = threading.Thread(target=serve, args=(args, account, True), daemon=True)
    thread.start()
    try:
        origin = ""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            captured = capsys.readouterr().out.strip()
            if captured.startswith("http://127.0.0.1:"):
                origin = captured.splitlines()[0]
                break
            time.sleep(0.05)
        assert origin, "local_server did not print origin"
        port = int(origin.rsplit(":", 1)[1])

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/launch", headers={"Host": f"127.0.0.1:{port}", "X-App-Start": secret})
            launch = conn.getresponse()
            launch.read()
            assert launch.status == 303
            cookie = launch.getheader("Set-Cookie").split(";", 1)[0]

            conn.request("GET", "/meetings-app.wasm", headers={"Host": f"127.0.0.1:{port}", "Cookie": cookie})
            resp = conn.getresponse()
            body = resp.read()
            csp = resp.getheader("Content-Security-Policy") or ""
            assert resp.status == 200, (resp.status, body[:200])
            assert resp.getheader("Content-Type") == "application/wasm"
            assert body == wasm_bytes
            assert "script-src 'self' 'wasm-unsafe-eval'" in csp
            assert "'unsafe-eval'" not in csp
        finally:
            conn.close()
    finally:
        os.close(w_fd)
        thread.join(timeout=5)
        reader.close()


def test_package_fails_when_web_notices_missing_and_generation_fails(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    _write_dist(dist, include_wasm=True)
    out = tmp_path / "out"
    out.mkdir()

    def _fail(_web_root):
        raise ValueError("Missing installed packages:\n  @rhwp/core 0.9.3")

    monkeypatch.setattr(package_local_server, "_load_generate_web_notices", lambda: _fail)
    with pytest.raises(ValueError, match="Missing installed packages"):
        package(dist, out, web_notices=None)


def test_local_server_main_rejects_missing_wasm(tmp_path):
    dist = tmp_path / "dist"
    _write_dist(dist, include_wasm=False)
    model = tmp_path / "model.bin"
    model.write_bytes(b"model")
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    script = Path(package_local_server.__file__).with_name("local_server.py")
    proc = subprocess.run(
        [sys.executable, "-I", str(script), "--desktop", "--data", str(data),
         "--model", str(model), "--dist", str(dist), "--port", "0"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 2
    assert "웹 빌드" in proc.stderr


@pytest.mark.parametrize("missing", ASSETS)
def test_missing_asset_is_rejected(missing):
    files = {WEB + name: b"asset" for name in ASSETS}
    files[WEB + "meetings-app.css"] = b"url(meetings-font-X.woff2)"
    files[WEB + "meetings-font-X.woff2"] = b"font"
    check_assets(files)
    del files[WEB + missing]
    with pytest.raises(ValueError, match=missing):
        check_assets(files)


@pytest.mark.parametrize("missing", NOTICES)
def test_missing_notice_is_rejected(missing):
    files = {name: b"notice" for name in NOTICES}
    check_notices(files)
    del files[missing]
    with pytest.raises(ValueError, match=missing):
        check_notices(files)


def test_package_renders_every_hwpx_form_with_only_the_standard_library(tmp_path):
    dist = tmp_path / "dist"
    _write_dist(dist, include_wasm=True)
    (tmp_path / "out").mkdir()
    notices = tmp_path / "notices.txt"
    notices.write_text("synthetic notices", encoding="utf-8")
    package(dist, tmp_path / "out", web_notices=notices)
    app = tmp_path / "app"
    with tarfile.open(next((tmp_path / "out").iterdir())) as archive:
        archive.extractall(app, filter="data")
    minutes = tmp_path / "minutes.md"
    minutes.write_text("# 가상 회의\n\n## 결정\n\n- 가상 행사를 금요일에 엽니다.\n", encoding="utf-8")
    forms = sorted((app / "templates/hwpx").glob("*.hwpx"))
    assert len(forms) == 3
    for form in forms:
        output = tmp_path / form.name
        # -I is how the embedded Python behaves: no script folder on sys.path.
        subprocess.run([sys.executable, "-I", "-S", str(app / ".agents/tools/render_hwpx.py"), str(minutes),
                        "--template", str(form), "--profile", str(form.with_suffix(".profile.json")),
                        "--output", str(output), "--verify"], check=True, timeout=60)
        assert output.stat().st_size > 0
    assert not list(app.rglob("*.pyc"))
