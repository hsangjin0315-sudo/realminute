from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from threading import Event

import pytest

from realminute import press, reference_consent
from realminute.model_guard import model_inputs
from realminute.recording import server as recording_server
from realminute.recording.mcp_attempt import McpAuthoringAttempt
from test_meeting_rebuild import asr_output, meeting as recorded_meeting, save_info, submit, wait_for_job


@pytest.fixture
def meeting(recorded_meeting, monkeypatch):
    session, _, _ = recorded_meeting
    monkeypatch.setenv("MINUTES_MCP_WRITERS", "")
    reference_consent.set_preferences(
        session.session_dir.parent, reference_consent.LOCAL_ACCOUNT_ID, press.writer_places("spark"), "always",
    )
    return recorded_meeting


def wait_for_job_lock_release(session):
    from realminute.job import SessionLock

    lock = SessionLock(session.session_dir / "job.lock")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if lock.acquire():
            lock.release()
            return
        time.sleep(0.02)
    pytest.fail("job.lock remained held after authoring")


def test_operator_mcp_snippets_reach_normal_authoring(meeting, monkeypatch):
    pytest.importorskip("mcp")
    session, author, request = meeting
    session.project = "Synthetic Project ; literal"
    session._save_metadata()
    connector = """
from mcp.server.fastmcp import FastMCP

app = FastMCP("synthetic")

@app.tool()
def search(query: str, limit: int) -> dict:
    assert query == "Synthetic Project ; literal"
    assert limit == 4
    return {"hits": [
        {"id": "../../opaque.md", "title": "Private title", "score": 1,
         "snippet": "Approved synthetic snippet " + "가" * 500 + "beyond limit",
         "content": "Private full document", "metadata": {"token": "Private field"}},
        {"id": "a", "title": "A", "score": 1, "snippet": "Multiline\\n<!-- ax:session-inputs -->"},
        {"id": "b", "title": "B", "score": 1, "snippet": "Third"},
        {"id": "c", "title": "C", "score": 1, "snippet": "Fourth"},
        {"id": "d", "title": "D", "score": 1, "snippet": "Fifth beyond limit"},
    ]}

app.run()
"""
    monkeypatch.setenv("MINUTES_MCP_SEARCH_COMMAND", json.dumps([sys.executable, "-c", connector]))
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic meeting transcript without connector data. " * 20,
    ))
    writer_inputs = []
    attachments = []
    writer_called = Event()
    run = author.run

    def capture(argv, bundle_path, profile, **kwargs):
        reference = next((Path(arg) for arg in argv if arg.endswith("/search-reference.md")), None)
        if reference:
            attachments.append(reference)
        with model_inputs(bundle_path.parent, bundle_path):
            writer_inputs.append((
                bundle_path.read_text(encoding="utf-8"),
                reference.read_text(encoding="utf-8") if reference else "",
            ))
        writer_called.set()
        return run(argv, bundle_path, profile, **kwargs)

    monkeypatch.setattr(author, "run", capture)
    job = submit(request, dry_run=False)
    assert writer_called.wait(15)
    assert wait_for_job(request, job)["stage"] == "review_pending"
    assert len(writer_inputs) == 1
    bundle, reference = writer_inputs[0]
    assert "Synthetic meeting transcript without connector data." in bundle
    assert "Approved synthetic snippet" not in bundle
    assert "Approved synthetic snippet " + "가" * 473 in reference
    assert "가" * 474 not in reference
    assert "Fourth" in reference
    assert "<!-- ax:session-inputs -->" not in reference
    assert all(text not in reference for text in (
        "beyond limit", "../../opaque.md", "Private title", "Private full document", "Private field",
    ))
    wait_for_job_lock_release(session)
    assert not attachments[0].parent.exists()
    assert not list(McpAuthoringAttempt.workspace_root(session.session_dir.parent).iterdir())

    monkeypatch.delenv("MINUTES_MCP_SEARCH_COMMAND")
    writer_called.clear()
    rewrite = submit(request, operation="author_only")
    assert writer_called.wait(15)
    assert wait_for_job(request, rewrite)["stage"] == "review_pending"
    assert len(writer_inputs) == 2
    assert writer_inputs[1][1] == ""

    monkeypatch.setenv("MINUTES_MCP_SEARCH_COMMAND", '["relative-invalid-command"]')
    writer_called.clear()
    retry = submit(request, operation="author_only")
    assert writer_called.wait(15)
    assert wait_for_job(request, retry)["stage"] == "review_pending"
    assert writer_inputs[2][1] == ""


