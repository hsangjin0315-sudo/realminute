"""A second device records the same meeting as a backup source (#314): kept apart, never a second meeting."""
import hashlib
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
from realminute.recording import backups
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


def _shown(screen):
    return {m["session"]["session_id"] for m in screen.sent if m.get("t") == "session"}


def test_backup_is_kept_apart_from_the_meeting(api):
    backend, screen, post = api
    sid = _start(post)["session_id"]
    reply = _start(post, backup_of=sid, memo_blocks=[{"id": "b1", "text": "not here"}])
    bid = reply["session_id"]
    assert reply["backup_of"] == sid and bid != sid
    # Not a meeting: not in the list, never announced to screens, the meeting announces it instead.
    assert bid not in backend.session_manager.sessions
    assert bid not in {s["session_id"] for s in backend.session_manager.list_sessions()}
    assert bid not in _shown(screen)
    meeting = backend.session_manager.sessions[sid]
    [entry] = meeting.backup_sources
    assert entry["session_id"] == bid and entry["owner_name"] == "Owner" and entry["upload_complete"] is False
    shown = [m["session"] for m in screen.sent if m.get("t") == "session" and m["session"]["session_id"] == sid]
    assert shown[-1]["backup_sources"][0]["session_id"] == bid
    # Its audio never goes into the meeting's audio.
    assert post(f"/api/meetings/chunk?session_id={urllib.parse.quote(bid)}&seq=0", CHUNK, who=PEER)[0] == 200
    assert meeting.bytes_written == 0
    status, data = post("/api/meetings/stop", {"session_id": bid, "duration_seconds": 1, "chunk_total": 1,
                                               "chunk_produced": 1}, who=PEER)
    assert status == 200, data
    [entry] = meeting.backup_sources
    assert entry["status"] == "completed" and entry["upload_complete"] is True
    assert (meeting.session_dir / entry["file"]).read_bytes() == CHUNK
    assert entry["recording_started_at"].startswith("2026-10-23T10:00:00")
    # Memos and minutes belong to the meeting: the backup takes neither.
    assert post("/api/meetings/memo", {"session_id": bid, "memo_blocks": []}, who=PEER)[0] == 404
    status, data = post("/api/meetings/transcribe", {"session_id": bid}, who=PEER)
    assert (status, data.get("backup_of")) == (200, sid)
    assert backend.job_store.find_active(bid, "minutes") is None
    assert not (backend.backup_manager.sessions[bid].session_dir / "inputs" / "memo_blocks.json").exists()


def test_the_meeting_knows_how_many_chunks_a_finished_backup_sent(api):
    backend, _, post = api
    sid = _start(post)["session_id"]
    bid = _start(post, backup_of=sid)["session_id"]
    assert post(f"/api/meetings/chunk?session_id={urllib.parse.quote(bid)}&seq=0", CHUNK, who=PEER)[0] == 200
    [entry] = backend.session_manager.sessions[sid].backup_sources
    assert "received_chunks" not in entry
    status, data = post("/api/meetings/stop", {"session_id": bid, "duration_seconds": 3600, "chunk_total": 1,
                                               "chunk_produced": 1}, who=PEER)
    assert status == 200, data
    [entry] = backend.session_manager.sessions[sid].backup_sources
    assert entry["received_chunks"] == 1


def test_one_backup_at_a_time_but_a_cloud_start_is_never_refused(api):
    backend, _, post = api
    sid = _start(post)["session_id"]
    _start(post, backup_of=sid)
    status, data = post("/api/meetings/start", {"title": "x", "backup_of": sid})
    assert (status, data.get("block")) == (409, "backup-taken")
    cloud = _start(post, backup_of=sid, relay="cloud")
    assert cloud["backup_of"] == sid
    assert backend.backup_manager.sessions[cloud["session_id"]].recording_relay == "cloud"
    assert len(backend.session_manager.sessions[sid].backup_sources) == 2


def test_a_missing_meeting_is_refused_without_a_separate_meeting(api):
    backend, _, post = api
    before = set(backend.session_manager.sessions)
    backups_before = set(backend.backup_manager.sessions)
    status, data = post("/api/meetings/start", {"title": "x", "backup_of": "20261023_100000_gone"})
    assert status == 404
    assert data.get("block") == "no-meeting"
    assert set(backend.session_manager.sessions) == before
    assert set(backend.backup_manager.sessions) == backups_before


