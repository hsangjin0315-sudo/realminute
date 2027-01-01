from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from unittest import mock

import pytest

from realminute import desktop_cli, job, web
from realminute.fake_models import FakeReviewRunner
from realminute.job import (ClaudeAuthoringAdapter, ClaudeReviewAdapter, CodexReviewAdapter,
                            OpencodeAuthoringAdapter, SessionLock, next_minutes_version)
from realminute.recording import server as recording_server
from reference_consent_fixture import reference_consent_given
from test_job_server_runner import ServerRunnerTestBase, busy, failed
from test_meeting_rebuild import asr_output, meeting, submit  # noqa: F401
from test_restart_authoring_interrupted_768 import DEAD_PID, _quiet_server

FULL = "# Example meeting\n\n## 회의 개요\n- 목적: Example\n\n## 결정 사항\n- Example decision\n"
CUT = "# Example meeting\n\n## 회의 개요\n- 목적: Example\n\n## 결정 사항\n- Exam"

FIRST = ("write", "answer")
LATER = ("rewrite", "revise", "answer-later", "review", "review-only")
EVENTS = ("exit", "timeout", "tool-error", "restart", "cancel")
EXPECTED = {
    **{(stage, event): "shown-with-warning" for stage in FIRST for event in EVENTS},
    **{(stage, event): "current-kept-with-warning" for stage in LATER for event in EVENTS},
    **{(stage, "cancel"): "discarded" for stage in FIRST + LATER},
    **{(stage, "invalid"): "current-kept-with-warning" for stage in ("review", "review-only")},
}
TOOLS = {"exit": ("claude", "opencode"), "timeout": ("claude", "opencode"),
         "tool-error": ("resident",), "cancel": ("resident",), "invalid": ("claude", "opencode")}
BODY = {"finish": FULL, "invalid": "x\n"}
CELLS = [(stage, event, tool) for (stage, event) in EXPECTED if event != "restart" for tool in TOOLS[event]]
CELLS += [(stage, event, "codex") for stage in ("review", "review-only") for event in ("exit", "timeout")]


@pytest.fixture(autouse=True)
def codex_catalog(monkeypatch):
    monkeypatch.setattr(desktop_cli, "locked_review_catalog", lambda *_: "{}")


class Writer:
    def __init__(self, tmp_path, session, event, tool, wrote):
        self.tmp_path, self.session, self.event, self.tool, self.wrote = tmp_path, session, event, tool, wrote

    def _script(self, session_dir):
        version = next_minutes_version(Path(session_dir) / "minutes")
        target = Path(session_dir) / "minutes" / f"v{version}"
        draft = self.tmp_path / "cut.md"
        draft.write_text(BODY.get(self.event, CUT), encoding="utf-8")
        lines = ["#!/bin/sh"]
        if self.wrote:
            lines.append(f"mkdir -p '{target}' && cp '{draft}' '{target}/minutes.md'")
        lines.append({"timeout": "exec sleep 30", "finish": "exit 0", "invalid": "exit 0"}.get(
            self.event, "echo 'usage limit reached' >&2; exit 1"))
        cli = self.tmp_path / "writer"
        cli.write_text("\n".join(lines) + "\n", encoding="utf-8")
        cli.chmod(0o755)
        return str(cli)

    def _resident(self, session_dir):
        if self.wrote:
            version = next_minutes_version(Path(session_dir) / "minutes")
            target = Path(session_dir) / "minutes" / f"v{version}"
            target.mkdir(parents=True, exist_ok=True)
            (target / "minutes.md").write_text(CUT, encoding="utf-8")
        if self.event == "restart":
            crash_copy(self.tmp_path)
        if self.event == "cancel":
            record = web._MEET_BACKEND.job_store.find_active(self.session.session_id, "minutes")
            web._MEET_BACKEND.job_store.update(record["job_id"], stage="cancelled")
            return {"ok": False, "aborted": True, "error": "사용자 취소", "opencode_session": "fake-sess-1"}
        return {"ok": False, "error": "작성 도구 오류(APIError): 외부 프로그램 오류", "opencode_session": "fake-sess-1"}

    def write(self, bundle_path):
        session_dir = Path(bundle_path).parent
        if self.tool == "resident":
            return self._resident(session_dir)
        cli = self._script(session_dir)
        if self.tool == "claude":
            adapter, argv = ClaudeAuthoringAdapter(claude_bin=cli), [cli, "-p", "prompt", "--verbose"]
        else:
            adapter, argv = OpencodeAuthoringAdapter(opencode_bin=cli), [cli, "run", "prompt"]
        adapter.timeout = 1
        return adapter.run(argv, bundle_path, {})

    def review(self, bundle_path, profile, meeting_meta, source, extra_inputs=(), **_):
        if self.tool == "resident":
            return self._resident(Path(bundle_path).parent)
        cli = self._script(Path(bundle_path).parent)
        adapter = {"claude": lambda: ClaudeReviewAdapter(claude_bin=cli),
                   "codex": lambda: CodexReviewAdapter(codex_bin=cli),
                   "opencode": lambda: OpencodeAuthoringAdapter(opencode_bin=cli)}[self.tool]()
        adapter.timeout = 1
        return adapter.review(bundle_path, profile, meeting_meta, source, extra_inputs=extra_inputs)


