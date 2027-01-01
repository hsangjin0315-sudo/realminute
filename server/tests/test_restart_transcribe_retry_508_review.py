"""Issue #508 review follow-up: durable exactly-once startup retry.

Covers what the first fix left open (Codex review):
- the original must be marked spent *before* the replacement is exposed to
  workers (a restart in between must not see a retryable lineage twice);
- the replacement must be born unretryable (top-level markers at creation,
  request lineage as the backstop that survives a lost marker write);
- only the current interrupted attempt per session may be retried, so a
  superseded older unclear job is never resurrected with stale settings;
- the actual replacement (real submit, live worker thread) interrupted again
  must not be retried a second time.
"""
import hashlib
import json
import time
from pathlib import Path
from unittest import mock

import pytest

from realminute import recording
from realminute import web
from realminute.job import JobStore
from realminute.job import SingleJobRunner
from reference_consent_fixture import reference_consent_given

DEAD_PID = 2 ** 30


def _quiet_server(recordings_dir, **kwargs):
    """Build a RecordingServer without background daemons under test."""
    with mock.patch.object(recording.RecordingServer, "_audio_check_first_pass"), \
            mock.patch.object(recording.RecordingServer, "_sweep_loop"), \
            mock.patch.object(recording, "pretranscribe_enabled", return_value=False):
        return recording.RecordingServer(
            "127.0.0.1", 0, recordings_dir, bind=False, **kwargs)


def _seed_killed_transcribe(server, job_id, title):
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
                            owner_pid=DEAD_PID, claimed_by=DEAD_PID,
                            attempts=1)
    return sid


def _jobs(recordings):
    out = []
    for path in sorted(Path(recordings, "_jobs").glob("*.json")):
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def test_original_marked_before_replacement_exposed(tmp_path):
    """The spent marker must be durable before submit runs, and the
    replacement must be born with its lineage (not marked afterwards)."""
    recordings = tmp_path / "recordings"
    server = _quiet_server(recordings)
    sid = _seed_killed_transcribe(server, "job_508_order",
                                  "Synthetic ordering probe")
    server.shutdown()

    seen = {}

    def fake_submit(self, session_id, phase, request, fn_factory,
                    on_accept=None, initial=None):
        disk = JobStore(recordings / "_jobs")
        seen["original"] = disk.load("job_508_order")
        seen["initial"] = dict(initial or {})
        seen["request"] = dict(request or {})
        return {"job_id": "auto_508_stub", "session_id": session_id,
                "phase": phase, "stage": "queued"}, True

    with mock.patch.object(SingleJobRunner, "submit", fake_submit):
        restarted = _quiet_server(recordings)
    try:
        assert seen, "startup auto-retry never ran"
        assert seen["original"] is not None
        assert seen["original"].get("auto_restarted") is True
        assert seen["initial"].get("auto_restart_of") == "job_508_order"
        assert seen["initial"].get("auto_restarted") is True
        assert seen["request"].get("auto_restart_of") == "job_508_order"
        assert seen["request"].get("mode") == "live"
    finally:
        restarted.shutdown()


