#!/usr/bin/env python3
"""Minutes work must not start while the meeting's wiki publish runs.

A running wiki publish leaves a phase="ingest" job record (stage running)
while uploading. Admitting a transcribe or revise job on the same meeting in
that window runs two pipeline jobs against one meeting. The reverse guard
(publish refuses while minutes are active) and the delete guard (both phases)
already treat the lanes as mutually exclusive, so transcribe and revise must
answer 409 job-active while ingest is active, and admit again once it ends.
"""
import threading
from unittest.mock import patch

import pytest

from realminute import recording, web
from reference_consent_fixture import reference_consent_given

import os

os.environ.setdefault("MINUTES_PRETRANSCRIBE", "0")


@pytest.fixture
def server1589(tmp_path):
    with patch.object(recording.RecordingServer, "_audio_check_first_pass"), \
            patch.object(recording.RecordingServer, "_sweep_loop"), \
            patch.object(recording, "pretranscribe_enabled", return_value=False):
        server = recording.RecordingServer("127.0.0.1", 0, tmp_path, bind=False)
    try:
        yield server
    finally:
        server.shutdown()


def _completed_session(server, title):
    session = server.session_manager.create_session(title=title)
    session.stop(duration_seconds=120)
    session.audio_path.write_bytes(b"synthetic audio")
    session._save_metadata()
    return session


def _hold_ingest(server, sid):
    """Leave a running phase="ingest" record, as a wiki publish does uploading."""
    entered = threading.Event()
    release = threading.Event()

    def factory(job_id):
        def _run():
            entered.set()
            assert release.wait(30), "worker never released"
        return _run

    record, is_new = server.job_runner.submit(
        sid, "ingest", {"kind": "record", "mode": "live"}, factory)
    assert is_new, record
    assert entered.wait(30), "publish worker never picked up the held job"
    assert server.job_store.find_active(sid, "ingest")["stage"] == "running"
    return record, release


def _finish_held(server, release):
    try:
        release.set()
    finally:
        for queue in server.job_runner._queues.values():
            queue.join()


def _post_transcribe(server, sid, body=None):
    handler = web.MeetingsHandlerMixin()
    handler.command = "POST"
    handler._meet_backend_or_503 = lambda: server
    payload = {"session_id": sid, "dry_run": False}
    if body:
        payload.update(body)
    handler._meet_read_json = lambda: payload
    responses = []
    handler._write_json = lambda status, resp: responses.append((int(status), resp))
    handler._handle_meet_transcribe()
    assert len(responses) == 1
    return responses[0]


def _post_revise(server, sid):
    handler = web.MeetingsHandlerMixin()
    handler.command = "POST"
    handler._meet_backend_or_503 = lambda: server
    handler._meet_read_json = lambda: {"session_id": sid, "request_text": "please shorten"}
    responses = []
    handler._write_json = lambda status, resp: responses.append((int(status), resp))
    handler._handle_meet_revise()
    assert len(responses) == 1
    return responses[0]


def test_live_transcribe_rejected_while_ingest_running(server1589):
    server = server1589
    session = _completed_session(server, "Synthetic ingest blocks transcribe")
    held, release = _hold_ingest(server, session.session_id)
    try:
        status, resp = _post_transcribe(server, session.session_id)
        assert status == 409, (status, resp)
        assert resp.get("block") == "job-active", resp
        assert resp.get("job_id") == held["job_id"], resp
        assert server.job_store.find_active(session.session_id, "minutes") is None
    finally:
        _finish_held(server, release)


def test_dry_run_transcribe_rejected_while_ingest_running(server1589):
    server = server1589
    session = _completed_session(server, "Synthetic ingest blocks dry run")
    held, release = _hold_ingest(server, session.session_id)
    try:
        status, resp = _post_transcribe(server, session.session_id, {"dry_run": True})
        assert status == 409, (status, resp)
        assert resp.get("block") == "job-active", resp
        assert resp.get("job_id") == held["job_id"], resp
    finally:
        _finish_held(server, release)


def test_revise_rejected_while_ingest_running(server1589):
    server = server1589
    session = _completed_session(server, "Synthetic ingest blocks revise")
    held, release = _hold_ingest(server, session.session_id)
    try:
        status, resp = _post_revise(server, session.session_id)
        assert status == 409, (status, resp)
        assert resp.get("block") == "job-active", resp
        assert resp.get("job_id") == held["job_id"], resp
        assert server.job_store.find_active(session.session_id, "minutes") is None
    finally:
        _finish_held(server, release)


def test_minutes_admitted_again_once_ingest_ends(server1589):
    server = server1589
    session = _completed_session(server, "Synthetic minutes resume after ingest")
    held, release = _hold_ingest(server, session.session_id)
    try:
        status, _ = _post_transcribe(server, session.session_id)
        assert status == 409, status
    finally:
        _finish_held(server, release)
    server.job_store.update(held["job_id"], stage="failed", error="synthetic publish end")
    assert server.job_store.find_active(session.session_id, "ingest") is None
    status, resp = _post_transcribe(server, session.session_id)
    assert status == 202, (status, resp)
    assert resp.get("is_new") is True, resp
    res = server.submit_revise_job(session.session_id, "please shorten", None)
    assert res.get("status") == 409, res
    assert res.get("block") == "job-active", res