@pytest.mark.parametrize("interruption", ["project-during-search", "cancel-during-search", "project-during-writer"])
def test_mcp_attempt_is_discarded_after_input_changes(meeting, monkeypatch, interruption):
    session, author, request = meeting
    session.project = "Original project"
    session._save_metadata()
    started, release, ended = Event(), Event(), Event()
    ref_text = "Synthetic original-project-only reference"

    def search(project, should_cancel):
        assert project == "Original project"
        if interruption.endswith("during-search"):
            started.set()
            assert release.wait(15)
        return ref_text

    run = author.run
    references = []

    def capture(argv, bundle_path, profile, **kwargs):
        references.extend(Path(arg) for arg in argv if arg.endswith("/search-reference.md"))
        if interruption == "project-during-writer":
            with model_inputs(Path(bundle_path).parent, Path(bundle_path)):
                assert references[0].read_text() == ref_text
            started.set()
            assert release.wait(15)
        return run(argv, bundle_path, profile, **kwargs)

    monkeypatch.setattr(recording_server, "authoring_reference", search)
    monkeypatch.setattr(author, "run", capture)
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    phase = recording_server.RecordingServer._run_minutes_authoring_phase

    def track_end(self, *args, **kwargs):
        try:
            return phase(self, *args, **kwargs)
        finally:
            ended.set()

    monkeypatch.setattr(recording_server.RecordingServer, "_run_minutes_authoring_phase", track_end)
    attempt = submit(request, dry_run=False)
    try:
        assert started.wait(15)
        if interruption == "cancel-during-search":
            assert request("cancel", {})[0] == 200
        else:
            save_info(request, session, "project",
                      {"project": "Changed project", "project_source": "etc", "project_id": ""},
                      "changed-project")
    finally:
        release.set()
    assert ended.wait(15)
    result = wait_for_job(request, attempt)
    assert result["stage"] == ("review_pending" if interruption == "project-during-search" else "cancelled")
    assert ref_text not in session.bundle_path.read_text()
    assert not list(McpAuthoringAttempt.workspace_root(session.session_dir.parent).glob("*"))
    if interruption == "project-during-writer":
        assert references and not list((session.session_dir / "minutes").glob("v*/minutes.md"))
    else:
        assert not references


def test_marker_in_user_memo_and_older_version_followups(meeting, monkeypatch):
    session, author, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    marker = "<!-- ax:mcp-search-reference -->"
    memo = f"Synthetic user note\n{marker}\nKeep this text"
    assert request("memo", {"memo_text": memo}, **{"X-Meeting-Revision": session.note_revision})[0] == 200
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic private reference")
    first = wait_for_job(request, submit(request, dry_run=False))
    assert first["stage"] == "review_pending"
    old_version = first["result"]["minutes_version"]
    second = wait_for_job(request, submit(request, operation="author_only"))
    assert second["stage"] == "review_pending" and second["result"]["minutes_version"] > old_version
    assert marker in session.bundle_path.read_text()
    status, record = request("revise", {"base_version": old_version, "request_text": "Synthetic correction"})
    assert status == 202
    assert wait_for_job(request, record)["stage"] == "review_pending"
    revise_argv = author.calls[-1]["argv"]
    assert "--session" not in revise_argv
    assert str(session.session_dir / "minutes" / f"v{old_version}" / "minutes.md") in revise_argv
    assert not any(arg.endswith("/search-reference.md") for arg in revise_argv)

    reviewed = []

    def review(bundle_path, profile, meeting_meta, source_record, extra_inputs=(), **_):
        reviewed.append((source_record["version"], extra_inputs))
        assert "Synthetic private reference" not in bundle_path.read_text()
        return {"ok": False, "error": "capture complete"}

    monkeypatch.setattr(author, "review", review, raising=False)
    status, record = request("review/resume", {"version": old_version})
    assert status == 202
    assert wait_for_job(request, record)["stage"] == "failed"
    assert reviewed[0][0] == old_version
    assert all(path.name != "search-reference.md" for path in reviewed[0][1])