def test_superseded_unclear_job_not_retried(tmp_path):
    """An older unclear job must not be resurrected when a newer interrupted
    request with different settings is the current attempt."""
    recordings = tmp_path / "recordings"
    server = _quiet_server(recordings)
    session = server.session_manager.create_session(title="Synthetic supersede")
    session.status = "completed"
    session.chunk_mode = "single"
    session.duration_seconds = 600
    session.transcribe_status = "transcribing"
    session.review_stage = "idle"
    session._save_metadata()
    sid = session.session_id
    server.job_store.create("job_508_a_old", sid, "minutes",
                            {"kind": "new", "profile": "old-profile",
                             "meeting_date": "2020-01-01"})
    server.job_store.update("job_508_a_old", stage="running",
                            owner_pid=DEAD_PID, claimed_by=DEAD_PID,
                            attempts=1)
    stale = server.job_store.load("job_508_a_old")
    stale["created_at"] = "2000-01-01T00:00:00"
    (recordings / "_jobs" / "job_508_a_old.json").write_text(
        json.dumps(stale, ensure_ascii=False, indent=2), encoding="utf-8")
    server.job_store.create("job_508_z_new", sid, "minutes",
                            {"kind": "new", "profile": "new-profile",
                             "meeting_date": "2030-05-06"})
    server.job_store.update("job_508_z_new", stage="running",
                            owner_pid=DEAD_PID, claimed_by=DEAD_PID,
                            attempts=1)
    server.shutdown()

    calls = []

    def fake_submit(self, session_id, phase, request, fn_factory,
                    on_accept=None, initial=None):
        calls.append({"session_id": session_id, "phase": phase,
                      "request": dict(request or {}),
                      "initial": dict(initial or {})})
        return {"job_id": "auto_508_stub", "session_id": session_id,
                "phase": phase, "stage": "queued"}, True

    with mock.patch.object(SingleJobRunner, "submit", fake_submit):
        restarted = _quiet_server(recordings)
    try:
        assert len(calls) == 1
        assert calls[0]["session_id"] == sid
        assert calls[0]["request"].get("profile") == "new-profile"
        assert calls[0]["request"].get("meeting_date") == "2030-05-06"
        assert calls[0]["initial"].get("auto_restart_of") == "job_508_z_new"
        disk = JobStore(recordings / "_jobs")
        assert disk.load("job_508_z_new").get("auto_restarted") is True
        assert not disk.load("job_508_a_old").get("auto_restarted")
    finally:
        restarted.shutdown()

    # The spent lineage stays spent: a further restart retries nothing,
    # and the superseded job is never picked up either.
    calls2 = []

    def fake_submit2(self, session_id, phase, request, fn_factory,
                     on_accept=None, initial=None):
        calls2.append(dict(request or {}))
        return {"job_id": "auto_508_stub2", "session_id": session_id,
                "phase": phase, "stage": "queued"}, True

    with mock.patch.object(SingleJobRunner, "submit", fake_submit2):
        restarted2 = _quiet_server(recordings)
    try:
        assert calls2 == []
    finally:
        restarted2.shutdown()


