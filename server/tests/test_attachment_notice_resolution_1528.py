from __future__ import annotations

import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from realminute import context, publish, recording
from realminute.fake_models import FakeAuthoringRunner, FakeReviewRunner
from realminute.job import chat_path
from realminute.recording import RecordingServer, SessionManager
from realminute.recording import pipeline
from realminute.recording.inputs import prepare_memo_only_bundle
from reference_consent_fixture import reference_consent_given


MINUTES = (
    "# 합성 첨부 회의\n-합성 일정 점검\n\n2026-09-16. 합성 작성;\n\n"
    "## 회의 개요\n- 목적: 일정 협의 — 쟁점 확인\n"
    "- 일시: 2026-09-16 10:00~10:30\n- 장소: 화상회의\n"
    "- 참석자:\n  - 새벼리컨설팅: 담당자\n\n"
    "## 주요 결정사항 및 합의사항\n- 예정 일정을 공유함\n\n"
    "## 향후 계획(안)\n- 일정 점검 (새벼리컨설팅)\n  - 세부 내용\n\n"
    "## [붙임] 상세회의록\n### 안건 1: 일정\n- 세부 내용\n"
)
PROFILE = {"usage": "기록형", "style": "민간", "output": "ingest정본형"}


def _pptx(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "ppt/slides/slide1.xml",
            '<a:p xmlns:a="http://purl.oclc.org/ooxml/drawingml/main">'
            f"<a:r><a:t>{text}</a:t></a:r></a:p>",
        )
    return buffer.getvalue()


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setenv("MINUTES_VOCAB_PROVIDER", "none")
    monkeypatch.setattr(RecordingServer, "_audio_check_first_pass", lambda self: None)
    monkeypatch.setattr(RecordingServer, "_sweep_loop", lambda self: None)
    monkeypatch.setattr(recording, "pretranscribe_enabled", lambda: False)
    monkeypatch.setattr(pipeline, "build_review_runner", lambda runner: runner)
    monkeypatch.setattr(
        context, "resolve_weekly_plan_provider",
        lambda: SimpleNamespace(find=lambda day: None),
    )
    server = RecordingServer(
        "127.0.0.1", 0, tmp_path / "recordings", bind=False,
        authoring_runner=FakeAuthoringRunner(minutes_text=MINUTES),
    )
    try:
        session = server.session_manager.create_session(
            title="합성 첨부 회의", meeting_date="2026-09-16",
            profile=PROFILE, status="completed",
        )
        session.save_attachment_stream("empty.pptx", io.BytesIO(_pptx("")))
        prepare_memo_only_bundle(session)
        session._save_metadata()
        yield server, session
    finally:
        server.shutdown()


def _author(server, session, job_id="author"):
    server.job_store.create(job_id, session.session_id, "minutes", {})
    server._run_minutes_authoring_phase(
        job_id, session, dry_run=False, profile=PROFILE,
        meeting_date="2026-09-16", output="합성 일정 메모",
        transcript_reused=True, memo_only_used=True, mode="live",
        allow_transcription=False,
    )
    return server.job_store.load(job_id)


def _notices(session, job_id):
    messages = [json.loads(line) for line in chat_path(session.session_dir).read_text(
        encoding="utf-8").splitlines()]
    return [message for message in messages
            if message.get("job_id") == job_id and message.get("kind") == "notice"]


def _assert_notice(session, job):
    notices = _notices(session, job["job_id"])
    assert len(notices) == 1
    assert notices[0]["role"] == "agent"
    assert "empty.pptx" in notices[0]["text"]
    assert "글자를 읽지 못해" in notices[0]["text"]
    assert "직접 수정해 저장" in notices[0]["text"]
    assert job["result"]["attachment_notices"] == [notices[0]["text"]]


@pytest.mark.parametrize("ask_first,succeed", [(False, True), (True, True), (False, False)])
def test_authoring_displays_notice_on_success_question_and_failure(backend, ask_first, succeed):
    server, session = backend
    server.authoring_runner = FakeAuthoringRunner(
        minutes_text=MINUTES, ask_first=ask_first, succeed=succeed,
    )
    job = _author(server, session)
    assert job["stage"] == (
        "failed" if not succeed else "awaiting_answer" if ask_first else "review_pending"
    )
    _assert_notice(session, job)
    argv = server.authoring_runner.calls[0]["argv"]
    assert str(session.session_dir.resolve() / ".model-work/inputs/attachments/empty.pptx") in argv
    assert not any(str((session.attachments_dir / "empty.pptx").resolve()) in arg for arg in argv)


def test_answer_resume_keeps_visible_notice_and_repeated_answer_does_not_duplicate_it(backend):
    server, session = backend
    server.authoring_runner = FakeAuthoringRunner(minutes_text=MINUTES, ask_first=True)
    job = _author(server, session)
    _assert_notice(session, job)
    answers = [{"id": "q1", "answer": "2026-09-16"}]
    result = server.resume_minutes_job("author", answers)
    assert result["ok"], result
    finished = server.job_store.load("author")
    assert finished["stage"] == "review_pending"
    assert finished["result"]["attachment_notices"] == job["result"]["attachment_notices"]
    notices = _notices(session, "author")
    assert len(notices) == 2
    assert all(message["text"] == job["result"]["attachment_notices"][0] for message in notices)
    duplicate = server.resume_minutes_job("author", answers)
    assert not duplicate["ok"]
    assert _notices(session, "author") == notices