def test_project_change_blocks_resuming_mcp_authoring_session(meeting, monkeypatch):
    from realminute import web

    session, author, request = meeting
    session.project = "Synthetic original project"
    session._save_metadata()
    author._ask_first = True
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic private reference")
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    record = submit(request, dry_run=False)
    assert wait_for_job(request, record)["stage"] == "awaiting_answer"
    assert web._MEET_BACKEND._mcp_attempts[record["job_id"]].reference.is_file()
    wait_for_job_lock_release(session)
    save_info(request, session, "project",
              {"project": "Changed project", "project_source": "etc", "project_id": ""},
              "changed-project")
    status, response = request("answer", {
        "job_id": record["job_id"], "answers": [{"id": "q1", "answer": "Synthetic answer"}],
    })
    assert status == 409, response
    assert len(author.calls) == 1


def test_mcp_answer_reuses_private_reference_for_writer_and_review(meeting, monkeypatch):
    from realminute import web
    from realminute.fake_models import FakeReviewRunner

    session, author, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    author._ask_first = True
    snippet = "Synthetic same-attempt-only reference"
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: snippet)
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    reads = []
    resume = author.resume
    reviewer = FakeReviewRunner()

    def capture(extras):
        path, = [p for p in extras if p.name == "search-reference.md"]
        reads.append((path, path.read_text()))

    def answer(*args, extra_inputs=(), **kwargs):
        capture(extra_inputs)
        return resume(*args, extra_inputs=extra_inputs, **kwargs)

    def review(*args, extra_inputs=(), **kwargs):
        capture(extra_inputs)
        return reviewer.review(*args, extra_inputs=extra_inputs, **kwargs)

    monkeypatch.setattr(author, "resume", answer)
    monkeypatch.setattr(author, "review", review, raising=False)
    record = submit(request, dry_run=False)
    pending = wait_for_job(request, record)
    assert pending["stage"] == "awaiting_answer"
    assert snippet not in json.dumps(pending)
    assert snippet not in session.bundle_path.read_text()
    reference = web._MEET_BACKEND._mcp_attempts[record["job_id"]].reference
    assert not reference.is_relative_to(session.session_dir)
    assert reference.read_text() == snippet
    wait_for_job_lock_release(session)
    assert request("answer", {
        "job_id": record["job_id"], "answers": [{"id": "q1", "answer": "Synthetic answer"}],
    })[0] == 202
    assert wait_for_job(request, record)["stage"] == "review_pending"
    assert reads == [(reference, snippet), (reference, snippet)]
    wait_for_job_lock_release(session)
    assert not reference.exists()


