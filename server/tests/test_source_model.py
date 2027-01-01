from __future__ import annotations

import hashlib
import itertools
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from realminute import reference_consent as rc, source_index, source_model, source_tools
from test_source_index import FAKE, Backend, _call_search, wait

pytest.importorskip("mcp")

MODEL = b"SYNTHETIC-EMBEDDING-MODEL-BYTES" * 256
SHA = hashlib.sha256(MODEL).hexdigest()


class ModelServer:
    def __init__(self, *, body: bytes = MODEL, cut: int = 0, status: int = 200,
                 script: list[object] | None = None) -> None:
        self.body, self.cut, self.status = body, cut, status
        self.ranges: list[str] = []
        self._script = list(script or [])
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.ranges.append(self.headers.get("Range") or "")
                action = outer._script.pop(0) if outer._script else None
                if action == "fail" or outer.status != 200:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if action == "416":
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(outer.body)}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                data = outer.body[:outer.cut] if outer.cut else outer.body
                total = len(data)
                start = 0
                if action and isinstance(action, tuple) and action[0] == "range":
                    start = action[1]
                    end = min(total, start + action[2])
                elif action != ("full",) and self.headers.get("Range"):
                    start = int(self.headers["Range"].removeprefix("bytes=").split("-")[0])
                    end = min(total, start + 4096)
                else:
                    end = total
                payload = data[start:end]
                self.send_response(200 if (start == 0 and action is None) or action == ("full",) else 206)
                if (start or (action and isinstance(action, tuple))) and action != ("full",):
                    self.send_header("Content-Range", f"bytes {start}-{max(end - 1, start)}/{total}")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.http.server_port}/model.gguf"

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def model_world(tmp_path, monkeypatch):
    server = ModelServer()
    data, folder, control = tmp_path / "app", tmp_path / "docs", tmp_path / "control"
    (data / "recordings").mkdir(parents=True)
    folder.mkdir()
    control.mkdir()
    (folder / "plan.md").write_text("# 합성 계획\n\n분기 예산 7731\n", encoding="utf-8")
    backend = Backend(data / "recordings")
    exe = tmp_path / "llama-server"
    exe.write_text(FAKE.replace("__PYTHON__", os.sys.executable).replace("__CONTROL__", repr(str(control))),
                   encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setenv(source_model.URL_ENV, server.url)
    monkeypatch.setenv(source_model.SHA256_ENV, SHA)
    index = source_index.SourceIndex(data, lambda: backend, server_exe=exe)
    yield SimpleNamespace(server=server, data=data, folder=folder, control=control, exe=exe,
                          backend=backend, index=index)
    index.close()
    server.close()


def test_decision_tables_have_no_blank_and_keep_word_search(tmp_path):
    for connected, semantic, installed, alive, resting, busy in itertools.product((False, True), repeat=6):
        step = source_index.next_step(connected=connected, semantic=semantic, installed=installed,
                                      alive=alive, resting=resting, busy=busy)
        assert step in {"off", "missing_model", "launch", "failed", "paused", "index"}
        assert (step == "off") == (not connected or not semantic)
        if step in ("index", "paused", "launch", "failed"):
            assert installed
        if step == "index":
            assert alive and not busy

    cases = (
        ("https source", source_model.MODEL_URL, SHA, True),
        ("loopback", "http://127.0.0.1:8000/g.gguf", SHA, True),
        ("no url", "", SHA, False),
        ("no hash", "https://example.com/g.gguf", "", False),
        ("short hash", "https://example.com/g.gguf", SHA[:-1], False),
        ("plain http remote", "http://example.com/g.gguf", SHA, False),
        ("credentials", "https://user:pass@example.com/g.gguf", SHA, False),
    )
    for name, url, digest, accepted in cases:
        assert source_model.valid_source(url, digest) is accepted, name

    assert source_model.source({source_model.AUTO_ENV: "1"}) == (source_model.MODEL_URL, source_model.MODEL_SHA256)
    assert source_model.source({}) is None
    assert source_model.source({source_model.URL_ENV: "https://example.com/g.gguf"}) is None

    for absolute, dots, exists in itertools.product((True, False), (True, False), (True, False)):
        file = (tmp_path / ".." / "model.gguf" if dots else tmp_path / "model.gguf") if absolute else Path("model.gguf")
        if exists and not dots:
            file.write_bytes(MODEL)
        try:
            source_model._safe_import_source(file)
            accepted = absolute and not dots and exists
        except source_model.Refused:
            accepted = False
        assert accepted is (absolute and not dots and exists), (absolute, dots, exists)
        if exists and not dots:
            file.unlink()


def test_download_verifies_hash_and_resumes_after_interruption(model_world):
    world = model_world
    world.server._script = [("range", 0, 4096)]
    world.index.connect(world.folder)
    world.index.round()
    part = world.index.model.with_name(source_model.MODEL_NAME + ".part")
    assert part.is_file() and part.stat().st_size == 4096
    assert world.index.state()["state"] == "downloading"
    assert not world.index.model.exists()

    world.index.round()
    assert world.index.model.read_bytes() == MODEL
    assert not part.exists()
    assert world.server.ranges == ["", "bytes=4096-"]
    assert world.index.state() == {"state": "ready"}


def test_corrupted_download_and_stored_model_are_refused(model_world):
    world = model_world
    world.server.body = MODEL[:-1] + b"X"
    world.index.connect(world.folder)
    with pytest.raises(source_model.Refused):
        source_model.download(world.index.model.parent, world.server.url, SHA)
    assert not world.index.model.exists()
    assert not world.index.model.with_name(source_model.MODEL_NAME + ".part").exists()

    world.server.cut = len(MODEL) - 1
    with pytest.raises(source_model.Refused):
        source_model.download(world.index.model.parent, world.server.url, SHA)
    assert not world.index.model.with_name(source_model.MODEL_NAME + ".part").exists()

    world.server.body, world.server.cut = MODEL, 0
    world.index.model.parent.mkdir(parents=True, exist_ok=True)
    world.index.model.write_bytes(b"corrupted")
    world.index.round()
    assert world.index.model.read_bytes() == MODEL
    assert world.index.state() == {"state": "ready"}


def test_offline_import_accepts_valid_and_rejects_bad_hash_and_path_escape(model_world, tmp_path):
    world = model_world
    good = tmp_path / "offline.gguf"
    good.write_bytes(MODEL)
    world.index.import_model(good)
    assert world.index.model.read_bytes() == MODEL
    assert world.index.state() == {"state": "ready"}

    bad = tmp_path / "bad.gguf"
    bad.write_bytes(b"wrong bytes")
    with pytest.raises(source_model.Refused, match="해시"):
        world.index.import_model(bad)
    assert world.index.model.read_bytes() == MODEL

    link = tmp_path / "link.gguf"
    link.symlink_to(good)
    with pytest.raises(source_model.Refused):
        world.index.import_model(link)
    with pytest.raises(source_model.Refused):
        world.index.import_model("relative.gguf")
    with pytest.raises(source_model.Refused):
        world.index.import_model(tmp_path / ".." / "missing.gguf")
    assert world.index.model.read_bytes() == MODEL


def test_range_ignoring_and_416_responses_restart_cleanly(model_world):
    world = model_world
    world.server._script = [("range", 0, 4096), ("full",)]
    world.index.connect(world.folder)
    assert source_model.download(world.index.model.parent, world.server.url, SHA)["state"] == "downloading"
    assert source_model.download(world.index.model.parent, world.server.url, SHA)["state"] == "ready"
    assert world.index.model.read_bytes() == MODEL

    world.index.model.unlink()
    world.server._script = [("range", 0, 4096), ("416",)]
    assert source_model.download(world.index.model.parent, world.server.url, SHA)["state"] == "downloading"
    assert source_model.download(world.index.model.parent, world.server.url, SHA)["state"] == "ready"
    assert world.index.model.read_bytes() == MODEL
    assert not world.index.model.with_name(source_model.MODEL_NAME + ".part").exists()


def test_import_while_a_partial_download_exists_keeps_ready(model_world, tmp_path):
    world = model_world
    world.server.status = 503
    good = tmp_path / "offline.gguf"
    good.write_bytes(MODEL)
    part = world.index.model.with_name(source_model.MODEL_NAME + ".part")
    world.index.model.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(MODEL[:4096])
    world.index.connect(world.folder)
    world.index.import_model(good)
    world.index.round()
    assert world.index.model.read_bytes() == MODEL
    assert world.index.state() == {"state": "ready"}

    with pytest.raises(source_model.Refused):
        source_model.import_file(part, world.index.model.parent, SHA)
    assert world.index.model.read_bytes() == MODEL


def test_import_serializes_with_a_download_round(model_world, tmp_path, monkeypatch):
    world = model_world
    good = tmp_path / "offline.gguf"
    good.write_bytes(MODEL)
    entered, release = threading.Event(), threading.Event()
    real_fetch = source_model.send.fetch_model_part

    def gated_fetch(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return real_fetch(*args, **kwargs)

    monkeypatch.setattr(source_model.send, "fetch_model_part", gated_fetch)
    world.index.connect(world.folder)
    round_thread = threading.Thread(target=world.index.round)
    round_thread.start()
    assert entered.wait(10)
    import_thread = threading.Thread(target=lambda: world.index.import_model(good))
    import_thread.start()
    release.set()
    round_thread.join(timeout=10)
    import_thread.join(timeout=10)
    assert not round_thread.is_alive() and not import_thread.is_alive()
    assert world.index.model.read_bytes() == MODEL
    assert world.index.state() == {"state": "ready"}


def test_offline_import_enables_meaning_search_without_download(model_world, tmp_path):
    world = model_world
    world.server.status = 503
    world.index.connect(world.folder)
    world.index.round()
    assert world.index.state() == {"state": "missing_model"}
    good = tmp_path / "offline.gguf"
    good.write_bytes(MODEL)
    world.index.import_model(good)
    world.index.round()
    assert world.index.model.read_bytes() == MODEL
    world.server.ranges.clear()
    world.index.round()
    assert world.server.ranges == []
    ticket = rc.issue_ticket(world.data / "recordings", rc.make_proof("alice", ["opencode"], "once"),
                             place="opencode", command=world.index.search_command())
    try:
        found = _call_search(source_tools.server_command(ticket), "분기 예산")
        assert found["status"] == "ok" and found["results"]
        assert "warnings" not in found or found["warnings"] == [source_tools.SEARCH_WARNINGS["indexing"]]
    finally:
        rc.revoke_ticket(ticket)


def test_model_failure_keeps_word_search_and_original_loss_blocks_both(model_world):
    world = model_world
    world.server.status = 503
    world.index.connect(world.folder)
    world.index.round()
    assert world.index.state() == {"state": "missing_model"}
    ticket = rc.issue_ticket(world.data / "recordings", rc.make_proof("alice", ["opencode"], "once"),
                             place="opencode", command=world.index.search_command())
    try:
        words = _call_search(source_tools.server_command(ticket), "분기 예산")
        assert words["status"] == "ok" and words["results"]
        assert words["warnings"] == [source_tools.SEARCH_WARNINGS["semantic_unavailable"]]
    finally:
        rc.revoke_ticket(ticket)

    world.server.status = 200
    world.index.round()
    assert world.index.model.read_bytes() == MODEL
    wait(lambda: world.index.state() == {"state": "ready"})

    (world.control / "hang").touch()
    ticket = rc.issue_ticket(world.data / "recordings", rc.make_proof("alice", ["opencode"], "once"),
                             place="opencode", command=world.index.search_command())
    try:
        hung = _call_search(source_tools.server_command(ticket), "분기 예산")
        assert hung["status"] == "ok" and hung["results"]
        assert hung["warnings"] == [source_tools.SEARCH_WARNINGS["semantic_unavailable"]]
    finally:
        rc.revoke_ticket(ticket)
        (world.control / "hang").unlink()

    world.folder.rename(world.folder.with_name("gone"))
    world.index.round()
    assert world.index.status()["state"] == "unreachable"
    ticket = rc.issue_ticket(world.data / "recordings", rc.make_proof("alice", ["opencode"], "once"),
                             place="opencode", command=world.index.search_command())
    try:
        blocked = _call_search(source_tools.server_command(ticket), "분기 예산")
        assert blocked == {"status": "ok", "results": [],
                           "warnings": [source_tools.SEARCH_WARNINGS["source_unreachable"]]}
    finally:
        rc.revoke_ticket(ticket)
