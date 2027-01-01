#!/usr/bin/env python3
"""Issue 571 follow-up: the accept-time stage reset must be serialized with
admission, so a fresh terminal outcome for the new job is never reset to idle.

The first fix reset the stage after submit() returned. submit() already makes
the job runnable and cancellable, so a fast worker (or a concurrent cancel)
could publish failed/cancelled for the NEW job before the caller's reset ran,
and the reset then persisted idle over that fresh outcome. The reset now runs
as an on_accept hook inside submit's critical section, before the new record
is visible. These tests pin that ordering by publishing the new job's terminal
outcome synchronously between admission and the end of the accept call: with
the old post-submit reset they fail (stage comes back idle), with the hook
they pass.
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
def server571race(tmp_path):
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


def _cancelled_session(server, title):
    session = _completed_session(server, title)
    sid = session.session_id
    server.job_store.create("race_first_571", sid, "minutes", {"kind": "new"})
    out = server.cancel_minutes_job(sid)
    assert out.get("ok"), out
    assert server.session_manager.get_session(sid).review_stage == "cancelled"
    return sid


def _hold_worker(server):
    release = threading.Event()

    def stub_run(job_id, session_id, *args, **kwargs):
        assert release.wait(30), "worker never released"

    return patch.object(server, "run_minutes_job", side_effect=stub_run), release


def _join(server):
    for queue in server.job_runner._queues.values():
        queue.join()


def _park_runner(server):
    """Hold the submit/dequeue lock while the accept call runs, so the lane
    worker cannot claim the new job mid-test and clobber the synthetic fresh
    outcome with its queued->running transition. submit() re-enters the same
    RLock, so admission still works."""
    return server.job_runner._submit_lock


def _post_meet_transcribe(server, sid, **extra):
    handler = web.MeetingsHandlerMixin()
    handler.command = "POST"
    handler._meet_backend_or_503 = lambda: server
    handler._meet_read_json = lambda: {"session_id": sid, "dry_run": False, **extra}
    responses = []
    handler._write_json = lambda status, resp: responses.append((int(status), resp))
    handler._handle_meet_transcribe()
    assert len(responses) == 1
    return responses[0]


def _fail_new_job_between_admission_and_accept(server):
    """Wrap submit so the new job reaches its terminal failure before the
    accept call finishes — the ordering a fast worker can produce."""
    real_submit = server.job_runner.submit

    def wrapped(session_id, phase, request, fn_factory, *args, **kwargs):
        record, is_new = real_submit(session_id, phase, request, fn_factory,
                                     *args, **kwargs)
        if is_new and phase == "minutes":
            server.job_store.update(record["job_id"], stage="failed",
                                    error="Synthetic fast failure")
            session = server.session_manager.get_session_for_write(session_id)
            session.review_stage = "failed"
            session._save_metadata()
        return record, is_new

    return patch.object(server.job_runner, "submit", side_effect=wrapped)


def test_meet_accept_keeps_fresh_failure_of_new_job(server571race):
    server = server571race
    sid = _cancelled_session(server, "Synthetic race failure")
    held, release = _hold_worker(server)
    lock = _park_runner(server)
    lock.acquire()
    try:
        with held, _fail_new_job_between_admission_and_accept(server):
            status, resp = _post_meet_transcribe(server, sid)
            assert status == 202, (status, resp)
            assert resp.get("is_new") is True, resp
            assert server.job_store.find_active(sid, "minutes") is None
            assert server.session_manager.get_session(sid).review_stage == "failed"
    finally:
        lock.release()
        release.set()
        _join(server)


def test_meet_accept_keeps_fresh_cancel_of_new_job(server571race):
    server = server571race
    sid = _cancelled_session(server, "Synthetic race cancel")
    held, release = _hold_worker(server)
    lock = _park_runner(server)
    real_submit = server.job_runner.submit

    def cancel_between_admission_and_accept(session_id, phase, request,
                                            fn_factory, *args, **kwargs):
        record, is_new = real_submit(session_id, phase, request, fn_factory,
                                     *args, **kwargs)
        if is_new and phase == "minutes":
            out = server.cancel_minutes_job(session_id)
            assert out.get("ok"), out
        return record, is_new

    lock.acquire()
    try:
        with held, patch.object(server.job_runner, "submit",
                                side_effect=cancel_between_admission_and_accept):
            status, resp = _post_meet_transcribe(server, sid)
            assert status == 202, (status, resp)
            assert resp.get("is_new") is True, resp
            assert server.job_store.find_active(sid, "minutes") is None
            assert server.session_manager.get_session(sid).review_stage == "cancelled"
    finally:
        lock.release()
        release.set()
        _join(server)


def test_meet_accept_keeps_the_fresh_failure_of_new_job(server571race):
    server = server571race
    sid = _cancelled_session(server, "Synthetic race recording")
    held, release = _hold_worker(server)
    lock = _park_runner(server)
    lock.acquire()
    try:
        with held, _fail_new_job_between_admission_and_accept(server):
            status, resp = _post_meet_transcribe(server, sid)
            assert status == 202, (status, resp)
            assert resp.get("is_new") is True, resp
            assert server.job_store.find_active(sid, "minutes") is None
            assert server.session_manager.get_session(sid).review_stage == "failed"
    finally:
        lock.release()
        release.set()
        _join(server)


@pytest.mark.parametrize("previous_stage", ["cancelled", "failed"])
def test_live_worker_keeps_cancel_after_entry_check(
        server571race, previous_stage):
    """Cancel after the worker reads False, before it resets the retry stage.

    Returning the saved False after a real cancellation deterministically
    models a worker paused immediately after its cancellation read. The real
    worker must recheck under the cancellation lock before resetting the stage;
    otherwise the ordinary transcription exception path leaves it at idle.
    """
    server = server571race
    session = _completed_session(server, "Synthetic worker cancellation")
    sid = session.session_id
    session.review_stage = previous_stage
    session._save_metadata()
    real_cancelled = server._minutes_job_cancelled
    checks = []
    cancellations = []

    def cancel_after_entry_read(job_id):
        cancelled = real_cancelled(job_id)
        checks.append(cancelled)
        if len(checks) == 2:
            assert cancelled is False
            assert session.review_stage == "idle"
            response = server.cancel_minutes_job(sid)
            cancellations.append(response)
            assert response["ok"] is True, response
            assert response["status"] == 200, response
            assert response["job_id"] == job_id, response
            assert response["stage"] == "cancelled", response
            assert json.loads(session.meta_path.read_text(encoding="utf-8"))[
                "review_stage"] == "cancelled"
        return cancelled

    def cancelled_transcription(*args, should_cancel, **kwargs):
        # Before the fix, the worker reaches this path after erasing the fresh
        # cancellation; the exception handler sees cancellation and just returns.
        assert should_cancel()
        raise RuntimeError("Synthetic cancelled transcription")

    with patch.object(server, "authoring_runner", object()), \
            patch.object(server, "_minutes_job_cancelled",
                         side_effect=cancel_after_entry_read), \
            patch.object(server, "check_session_audio", return_value=False), \
            patch.object(server, "_verified_transcript_available", return_value=False), \
            patch.object(server, "_watch_transcribe_progress"), \
            patch.object(recording, "transcribe_command",
                         return_value=["synthetic-transcribe"]), \
            patch.object(recording, "transcribe_timeout_for", return_value=1), \
            patch.object(recording, "_run_cancellable",
                         side_effect=cancelled_transcription) as transcribe:
        try:
            status, response = _post_meet_transcribe(server, sid)
        finally:
            _join(server)

    assert status == 202, (status, response)
    assert response["is_new"] is True, response
    assert len(cancellations) == 1
    job = server.job_store.load(response["job_id"])
    assert job["stage"] == "cancelled"
    assert job["error"] == "사용자 취소"
    assert server.job_store.find_active(sid, "minutes") is None
    assert session.review_stage == "cancelled"
    assert json.loads(session.meta_path.read_text(encoding="utf-8"))[
        "review_stage"] == "cancelled"
    reloaded = recording.SessionManager(base_dir=server.recordings_dir).get_session(sid)
    assert reloaded.review_stage == "cancelled"
    transcribe.assert_not_called()
    lock = recording.SessionLock(session.session_dir / "job.lock")
    try:
        assert lock.acquire(), "cancelled worker did not release its session lock"
    finally:
        lock.release()


def test_minutes_admission_notifies_viewers_once(server571race):
    server = server571race
    sid = _completed_session(server, "Example queued meeting").session_id
    held, release = _hold_worker(server)
    try:
        with held, patch.object(web.live.HUB, "broadcast") as broadcast:
            status, first = _post_meet_transcribe(server, sid)
            assert status == 202
            status, second = _post_meet_transcribe(server, sid)
            assert status == 202
            assert second["job_id"] == first["job_id"]
            notices = [c.args[0] for c in broadcast.call_args_list if c.args[0]["t"] == "minutes.accepted"]
            assert notices == [{"t": "minutes.accepted", "session_id": sid}]
    finally:
        release.set()
        _join(server)