def crash_copy(tmp_path):
    copy = tmp_path / "after-crash"
    shutil.copytree(tmp_path / "recordings", copy)
    for path in (copy / "_jobs").glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**record, "owner_pid": DEAD_PID, "claimed_by": None}), encoding="utf-8")


def after_restart(tmp_path, session):
    restarted = _quiet_server(tmp_path / "after-crash")
    try:
        after = restarted.session_manager.get_session(session.session_id)
        index = job._load_minutes_index(after.session_dir / "minutes")
        chat = [json.loads(line) for line in
                (after.session_dir / "chat" / "messages.jsonl").read_text(encoding="utf-8").splitlines()]
        notices = [m["text"] for m in chat if (m["role"], m["kind"]) == ("agent", "notice")]
        return [v["version"] for v in index["versions"]], index["current_version"], after.minutes_current_version, notices
    finally:
        restarted.shutdown()


def settle(request, record):
    session_id = web._MEET_BACKEND.job_store.load(record["job_id"])["session_id"]
    lock = SessionLock(web._MEET_BACKEND.session_manager.get_session(session_id).session_dir / "job.lock")
    for _ in range(600):
        result = request(f"job?job_id={record['job_id']}")[1]["job"]
        if result["stage"] not in ("queued", "running", "authoring", "transcribed") and lock.acquire():
            lock.release()
            return result
        time.sleep(0.02)
    pytest.fail(str(result))


def index_of(request, session):
    status, data = request(f"minutes/versions?session_id={session.session_id}")
    return data["index"] if status == 200 else {"current_version": 0, "versions": []}


def chat_notices(request, session):
    messages = request(f"chat?session_id={session.session_id}")[1]["messages"]
    return [m["text"] for m in messages if (m["role"], m["kind"]) == ("agent", "notice")]


def answer(request, record):
    status, reply = request("answer", {"job_id": record["job_id"], "answers": [{"id": "q1", "answer": "Example"}]})
    assert status == 202, reply


@pytest.fixture
def world(meeting, monkeypatch):
    session, author, request = meeting
    monkeypatch.setattr(recording_server, "_run_cancellable",
                        lambda argv, **_: asr_output(argv, "Synthetic recorded discussion. " * 30))
    author._minutes_text = FULL
    return session, author, request