def test_a_non_portal_meeting_is_refused_without_a_separate_meeting(api):
    backend, _, post = api
    upload = backend.session_manager.create_session(title="up", recording_source="upload")
    before = set(backend.session_manager.sessions)
    status, data = post("/api/meetings/start", {"title": "x", "backup_of": upload.session_id})
    assert (status, data.get("block")) == (409, "not-portal")
    assert set(backend.session_manager.sessions) == before


def test_an_ended_meeting_is_refused_without_a_separate_meeting(api):
    backend, _, post = api
    sid = _start(post)["session_id"]
    meeting = backend.session_manager.sessions[sid]
    meeting.status = "completed"
    meeting._save_metadata()
    before = set(backend.session_manager.sessions)
    status, data = post("/api/meetings/start", {"title": "x", "backup_of": sid})
    assert (status, data.get("block")) == (410, "ended")
    assert set(backend.session_manager.sessions) == before


def test_a_sealed_meeting_is_refused_without_a_separate_meeting(api):
    backend, _, post = api
    sid = _start(post)["session_id"]
    meeting = backend.session_manager.sessions[sid]
    meeting.recording_relay = "cloud"
    meeting.relay_progress = {"behind_parts": 0, "sealed": True, "seen_at": "2026-10-23T10:05:00+09:00"}
    meeting._save_metadata()
    before = set(backend.session_manager.sessions)
    status, data = post("/api/meetings/start", {"title": "x", "backup_of": sid})
    assert (status, data.get("block")) == (409, "sealed")
    assert set(backend.session_manager.sessions) == before


def test_malformed_backup_requests_are_refused_without_a_session(api):
    backend, _, post = api
    before = set(backend.session_manager.sessions)
    for bad in ["", "../gone", "a" * 200, None, 123, ["x"], {"sid": "x"}]:
        status, data = post("/api/meetings/start", {"title": "x", "backup_of": bad})
        assert status == 400, bad
        assert data.get("block") == "invalid-backup", bad
    assert set(backend.session_manager.sessions) == before


def _start_under_lock(backend, sid):
    outcome = {}

    def run():
        try:
            outcome["result"] = backups.start(
                backend.session_manager, backend.backup_manager, sid,
                cloud=False, mime_type="audio/webm")
        except Exception as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=run)
    return worker, outcome


class _LockArriveProbe:
    def __init__(self, real):
        self._real = real
        self.arrived = threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        self.arrived.set()
        return self._real.acquire(blocking, timeout)

    def release(self):
        return self._real.release()

    def locked(self):
        return self._real.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def _race_transition_to_rejection(api, sid, transition, reason):
    backend, _, _ = api
    meeting = backend.session_manager.sessions[sid]
    backups_before = set(backend.backup_manager.sessions)
    sessions_before = set(backend.session_manager.sessions)
    real_lock = meeting._lock
    meeting._lock = _LockArriveProbe(real_lock)
    outcome = {}

    def run():
        try:
            outcome["result"] = backups.start(
                backend.session_manager, backend.backup_manager, sid,
                cloud=False, mime_type="audio/webm")
        except Exception as exc:
            outcome["error"] = exc

    real_lock.acquire()
    worker = threading.Thread(target=run)
    try:
        worker.start()
        assert meeting._lock.arrived.wait(timeout=10), "worker did not reach the creation boundary"
        transition(meeting)
    finally:
        real_lock.release()
        meeting._lock = real_lock
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert "error" not in outcome, outcome.get("error")
    assert outcome.get("result") == (None, reason)
    assert set(backend.backup_manager.sessions) == backups_before
    assert set(backend.session_manager.sessions) == sessions_before


def test_start_waits_out_a_stop_transition_and_rejects(api):
    _, _, post = api
    sid = _start(post)["session_id"]
    _race_transition_to_rejection(api, sid, lambda meeting: meeting.stop(), "ended")


