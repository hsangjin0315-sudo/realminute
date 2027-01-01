import hashlib
import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from uuid import uuid4

import pytest

from realminute import web
from realminute.recording import RecordingServer
from test_web import _Host

OWNER = {"id": "owner@example.com", "name": "Owner"}


def _scoped(device_key, who=OWNER):
    principal = hashlib.sha256(who["id"].encode()).hexdigest()
    return hashlib.sha256(f"{principal}:{device_key}".encode()).hexdigest()


@pytest.fixture
def api(tmp_path, monkeypatch):
    backend = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    monkeypatch.setattr(web, "_MEET_BACKEND", backend)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def post(path, body, who=OWNER):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        monkeypatch.setattr(web, "_IDENTITY", lambda h: who)
        conn.request("POST", path, json.dumps(body).encode(),
                     {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"})
        response = conn.getresponse()
        data = json.loads(response.read())
        conn.close()
        return response.status, data

    yield backend, post
    server.shutdown()
    server.server_close()
    thread.join()
    backend.job_runner.close()


def test_purged_meeting_releases_device_key_for_clean_retry(api):
    backend, post = api
    device_key = uuid4().hex
    body = {"title": "Synthetic device meeting", "mime_type": "audio/webm",
            "device_principal": hashlib.sha256(OWNER["id"].encode()).hexdigest(),
            "device_recording_key": device_key}
    status, first = post("/api/meetings/start", body)
    assert status == 200, first
    sid = first["session_id"]
    binding = backend.session_manager.device_binding_path(_scoped(device_key))
    assert binding.read_text(encoding="utf-8") == sid

    assert backend.session_manager.delete_session(sid, retention_days=-1)["ok"]
    assert binding.is_file()
    assert post("/api/meetings/start", body)[0] == 410

    assert backend.sweep_expired_trash() != []
    assert not list((backend.recordings_dir / "_trash").iterdir())
    assert not binding.exists()

    status, second = post("/api/meetings/start", body)
    assert status == 200, second
    assert second["session_id"] in backend.session_manager.sessions
    assert binding.read_text(encoding="utf-8") == second["session_id"]
    status, third = post("/api/meetings/start", body)
    assert status == 200, third
    assert third["session_id"] == second["session_id"]