def run_stage(world, monkeypatch, writer, stage):
    session, author, request = world

    def fail(bundle_path, *_, **__):
        return writer.write(bundle_path)

    def first():
        return submit(request, dry_run=False)

    if stage == "answer":
        author._ask_first = True
    if stage == "answer-later":
        author._ask_with_files = True
    if stage in LATER and stage != "review" or stage == "answer":
        record = first()
        settle(request, record)
    before = index_of(request, session)["current_version"] or (1 if stage == "review" else 0)
    if stage in ("write", "rewrite"):
        monkeypatch.setattr(author, "run", lambda argv, bundle_path, profile, **_: writer.write(bundle_path))
        record = first() if stage == "write" else submit(request, operation="author_only")
    elif stage == "revise":
        monkeypatch.setattr(author, "revise", fail, raising=False)
        status, record = request("revise", {"request_text": "Example change", "base_version": 1})
        assert status == 202, record
    elif stage in ("answer", "answer-later"):
        monkeypatch.setattr(author, "resume", fail)
        answer(request, record)
    else:
        monkeypatch.setattr(author, "review", writer.review, raising=False)
        record = first() if stage == "review" else web._MEET_BACKEND.submit_review_only_job(session.session_id, 1)
    return before, settle(request, record)


@pytest.mark.parametrize("stage,event,tool", CELLS)
def test_cut_off_output(world, monkeypatch, tmp_path, stage, event, tool):
    session, _, request = world
    before, done = run_stage(world, monkeypatch, Writer(tmp_path, session, event, tool, True), stage)
    index = index_of(request, session)
    listed = [v["version"] for v in index["versions"]]
    shown = chat_notices(request, session)
    if EXPECTED[stage, event] == "discarded":
        assert done["stage"] == "cancelled"
        assert shown == [] and before + 1 not in listed
        if stage != "review":
            assert index["current_version"] == before
        return
    cut = before + 1
    assert (session.session_dir / "minutes" / f"v{cut}" / "minutes.md").read_text(encoding="utf-8") == BODY.get(event, CUT)
    assert cut in listed
    warning = "구조 검증 실패" if event == "invalid" else "회의록이 끝까지 쓰였는지 확인 필요"
    assert len(shown) == 1 and f"v{cut} {warning}" in shown[0], shown
    current = cut if EXPECTED[stage, event] == "shown-with-warning" else before
    assert index["current_version"] == session.minutes_current_version == current
    if stage == "review-only":
        assert done["stage"] == "failed"
    if not stage.startswith("review"):
        assert not done["result"]["report_text"]


@pytest.mark.parametrize("stage", FIRST + LATER)
def test_a_failure_that_wrote_nothing_changes_nothing(world, monkeypatch, tmp_path, stage):
    session, _, request = world
    before, _ = run_stage(world, monkeypatch, Writer(tmp_path, session, "tool-error", "resident", False), stage)
    index = index_of(request, session)
    assert index["current_version"] == before
    assert [v["version"] for v in index["versions"]] == ([before] if before else [])
    assert chat_notices(request, session) == []


@pytest.mark.parametrize("stage", FIRST + LATER)
def test_restart_while_writing(world, monkeypatch, tmp_path, stage):
    session, _, _ = world
    before, _ = run_stage(world, monkeypatch, Writer(tmp_path, session, "restart", "resident", True), stage)
    cut = before + 1
    current = cut if EXPECTED[stage, "restart"] == "shown-with-warning" else before
    listed, index_current, session_current, notices = after_restart(tmp_path, session)
    assert listed == list(range(1, cut + 1))
    assert index_current == session_current == current
    assert len(notices) == 1 and f"v{cut} 회의록이 끝까지 쓰였는지 확인 필요" in notices[0]


@pytest.mark.parametrize("wrote", [False, True])
@pytest.mark.parametrize("stage", ["answer", "answer-later", "rewrite", "revise", "review-only"])
def test_restart_does_not_bring_back_a_cancelled_draft(world, monkeypatch, tmp_path, stage, wrote):
    session, author, request = world
    before, done = run_stage(world, monkeypatch, Writer(tmp_path, session, "cancel", "resident", True), stage)
    assert done["stage"] == "cancelled"
    new = next_minutes_version(session.session_dir / "minutes")
    writer = Writer(tmp_path, session, "restart", "resident", wrote)
    monkeypatch.setattr(author, "run", lambda argv, bundle_path, profile, **_: writer.write(bundle_path))
    settle(request, submit(request, operation="author_only"))
    listed, index_current, session_current, notices = after_restart(tmp_path, session)
    assert listed == ([before] if before else []) + ([new] if wrote else [])
    assert index_current == (session_current or 0) == (before or (new if wrote else 0))
    assert len(notices) == wrote


