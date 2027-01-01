"""Issue #508: a restart-killed transcribe job must not strand the meeting.

A minutes job killed mid-transcribe leaves the session with
``transcribe_status == "unclear_retry_needed"``. The meeting list must show
that meeting as needing attention (failed bucket, never in-progress), the
recovery status must offer the user a retry path instead of ops-only, and
the server must automatically re-run the killed transcribe work exactly
once on startup.
"""
import json
from unittest import mock

import pytest

from realminute import recording, web
from realminute.job import SingleJobRunner


def _quiet_server(recordings_dir, **kwargs):
    """Build a RecordingServer without background daemons under test."""
    with mock.patch.object(recording.RecordingServer, "_audio_check_first_pass"), \
            mock.patch.object(recording.RecordingServer, "_sweep_loop"), \
            mock.patch.object(recording, "pretranscribe_enabled", return_value=False):
        return recording.RecordingServer(
            "127.0.0.1", 0, recordings_dir, bind=False, **kwargs)


def _seed_killed_transcribe(server, job_id="job_508_transcribe", attempts=1,
                            title="Synthetic restart transcribe"):
    """Persist a session + minutes job as if the server died mid-transcribe."""
    session = server.session_manager.create_session(title=title)
    session.status = "completed"
    session.chunk_mode = "single"
    session.duration_seconds = 600
    session.transcribe_status = "transcribing"
    session.review_stage = "idle"
    session._save_metadata()
    sid = session.session_id
    server.job_store.create(job_id, sid, "minutes", {"kind": "new"})
    server.job_store.update(job_id, stage="running",
                            owner_pid=2 ** 30, claimed_by=2 ** 30,
                            attempts=attempts)
    return sid


def _restart_over_same_dir(recordings_dir, calls):
    """Fresh server over the same dirs; background submit is captured, never run."""
    def fake_submit(self, session_id, phase, request, fn_factory, on_accept=None,
                    initial=None):
        calls.append({"session_id": session_id, "phase": phase,
                      "request": dict(request or {}),
                      "initial": dict(initial or {})})
        record = {"job_id": "auto_508_stub", "session_id": session_id,
                  "phase": phase, "stage": "queued"}
        return record, True

    with mock.patch.object(SingleJobRunner, "submit", fake_submit):
        return _quiet_server(recordings_dir)


def _get(server, sid, path, **query):
    handler = web.MeetingsHandlerMixin()
    handler.command = "GET"
    handler._meet_backend_or_503 = lambda: server
    responses = []
    handler._write_json = lambda status, body: responses.append((int(status), body))
    params = {"session_id": [sid], **{key: [str(value)] for key, value in query.items()}}
    with mock.patch.object(web, "_ensure_host"):
        assert handler._route_meetings_get(path, params, None)
    assert len(responses) == 1
    return responses[0]


@pytest.fixture
def restarted_508(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_killed_transcribe(server)
    server.shutdown()
    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        yield restarted, sid, calls
    finally:
        restarted.shutdown()


def test_transcribe_unclear_session_lists_as_failed(restarted_508):
    """The list must show the interrupted meeting as needing attention."""
    restarted, sid, _ = restarted_508
    session = restarted.session_manager.get_session(sid)
    assert session.transcribe_status == "unclear_retry_needed"
    assert session.to_dict()["status_bucket"] == "failed"

    status, detail = _get(restarted, sid, "/api/meetings/session", id=sid)
    assert status == 200
    assert detail["session"]["status_bucket"] == "failed"

    status, active = _get(restarted, sid, "/api/meetings/sessions", status="active")
    assert status == 200
    assert [r["session_id"] for r in active["sessions"]] == []

    status, failed = _get(restarted, sid, "/api/meetings/sessions", status="failed")
    assert status == 200
    rows = [r for r in failed["sessions"] if r["session_id"] == sid]
    assert len(rows) == 1
    assert rows[0]["status_bucket"] == "failed"


def test_transcribe_unclear_with_minutes_still_needs_attention(tmp_path):
    """A preserved version must not mask the interrupted transcribe behind done."""
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_killed_transcribe(server, job_id="job_508_v1", attempts=5,
                                  title="Synthetic restart with version")
    session = server.session_manager.get_session(sid)
    session.minutes_current_version = 1
    session._save_metadata()
    server.shutdown()
    # Attempts are spent: no automatic re-run may fire, the unclear state stays.
    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        session = restarted.session_manager.get_session(sid)
        assert session.transcribe_status == "unclear_retry_needed"
        assert session.to_dict()["status_bucket"] == "failed"
    finally:
        restarted.shutdown()


def test_transcribe_unclear_recovery_is_user_retryable(restarted_508):
    """Recovery must offer the user a retry path, never ops-only."""
    restarted, sid, _ = restarted_508
    with mock.patch.object(restarted, "_verified_transcript_available",
                           return_value=False), \
            mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                              return_value=None):
        status, data = _get(restarted, sid, "/api/meetings/recovery/status",
                            version="current")
    assert status == 200
    assert data["phase"] == "transcribe_unclear"
    assert data["recoverability"] == "user"
    assert data["action"] == "transcribe"
    assert data["action"] != "ops"
    assert "다시" in (data["action_detail"] or "")