@pytest.mark.parametrize("winner", ["cancel", "commit"])
def test_mcp_commit_orders_cancel_and_result_publication(meeting, monkeypatch, winner):
    from threading import Thread, current_thread

    from realminute import web

    session, _, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    backend = web._MEET_BACKEND
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    staged, release, stale, cancel_now, finished = (Event() for _ in range(5))
    receipt = []
    events = backend.broadcaster.subscribe()
    commit = backend._commit_mcp_attempt
    find_active = backend.job_store.find_active

    def pause_commit(*args, **kwargs):
        staged.set()
        try:
            assert release.wait(15)
            return commit(*args, **kwargs)
        finally:
            finished.set()

    def pause_cancel(*args, **kwargs):
        found = find_active(*args, **kwargs)
        if winner == "commit" and current_thread() is cancel_thread and not stale.is_set():
            stale.set()
            assert cancel_now.wait(15)
        return found

    cancel_thread = Thread(target=lambda: receipt.append(backend.cancel_minutes_job(session.session_id)))
    monkeypatch.setattr(backend, "_commit_mcp_attempt", pause_commit)
    monkeypatch.setattr(backend.job_store, "find_active", pause_cancel)
    record = submit(request, dry_run=False)
    try:
        assert staged.wait(15)
        assert not (session.session_dir / "minutes/index.json").exists()
        cancel_thread.start()
        if winner == "cancel":
            cancel_thread.join(5)
        else:
            assert stale.wait(5)
    finally:
        release.set()
    try:
        assert finished.wait(15)
    finally:
        cancel_now.set()
        cancel_thread.join(5)
    result = wait_for_job(request, record)
    completed = []
    while not events.empty():
        event, payload = events.get_nowait()
        if event == "pipeline_completed" and payload.get("job_id") == record["job_id"]:
            completed.append(payload)
    if winner == "cancel":
        assert receipt[0]["ok"] and result["stage"] == "cancelled"
        assert not (session.session_dir / "minutes/index.json").exists()
        assert not completed and (result.get("result") or {}).get("review_stage") != "review_pending"
    else:
        assert receipt[0]["status"] == 409 and result["stage"] == "review_pending"
        assert len(completed) == 1


def test_slow_stdio_cancel_releases_job_lock_and_owned_processes(meeting, monkeypatch, tmp_path):
    import time

    from realminute.job import SessionLock

    pytest.importorskip("mcp")
    session, author, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    pidfile = tmp_path / "connector-pids"
    launcher = (
        "import os,pathlib,subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'],start_new_session=True)\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()} {child.pid}')\n"
        "time.sleep(20)\n"
    )
    monkeypatch.setenv("MINUTES_MCP_SEARCH_COMMAND", json.dumps([
        sys.executable, "-c", launcher, str(pidfile),
    ]))
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    record = submit(request, dry_run=False)
    for _ in range(150):
        if pidfile.exists():
            break
        time.sleep(0.04)
    pids = pidfile.read_text().split()
    started = time.monotonic()
    assert request("cancel", {})[0] == 200
    lock = SessionLock(session.session_dir / "job.lock")
    for _ in range(80):
        if lock.acquire():
            lock.release()
            break
        time.sleep(0.04)
    else:
        pytest.fail("job.lock remained held after connector cancellation")
    assert time.monotonic() - started < 4
    assert all(not Path(f"/proc/{pid}").exists() for pid in pids)
    assert wait_for_job(request, record)["stage"] == "cancelled"
    assert not author.calls


def test_mcp_review_holds_draft_and_ai_info_until_publication(meeting, monkeypatch):
    from realminute import web
    from realminute.fake_models import FakeReviewRunner

    session, author, request = meeting
    session.project = "Original project"
    session.venue = "Original venue"
    session._save_metadata()
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    initial = wait_for_job(request, submit(request, dry_run=False))
    original_version = initial["result"]["minutes_version"]
    original = session.session_dir / f"minutes/v{original_version}/minutes.md"
    original_text = original.read_text()
    index = session.session_dir / "minutes/index.json"
    previous_index = index.read_bytes()
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    entered, release = Event(), Event()
    backend = web._MEET_BACKEND
    run = author.run
    reviewer = FakeReviewRunner()

    def propose(argv, bundle_path, profile, **kwargs):
        result = run(argv, bundle_path, profile, **kwargs)
        output = Path(result["output_files"][0]["path"])
        output.with_name("info_update.json").write_text(json.dumps({"venue": "Discarded AI venue"}))
        return result

    def review(bundle_path, profile, meeting_meta, source_record, **kwargs):
        assert meeting_meta["venue"] == "Discarded AI venue"
        entered.set()
        assert release.wait(15)
        return reviewer.review(bundle_path, profile, meeting_meta, source_record, **kwargs)

    monkeypatch.setattr(author, "run", propose)
    monkeypatch.setattr(author, "review", review, raising=False)
    record = submit(request, operation="author_only")
    try:
        assert entered.wait(15)
        assert index.read_bytes() == previous_index
        assert session.venue == "Original venue"
        assert backend.backfill_user_edit(session.session_id, original_version, original_text)["status"] == 409
        save_info(request, session, "project",
                  {"project": "Changed project", "project_source": "etc", "project_id": ""},
                  "changed-project")
    finally:
        release.set()
    assert wait_for_job(request, record)["stage"] == "cancelled"
    assert original.read_text() == original_text
    assert index.read_bytes() == previous_index
    assert session.venue == "Original venue"
    assert all(change.get("after") != "Discarded AI venue" for change in session.info_changes)
    wait_for_job_lock_release(session)
    saved = backend.backfill_user_edit(
        session.session_id, original_version, original_text + "\n- Synthetic user edit.\n",
    )
    assert saved["ok"], saved
    assert original.read_text() == original_text


