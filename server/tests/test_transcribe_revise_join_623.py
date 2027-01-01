#!/usr/bin/env python3
"""Issue 623: a live transcribe request must not silently join a revise/review job.

Ordinary flow: tab A starts a revision (phase "minutes", kind "revise");
tab B clicks retry transcribe ("다시 전사"). The transcribe accept path used
to dedup on (session, phase) only, so the transcribe request was dropped and
the UI adopted the revise job id as its own transcription. The revise/review
endpoints answer 409 on the same join; transcribe must do the same.

Same-kind duplicate transcribe (transcribe while transcribe runs) keeps the
old join behaviour (202, is_new False) so polling retries keep working.
"""
import json
import os
import threading
import urllib.error
import urllib.request
from unittest.mock import patch

import pytest

from realminute import recording, web
from reference_consent_fixture import reference_consent_given  # noqa: F401

os.environ.setdefault("MINUTES_PRETRANSCRIBE", "0")


@pytest.fixture
def server623(tmp_path):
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


def _hold_job(server, sid, request):
    """Submit a job that stays active until the caller sets the release event."""
    entered = threading.Event()
    release = threading.Event()

    def factory(job_id):
        def _run():
            entered.set()
            assert release.wait(30), "worker never released"
        return _run

    record, is_new = server.job_runner.submit(sid, "minutes", dict(request), factory)
    assert is_new, record
    assert entered.wait(30), "worker never picked up the held job"
    return record, release


def _release(server, release):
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


def test_live_transcribe_rejected_while_revise_active(server623):
    server = server623
    session = _completed_session(server, "Synthetic revise blocks transcribe")
    held, release = _hold_job(
        server, session.session_id,
        {"kind": "revise", "mode": "live", "request_text": "revise me"})
    try:
        status, resp = _post_transcribe(server, session.session_id)
        assert status == 409, (status, resp)
        assert resp.get("block") == "job-active", resp
        assert resp.get("job_id") == held["job_id"], resp
    finally:
        _release(server, release)


def test_live_transcribe_rejected_while_review_only_active(server623):
    server = server623
    session = _completed_session(server, "Synthetic review blocks transcribe")
    held, release = _hold_job(
        server, session.session_id,
        {"kind": "review_only", "mode": "live", "base_version": 1})
    try:
        status, resp = _post_transcribe(server, session.session_id)
        assert status == 409, (status, resp)
        assert resp.get("block") == "job-active", resp
        assert resp.get("job_id") == held["job_id"], resp
    finally:
        _release(server, release)


def test_dry_run_rejected_while_revise_active(server623):
    server = server623
    session = _completed_session(server, "Synthetic revise blocks dry run")
    held, release = _hold_job(
        server, session.session_id,
        {"kind": "revise", "mode": "live", "request_text": "revise me"})
    try:
        status, resp = _post_transcribe(server, session.session_id, {"dry_run": True})
        assert status == 409, (status, resp)
        assert resp.get("job_id") == held["job_id"], resp
    finally:
        _release(server, release)


def test_duplicate_live_transcribe_still_joins(server623):
    """Same-kind retry keeps the old join: 202 with is_new False."""
    server = server623
    session = _completed_session(server, "Synthetic duplicate transcribe")
    held, release = _hold_job(
        server, session.session_id, {"mode": "live", "dry_run": False})
    try:
        status, resp = _post_transcribe(server, session.session_id)
        assert status == 202, (status, resp)
        assert resp.get("is_new") is False, resp
        assert resp.get("job_id") == held["job_id"], resp
    finally:
        _release(server, release)
