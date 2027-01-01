"""Synthetic issue374 regressions through real adapters and local GET handlers."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from realminute import recording, web
from realminute.job import collect_minutes_outputs
from reference_consent_fixture import reference_consent_given
from test_recording import FakeAuthoringRunner, VALID_MINUTES_A, VALID_MINUTES_B


@pytest.fixture
def seeded_minutes(tmp_path):
    runner = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
    with patch.object(recording.RecordingServer, "_audio_check_first_pass"), \
            patch.object(recording.RecordingServer, "_sweep_loop"), \
            patch.object(recording, "pretranscribe_enabled", return_value=False):
        server = recording.RecordingServer(
            "127.0.0.1", 0, tmp_path, authoring_runner=runner, bind=False)
    # Keep canonical path resolution local; neither authoring nor GETs start a host.
    with patch.object(recording, "canonical_layer_root",
                      side_effect=lambda layer, **kw: tmp_path / "canonical" / layer):
        try:
            session = server.session_manager.create_session(title="Synthetic current minutes")
            session.stop(duration_seconds=60)
            session.audio_path.write_bytes(b"synthetic audio")
            session.bundle_path.write_text("# Synthetic transcript\n", encoding="utf-8")
            for version in (1, 2):
                result = recording.trigger_meeting_pipeline_integration(
                    session, dry_run=False, authoring_runner=runner)
                assert result["minutes_version"] == version
                assert result["review_stage"] == "review_pending"
            session.save_memo_raw("Synthetic budget decision")
            audio = session.audio_path.stat()
            session.audio_check = {"silent": True, "size": audio.st_size, "mtime": audio.st_mtime}
            session._save_metadata()
            minutes = session.session_dir / "minutes"
            before = {p: p.read_bytes() for p in minutes.rglob("*")
                      if p.is_file() and p.name != "pending_questions.json"}
            yield server, session.session_id, before
        finally:
            server.shutdown()


def _get(server, sid, path, **query):
    handler = web.MeetingsHandlerMixin()
    handler.command = "GET"
    handler._meet_backend_or_503 = lambda: server
    responses = []
    handler._write_json = lambda status, body: responses.append((int(status), body))
    params = {"session_id": [sid], **{key: [str(value)] for key, value in query.items()}}
    with patch.object(web, "_ensure_host"):
        assert handler._route_meetings_get(path, params, None)
    assert len(responses) == 1
    return responses[0]


def _reload_current(server, sid, version):
    server.session_manager = recording.SessionManager(base_dir=server.recordings_dir)
    session = server.session_manager.get_session(sid)
    assert session.minutes_current_version == version
    assert json.loads(session.meta_path.read_bytes())["minutes_current_version"] == version
    status, versions = _get(server, sid, "/api/meetings/minutes/versions")
    assert status == 200
    assert versions["index"]["current_version"] == version
    assert [r["version"] for r in versions["index"]["versions"]] == list(range(1, version + 1))
    for selected in ("current", str(version), "1"):
        status, document = _get(server, sid, "/api/meetings/minutes", version=selected)
        assert status == 200
        expected = 1 if selected == "1" else version
        assert document["version"] == expected
        assert document["minutes"].encode("utf-8") == (
            session.session_dir / "minutes" / f"v{expected}" / "minutes.md").read_bytes()
    return session


def _run_initial(server, sid, job_id):
    server.job_store.create(job_id, sid, "minutes", {})
    server.run_minutes_job(job_id, sid, False, None, None, memo_only=True)


def _assert_session_classification(server, sid, stage, bucket, version):
    session = server.session_manager.get_session(sid)
    assert session.review_stage == stage
    assert session.to_dict()["status_bucket"] == bucket
    status, data = _get(server, sid, "/api/meetings/session")
    assert status == 200
    assert data["session"]["review_stage"] == stage
    assert data["session"]["status_bucket"] == bucket
    assert data["session"]["minutes_current_version"] == version
    for selected in ("active", "awaiting", "done", "failed"):
        status, data = _get(server, sid, "/api/meetings/sessions", status=selected)
        assert status == 200
        assert data["total"] == (1 if selected == bucket else 0)
        assert len(data["sessions"]) == data["total"]
        if selected == bucket:
            row = data["sessions"][0]
            assert row["session_id"] == sid
            assert row["review_stage"] == stage
            assert row["status_bucket"] == bucket
            assert row["minutes_current_version"] == version


def _unwritten_result(case, session_dir):
    result = {"ok": True, "output_files": [], "questions": [],
              "report_text": "Synthetic attempt report", "opencode_session": "fake-sess-1"}
    if case == "questions":
        result["questions"] = [{"id": "q1", "question": "Which synthetic date?"}]
    elif case == "stale_files":
        result["output_files"] = collect_minutes_outputs(session_dir)
    elif case == "missing_file":
        result["output_files"] = [{"version": 3, "name": "minutes.md", "sha256": "0" * 64}]
    elif case == "failure":
        result.update(ok=False, error="Synthetic authoring failure")
    elif case == "cancel":
        result.update(ok=False, aborted=True, error="Synthetic cancellation")
    elif case == "skip":
        result.update(ok=False, skipped=True)
    return result


@pytest.mark.parametrize("entry", ["initial", "resume", "revision"])
@pytest.mark.parametrize("case", ["questions", "no_file", "stale_files", "missing_file",
                                  "failure", "cancel", "skip"])
def test_nonreplacement_preserves_current_and_retry_registers_output(seeded_minutes, entry, case):
    server, sid, before = seeded_minutes
    session = server.session_manager.get_session(sid)
    job_id = "preserve_" + entry + "_" + case
    if entry == "revision":
        # Exercise revision authoring itself, rather than the silent-legacy preflight.
        session.audio_check["silent"] = False
        session._save_metadata()
    if entry == "resume":
        server.authoring_runner = FakeAuthoringRunner(ask_first=True)
        _run_initial(server, sid, job_id)
        waiting = server.job_store.load(job_id)
        assert waiting["stage"] == "awaiting_answer"
        assert waiting["result"]["authoring_base_version"] == 2
        session = _reload_current(server, sid, 2)

    def unwritten(*args, **kwargs):
        return _unwritten_result(case, session.session_dir)

    server.authoring_runner = SimpleNamespace(run=unwritten, resume=unwritten, revise=unwritten)
    if entry == "initial":
        _run_initial(server, sid, job_id)
    elif entry == "resume":
        server.resume_minutes_job(job_id, [{"id": "q1", "answer": "Synthetic answer"}])
    else:
        server.job_store.create(job_id, sid, "minutes", {})
        server.run_revise_job(job_id, sid, "Revise the synthetic decision", None)

    record = server.job_store.load(job_id)
    expected_stage = ("cancelled" if case == "cancel" else "author_skipped" if case == "skip"
                      else "awaiting_answer" if case == "questions" and entry != "resume" else "failed")
    assert record["stage"] == expected_stage
    result = record.get("result") or {}
    assert result.get("minutes_version") is None
    assert result.get("minutes_versions", []) == []
    assert result.get("minutes_files", []) == []
    session = _reload_current(server, sid, 2)
    expected_bucket = {
        "questions": "failed" if entry == "resume" else "awaiting",
        "no_file": "failed",
        "stale_files": "failed",
        "missing_file": "failed",
        "failure": "failed",
        "cancel": "done",
        "skip": "failed",
    }[case]
    _assert_session_classification(server, sid, expected_stage, expected_bucket, 2)
    assert session.memo_only_rebuilt_version is None
    assert json.loads(session.meta_path.read_bytes())["memo_only_rebuilt_version"] is None
    assert recording._completed_memo_only_replacement(session, result) is None
    if entry != "revision":
        assert recording.silent_legacy_bundle_error(session) is not None
        refused = server.submit_revise_job(sid, "Revise the synthetic decision")
        # Pending questions are rejected by the active-job guard before provenance.
        assert refused["status"] == (409 if expected_stage == "awaiting_answer" else 422)
    assert {p: p.read_bytes() for p in before} == before
    assert not (session.session_dir / "minutes" / "v3").exists()
    assert _get(server, sid, "/api/meetings/minutes", version="3")[0] == 404
    messages = [json.loads(line) for line in
                (session.session_dir / "chat" / "messages.jsonl").read_text(encoding="utf-8").splitlines()]
    attempt_messages = [m for m in messages if m.get("job_id") == job_id]
    assert attempt_messages
    assert all(m.get("version") is None for m in attempt_messages)
    assert not any(m["kind"] in ("report", "revision", "review") for m in attempt_messages)

    replacement = FakeAuthoringRunner(minutes_text=VALID_MINUTES_B)
    server.authoring_runner = replacement
    if record["stage"] == "awaiting_answer":
        server.resume_minutes_job(job_id, [{"id": "q1", "answer": "Synthetic answer"}])
        assert replacement.calls[-1]["current_version"] == 2
        assert replacement.calls[-1]["next_version"] == 3
        retry_id = job_id
    else:
        retry_id = job_id + "_retry"
        if entry == "revision":
            server.job_store.create(retry_id, sid, "minutes", {})
            server.run_revise_job(retry_id, sid, "Revise the synthetic decision", None)
        else:
            _run_initial(server, sid, retry_id)
    done = server.job_store.load(retry_id)
    assert done["stage"] == "review_pending"
    assert done["result"]["minutes_version"] == 3
    assert done["result"]["minutes_versions"] == [3]
    session = _reload_current(server, sid, 3)
    _assert_session_classification(server, sid, "review_pending", "done", 3)
    assert session.memo_only_rebuilt_version == (None if entry == "revision" else 3)
    assert b"B " in (session.session_dir / "minutes" / "v3" / "minutes.md").read_bytes()
    assert {p: p.read_bytes() for p in before if p.name != "index.json"} == {
        p: data for p, data in before.items() if p.name != "index.json"}


@pytest.mark.parametrize("continuation", ["no_file", "failure", "cancel"])
def test_unwritten_continuation_preserves_registered_current(seeded_minutes, continuation):
    server, sid, before = seeded_minutes
    session = server.session_manager.get_session(sid)
    calls = []

    def continue_unwritten(*args, **kwargs):
        calls.append(True)
        return _unwritten_result(continuation, session.session_dir)

    server.authoring_runner = SimpleNamespace(
        run=lambda *a, **kw: _unwritten_result("no_file", session.session_dir),
        continue_unwritten=continue_unwritten)
    _run_initial(server, sid, "continue_unwritten")
    assert calls == [True]
    record = server.job_store.load("continue_unwritten")
    assert record["stage"] == ("cancelled" if continuation == "cancel" else "failed")
    assert (record.get("result") or {}).get("minutes_version") is None
    session = _reload_current(server, sid, 2)
    _assert_session_classification(
        server, sid, "cancelled" if continuation == "cancel" else "failed",
        "done" if continuation == "cancel" else "failed", 2)
    assert session.memo_only_rebuilt_version is None
    assert recording.silent_legacy_bundle_error(session) is not None
    assert {p: p.read_bytes() for p in before} == before


def test_unconnected_initial_authoring_stays_pending_after_reload(seeded_minutes):
    server, sid, before = seeded_minutes
    server.authoring_runner = None
    _run_initial(server, sid, "unconnected_initial")
    record = server.job_store.load("unconnected_initial")
    assert record["stage"] == "author_skipped"
    assert record["result"]["minutes_version"] is None
    assert record["result"]["minutes_versions"] == []
    session = _reload_current(server, sid, 2)
    _assert_session_classification(server, sid, "author_skipped", "failed", 2)
    assert session.memo_only_rebuilt_version is None
    assert recording._completed_memo_only_replacement(session, record["result"]) is None
    assert recording.silent_legacy_bundle_error(session) is not None
    assert {p: p.read_bytes() for p in before} == before


def _dismiss(server, sid):
    handler = web.MeetingsHandlerMixin()
    handler.command = "POST"
    handler._meet_backend_or_503 = lambda: server
    handler._meet_read_json = lambda: {"session_id": sid}
    responses = []
    handler._write_json = lambda status, body: responses.append((int(status), body))
    handler._handle_meet_questions_dismiss()
    assert len(responses) == 1
    return responses[0]


@pytest.mark.parametrize("with_output", [False, True])
def test_dismiss_requires_output_from_the_waiting_attempt(seeded_minutes, with_output):
    server, sid, before = seeded_minutes
    server.authoring_runner = FakeAuthoringRunner(
        minutes_text=VALID_MINUTES_B, ask_first=not with_output, ask_with_files=with_output)
    job_id = "dismiss_attempt"
    _run_initial(server, sid, job_id)
    waiting = server.job_store.load(job_id)
    assert waiting["stage"] == "awaiting_answer"
    assert waiting["result"]["minutes_versions"] == ([3] if with_output else [])
    session = _reload_current(server, sid, 3 if with_output else 2)
    meta_before = session.meta_path.read_bytes()
    questions_path = session.session_dir / "minutes/pending_questions.json"
    questions_before = questions_path.read_bytes()
    assert session.memo_only_rebuilt_version is None

    status, response = _dismiss(server, sid)
    if with_output:
        assert status == 200
        assert response["stage"] == "review_pending"
        done = server.job_store.load(job_id)
        assert done["stage"] == "review_pending"
        assert done["result"]["minutes_version"] == 3
        assert done["result"]["questions"] == []
        assert "pending_resume" not in done["result"]
        session = _reload_current(server, sid, 3)
        assert session.pending_questions == []
        assert session.memo_only_rebuilt_version == 3
        assert recording.silent_legacy_bundle_error(session) is None
    else:
        assert status == 400
        assert "답변" in response["error"]
        assert server.job_store.load(job_id) == waiting
        assert session.meta_path.read_bytes() == meta_before
        assert questions_path.read_bytes() == questions_before
        session = _reload_current(server, sid, 2)
        assert session.review_stage == "awaiting_answer"
        assert session.pending_questions == waiting["result"]["questions"]
        assert session.memo_only_rebuilt_version is None
        assert recording.silent_legacy_bundle_error(session) is not None
        assert {p: p.read_bytes() for p in before} == before
        replacement = FakeAuthoringRunner(minutes_text=VALID_MINUTES_B)
        server.authoring_runner = replacement
        server.resume_minutes_job(job_id, [{"id": "q1", "answer": "Synthetic answer"}])
        done = server.job_store.load(job_id)
        assert done["stage"] == "review_pending"
        assert done["result"]["minutes_version"] == 3
        assert replacement.calls[-1]["current_version"] == 2
        assert replacement.calls[-1]["next_version"] == 3
        assert _reload_current(server, sid, 3).memo_only_rebuilt_version == 3
    assert {p: p.read_bytes() for p in before if p.name != "index.json"} == {
        p: data for p, data in before.items() if p.name != "index.json"}


def test_output_free_questions_can_still_be_cancelled(seeded_minutes):
    server, sid, before = seeded_minutes
    server.authoring_runner = FakeAuthoringRunner(ask_first=True)
    _run_initial(server, sid, "cancel_unwritten")
    assert _dismiss(server, sid)[0] == 400
    assert server.cancel_minutes_job(sid)["ok"]
    assert server.job_store.load("cancel_unwritten")["stage"] == "cancelled"
    session = _reload_current(server, sid, 2)
    assert session.review_stage == "cancelled"
    assert session.pending_questions == []
    assert session.to_dict()["status_bucket"] == "done"
    assert session.memo_only_rebuilt_version is None
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize("case", ["no_file", "stale_files", "missing_file", "failure"])
def test_failed_rebuild_is_visible_in_session_and_failed_list(seeded_minutes, case):
    server, sid, before = seeded_minutes
    session = server.session_manager.get_session(sid)
    server.authoring_runner = SimpleNamespace(
        run=lambda *a, **kw: _unwritten_result(case, session.session_dir))
    _run_initial(server, sid, "failed_visible")
    assert server.job_store.load("failed_visible")["stage"] == "failed"
    session = _reload_current(server, sid, 2)
    assert session.to_dict()["status_bucket"] == "failed"
    failed = server.job_store.load("failed_visible")
    meta_before = session.meta_path.read_bytes()
    assert _dismiss(server, sid)[0] == 400
    assert server.job_store.load("failed_visible") == failed
    assert session.meta_path.read_bytes() == meta_before
    status, data = _get(server, sid, "/api/meetings/session")
    assert status == 200
    assert data["session"]["review_stage"] == "failed"
    assert data["session"]["status_bucket"] == "failed"
    assert data["session"]["minutes_current_version"] == 2
    status, data = _get(server, sid, "/api/meetings/sessions", status="failed")
    assert status == 200
    assert data["total"] == 1
    assert data["sessions"][0]["session_id"] == sid
    assert data["sessions"][0]["status_bucket"] == "failed"
    assert data["sessions"][0]["minutes_current_version"] == 2
    status, data = _get(server, sid, "/api/meetings/sessions", status="done")
    assert status == 200
    assert data["total"] == 0
    assert {p: p.read_bytes() for p in before} == before


def test_uncertain_attempt_needs_attention_but_genuine_completion_stays_done(seeded_minutes):
    server, sid, _ = seeded_minutes
    session = server.session_manager.get_session(sid)
    assert session.to_dict()["status_bucket"] == "done"
    session.review_stage = "unclear_retry_needed"
    session._save_metadata()
    session = _reload_current(server, sid, 2)
    assert session.to_dict()["status_bucket"] == "failed"


def _assert_resume_recovery(server, sid, job_id, waiting, job_stage, with_output, before):
    record = server.job_store.load(job_id)
    assert record["stage"] == job_stage
    assert record["result"] == waiting["result"]
    assert record["result"]["minutes_version"] == (3 if with_output else None)
    assert record["result"]["minutes_versions"] == ([3] if with_output else [])
    assert "pending_resume" in record["result"]
    version = 3 if with_output else 2
    stage = "review_pending" if with_output else job_stage
    bucket = "done" if with_output else "failed"
    session = _reload_current(server, sid, version)
    assert session.review_stage == stage
    assert session.memo_only_rebuilt_version is None
    assert json.loads(session.meta_path.read_bytes())["memo_only_rebuilt_version"] is None
    assert recording._completed_memo_only_replacement(session, record["result"]) is None
    assert recording.silent_legacy_bundle_error(session) is not None
    status, data = _get(server, sid, "/api/meetings/session")
    assert status == 200
    assert data["session"]["review_stage"] == stage
    assert data["session"]["status_bucket"] == bucket
    assert data["session"]["minutes_current_version"] == version
    status, data = _get(server, sid, "/api/meetings/sessions", status=bucket)
    assert status == 200
    assert data["total"] == 1
    assert data["sessions"][0]["session_id"] == sid
    assert data["sessions"][0]["review_stage"] == stage
    assert data["sessions"][0]["minutes_current_version"] == version
    status, data = _get(server, sid, "/api/meetings/sessions",
                        status="failed" if with_output else "done")
    assert status == 200
    assert data["total"] == 0
    assert {p: p.read_bytes() for p in before} == before
    assert not (session.session_dir / "minutes" / f"v{version + 1}").exists()
    if not with_output:
        meta_before = session.meta_path.read_bytes()
        assert _dismiss(server, sid)[0] == 400
        assert session.meta_path.read_bytes() == meta_before
        assert server.job_store.load(job_id) == record


@pytest.mark.parametrize("with_output", [False, True])
@pytest.mark.parametrize("background", [False, True])
def test_raised_resume_preserves_attempt_status_and_registered_output(
        seeded_minutes, with_output, background):
    server, sid, _ = seeded_minutes
    server.authoring_runner = FakeAuthoringRunner(
        minutes_text=VALID_MINUTES_B, ask_first=not with_output, ask_with_files=with_output)
    job_id = "raised_resume"
    _run_initial(server, sid, job_id)
    waiting = server.job_store.load(job_id)
    assert waiting["stage"] == "awaiting_answer"
    session = _reload_current(server, sid, 3 if with_output else 2)
    before = {p: p.read_bytes() for p in (session.session_dir / "minutes").rglob("*")
              if p.is_file() and p.name != "pending_questions.json"}
    answers = [{"id": "q1", "answer": "Synthetic answer"}]
    with patch.object(server.authoring_runner, "resume",
                      side_effect=RuntimeError("Synthetic transport failure")) as resume:
        if background:
            with patch.object(recording.threading, "Thread") as thread:
                accepted = server.resume_minutes_job(job_id, answers, background=True)
                assert accepted["accepted"] is True
                finish = thread.call_args.kwargs["target"]
                thread.return_value.start.assert_called_once_with()
            response = finish()
            assert response["ok"] is False
            assert response["stage"] == "failed"
        else:
            with pytest.raises(RuntimeError, match="Synthetic transport failure"):
                server.resume_minutes_job(job_id, answers)
        resume.assert_called_once()
    _assert_resume_recovery(server, sid, job_id, waiting, "failed", with_output, before)


@pytest.mark.parametrize("with_output", [False, True])
def test_actual_server_startup_recovers_interrupted_resume(seeded_minutes, with_output):
    server, sid, _ = seeded_minutes
    server.authoring_runner = FakeAuthoringRunner(
        minutes_text=VALID_MINUTES_B, ask_first=not with_output, ask_with_files=with_output)
    job_id = "interrupted_resume"
    _run_initial(server, sid, job_id)
    waiting = server.job_store.load(job_id)
    assert waiting["stage"] == "awaiting_answer"
    session = _reload_current(server, sid, 3 if with_output else 2)
    before = {p: p.read_bytes() for p in (session.session_dir / "minutes").rglob("*")
              if p.is_file() and p.name != "pending_questions.json"}
    # Leave the real admission writes on disk; process interruption bypasses
    # Exception handling but still releases the synthetic test's file lock.
    with patch.object(server.authoring_runner, "resume",
                      side_effect=SystemExit("Synthetic process interruption")):
        with pytest.raises(SystemExit, match="Synthetic process interruption"):
            server.resume_minutes_job(job_id, [{"id": "q1", "answer": "Synthetic answer"}])
    assert server.job_store.load(job_id)["stage"] == "authoring"
    assert json.loads(session.meta_path.read_bytes())["review_stage"] == "authoring"
    # Model a departed owner without inspecting or terminating any process.
    server.job_store.update(job_id, owner_pid=0, claimed_by=0)
    runner = FakeAuthoringRunner()
    with patch.object(recording.RecordingServer, "_audio_check_first_pass"), \
            patch.object(recording.RecordingServer, "_sweep_loop"), \
            patch.object(recording, "pretranscribe_enabled", return_value=False):
        restarted = recording.RecordingServer(
            "127.0.0.1", 0, server.recordings_dir, authoring_runner=runner, bind=False)
    try:
        assert runner.calls == []
        recovered = restarted.job_store.load(job_id)
        assert recovered["stages"][-1]["stage"] == "unclear_retry_needed"
        _assert_resume_recovery(
            restarted, sid, job_id, waiting, "unclear_retry_needed", with_output, before)
    finally:
        restarted.shutdown()