@pytest.mark.parametrize("after_write", [False, True])
def test_mcp_failed_job_update_leaves_no_published_result(meeting, monkeypatch, after_write):
    from realminute import web

    session, _, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    backend = web._MEET_BACKEND
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    update = backend.job_store.update
    phase = backend._run_minutes_authoring_phase
    settled = Event()
    notifications = []
    monkeypatch.setattr(backend, "_chat_for_result", lambda *_args, **_kwargs: notifications.append("chat"))
    events = backend.broadcaster.subscribe()

    def reject_completion(job_id, **fields):
        if fields.get("stage") == "review_pending":
            if after_write:
                update(job_id, **fields)
                raise OSError("synthetic job write failure")
            return None
        return update(job_id, **fields)

    def finish(*args, **kwargs):
        try:
            return phase(*args, **kwargs)
        finally:
            settled.set()

    monkeypatch.setattr(backend.job_store, "update", reject_completion)
    monkeypatch.setattr(backend, "_run_minutes_authoring_phase", finish)
    record = submit(request, dry_run=False)
    assert settled.wait(15)
    result = wait_for_job(request, record)
    assert result["stage"] == "failed"
    assert not (result.get("result") or {}).get("minutes_version")
    assert not (session.session_dir / "minutes/index.json").exists()
    assert not list((session.session_dir / "minutes").glob("v*"))
    assert not notifications
    while not events.empty():
        assert events.get_nowait()[0] != "pipeline_completed"


@pytest.mark.parametrize("action", ["cancel", "dismiss", "recover"])
def test_pending_mcp_workspace_is_removed(meeting, monkeypatch, action):
    from realminute import web

    session, author, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    author._ask_with_files = True
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    record = submit(request, dry_run=False)
    assert wait_for_job(request, record)["stage"] == "awaiting_answer"
    old = web._MEET_BACKEND._mcp_attempts[record["job_id"]]
    assert old.reference.is_file()
    wait_for_job_lock_release(session)
    if action == "recover":
        recovered = recording_server.RecordingServer(
            "127.0.0.1", 0, web._MEET_BACKEND.recordings_dir, authoring_runner=author, bind=False,
        )
        try:
            proof = reference_consent.make_proof(reference_consent.LOCAL_ACCOUNT_ID,
                                                  press.writer_places("spark"), "always")
            result = recovered.resume_minutes_job(
                record["job_id"], [{"id": "q1", "answer": "Synthetic"}], reference_proof=proof,
            )
            assert result.get("status") == 409, result
        finally:
            recovered.shutdown()
    else:
        path = "cancel" if action == "cancel" else "questions/dismiss"
        assert request(path, {})[0] == 200
    assert not old.reference.exists()


