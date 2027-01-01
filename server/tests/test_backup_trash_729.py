import datetime
import http.client
import io
import json
import threading
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from realminute import live, web
from realminute.recording import RecordingServer
from test_web import _Host

CHUNK = b"\x1a\x45\xdf\xa3" + b"\0" * 40
OWNER = {"id": "owner@example.com", "name": "Owner"}
PEER = {"id": "peer@example.com", "name": "Peer"}


class FakeConn(live.Conn):
    def __init__(self):
        super().__init__(io.BytesIO(), PEER)
        self.sent: list[dict] = []

    def send(self, m):
        self.sent.append(m)
        return True


@pytest.fixture
def api(tmp_path, monkeypatch):
    backend = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    monkeypatch.setattr(web, "_MEET_BACKEND", backend)
    hub = live.Hub()
    screen = FakeConn()
    hub.conns.append(screen)
    monkeypatch.setattr(live, "HUB", hub)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def post(path, body, who=OWNER):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        kind = "application/octet-stream" if isinstance(body, bytes) else "application/json"
        monkeypatch.setattr(web, "_IDENTITY", lambda h: who)
        conn.request("POST", path, raw, {"Content-Type": kind, "X-Requested-With": "XMLHttpRequest"})
        response = conn.getresponse()
        data = json.loads(response.read())
        conn.close()
        return response.status, data

    yield backend, screen, post
    server.shutdown()
    server.server_close()
    thread.join()
    backend.job_runner.close()


def _start(post, **extra):
    status, data = post("/api/meetings/start", {"title": "Demo joint meeting", "mime_type": "audio/webm",
                                                "recording_started_at": "2026-10-23T10:00:00+09:00",
                                                "time_zone": "Asia/Seoul", **extra})
    assert status == 200, data
    return data


def test_cancelled_backup_is_restorable_via_the_restore_api(api):
    backend, screen, post = api
    sid = _start(post)["session_id"]
    bid = _start(post, backup_of=sid)["session_id"]
    status, data = post("/api/meetings/discard", {"session_id": bid}, who=PEER)
    assert status == 200, data
    assert bid not in backend.backup_manager.sessions

    screen.sent.clear()
    status, data = post("/api/meetings/restore", {"session_id": bid}, who=PEER)
    assert status == 200, data
    assert data.get("ok") is True
    assert bid in backend.backup_manager.sessions
    assert any(e.get("session_id") == bid
               for e in backend.session_manager.sessions[sid].backup_sources)
    assert bid not in {m["session"]["session_id"] for m in screen.sent if m.get("t") == "session"}
    assert post(f"/api/meetings/chunk?session_id={urllib.parse.quote(bid)}&seq=0",
                CHUNK, who=PEER)[0] == 200


def test_cancelled_backup_is_purged_after_retention(api, tmp_path):
    backend, _, post = api
    sid = _start(post)["session_id"]
    bid = _start(post, backup_of=sid)["session_id"]
    status, data = post("/api/meetings/discard", {"session_id": bid}, who=PEER)
    assert status == 200, data
    entries = list((tmp_path / "recordings" / "_backups" / "_trash").glob(f"{bid}__*"))
    assert entries, "expected the cancelled backup under _backups/_trash"
    meta_path = entries[0] / "metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["purge_after"] = (datetime.datetime.now() - datetime.timedelta(days=1)).isoformat()
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    purged = backend.sweep_expired_trash()
    assert not entries[0].exists()
    assert entries[0].name in purged
    sid = entries[0].name.rsplit("__", 1)[0]
    assert backend.cloud_erase_pending() == [sid], "permanent delete queues the cloud audio for erasing"
    backend.cloud_erase_ack([sid])
    assert backend.cloud_erase_pending() == []