def test_revise_displays_notice(backend):
    server, session = backend
    initial = _author(server, session)
    server.job_store.create("revise", session.session_id, "minutes", {"kind": "revise"})
    server.run_revise_job("revise", session.session_id, "일정 표현을 다듬어 주세요.",
                          initial["result"]["minutes_version"])
    revised = server.job_store.load("revise")
    assert revised["stage"] == "review_pending"
    _assert_notice(session, revised)


@pytest.mark.parametrize("review_fail", [False, True])
def test_review_continuation_displays_notice_even_when_review_fails(backend, review_fail):
    server, session = backend
    initial = _author(server, session)
    version = initial["result"]["minutes_version"]
    server.authoring_runner = FakeReviewRunner(minutes_text=MINUTES, review_fail=review_fail)
    server.job_store.create("review", session.session_id, "minutes", {"kind": "review_only"})
    server.run_review_only_job("review", session.session_id, version,
                               server._version_file_sha(session, version))
    reviewed = server.job_store.load("review")
    assert reviewed["stage"] == ("failed" if review_fail else "review_pending")
    _assert_notice(session, reviewed)


def _eligibility(session, version):
    snapshot = publish.build_snapshot(
        session.session_dir, session.session_id, version, "record", "일반 회의",
        meeting_date="2026-09-16",
    )
    assert snapshot["ok"], snapshot
    return publish.check_eligibility(session.session_dir, snapshot["snapshot"])


@pytest.mark.parametrize("flow", ["author", "revise", "review_only"])
def test_manual_correction_resolves_attachment_blocker_after_each_flow_and_reload(backend, flow):
    server, session = backend
    if flow != "review_only":
        server.authoring_runner = FakeReviewRunner(minutes_text=MINUTES)
    initial = _author(server, session)
    version = initial["result"]["minutes_version"]
    if flow != "author":
        server.authoring_runner = FakeReviewRunner(minutes_text=MINUTES)
        server.job_store.create("followup", session.session_id, "minutes", {"kind": flow})
        if flow == "revise":
            server.run_revise_job("followup", session.session_id, "일정을 정리해 주세요.", version)
        else:
            server.run_review_only_job("followup", session.session_id, version,
                                       server._version_file_sha(session, version))
        completed = server.job_store.load("followup")
        assert completed["stage"] == "review_pending"
        version = completed["result"]["minutes_version"]
    version_dir = session.session_dir / "minutes" / f"v{version}"
    original = (version_dir / "minutes.md").read_bytes()
    original_meta = (version_dir / "meta.json").read_bytes()
    meta = json.loads(original_meta)
    assert len(meta["needs_confirmation"]) == 1
    assert "empty.pptx" in meta["needs_confirmation"][0]
    assert _eligibility(session, version) == (
        False, ["판본에 확인 필요 항목이 남아 있습니다."], "block",
    )
    unchanged = server.backfill_user_edit(session.session_id, version, original.decode("utf-8"))
    assert unchanged["ok"] and unchanged["unchanged"], unchanged
    assert _eligibility(session, version)[0] is False
    corrected = original.decode("utf-8").replace("예정 일정", "확정 일정")
    assert corrected != original.decode("utf-8")
    saved = server.backfill_user_edit(session.session_id, version, corrected)
    assert saved["ok"], saved
    edited_version = saved["version"]
    reloaded = SessionManager(base_dir=server.recordings_dir).get_session(session.session_id)
    assert reloaded.minutes_current_version == edited_version
    edited_dir = reloaded.session_dir / "minutes" / f"v{edited_version}"
    edited_meta = json.loads((edited_dir / "meta.json").read_text(encoding="utf-8"))
    assert edited_meta["origin"] == "user_edit"
    assert edited_meta["needs_confirmation"] == []
    assert (edited_dir / "minutes.md").read_text(encoding="utf-8") == corrected
    assert _eligibility(reloaded, edited_version) == (True, [], "ok")
    assert (version_dir / "minutes.md").read_bytes() == original
    assert (version_dir / "meta.json").read_bytes() == original_meta


def test_manual_correction_preserves_confirmation_when_edited_text_still_has_open_item(backend):
    server, session = backend
    server.authoring_runner = FakeReviewRunner(minutes_text=MINUTES)
    initial = _author(server, session)
    version = initial["result"]["minutes_version"]
    text = (session.session_dir / "minutes" / f"v{version}" / "minutes.md").read_text(
        encoding="utf-8")
    saved = server.backfill_user_edit(
        session.session_id, version, text + "\n- 일정 확인 필요\n",
    )
    assert saved["ok"], saved
    assert _eligibility(session, saved["version"])[0] is False


@pytest.mark.parametrize("text", ["", " \n\t", "합성 일정"])
def test_only_empty_office_extraction_requires_attachment_confirmation(backend, text):
    _server, session = backend
    target = session.attachments_dir / "empty.pptx"
    target.write_bytes(_pptx(text))
    notices = []
    extras = pipeline._session_extra_inputs(session, extraction_notices=notices)
    assert bool(notices) is (not bool(text.strip()))
    if text.strip():
        assert target.resolve() not in extras
        assert any(text in path.read_text(encoding="utf-8") for path in extras)
    else:
        assert extras == [target.resolve()]