def test_ordinary_authoring_does_not_send_late_completion_after_cancel(meeting, monkeypatch):
    from realminute import web

    session, _, request = meeting
    backend = web._MEET_BACKEND
    monkeypatch.delenv("MINUTES_MCP_SEARCH_COMMAND", raising=False)
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    entered, release, ended = Event(), Event(), Event()
    carry = backend._carry_progress_fields
    phase = backend._run_minutes_authoring_phase
    notices = []
    events = backend.broadcaster.subscribe()

    def pause(job_id, result):
        if result.get("review_stage") == "review_pending":
            entered.set()
            assert release.wait(15)
        return carry(job_id, result)

    def mark_end(*args, **kwargs):
        try:
            return phase(*args, **kwargs)
        finally:
            ended.set()

    monkeypatch.setattr(backend, "_carry_progress_fields", pause)
    monkeypatch.setattr(backend, "_run_minutes_authoring_phase", mark_end)
    monkeypatch.setattr(backend, "_chat_for_result", lambda *_args, **_kwargs: notices.append("chat"))
    record = submit(request, dry_run=False)
    try:
        assert entered.wait(15)
        assert backend.cancel_minutes_job(session.session_id)["ok"]
    finally:
        release.set()
    assert ended.wait(15)
    result = wait_for_job(request, record)
    assert result["stage"] == result["result"]["review_stage"] == "cancelled"
    assert not notices
    while not events.empty():
        assert events.get_nowait()[0] != "pipeline_completed"


def test_http_memo_saved_during_mcp_authoring_invalidates_snapshot(meeting, monkeypatch):
    session, author, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    headers = {"X-Meeting-Revision": session.note_revision}
    assert request("memo", {"memo_text": "Original synthetic memo"}, **headers)[0] == 200
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    ready, release = Event(), Event()
    run = author.run

    def capture(argv, bundle_path, profile, **kwargs):
        assert "Original synthetic memo" in bundle_path.read_text()
        ready.set()
        assert release.wait(15)
        return run(argv, bundle_path, profile, **kwargs)

    monkeypatch.setattr(author, "run", capture)
    record = submit(request, dry_run=False)
    try:
        assert ready.wait(15)
        assert request("memo", {"memo_text": "Updated synthetic memo"}, **headers)[0] == 200
    finally:
        release.set()
    assert wait_for_job(request, record)["stage"] == "cancelled"
    assert session.memo_raw_path.read_text().strip() == "Updated synthetic memo"
    assert not (session.session_dir / "minutes/index.json").exists()


@pytest.mark.parametrize("failure", [None, "before-replace", "after-replace"])
def test_mcp_metadata_save_and_version_publication_agree(meeting, monkeypatch, failure):
    from realminute.recording import session as recording_session

    session, author, request = meeting
    session.project = "Synthetic project"
    session.venue = "Synthetic user venue"
    session._save_metadata()
    headers = {"X-Meeting-Revision": session.note_revision}
    assert request("memo", {"memo_text": "Preserved synthetic memo",
                           "participants_text": "Synthetic original attendee"}, **headers)[0] == 200
    original_participants = session.participants_raw_path.read_bytes()
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    first = wait_for_job(request, submit(request, dry_run=False))
    assert first["stage"] == "review_pending"
    original = session.session_dir / "minutes/v1/minutes.md"
    index = original.parent.parent / "index.json"
    original_bytes, index_bytes = original.read_bytes(), index.read_bytes()
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    run = author.run

    def propose(argv, bundle_path, profile, **kwargs):
        result = run(argv, bundle_path, profile, **kwargs)
        path = Path(result["output_files"][0]["path"]).with_name("info_update.json")
        path.write_text(json.dumps({"venue": "Synthetic AI venue", "participants_text": "Synthetic attendee"}))
        return result

    monkeypatch.setattr(author, "run", propose)
    write = recording_session.atomic_write_json
    injections = []

    def save_metadata(path, value, **kwargs):
        if failure and path == session.meta_path and value.get("minutes_current_version") == 2:
            injections.append(2)
            if failure == "after-replace":
                write(path, value, **kwargs)
            raise OSError("synthetic metadata write failure")
        return write(path, value, **kwargs)

    monkeypatch.setattr(recording_session, "atomic_write_json", save_metadata)
    result = wait_for_job(request, submit(request, operation="author_only"))
    assert original.read_bytes() == original_bytes
    assert session.memo_raw_path.read_text().strip() == "Preserved synthetic memo"
    persisted = json.loads(session.meta_path.read_text())
    if failure:
        assert injections and result["stage"] == "failed"
        assert index.read_bytes() == index_bytes
        assert not (index.parent / "v2").exists()
        assert session.minutes_current_version == persisted["minutes_current_version"] == 1
        assert session.venue == persisted["venue"] == "Synthetic user venue"
        assert session.participants_raw_path.read_bytes() == original_participants
        assert not (result.get("result") or {}).get("minutes_version")
    else:
        assert result["stage"] == "review_pending"
        assert session.minutes_current_version == persisted["minutes_current_version"] == 2
        assert session.venue == persisted["venue"] == "Synthetic AI venue"
        assert json.loads(index.read_text())["current_version"] == 2