def _wait_for_replacement(recordings, orig_id, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for record in _jobs(recordings):
            req = record.get("request")
            if (record.get("phase") == "minutes"
                    and isinstance(req, dict)
                    and req.get("auto_restart_of") == orig_id):
                if record.get("stage") == "running":
                    return record
        time.sleep(0.05)
    raise AssertionError("replacement job never reached running")


def test_actual_replacement_interruption_not_retried_again(tmp_path):
    """Kill the real auto-retried replacement (live worker thread ran it);
    the next startup must not retry that lineage a second time."""
    recordings = tmp_path / "recordings"
    server = _quiet_server(recordings)
    sid = _seed_killed_transcribe(server, "job_508_real",
                                  "Synthetic real replacement")
    server.shutdown()

    with mock.patch.object(recording.RecordingServer, "run_minutes_job",
                           lambda *args, **kwargs: None):
        restarted = _quiet_server(recordings)
        try:
            repl = _wait_for_replacement(recordings, "job_508_real")
            # Born unretryable, even while the worker runs it.
            assert repl.get("auto_restarted") is True
            assert repl.get("auto_restart_of") == "job_508_real"
            repl_id = str(repl.get("job_id"))
            restarted.job_store.update(repl_id, stage="running",
                                       owner_pid=DEAD_PID,
                                       claimed_by=DEAD_PID)
        finally:
            restarted.shutdown()

    calls = []

    def fake_submit(self, session_id, phase, request, fn_factory,
                    on_accept=None, initial=None):
        calls.append(dict(request or {}))
        return {"job_id": "auto_508_stub", "session_id": session_id,
                "phase": phase, "stage": "queued"}, True

    with mock.patch.object(SingleJobRunner, "submit", fake_submit):
        restarted2 = _quiet_server(recordings)
    try:
        assert calls == []
        assert restarted2.session_manager.get_session(sid) is not None
        minutes_jobs = [r for r in _jobs(recordings)
                        if r.get("phase") == "minutes"]
        assert len(minutes_jobs) == 2
    finally:
        restarted2.shutdown()


def test_replacement_lineage_recognized_without_top_level_markers(tmp_path):
    """A replacement file that lost its top-level markers (crash between
    submit and the marker write, or a racing running update) must still be
    recognized by its request lineage and never auto-retried again."""
    recordings = tmp_path / "recordings"
    server = _quiet_server(recordings)
    _seed_killed_transcribe(server, "job_508_lineage",
                            "Synthetic lineage probe")
    server.shutdown()

    with mock.patch.object(recording.RecordingServer, "run_minutes_job",
                           lambda *args, **kwargs: None):
        restarted = _quiet_server(recordings)
        try:
            repl = _wait_for_replacement(recordings, "job_508_lineage")
            repl_id = str(repl.get("job_id"))
            path = restarted.job_store._path(repl_id)
            record = json.loads(path.read_text(encoding="utf-8"))
            record.pop("auto_restarted", None)
            record.pop("auto_restart_of", None)
            assert record["request"].get("auto_restart_of") == "job_508_lineage"
            record["stage"] = "running"
            record["owner_pid"] = DEAD_PID
            record["claimed_by"] = DEAD_PID
            path.write_text(json.dumps(record, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        finally:
            restarted.shutdown()

    calls = []

    def fake_submit(self, session_id, phase, request, fn_factory,
                    on_accept=None, initial=None):
        calls.append(dict(request or {}))
        return {"job_id": "auto_508_stub", "session_id": session_id,
                "phase": phase, "stage": "queued"}, True

    with mock.patch.object(SingleJobRunner, "submit", fake_submit):
        restarted2 = _quiet_server(recordings)
    try:
        assert calls == []
    finally:
        restarted2.shutdown()


def _seed_historical_unclear(server):
    job_id = "job_508_z_historical"
    sid = _seed_killed_transcribe(server, job_id, "Synthetic cancelled supersession")
    session = server.session_manager.get_session(sid)
    session.transcribe_status = "unclear_retry_needed"
    session.audio_path.write_bytes(b"synthetic audio")
    session._save_metadata()
    server.job_store.update(
        job_id, stage="unclear_retry_needed", created_at="2000-01-01T00:00:00",
        request={"dry_run": False,
                 "profile": {"usage": "기록형", "style": "공공", "output": "렌더형"},
                 "meeting_date": "2020-01-01", "reuse_transcript": True})
    return session, job_id


def test_newer_queued_cancellation_prevents_historical_retry(tmp_path):
    """A real queued request and cancellation must survive repeated restarts."""
    recordings = tmp_path / "recordings"
    server = _quiet_server(recordings, authoring_runner=object())
    try:
        session, old_id = _seed_historical_unclear(server)
        sid = session.session_id
        request = {
            "session_id": sid, "dry_run": False,
            "profile": {"usage": "외부제출형", "style": "민간", "output": "렌더형"},
            "meeting_date": "2030-05-06", "reuse_transcript": False,
        }
        handler = web.MeetingsHandlerMixin()
        handler.command = "POST"
        handler._meet_backend_or_503 = lambda: server
        handler._meet_read_json = lambda: dict(request)
        responses = []
        handler._write_json = lambda status, body: responses.append((int(status), body))
        with mock.patch.object(server, "run_minutes_job") as run:
            try:
                # Admission re-enters this lock; the worker cannot claim B
                # before its real queued cancellation has been persisted.
                with server.job_runner._submit_lock:
                    handler._handle_meet_transcribe()
                    assert len(responses) == 1
                    status, response = responses[0]
                    assert status == 202, response
                    assert response["is_new"] is True
                    new_id = response["job_id"]
                    queued = server.job_store.load(new_id)
                    assert queued["stage"] == "queued"
                    assert queued["attempts"] == 0
                    for key in ("profile", "meeting_date", "reuse_transcript"):
                        assert queued["request"][key] == request[key]
                    server.job_store.update(new_id, created_at="2001-01-01T00:00:00")
                    cancelled = server.cancel_minutes_job(sid)
                    assert cancelled["ok"] is True, cancelled
                    assert cancelled["status"] == 200
                    assert cancelled["job_id"] == new_id
                    assert cancelled["stage"] == "cancelled"
                    assert session.review_stage == "cancelled"
                    assert session.transcribe_status == "unclear_retry_needed"
            finally:
                for work_queue in server.job_runner._queues.values():
                    work_queue.join()
            run.assert_not_called()
        assert server.job_store.find_active(sid, "minutes") is None
        preserved = {path: path.read_bytes() for path in (
            server.job_store._path(old_id), server.job_store._path(new_id),
            session.meta_path)}
    finally:
        server.shutdown()

    for _ in range(2):
        with mock.patch.object(SingleJobRunner, "submit") as submit:
            restarted = _quiet_server(recordings, authoring_runner=object())
        try:
            submit.assert_not_called()
            restored = restarted.session_manager.get_session(sid)
            assert restored.review_stage == "cancelled"
            assert restored.transcribe_status == "unclear_retry_needed"
            assert restarted.job_store.load(new_id)["stage"] == "cancelled"
            assert not restarted.job_store.load(old_id).get("auto_restarted")
            assert {record["job_id"] for record in _jobs(recordings)} == {old_id, new_id}
            for path, original in preserved.items():
                assert path.read_bytes() == original
        finally:
            restarted.shutdown()


@pytest.mark.parametrize("newer_stage", [
    "failed", "review_pending", "queued", "running", "authoring",
    "awaiting_answer", "transcribed",
])
def test_newer_noninterrupted_attempt_supersedes_historical_unclear(tmp_path, newer_stage):
    """Eligibility is checked only after selecting the latest minutes attempt."""
    recordings = tmp_path / "recordings"
    server = _quiet_server(recordings, authoring_runner=object())
    try:
        session, old_id = _seed_historical_unclear(server)
        sid = session.session_id
        new_id = "job_508_a_current"
        server.job_store.create(new_id, sid, "minutes", {"kind": "new"})
        server.job_store.update(new_id, stage=newer_stage,
                                created_at="2001-01-01T00:00:00")
        # Historical annotations and filename ordering must not make A current.
        historical_path = server.job_store._path(old_id)
        historical = server.job_store.load(old_id)
        historical["updated_at"] = "2100-01-01T00:00:00"
        historical_path.write_text(json.dumps(historical), encoding="utf-8")
    finally:
        server.shutdown()

    with mock.patch.object(SingleJobRunner, "submit") as submit:
        restarted = _quiet_server(recordings, authoring_runner=object())
    try:
        submit.assert_not_called()
        assert restarted.job_store.load(new_id)["stage"] == newer_stage
        assert not restarted.job_store.load(old_id).get("auto_restarted")
        assert {record["job_id"] for record in _jobs(recordings)} == {old_id, new_id}
    finally:
        restarted.shutdown()


@pytest.mark.parametrize("kind", ["revise", "review_only"])
def test_recovered_author_only_request_never_retries_transcription(tmp_path, kind):
    """Real author-only admission and recovery must preserve both operations."""
    recordings = tmp_path / "recordings"
    server = _quiet_server(recordings, authoring_runner=object())
    try:
        session, old_id = _seed_historical_unclear(server)
        sid = session.session_id
        old_request = {"kind": "new", "profile": "synthetic-old-profile",
                       "meeting_date": "2020-01-01", "reuse_transcript": True}
        server.job_store.update(old_id, request=old_request)
        minutes_dir = session.session_dir / "minutes"
        version_dir = minutes_dir / "v1"
        version_dir.mkdir(parents=True)
        content = b"# Synthetic minutes\n\nDecision: review the sample plan.\n"
        (version_dir / "minutes.md").write_bytes(content)
        source_sha = hashlib.sha256(content).hexdigest()
        (minutes_dir / "index.json").write_text(json.dumps({
            "current_version": 1,
            "versions": [{"version": 1, "name": "minutes.md",
                          "sha256": source_sha, "stage": "review_pending"}],
        }), encoding="utf-8")
        session.minutes_current_version = 1
        session.review_stage = "review_pending"
        session.meeting_purpose = "research"
        session._save_metadata()
        preserved = {path: path.read_bytes() for path in (
            session.meta_path, minutes_dir / "index.json", version_dir / "minutes.md",
            server.job_store._path(old_id))}

        with mock.patch.object(server, "run_revise_job") as revise, \
                mock.patch.object(server, "run_review_only_job") as review, \
                mock.patch.object(server, "run_minutes_job") as transcribe:
            with server.job_runner._submit_lock:
                # Stop the idle author worker with its normal shutdown sentinel
                # before admission. The real submit can persist and queue the
                # request, but no callable can run before the simulated crash.
                server.job_runner._queues["author"].put(SingleJobRunner._SENTINEL)
                server.job_runner._threads["author"].join(timeout=5)
                assert not server.job_runner._threads["author"].is_alive()
                if kind == "revise":
                    new_request = {
                        "kind": kind, "request_text": "Clarify the synthetic decision.",
                        "base_version": 1, "meeting_purpose": "deliberation",
                        "reuse_transcript": True, "mode": "live",
                    }
                    response = server.submit_revise_job(
                        sid, new_request["request_text"], new_request["base_version"],
                        meeting_purpose=new_request["meeting_purpose"])
                else:
                    new_request = {
                        "kind": kind, "base_version": 1, "source_sha": source_sha,
                        "reuse_transcript": True, "mode": "live",
                    }
                    response = server.submit_review_only_job(sid, 1)
                assert response["ok"] is True, response
                assert response["status"] == 202
                assert response["stage"] == "queued"
                new_id = response["job_id"]
                queued = server.job_store.load(new_id)
                assert queued["request"] == new_request
                assert queued["stage"] == "queued"
                assert queued["attempts"] == 0
                assert session.transcribe_status == "unclear_retry_needed"
                assert json.loads(session.meta_path.read_bytes())["transcribe_status"] == "unclear_retry_needed"
                server.job_store.update(
                    new_id, created_at="2001-01-01T00:00:00",
                    owner_pid=DEAD_PID, claimed_by=DEAD_PID)
                assert list(server.job_runner._pending["author"]) == [new_id]
            server.shutdown()
            assert all(not thread.is_alive() for thread in server.job_runner._threads.values())
            revise.assert_not_called()
            review.assert_not_called()
            transcribe.assert_not_called()
        queued = server.job_store.load(new_id)
        assert queued["stage"] == "queued"
        assert queued["attempts"] == 0
        assert queued["owner_pid"] == queued["claimed_by"] == DEAD_PID
    finally:
        if not server.job_runner.closed:
            server.shutdown()

    real_recover = JobStore.recover_incomplete
    recovered_batches = []

    def capture_recovery(store, reason):
        recovered = real_recover(store, reason=reason)
        recovered_batches.append([record["job_id"] for record in recovered])
        return recovered

    recovered_bytes = None
    for startup in range(2):
        with mock.patch.object(JobStore, "recover_incomplete", autospec=True,
                               side_effect=capture_recovery) as recover, \
                mock.patch.object(SingleJobRunner, "submit") as submit, \
                mock.patch.object(recording.RecordingServer, "run_minutes_job") as transcribe, \
                mock.patch.object(recording.RecordingServer, "run_revise_job") as revise, \
                mock.patch.object(recording.RecordingServer, "run_review_only_job") as review:
            restarted = _quiet_server(recordings, authoring_runner=object())
            try:
                recover.assert_called_once_with(restarted.job_store, reason="서버 재시작")
                assert recovered_batches[-1] == ([new_id] if startup == 0 else [])
                submit.assert_not_called()
                transcribe.assert_not_called()
                revise.assert_not_called()
                review.assert_not_called()
                records = _jobs(recordings)
                assert {record["job_id"] for record in records} == {old_id, new_id}
                latest = max(records, key=lambda record: (
                    record["created_at"], record["updated_at"], record["job_id"]))
                assert latest["job_id"] == new_id
                assert restarted.job_store.load(old_id)["request"] == old_request
                assert restarted.job_store.load(new_id)["request"] == new_request
                assert latest["stage"] == "unclear_retry_needed"
                assert latest["attempts"] == 0
                assert [entry["stage"] for entry in latest["stages"]] == [
                    "queued", "unclear_retry_needed"]
                for record in records:
                    assert record["stage"] == "unclear_retry_needed"
                    assert not record.get("auto_restarted")
                    assert not record.get("auto_restart_of")
                    assert not record["request"].get("auto_restart_of")
                restored = restarted.session_manager.get_session(sid)
                assert restored.transcribe_status == "unclear_retry_needed"
                assert restored.review_stage == "review_pending"
                assert restored.minutes_current_version == 1
                assert restored.meeting_purpose == "research"
                for path, original in preserved.items():
                    assert path.read_bytes() == original
                assert {path.relative_to(minutes_dir) for path in minutes_dir.rglob("*")
                        if path.is_file()} == {Path("index.json"), Path("v1/minutes.md")}
                recovered_path = restarted.job_store._path(new_id)
                if recovered_bytes is None:
                    recovered_bytes = recovered_path.read_bytes()
                else:
                    assert recovered_path.read_bytes() == recovered_bytes
            finally:
                restarted.shutdown()


@pytest.mark.parametrize("kind", [None, "new"])
@pytest.mark.parametrize("transcription_free", [False, True])
def test_ordinary_retry_eligibility_uses_operation_not_lane(tmp_path, kind, transcription_free):
    """Legacy and ordinary minutes requests remain retryable in either lane."""
    recordings = tmp_path / "recordings"
    server = _quiet_server(recordings, authoring_runner=object())
    job_id = "job_508_ordinary"
    try:
        sid = _seed_killed_transcribe(server, job_id, "Synthetic ordinary retry")
        request = {"transcription_free": transcription_free, "reuse_transcript": True,
                   "meeting_date": "2030-05-06"}
        if kind is not None:
            request["kind"] = kind
        server.job_store.update(job_id, request=request)
    finally:
        server.shutdown()

    with mock.patch.object(SingleJobRunner, "submit") as submit, \
            mock.patch.object(recording.RecordingServer, "run_minutes_job") as run:
        restarted = _quiet_server(recordings, authoring_runner=object())
        try:
            submit.assert_called_once()
            args, kwargs = submit.call_args
            assert args[:2] == (sid, "minutes")
            assert args[2]["auto_restart_of"] == job_id
            assert args[2]["meeting_date"] == request["meeting_date"]
            assert args[2]["reuse_transcript"] is True
            assert kwargs["initial"] == {"auto_restarted": True, "auto_restart_of": job_id}
            original = restarted.job_store.load(job_id)
            assert original["request"] == request
            assert original["auto_restarted"] is True
            assert original["stage"] == "unclear_retry_needed"
            assert restarted.session_manager.get_session(sid).transcribe_status == "unclear_retry_needed"
            run.assert_not_called()
            args[3]("synthetic_replacement")()
            run.assert_called_once_with(
                job_id="synthetic_replacement", session_id=sid, dry_run=False,
                profile=None, meeting_date="2030-05-06", reuse_transcript=True,
                memo_only=False)
        finally:
            restarted.shutdown()
