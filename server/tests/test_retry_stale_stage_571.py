#!/usr/bin/env python3
"""Issue 571: retrying minutes work after cancel/failure must not leave the
meeting row showing the stale terminal state while the new job runs.

Ordinary flow (web app): record -> transcribe requested -> cancel (or the job
fails) -> press retry ("다시 작성") -> new job queued/running, but the meeting
list row / detail still said cancelled/failed. The accept path and the worker
entry only moved review_stage back to idle from transcript_low, leaving
cancelled/failed in place until the new job finished.
"""
import json
import os
import threading
from unittest.mock import patch

import pytest

from realminute import recording, web
from reference_consent_fixture import reference_consent_given

os.environ.setdefault("MINUTES_PRETRANSCRIBE", "0")


@pytest.fixture
def server571(tmp_path):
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


def _post_transcribe(server, sid, body=None):
    handler = web.MeetingsHandlerMixin()
    handler.command = "POST"
    handler._meet_backend_or_503 = lambda: server
    handler._meet_read_json = lambda: {"session_id": sid, "dry_run": False, **(body or {})}
    responses = []
    handler._write_json = lambda status, resp: responses.append((int(status), resp))
    handler._handle_meet_transcribe()
    assert len(responses) == 1
    return responses[0]


def _terminal_session(server, kind):
    session = _completed_session(server, "Synthetic retry %s" % kind)
    sid = session.session_id
    server.job_store.create("first_571_%s" % kind, sid, "minutes", {"kind": "new"})
    if kind == "cancelled":
        out = server.cancel_minutes_job(sid)
        assert out.get("ok"), out
    else:
        server.job_store.update("first_571_%s" % kind, stage="failed",
                                error="Synthetic failure")
        session.review_stage = "failed"
        session._save_metadata()
    assert server.session_manager.get_session(sid).review_stage == kind
    return sid


@pytest.mark.parametrize("kind", ["cancelled", "failed"])
def test_retry_accept_clears_terminal_stage_while_new_job_queued(server571, kind):
    server = server571
    sid = _terminal_session(server, kind)

    # Hold the worker so the retry stays queued while the accept is checked.
    entered = threading.Event()
    release = threading.Event()

    def stub_run(job_id, session_id, *args, **kwargs):
        entered.set()
        assert release.wait(30), "worker never released"

    try:
        with patch.object(server, "run_minutes_job", side_effect=stub_run):
            status, resp = _post_transcribe(server, sid)
            assert status == 202, (status, resp)
            assert resp.get("is_new") is True, resp
            assert entered.wait(30), "worker never picked up the retry"
            sess = server.session_manager.get_session(sid)
            active = server.job_store.find_active(sid, "minutes")
            assert active is not None, "retry job must be active"
            assert sess.review_stage == "idle", sess.review_stage
            assert json.loads(sess.meta_path.read_text(encoding="utf-8"))[
                "review_stage"] == "idle"
    finally:
        release.set()
        for queue in server.job_runner._queues.values():
            queue.join()


def test_worker_entry_clears_cancelled_and_failed(server571):
    server = server571
    for kind in ("cancelled", "failed"):
        session = _completed_session(server, "Synthetic worker %s" % kind)
        sid = session.session_id
        audio = session.audio_path.stat()
        session.audio_check = {"silent": True, "size": audio.st_size,
                               "mtime": audio.st_mtime}
        session.review_stage = kind
        session._save_metadata()
        server.job_store.create("worker_571_%s" % kind, sid, "minutes", {})
        # Silent audio fails fast after the reset point; the run is synchronous.
        server.run_minutes_job("worker_571_%s" % kind, sid, False, None, None)
        assert server.session_manager.get_session(sid).review_stage == "idle"


def test_dry_run_accept_leaves_terminal_stage_alone(server571):
    server = server571
    sid = _terminal_session(server, "cancelled")
    handler = web.MeetingsHandlerMixin()
    handler.command = "POST"
    handler._meet_backend_or_503 = lambda: server
    handler._meet_read_json = lambda: {"session_id": sid, "dry_run": True}
    responses = []
    handler._write_json = lambda status, resp: responses.append((int(status), resp))
    entered = threading.Event()
    release = threading.Event()

    def stub_run(job_id, session_id, *args, **kwargs):
        entered.set()
        assert release.wait(30), "worker never released"

    try:
        with patch.object(server, "run_minutes_job", side_effect=stub_run):
            handler._handle_meet_transcribe()
            assert len(responses) == 1
            assert entered.wait(30), "worker never picked up the dry run"
            assert server.session_manager.get_session(sid).review_stage == "cancelled"
    finally:
        release.set()
        for queue in server.job_runner._queues.values():
            queue.join()


def test_resubmit_while_running_leaves_stage_alone(server571):
    server = server571
    session = _completed_session(server, "Synthetic resubmit running")
    sid = session.session_id
    server.job_store.create("running_571", sid, "minutes", {"kind": "new"})
    session.review_stage = "authoring"
    session._save_metadata()
    status, resp = _post_transcribe(server, sid)
    assert status == 202, (status, resp)
    assert resp.get("is_new") is False, resp
    assert resp.get("job_id") == "running_571", resp
    assert server.session_manager.get_session(sid).review_stage == "authoring"
