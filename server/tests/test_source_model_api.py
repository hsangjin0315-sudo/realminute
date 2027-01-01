from __future__ import annotations

import hashlib
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from realminute import reference_consent, source_tools
from test_solo_server import Harness
from test_source_index import FAKE, _call_search, wait

pytest.importorskip("mcp")

MODEL = b"SYNTHETIC-API-MODEL-BYTES" * 128
SHA = hashlib.sha256(MODEL).hexdigest()


class _Server:
    def __init__(self):
        self.status = 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if outer.status != 200:
                    self.send_response(outer.status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start = 0
                if self.headers.get("Range"):
                    start = int(self.headers["Range"].removeprefix("bytes=").split("-")[0])
                data = MODEL[start:]
                self.send_response(206 if start else 200)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(MODEL) - 1}/{len(MODEL)}")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.http.server_port}/model.gguf"

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=5)


def test_offline_model_import_through_the_api(tmp_path, monkeypatch):
    server = _Server()
    server.status = 503
    good, bad = tmp_path / "good.gguf", tmp_path / "bad.gguf"
    good.write_bytes(MODEL)
    bad.write_bytes(b"wrong")
    link = tmp_path / "link.gguf"
    link.symlink_to(good)
    monkeypatch.setenv("REALMINUTE_EMBEDDING_URL", server.url)
    monkeypatch.setenv("REALMINUTE_EMBEDDING_SHA256", SHA)
    folder, control = tmp_path / "docs", tmp_path / "control"
    folder.mkdir()
    control.mkdir()
    (folder / "plan.md").write_text("# 합성 계획\n\n분기 예산 7731\n", encoding="utf-8")
    exe = tmp_path / "llama-server"
    exe.write_text(FAKE.replace("__PYTHON__", os.sys.executable).replace("__CONTROL__", repr(str(control))),
                   encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setenv("REALMINUTE_LLAMA_SERVER", str(exe))
    seen = []

    def check(harness, data, client, backend):
        status, shown = client.call("POST", "/api/source-folder", {"dir": str(folder)})
        assert status == 200 and shown["folder"] == str(folder.resolve()), shown
        wait(lambda: client.call("GET", "/api/source-folder")[1]["state"] == "missing_model")

        status, refused = client.call("POST", "/api/source-folder", {"model": str(bad)})
        assert status == 400 and "해시" in refused.get("error", ""), refused
        status, refused = client.call("POST", "/api/source-folder", {"model": str(link)})
        assert status == 400, refused
        status, refused = client.call("POST", "/api/source-folder", {"model": "relative.gguf"})
        assert status == 400, refused
        assert not (data / "source_search" / "model" / "Qwen3-Embedding-0.6B-Q8_0.gguf").exists()

        status, imported = client.call("POST", "/api/source-folder", {"model": str(good)})
        assert status == 200 and imported["state"] in ("ready", "indexing", "paused"), imported
        assert (data / "source_search" / "model" / "Qwen3-Embedding-0.6B-Q8_0.gguf").read_bytes() == MODEL
        wait(lambda: client.call("GET", "/api/source-folder")[1]["state"] in ("missing_model", "ready"))
        assert (data / "source_search" / "model" / "Qwen3-Embedding-0.6B-Q8_0.gguf").read_bytes() == MODEL
        ticket = reference_consent.issue_ticket(data / "recordings", reference_consent.make_proof(
            "alice", ["opencode"], "once"), place="opencode",
            command=reference_consent.mcp_search_command())
        try:
            seen.append(_call_search(source_tools.server_command(ticket), "분기 예산"))
        finally:
            reference_consent.revoke_ticket(ticket)
        assert seen[0]["status"] == "ok" and seen[0]["results"]

    try:
        Harness(check).run()
    finally:
        server.close()