def test_start_waits_out_a_seal_transition_and_rejects(api):
    backend, _, post = api
    sid = _start(post)["session_id"]
    meeting = backend.session_manager.sessions[sid]
    meeting.recording_relay = "cloud"
    meeting._save_metadata()
    _race_transition_to_rejection(
        api, sid, lambda m: m.note_relay(0.0, 0, True), "sealed")


def test_screens_learn_that_the_recorder_sealed_without_another_change(api):
    backend, screen, post = api
    sid = _start(post)["session_id"]
    meeting = backend.session_manager.sessions[sid]
    meeting.recording_relay = "cloud"
    meeting._save_metadata()
    meeting.note_relay(1.0, 0, False)
    screen.sent.clear()
    meeting.note_relay(1.0, 3, True)
    meeting.note_relay(1.0, 2, True)
    sealed = [m["session"] for m in screen.sent if m.get("t") == "session" and m["session"]["session_id"] == sid]
    assert [s["relay_sealed"] for s in sealed] == [True]


def test_restart_keeps_the_backup_out_of_the_list_and_still_recording(api, tmp_path):
    backend, _, post = api
    sid = _start(post)["session_id"]
    bid = _start(post, backup_of=sid)["session_id"]
    again = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    try:
        assert bid not in again.session_manager.sessions and bid in again.backup_manager.sessions
        backup = again.backup_manager.sessions[bid]
        assert backup.backup_of == sid and backup.main is again.session_manager
        assert again.session_manager.sessions[sid].backup_sources[0]["session_id"] == bid
    finally:
        again.job_runner.close()


def test_cancelled_backup_leaves_the_meeting(api):
    backend, _, post = api
    sid = _start(post)["session_id"]
    bid = _start(post, backup_of=sid)["session_id"]
    status, data = post("/api/meetings/discard", {"session_id": bid}, who=PEER)
    assert status == 200, data
    assert backend.session_manager.sessions[sid].backup_sources == []
    assert bid not in backend.backup_manager.sessions
    assert backend.session_manager.sessions[sid].status == "recording"


def test_cloud_relay_carries_the_backup_mark():
    from realminute import intake
    assert "backup_of" in intake.START_FIELDS


def test_a_finished_backup_frees_the_place(api):
    backend, _, post = api
    sid = _start(post)["session_id"]
    first = _start(post, backup_of=sid)["session_id"]
    status, data = post("/api/meetings/stop", {"session_id": first, "duration_seconds": 0, "chunk_total": 0,
                                               "chunk_produced": 0}, who=PEER)
    assert status == 200, data
    second = _start(post, backup_of=sid)
    assert second["backup_of"] == sid and second["session_id"] != first


def test_a_phone_backup_start_is_retried_onto_the_same_backup(api):
    backend, _, post = api
    sid = _start(post)["session_id"]
    phone = {"backup_of": sid, "device_recording_key": "0123456789abcdef" * 2,
             "device_principal": hashlib.sha256(PEER["id"].encode()).hexdigest()}

    def start():
        return post("/api/meetings/start", {"title": "x", "mime_type": "audio/wav", **phone}, who=PEER)

    status, first = start()
    assert (status, first.get("backup_of")) == (200, sid), first
    bid = first["session_id"]
    for _ in range(2):
        status, again = start()
        assert (status, again.get("session_id"), again.get("backup_of")) == (200, bid, sid), again
    assert len(backend.backup_manager.sessions) == 1
    assert post(f"/api/meetings/chunk?session_id={urllib.parse.quote(bid)}&seq=0", CHUNK, who=PEER)[0] == 200
    status, data = post("/api/meetings/stop", {"session_id": bid, "duration_seconds": 1, "chunk_total": 1,
                                               "mic_events": [], "interrupted": True}, who=PEER)
    assert status == 200, data
    assert backend.job_store.find_active(bid, "minutes") is None
    status, again = start()
    assert (status, again.get("session_id")) == (200, bid), again
    assert len(backend.backup_manager.sessions) == 1


def test_another_account_cannot_take_a_phone_backup_key(api):
    _, _, post = api
    sid = _start(post)["session_id"]
    status, data = post("/api/meetings/start", {"backup_of": sid, "device_recording_key": "a" * 32,
                                                "device_principal": hashlib.sha256(PEER["id"].encode()).hexdigest()})
    assert (status, data.get("block")) == (403, "device-account")