def test_transcribe_unclear_with_transcript_offers_rewrite_reuse(restarted_508):
    """With a verified transcript the interrupted job follows the #220 retry rule."""
    from realminute.recording import AUTHORING_RETRY_HINT
    restarted, sid, _ = restarted_508
    with mock.patch.object(restarted, "_verified_transcript_available",
                           return_value=True), \
            mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                              return_value=None):
        status, data = _get(restarted, sid, "/api/meetings/recovery/status",
                            version="current")
    assert status == 200
    assert data["phase"] == "transcribe_unclear"
    assert (data["recoverability"], data["action"]) == ("user", "retry_rewrite")
    assert AUTHORING_RETRY_HINT in (data["action_detail"] or "")
    assert "운영자" not in (data["action_detail"] or "")
    assert data["job_id"] == "job_508_transcribe"


def test_startup_auto_retries_killed_transcribe_exactly_once(tmp_path):
    """The restart re-queues the killed transcribe work; the retry is not repeated."""
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_killed_transcribe(server)
    server.shutdown()

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert len(calls) == 1
        assert calls[0]["session_id"] == sid
        assert calls[0]["phase"] == "minutes"
        old = restarted.job_store.load("job_508_transcribe")
        assert old["stage"] == "unclear_retry_needed"
        assert old.get("auto_restarted") is True
    finally:
        restarted.shutdown()

    # A second restart must not re-queue the same lineage again.
    calls2 = []
    restarted2 = _restart_over_same_dir(tmp_path / "recordings", calls2)
    try:
        assert calls2 == []
        old = restarted2.job_store.load("job_508_transcribe")
        assert old["stage"] == "unclear_retry_needed"
    finally:
        restarted2.shutdown()


def test_startup_does_not_auto_retry_authoring_killed_job(tmp_path):
    """An authoring-phase interruption keeps the existing no-auto-run behavior."""
    server = _quiet_server(tmp_path / "recordings")
    session = server.session_manager.create_session(title="Synthetic authoring cut")
    session.status = "completed"
    session.transcribe_status = "completed"
    session.review_stage = "authoring"
    session._save_metadata()
    sid = session.session_id
    server.job_store.create("job_508_authoring", sid, "minutes", {"kind": "new"})
    server.job_store.update("job_508_authoring", stage="authoring",
                            owner_pid=0, claimed_by=0, attempts=1)
    server.shutdown()

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        record = restarted.job_store.load("job_508_authoring")
        assert record["stage"] == "unclear_retry_needed"
    finally:
        restarted.shutdown()


@pytest.mark.parametrize("shown", [None, {"choice": "spark", "sends_to": ["codex", "gemini", "opencode"]}])
def test_startup_retry_carries_only_the_press_of_the_interrupted_job(tmp_path, shown):
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_killed_transcribe(server)
    if shown:
        server.job_store.update("job_508_transcribe", request={"kind": "new", "press": shown})
    server.shutdown()
    runs = []

    def submit(self, session_id, phase, request, fn_factory, on_accept=None, initial=None):
        fn_factory("auto_508_stub")()
        runs.append(request)
        return {"job_id": "auto_508_stub", "session_id": session_id, "phase": phase, "stage": "queued"}, True

    with mock.patch.object(SingleJobRunner, "submit", submit), \
            mock.patch.object(recording.RecordingServer, "run_minutes_job") as run:
        restarted = _quiet_server(tmp_path / "recordings")
    try:
        assert run.call_args.kwargs["session_id"] == sid
        assert (runs[0].get("press"), run.call_args.kwargs.get("press")) == (shown, shown)
    finally:
        restarted.shutdown()