@pytest.mark.parametrize("event,tool", [("exit", "codex"), ("timeout", "opencode"), ("tool-error", "resident")])
def test_a_cut_off_review_of_an_older_version_keeps_the_current_one(world, monkeypatch, tmp_path, event, tool):
    session, author, request = world
    settle(request, submit(request, dry_run=False))
    settle(request, submit(request, operation="author_only"))
    assert session.minutes_current_version == 2
    monkeypatch.setattr(author, "review", Writer(tmp_path, session, event, tool, True).review, raising=False)
    done = settle(request, web._MEET_BACKEND.submit_review_only_job(session.session_id, 1))
    index = index_of(request, session)
    assert index["current_version"] == session.minutes_current_version == 2
    assert done["stage"] == "failed"
    assert done["result"]["review"]["current_version"] == 2
    assert [v["version"] for v in index["versions"]] == [1, 2, 3]
    assert len(chat_notices(request, session)) == 1


@pytest.mark.parametrize("reviewed", [1, 2])
@pytest.mark.parametrize("event", ["invalid", "finish"])
def test_a_finished_review_becomes_current_only_when_it_is_valid(world, monkeypatch, tmp_path, event, reviewed):
    session, author, request = world
    settle(request, submit(request, dry_run=False))
    settle(request, submit(request, operation="author_only"))
    stage = session.review_stage
    monkeypatch.setattr(author, "review", Writer(tmp_path, session, event, "opencode", True).review, raising=False)
    done = settle(request, web._MEET_BACKEND.submit_review_only_job(session.session_id, reviewed))
    index = index_of(request, session)
    texts = [m["text"] for m in request(f"chat?session_id={session.session_id}")[1]["messages"]]
    valid = event == "finish"
    assert index["current_version"] == session.minutes_current_version == (3 if valid else 2)
    assert index["versions"][2]["stage"] == ("review_pending" if valid else "validation_failed")
    assert done["stage"] == ("review_pending" if valid else "failed")
    assert session.review_stage == stage
    assert any("v3로 정리했습니다" in text for text in texts) == valid
    shown = chat_notices(request, session)
    assert shown == [] if valid else len(shown) == 1 and "v3 구조 검증 실패" in shown[0] and "v2" in shown[0]


def test_an_invalid_review_does_not_replace_minutes_a_person_edited(world, monkeypatch, tmp_path):
    session, author, request = world
    settle(request, submit(request, dry_run=False))
    base = index_of(request, session)["versions"][0]
    job.save_user_edit_version(session.session_dir, FULL + "- Example edit\n", base, base["sha256"])
    session.minutes_current_version = 2
    monkeypatch.setattr(author, "review", Writer(tmp_path, session, "invalid", "opencode", True).review, raising=False)
    done = settle(request, web._MEET_BACKEND.submit_review_only_job(session.session_id, 2))
    index = index_of(request, session)
    assert index["versions"][1]["stage"] == "user_edited"
    assert index["current_version"] == session.minutes_current_version == 2
    assert done["stage"] == "failed"


@pytest.mark.parametrize("event,current", [("exit", 1), ("finish", 3)])
def test_a_review_does_not_list_an_earlier_cancelled_draft(world, monkeypatch, tmp_path, event, current):
    session, author, request = world
    run_stage(world, monkeypatch, Writer(tmp_path, session, "cancel", "resident", True), "revise")
    monkeypatch.setattr(author, "review", Writer(tmp_path, session, event, "opencode", True).review, raising=False)
    settle(request, web._MEET_BACKEND.submit_review_only_job(session.session_id, 1))
    index = index_of(request, session)
    assert [v["version"] for v in index["versions"]] == [1, 3]
    assert index["current_version"] == session.minutes_current_version == current