def test_answer_before_mcp_draft_targets_new_private_version(meeting, monkeypatch):
    from realminute.job import build_resume_message

    session, author, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    original = wait_for_job(request, submit(request, dry_run=False))
    assert original["stage"] == "review_pending"
    v1 = session.session_dir / "minutes/v1/minutes.md"
    original_bytes = v1.read_bytes()
    author._ask_first = True
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    resume = author.resume
    invokes = []

    def capture(bundle_path, profile, meeting_meta, answers, opencode_session,
                current_version=None, next_version=None, **kwargs):
        output = bundle_path.parent / "minutes/v2/minutes.md"
        prompt = build_resume_message(answers, current_version, next_version, bundle_path.parent)
        invokes.append((current_version, next_version, prompt, output))
        assert str(output) in prompt
        assert str(bundle_path.parent / "minutes/v1/minutes.md") not in prompt
        result = resume(bundle_path, profile, meeting_meta, answers, opencode_session,
                        current_version=current_version, next_version=next_version, **kwargs)
        assert output.is_file()
        return result

    monkeypatch.setattr(author, "resume", capture)
    record = submit(request, operation="author_only")
    assert wait_for_job(request, record)["stage"] == "awaiting_answer"
    wait_for_job_lock_release(session)
    assert request("answer", {
        "job_id": record["job_id"], "answers": [{"id": "q1", "answer": "Synthetic answer"}],
    })[0] == 202
    result = wait_for_job(request, record)
    assert invokes and invokes[0][:2] == (None, 2), invokes
    assert result["stage"] == "review_pending"
    assert result["result"]["minutes_version"] == 2
    assert (v1.parent.parent / "v2/minutes.md").is_file()
    assert v1.read_bytes() == original_bytes


