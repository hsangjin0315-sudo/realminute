import json
import os

import pytest

from realminute import job, web
from realminute.recording import server as recording_server
from realminute.recording.mcp_attempt import McpAuthoringAttempt
from realminute.recording.rebuild import project_identity
from test_authoring_choices import ISOLATED_MINUTES
from test_mcp_authoring_context import (
    asr_output, meeting, recorded_meeting, submit, wait_for_job, wait_for_job_lock_release,
)
from test_restart_authoring_interrupted_768 import DEAD_PID, _quiet_server


@pytest.mark.parametrize("action", ["cancel", "restart", "close_private", "restart_private"])
def test_foreign_minutes_survive_job_cleanup(tmp_path, action):
    server = _quiet_server(tmp_path)
    try:
        session = server.session_manager.create_session(title="Example A")
        session.stop(duration_seconds=60)
        other = server.session_manager.create_session(title="Example B")
        other.stop(duration_seconds=60)
        foreign = other.session_dir / "minutes"
        (foreign / "v7").mkdir(parents=True)
        text = ISOLATED_MINUTES.replace("테스트 기관", "Example B")
        (foreign / "v7/minutes.md").write_text(text)
        job.register_skill_outputs(other.session_dir, job.collect_minutes_outputs(other.session_dir), {}, None)
        (foreign / "v9").mkdir()
        (foreign / "v9/minutes.md").write_text(text)
        (foreign / "pending_questions.json").write_bytes(b' { "questions": [{"id":"b","question":"B?"}]}\r\n')
        server.job_store.create("draft", session.session_id, "minutes", {})
        server._begin_authoring("draft", session, owner_pid=DEAD_PID if action.startswith("restart") else os.getpid())
        session.review_stage = "authoring"
        session._save_metadata()
        target = session.session_dir
        if action.endswith("_private"):
            attempt = McpAuthoringAttempt(session, project_identity(session), "", server._mcp_workspace_root)
            target = attempt.root
        minutes = target / "minutes"
        if minutes.exists():
            minutes.rename(target / "original")
        foreign.rename(minutes)

        def snapshot():
            return {p: (p.stat().st_ino, p.read_bytes() if p.is_file() else None)
                    for p in minutes.rglob("*")}

        before = snapshot()
        if action == "cancel":
            assert server.cancel_minutes_job(session.session_id)["stage"] == "cancelled"
        elif action == "close_private":
            attempt.close()
        else:
            server.shutdown()
            server = _quiet_server(tmp_path)
        assert snapshot() == before
        assert "Example B" not in session.meta_path.read_text()
        assert json.loads(session.meta_path.read_text())["minutes_current_version"] is None
    finally:
        server.shutdown()


@pytest.mark.parametrize("private", [False, True])
def test_refused_review_keeps_the_answered_draft(meeting, monkeypatch, private):
    session, author, request = meeting
    author._ask_first = True
    if private:
        session.project = "Example project"
        session._save_metadata()
        monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Example reference")
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30))
    monkeypatch.setattr(author, "review", lambda *args, **kwargs: {
        "ok": False, "error": "Copy failed", "inputs_refused": True}, raising=False)
    record = submit(request, dry_run=False)
    assert wait_for_job(request, record)["stage"] == "awaiting_answer"
    wait_for_job_lock_release(session)
    assert request("answer", {
        "job_id": record["job_id"], "answers": [{"id": "q1", "answer": "Example"}],
    })[0] == 202
    assert wait_for_job(request, record)["stage"] == "review_pending"
    wait_for_job_lock_release(session)
    result = web._MEET_BACKEND.job_store.load(record["job_id"])["result"]
    assert result["inputs_refused"]
    assert result["minutes_versions"] == [1]
    assert (session.session_dir / "minutes/v1/minutes.md").is_file()
    assert session.review_stage == "review_pending"
    assert session.minutes_current_version == 1
    assert session.pending_questions == []


@pytest.mark.parametrize(("checkpoint", "stage"), [("matches", "cancelled"), ("publication", "failed")])
def test_refused_private_resume_keeps_saved_index_after_swap(meeting, monkeypatch, tmp_path, checkpoint, stage):
    session, author, request = meeting
    minutes = session.session_dir / "minutes"
    foreign = tmp_path / "other" / "minutes"
    for folder, version, group in [(minutes, "v1", "Example A"), (foreign, "v7", "Example B")]:
        (folder / version).mkdir(parents=True)
        (folder / version / "minutes.md").write_text(ISOLATED_MINUTES.replace("테스트 기관", group))
        job.register_skill_outputs(folder.parent, job.collect_minutes_outputs(folder.parent), {}, None)
    session.minutes_current_version = 1
    session.project = "Example project"
    session._save_metadata()
    author._ask_first = True
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Example reference")
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30))
    record = submit(request, dry_run=False)
    assert wait_for_job(request, record)["stage"] == "awaiting_answer"
    wait_for_job_lock_release(session)
    before = json.loads(session.meta_path.read_text())
    assert before["index"]["participants"][0]["org"] == "Example A"
    attempt = web._MEET_BACKEND._mcp_attempts[record["job_id"]]
    check = getattr(attempt, checkpoint)

    def swap_then_check(*args, **kwargs):
        minutes.rename(tmp_path / "original")
        foreign.rename(minutes)
        return check(*args, **kwargs)

    def refuse(*args, **kwargs):
        monkeypatch.setattr(attempt, checkpoint, swap_then_check)
        return {"ok": False, "error": "Copy failed", "inputs_refused": True}

    monkeypatch.setattr(author, "resume", refuse)
    assert request("answer", {
        "job_id": record["job_id"], "answers": [{"id": "q1", "answer": "Example"}],
    })[0] == 202
    assert wait_for_job(request, record)["stage"] == stage
    wait_for_job_lock_release(session)
    minutes.rename(foreign)
    (tmp_path / "original").rename(minutes)
    saved = json.loads(session.meta_path.read_text())
    assert saved["review_stage"] == stage
    assert saved["minutes_current_version"] == before["minutes_current_version"] == 1
    assert saved["index"] == before["index"]
