import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from realminute import recording
from realminute.fake_models import FakeAuthoringRunner, FakeReviewRunner
from realminute.job import (
    collect_minutes_outputs,
    register_skill_outputs,
)
from realminute.recording import RecordingServer
from reference_consent_fixture import reference_consent_given

VALID_MINUTES = (
    "# 누수탐지 협의\n-수위관측소\n\n2026-11-03. 관측소 점검 협의;\n\n"
    "## 회의 개요\n- 목적: 수위관측소 점검 — 쟁점 확인\n- 일시: 2026-11-03 10:00~10:30\n- 장소: 현장 사무실\n"
    "- 참석자:\n  - 수위관측소: 김관측 대리\n\n"
    "## 주요 결정사항 및 합의사항\n- 3번 센서 교체를 합의함\n\n"
    "## 향후 계획(안)\n- 교체 일정 확정 (수위관측소)\n  - 세부 내용\n\n"
    "## [붙임] 상세회의록\n### 안건 1: 점검\n- 세부 내용\n"
)


class BlockingReviseRunner(FakeAuthoringRunner):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entered = threading.Event()
        self.release = threading.Event()

    def revise(self, bundle_path, profile, meeting_meta, message, opencode_session,
               extra_inputs=(), env=None, should_cancel=None):
        self.entered.set()
        assert self.release.wait(30), "revise runner never released"
        self.calls.append({"revise": True, "message": str(message)[:200],
                           "opencode_session": opencode_session})
        return {
            "ok": True, "report_text": "가짜 수정 반영 보고",
            "output_files": self._write_minutes_file(bundle_path),
            "questions": [], "opencode_session": opencode_session or "fake-sess-1",
        }


class RaisingReviseRunner(FakeAuthoringRunner):
    def revise(self, *args, **kwargs):
        raise RuntimeError("synthetic revise boom")


@pytest.fixture
def backend_1047(tmp_path):
    runner = BlockingReviseRunner(minutes_text=VALID_MINUTES)
    with patch.object(RecordingServer, "_audio_check_first_pass"), \
            patch.object(RecordingServer, "_sweep_loop"), \
            patch.object(recording, "pretranscribe_enabled", return_value=False):
        server = RecordingServer("127.0.0.1", 0, tmp_path / "recordings",
                                 bind=False, authoring_runner=runner)
    try:
        yield server, runner
    finally:
        server.shutdown()


def _seed_completed(server, title="누수탐지 협의"):
    session = server.session_manager.create_session(
        title=title, agenda="펌프장 점검 협의",
        meeting_purpose="cooperation", status="completed")
    folder = session.session_dir / "minutes" / "v1"
    folder.mkdir(parents=True)
    (folder / "minutes.md").write_text(VALID_MINUTES)
    records = register_skill_outputs(
        session.session_dir, collect_minutes_outputs(session.session_dir), {}, None)
    session.minutes_current_version = records[0]["version"]
    session.review_stage = "review_pending"
    session.status = "completed"
    session.duration_seconds = 1800.0
    session.bundle_path.write_text("Synthetic transcript for revise lock probe.")
    session._save_metadata()
    return session.session_id


def test_peer_revise_refused_in_plain_words_1047(backend_1047):
    server, _ = backend_1047
    sid = _seed_completed(server)
    server.job_store.create("rev_hold_1047", sid, "minutes",
                            {"kind": "revise", "request_text": "요약해 주세요."})
    server.job_store.update("rev_hold_1047", stage="authoring")
    try:
        refused = server.submit_revise_job(sid, "비의 추가 질문입니다.")
    finally:
        server.job_store.update("rev_hold_1047", stage="failed", error="probe release")
    assert refused["ok"] is False
    assert refused["status"] == 409
    assert refused["job_id"] == "rev_hold_1047"
    assert "(현재:" not in refused["error"]
    assert "authoring" not in refused["error"]
    assert "다시" in refused["error"]
    assert "그대로" in refused["error"]


def test_peer_review_resume_refused_in_plain_words_1047(backend_1047):
    server, _ = backend_1047
    sid = _seed_completed(server)
    server.job_store.create("rev_hold_1047b", sid, "minutes",
                            {"kind": "revise", "request_text": "요약해 주세요."})
    server.job_store.update("rev_hold_1047b", stage="authoring")
    try:
        refused = server.submit_review_only_job(sid, 1)
    finally:
        server.job_store.update("rev_hold_1047b", stage="failed", error="probe release")
    assert refused["ok"] is False
    assert refused["status"] == 409
    assert "(현재:" not in refused["error"]
    assert "authoring" not in refused["error"]
    assert "다시" in refused["error"]