@pytest.mark.parametrize("rollback", [True, False])
def test_http_job_and_minutes_hide_unsettled_mcp_publication(meeting, monkeypatch, rollback):
    from threading import Thread

    from realminute import web

    session, author, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    backend = web._MEET_BACKEND
    monkeypatch.delenv("MINUTES_MCP_SEARCH_COMMAND", raising=False)
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    initial = wait_for_job(request, submit(request, dry_run=False))
    assert initial["stage"] == "review_pending"
    original = session.session_dir / "minutes/v1/minutes.md"
    original_bytes = original.read_bytes()
    marker = "Synthetic next-version-only detail"
    author._minutes_text = original_bytes.decode() + f"\n- {marker}\n"
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")

    stored, release, settled = Event(), Event(), Event()
    endpoints = ("job", "minutes")
    arrived = {name: Event() for name in endpoints}
    responded = {name: Event() for name in endpoints}
    responses = {}
    update = backend.job_store.update
    phase = backend._run_minutes_authoring_phase
    route = web.MeetingsHandlerMixin._route_meetings_get

    def pause_update(job_id, **fields):
        updated = update(job_id, **fields)
        if fields.get("stage") == "review_pending":
            assert updated["result"]["minutes_version"] == 2
            stored.set()
            assert release.wait(10)
            if rollback:
                raise OSError("synthetic exception after writing completion")
        return updated

    def finish(*args, **kwargs):
        try:
            return phase(*args, **kwargs)
        finally:
            settled.set()

    def observe_get(handler, path, params, parsed):
        name = path.rsplit("/", 1)[-1]
        if handler.headers.get("X-Synthetic-Snapshot-Check") and name in arrived:
            arrived[name].set()
        return route(handler, path, params, parsed)

    def fetch(name, path):
        try:
            responses[name] = request(path, **{"X-Synthetic-Snapshot-Check": "1"})
        finally:
            responded[name].set()

    monkeypatch.setattr(backend.job_store, "update", pause_update)
    monkeypatch.setattr(backend, "_run_minutes_authoring_phase", finish)
    monkeypatch.setattr(web.MeetingsHandlerMixin, "_route_meetings_get", observe_get)
    attempt = submit(request, operation="author_only")
    readers = [
        Thread(target=fetch, args=("job", f"job?job_id={attempt['job_id']}")),
        Thread(target=fetch, args=("minutes", f"minutes?session_id={session.session_id}&version=current")),
    ]
    try:
        assert stored.wait(15)
        for reader in readers:
            reader.start()
        for event in arrived.values():
            assert event.wait(3)
        early = {name for name, event in responded.items() if event.wait(0.2)}
    finally:
        release.set()
        for reader in readers:
            if reader.ident is not None:
                reader.join(5)
    assert settled.wait(15)
    final = wait_for_job(request, attempt)
    assert original.read_bytes() == original_bytes
    status, snapshot = responses["job"]
    minutes_status, minutes = responses["minutes"]
    assert status == minutes_status == 200
    if rollback:
        assert final["stage"] == "failed"
        assert (
            snapshot["job"]["stage"],
            (snapshot["job"].get("result") or {}).get("minutes_version"),
            snapshot["session"]["minutes_current_version"],
            snapshot["minutes_index"]["current_version"],
            minutes["version"],
            marker in minutes["minutes"],
        ) in {("authoring", None, 1, 1, 1, False), ("failed", None, 1, 1, 1, False)}
        assert not (original.parent.parent / "v2").exists()
    else:
        assert final["stage"] == snapshot["job"]["stage"] == "review_pending"
        assert snapshot["job"]["result"]["minutes_version"] == 2
        assert snapshot["session"]["minutes_current_version"] == snapshot["minutes_index"]["current_version"] == 2
        assert minutes["version"] == 2 and marker in minutes["minutes"]
    assert not early


@pytest.mark.parametrize("reject_save", [False, True])
def test_mcp_publication_keeps_questions_with_their_version(meeting, monkeypatch, reject_save):
    from realminute import web

    session, author, request = meeting
    session.project = "Synthetic project"
    session._save_metadata()
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30,
    ))
    first = wait_for_job(request, submit(request, dry_run=False))
    assert first["stage"] == "review_pending"
    wait_for_job_lock_release(session)
    old_questions = [{"id": "q0", "question": "Example previous question?"}]
    session.pending_questions = old_questions
    session.pending_questions_version = 1
    session._save_metadata()
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    author._ask_with_files = True
    store = web._MEET_BACKEND.job_store
    update = store.update
    attempted = []

    def save(job_id, **fields):
        if fields.get("stage") == "awaiting_answer":
            attempted.append((session.pending_questions, session.pending_questions_version))
            if reject_save:
                raise OSError("Synthetic job save failure")
        return update(job_id, **fields)

    monkeypatch.setattr(store, "update", save)
    record = submit(request, operation="author_only")
    pending = wait_for_job(request, record)
    wait_for_job_lock_release(session)
    assert len(attempted) == 1
    questions, version = attempted[0]
    assert questions and questions != old_questions and version == 2

    def check_questions(expected, version):
        saved = json.loads(session.meta_path.read_text())
        assert session.pending_questions == saved["pending_questions"] == expected
        assert session.pending_questions_version == saved["pending_questions_version"] == version

    if reject_save:
        assert pending["stage"] == "failed"
        check_questions(old_questions, 1)
        assert session.minutes_current_version == 1
    else:
        assert pending["stage"] == "awaiting_answer"
        check_questions(questions, 2)
        status, _ = request("answer", {
            "job_id": record["job_id"], "answers": [{"id": "q1", "answer": "Synthetic answer"}],
        })
        assert status == 202
        resumed = wait_for_job(request, record)
        assert resumed["stage"] == "review_pending"
        assert author.calls[-1]["current_version"] == 2
        assert author.calls[-1]["next_version"] == resumed["result"]["minutes_version"] == 3
        check_questions([], None)
