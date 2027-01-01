import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import pytest

from realminute import recording, web
from reference_consent_fixture import reference_consent_given
from test_web import _Host



@pytest.fixture
def server1209(tmp_path, monkeypatch):
    monkeypatch.setenv("MINUTES_PRETRANSCRIBE", "0")
    with patch.object(recording.RecordingServer, "_audio_check_first_pass"), \
            patch.object(recording.RecordingServer, "_sweep_loop"), \
            patch.object(recording, "pretranscribe_enabled", return_value=False):
        server = recording.RecordingServer("127.0.0.1", 0, tmp_path, authoring_runner=object(), bind=False)
    try:
        with patch.object(server, "run_minutes_job"):
            yield server
    finally:
        server.shutdown()
        server.server_close()


def _held_session(server):
    sess = server.session_manager.create_session(
        title="Synthetic low hold", recording_source="upload")
    sess.stop(duration_seconds=120)
    sess.audio_path.write_bytes(b"synthetic-audio")
    sess._save_metadata()
    server.job_store.create("hold-1", sess.session_id, "minutes", {"dry_run": False})
    server.job_store.update(
        "hold-1", stage="transcript_low", result={"transcript_check": {"low": True}})
    sess.review_stage = "transcript_low"
    sess._save_metadata()
    return sess


@pytest.fixture
def post(server1209, monkeypatch):
    monkeypatch.setattr(web, "_MEET_BACKEND", server1209)
    with ThreadingHTTPServer(("127.0.0.1", 0), _Host) as host:
        thread = threading.Thread(target=host.serve_forever)
        thread.start()

        def request(route, sid, **fields):
            conn = http.client.HTTPConnection(*host.server_address, timeout=5)
            try:
                conn.request("POST", "/api/meetings/" + route,
                             json.dumps({"session_id": sid, **fields}),
                             {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        try:
            yield request
        finally:
            host.shutdown()
            thread.join()


def test_duplicate_transcribe_joins_hold(server1209):
    server = server1209
    sess = _held_session(server)
    assert server.job_store.find_active(sess.session_id, "minutes") is None
    active = server.job_store.find_active(sess.session_id, "minutes", include_transcript_hold=True)
    assert active is not None and active["job_id"] == "hold-1"
    assert active["stage"] == "transcript_low"
    assert not server.job_store.has_active()

    before = sorted(p.name for p in server.job_store.jobs_dir.glob("*.json"))
    record, is_new = server.job_runner.submit(
        sess.session_id, "minutes", {"dry_run": False}, lambda j: (lambda: None))
    assert is_new is False
    assert record["job_id"] == "hold-1"
    assert sorted(p.name for p in server.job_store.jobs_dir.glob("*.json")) == before
    assert server.session_manager.get_session(sess.session_id).review_stage == "transcript_low"


def test_hold_survives_dead_owner(server1209):
    server = server1209
    sess = _held_session(server)
    server.job_store.update("hold-1", owner_pid=2 ** 30, claimed_by=2 ** 30)
    assert server.job_store.find_active(sess.session_id, "minutes") is None
    active = server.job_store.find_active(sess.session_id, "minutes", include_transcript_hold=True)
    assert active is not None and active["job_id"] == "hold-1"
    assert (server.job_store.load("hold-1") or {}).get("stage") == "transcript_low"
    assert not server.job_store.has_active()


def test_transcribe_endpoint_joins_hold(server1209, post):
    server = server1209
    sess = _held_session(server)
    status, resp = post("transcribe", sess.session_id, dry_run=False)
    assert status == 202, (status, resp)
    assert resp.get("is_new") is False, resp
    assert resp.get("job_id") == "hold-1", resp
    assert resp.get("status") == "transcript_low", resp
    server.run_minutes_job.assert_not_called()


@pytest.mark.parametrize("options", [{"accept_low_transcript": True}, {"memo_only": True},
                                     {"speech_language": "en"}])
def test_resolve_hold_and_start_new_job(server1209, post, options):
    server = server1209
    sess = _held_session(server)
    sess.save_memo_raw("Synthetic saved meeting memo.")
    status, resp = post("transcribe", sess.session_id, dry_run=False, **options)
    for queue in server.job_runner._queues.values():
        queue.join()
    server.run_minutes_job.assert_called_once()
    assert server.run_minutes_job.call_args.kwargs["memo_only"] == options.get("memo_only", False)
    assert status == 202, (status, resp)
    assert resp.get("is_new") is True, resp
    assert resp.get("job_id") != "hold-1", resp
    hold = server.job_store.load("hold-1") or {}
    assert hold.get("stage") == "cancelled", hold
    assert isinstance((hold.get("result") or {}).get("superseded"), dict), hold
    assert server.session_manager.get_session(sess.session_id).review_stage == "idle"


def test_cancel_clears_active_hold(server1209, post):
    server = server1209
    sess = _held_session(server)
    status, out = post("cancel", sess.session_id)
    assert status == 200
    assert out.get("ok") is True, out
    assert out.get("status") == "cancelled", out
    assert out.get("job_id") == "hold-1", out
    assert sess.review_stage == "cancelled"
    assert (server.job_store.load("hold-1") or {}).get("stage") == "cancelled"
    assert ((server.job_store.load("hold-1") or {}).get("result") or {}).get(
        "cancelled", {}).get("from_hold") == "transcript_low"


def test_recovery_status_reports_hold_not_working(server1209):
    server = server1209
    sess = _held_session(server)
    handler = web.MeetingsHandlerMixin()
    handler.command = "GET"
    handler._meet_backend_or_503 = lambda: server
    responses = []
    handler._write_json = lambda status, resp: responses.append((int(status), resp))
    handler._handle_meet_recovery_status({"session_id": [sess.session_id]})
    assert len(responses) == 1
    status, resp = responses[0]
    assert status == 200, (status, resp)
    assert resp.get("phase") == "transcript_low", resp
    assert resp.get("action") == "transcript_check", resp
    assert resp.get("job_id") == "hold-1", resp


def test_older_hold_does_not_reopen_after_a_newer_completed_job(server1209):
    server = server1209
    sess = _held_session(server)
    server.job_store.create("newer", sess.session_id, "minutes", {})
    server.job_store.update("newer", stage="review_pending")
    assert server.job_store.find_active(sess.session_id, "minutes", include_transcript_hold=True) is None
    assert not server.job_store.has_active()