def test_running_revise_job_shares_working_stage_1047(backend_1047):
    server, runner = backend_1047
    sid = _seed_completed(server)
    session_dir = server.session_manager.get_session(sid).session_dir
    server.job_store.create("rev_run_1047", sid, "minutes",
                            {"kind": "revise", "request_text": "요약해 주세요."})
    thread = threading.Thread(
        target=server.run_revise_job,
        args=("rev_run_1047", sid, "요약해 주세요.", 1),
        daemon=True)
    thread.start()
    try:
        assert runner.entered.wait(30), "revise runner never started"
        live = server.session_manager.get_session(sid)
        assert live.review_stage == "authoring"
    finally:
        runner.release.set()
        thread.join(60)
    assert not thread.is_alive()
    done = server.job_store.load("rev_run_1047")
    assert done["stage"] == "review_pending"
    finished = server.session_manager.get_session(sid)
    assert finished.review_stage == "review_pending"
    assert finished.minutes_current_version == 2
    assert (Path(session_dir) / "minutes" / "v2" / "minutes.md").is_file()


def test_failed_review_only_restores_prior_stage_1047(backend_1047):
    server, _ = backend_1047
    sid = _seed_completed(server)
    server.authoring_runner = FakeReviewRunner(minutes_text=VALID_MINUTES, review_fail=True)
    session = server.session_manager.get_session(sid)
    source_sha = server._version_file_sha(session, 1)
    server.job_store.create("rev_fail_1047", sid, "minutes",
                            {"kind": "review_only", "base_version": 1})
    server.run_review_only_job("rev_fail_1047", sid, 1, source_sha)
    failed = server.job_store.load("rev_fail_1047")
    assert failed["stage"] == "failed"
    finished = server.session_manager.get_session(sid)
    assert finished.review_stage == "review_pending"
    assert finished.minutes_current_version == 1
    assert not (finished.session_dir / "minutes" / "v2").exists()
    assert server.job_store.find_active(sid, "minutes") is None
    retry = server.submit_revise_job(sid, "다시 보내기")
    assert retry["ok"] is True
    assert retry["status"] == 202


def test_revise_exception_restores_prior_stage_1047(backend_1047):
    server, _ = backend_1047
    sid = _seed_completed(server)
    server.authoring_runner = RaisingReviseRunner(minutes_text=VALID_MINUTES)
    server.job_store.create("rev_boom_1047", sid, "minutes",
                            {"kind": "revise", "request_text": "요약해 주세요."})
    with pytest.raises(RuntimeError, match="synthetic revise boom"):
        server.run_revise_job("rev_boom_1047", sid, "요약해 주세요.", 1)
    server.job_store.update("rev_boom_1047", stage="failed", error="synthetic revise boom")
    finished = server.session_manager.get_session(sid)
    assert finished.review_stage == "review_pending"
    assert server.job_store.find_active(sid, "minutes") is None
    retry = server.submit_review_only_job(sid, 1)
    assert retry["ok"] is True
    assert retry["status"] == 202


def test_review_only_exception_restores_prior_stage_1047(backend_1047):
    server, _ = backend_1047
    sid = _seed_completed(server)
    server.authoring_runner = FakeReviewRunner(minutes_text=VALID_MINUTES)
    session = server.session_manager.get_session(sid)
    source_sha = server._version_file_sha(session, 1)
    server.job_store.create("rev_boom_1047b", sid, "minutes",
                            {"kind": "review_only", "base_version": 1})
    with patch("realminute.recording.server._run_review_pass",
                 side_effect=RuntimeError("synthetic review boom")):
        with pytest.raises(RuntimeError, match="synthetic review boom"):
            server.run_review_only_job("rev_boom_1047b", sid, 1, source_sha)
    server.job_store.update("rev_boom_1047b", stage="failed", error="synthetic review boom")
    finished = server.session_manager.get_session(sid)
    assert finished.review_stage == "review_pending"
    assert server.job_store.find_active(sid, "minutes") is None
    retry = server.submit_review_only_job(sid, 1)
    assert retry["ok"] is True
    assert retry["status"] == 202