@pytest.mark.parametrize("stage", ["write", "rewrite"])
def test_private_workspace_output_is_published(world, monkeypatch, tmp_path, stage):
    session, _, request = world
    session.project = "Synthetic project"
    session._save_metadata()
    monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Synthetic reference")
    writer = Writer(tmp_path, session, "tool-error", "resident", True)
    if stage == "rewrite":
        settle(request, submit(request, dry_run=False))
        monkeypatch.setattr(world[1], "run", lambda argv, bundle_path, profile, **_: writer.write(bundle_path))
        settle(request, submit(request, dry_run=False))
        versions = [1, 2]
    else:
        run_stage(world, monkeypatch, writer, stage)
        versions = [1]
    index = index_of(request, session)
    assert index["current_version"] == session.minutes_current_version == 1
    assert [v["version"] for v in index["versions"]] == versions
    assert (session.session_dir / "minutes" / f"v{versions[-1]}" / "minutes.md").read_text(encoding="utf-8") == CUT
    assert len(chat_notices(request, session)) == 1


def test_a_stand_in_review_that_writes_nothing_does_not_adopt_the_failed_reviewers_file(
        world, monkeypatch, tmp_path):
    session, author, request = world
    limited = Writer(tmp_path, session, "exit", "codex", True)
    monkeypatch.setattr(recording_server, "log", mock.Mock())
    monkeypatch.setattr("realminute.recording.pipeline.build_review_runner", lambda runner: limited)
    monkeypatch.setattr(author, "review", lambda bundle_path, *_, **__: {
        "ok": True, "output_files": job.collect_minutes_outputs(Path(bundle_path).parent)[1:]}, raising=False)
    settle(request, submit(request, dry_run=False))
    index = index_of(request, session)
    assert index["current_version"] == session.minutes_current_version == 1
    assert [v["version"] for v in index["versions"]] == [1, 2]
    assert len(chat_notices(request, session)) == 1


def test_review_retry_that_writes_nothing_does_not_adopt_an_older_cut_off_review(world, monkeypatch, tmp_path):
    session, author, request = world
    run_stage(world, monkeypatch, Writer(tmp_path, session, "exit", "opencode", True), "review")
    monkeypatch.setattr(author, "review", lambda bundle_path, *_, **__: {
        "ok": True, "output_files": job.collect_minutes_outputs(Path(bundle_path).parent)[1:]})
    done = settle(request, web._MEET_BACKEND.submit_review_only_job(session.session_id, 1))
    assert done["stage"] == "failed"
    assert index_of(request, session)["current_version"] == session.minutes_current_version == 1


def test_a_finished_run_after_a_cut_off_one_becomes_current(world, monkeypatch, tmp_path):
    session, author, request = world
    writer = Writer(tmp_path, session, "exit", "opencode", True)
    with monkeypatch.context() as patch:
        run_stage(world, patch, writer, "revise")
    author.review = FakeReviewRunner().review
    settle(request, submit(request, operation="author_only"))
    assert index_of(request, session)["current_version"] == session.minutes_current_version == 4
    assert len(chat_notices(request, session)) == 1


def test_a_continued_turn_that_fails_after_writing_is_kept(world, monkeypatch, tmp_path):
    session, author, request = world
    monkeypatch.setattr(author, "run", lambda *_, **__: {
        "ok": True, "report_text": "", "output_files": [], "questions": [], "opencode_session": "fake-sess-1"})
    writer = Writer(tmp_path, session, "timeout", "opencode", True)
    monkeypatch.setattr(author, "continue_unwritten", lambda bundle_path, *_, **__: writer.write(bundle_path),
                        raising=False)
    settle(request, submit(request, dry_run=False))
    assert index_of(request, session)["current_version"] == 1
    assert len(chat_notices(request, session)) == 1


@pytest.mark.parametrize("tool", ["claude", "codex"])
def test_a_timed_out_run_leaves_minutes_with_the_original_characters(tmp_path, tool):
    session = tmp_path / "session"
    (session / "minutes" / "v1").mkdir(parents=True)
    (session / "minutes" / "v1" / "minutes.md").write_text(FULL, encoding="utf-8")
    (session / "bundle.md").write_text("Example\n", encoding="utf-8")
    cli = tmp_path / "writer"
    cli.write_text(f"#!/bin/sh\nmkdir -p '{session}/minutes/v2'\n"
                   f"echo 'a＠example.com' > '{session}/minutes/v2/minutes.md'\nexec sleep 30\n", encoding="utf-8")
    cli.chmod(0o755)
    adapter = ClaudeReviewAdapter(claude_bin=str(cli)) if tool == "claude" else CodexReviewAdapter(codex_bin=str(cli))
    adapter.timeout = 1
    result = adapter.review(session / "bundle.md", {}, {"title": "a@example.com"}, {"version": 1})
    assert "시간 초과" in result["error"]
    assert (session / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8") == "a@example.com\n"


@pytest.mark.parametrize("tool", ["claude", "opencode", "codex"])
def test_a_review_that_writes_nothing_does_not_adopt_a_leftover_file(world, monkeypatch, tmp_path, tool):
    session, author, request = world
    settle(request, submit(request, dry_run=False))
    leftover = session.session_dir / "minutes" / "v2"
    leftover.mkdir()
    (leftover / "minutes.md").write_text(CUT, encoding="utf-8")
    cli = tmp_path / "writer"
    cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cli.chmod(0o755)
    adapter = {"claude": lambda: ClaudeReviewAdapter(claude_bin=str(cli)),
               "codex": lambda: CodexReviewAdapter(codex_bin=str(cli)),
               "opencode": lambda: OpencodeAuthoringAdapter(opencode_bin=str(cli))}[tool]()
    monkeypatch.setattr(author, "review", adapter.review, raising=False)
    settle(request, web._MEET_BACKEND.submit_review_only_job(session.session_id, 1))
    assert index_of(request, session)["current_version"] == session.minutes_current_version == 1


@pytest.mark.parametrize("kind,message,expected", [
    ("provider.api", "합성오류원문", "외부 프로그램"),
    ("engine_custom-v2", "합성오류원문", "외부 프로그램"),
    ("engine_custom-v2", "usage limit 합성오류원문", "사용 한도"),
    ("provider.timeout", "timed out 합성오류원문", "제한 시간을 넘겼습니다"),
    ("provider.api", "HTTP 429 합성오류원문", "사용 한도"),
    ("provider.timeout", "HTTP 429 합성오류원문", "사용 한도"),
])
def test_resident_failure_notice_keeps_only_public_cause_and_version(world, monkeypatch, kind, message, expected):
    session, author, request = world
    fake = ServerRunnerTestBase()
    fake.setUp()
    try:
        fake.state.script = [[busy(), {"__write_minutes__": True}, failed(kind, message)]]

        def run(argv, bundle_path, profile, **kwargs):
            fake.state.session_dir = Path(bundle_path).parent
            return fake.runner.run(fake.argv(), bundle_path, profile)

        monkeypatch.setattr(author, "run", run)
        settle(request, submit(request, dry_run=False))
    finally:
        fake.tearDown()

    assert index_of(request, session)["current_version"] == 1
    saved = [json.loads(line) for line in job.chat_path(session.session_dir).read_text(encoding="utf-8").splitlines()]
    notices = [m["text"] for m in saved if (m["role"], m["kind"]) == ("agent", "notice")]
    shown = chat_notices(request, session)
    assert len(notices) == len(shown) == 1
    assert notices == shown
    for text in (notices[0], shown[0]):
        assert "v1 회의록이 끝까지 쓰였는지 확인 필요" in text
        assert expected in text
        assert kind not in text and "합성오류원문" not in text and "quota" not in text
        assert "HTTP 429" not in text and "timed out" not in text
        if expected == "사용 한도":
            assert "시간 안에" not in text and "제한 시간" not in text
