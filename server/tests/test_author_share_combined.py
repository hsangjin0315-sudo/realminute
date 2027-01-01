from __future__ import annotations

import itertools
import json
from pathlib import Path
from unittest import mock

import pytest

from realminute import job, share_brief
from realminute.minutes_artifacts import MinutesArtifacts
from realminute.recording import server as recording_server
from realminute.text_runner import TextRunner
from test_access import SECRET
from test_access_share import MATE, OUT, ShareCase
from test_authoring_choices import ISOLATED_MINUTES
from test_mcp_authoring_context import (
    asr_output, meeting, submit, wait_for_job, wait_for_job_lock_release,
)
from test_meeting_rebuild import meeting as recorded_meeting

BASE_BODY = ISOLATED_MINUTES.replace("테스트 기관", "Example A")
V1_BODY = BASE_BODY.replace("- A 결정을 합의함", f"- {SECRET}\n- A 결정을 합의함")
TITLE = "합성 회의"
LATER_BODY = "Synthetic later decision"
LATER_BRIEF = "Synthetic later brief"
QUESTION = {"question": "일정을 확정할까요?", "context": "수량 12개"}


def _swap(minutes: Path, foreign: Path, original: Path) -> None:
    minutes.rename(original)
    foreign.rename(minutes)


def _unswap(minutes: Path, foreign: Path, original: Path) -> None:
    minutes.rename(foreign)
    original.rename(minutes)


@pytest.mark.parametrize("swap_when", ["before_answer", "during_resume"])
def test_private_resume_after_swap_preserves_last_successful_index(meeting, monkeypatch, tmp_path, swap_when):
    session, author, request = meeting
    minutes = session.session_dir / "minutes"
    foreign = tmp_path / "other" / "minutes"
    original = tmp_path / "original"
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

    if swap_when == "before_answer":
        _swap(minutes, foreign, original)

    def refuse(*args, **kwargs):
        if swap_when == "during_resume":
            _swap(minutes, foreign, original)
        return {"ok": False, "error": "Copy failed", "inputs_refused": True}

    monkeypatch.setattr(author, "resume", refuse)
    status, answer_response = request("answer", {
        "job_id": record["job_id"], "answers": [{"id": "q1", "answer": "Example"}],
    })
    if swap_when == "before_answer":
        assert status == 409, answer_response
        assert wait_for_job(request, record)["stage"] == "awaiting_answer"
    else:
        assert status == 202, answer_response
        assert wait_for_job(request, record)["stage"] == "failed"
        wait_for_job_lock_release(session)
    _unswap(minutes, foreign, original)
    saved = json.loads(session.meta_path.read_text())
    assert saved["index"] == before["index"]
    assert (minutes / "v1/minutes.md").read_text() == BASE_BODY
    assert saved["pending_questions"] == before["pending_questions"]
    assert not (minutes / "v7").exists()


@pytest.mark.parametrize("swap_when,private", [
    *itertools.product(("during_resume", "failure_save", "before_answer"), (False, True)),
    ("returned_failure_save", False),
])
def test_generic_resume_exception_after_swap_preserves_last_successful_index(
        meeting, monkeypatch, tmp_path, private, swap_when):
    session, author, request = meeting
    minutes = session.session_dir / "minutes"
    foreign = tmp_path / "other" / "minutes"
    original = tmp_path / "original"
    for folder, version, group in [(minutes, "v1", "Example A"), (foreign, "v1", "Example B")]:
        (folder / version).mkdir(parents=True)
        (folder / version / "minutes.md").write_text(ISOLATED_MINUTES.replace("테스트 기관", group))
        job.register_skill_outputs(folder.parent, job.collect_minutes_outputs(folder.parent), {}, None)
    session.minutes_current_version = 1
    if private:
        session.project = "Example project"
    session._save_metadata()
    author._ask_first = True
    if private:
        monkeypatch.setattr(recording_server, "authoring_reference", lambda *_: "Example reference")
    monkeypatch.setattr(recording_server, "_run_cancellable", lambda argv, **_: asr_output(
        argv, "Synthetic recorded discussion. " * 30))
    record = submit(request, dry_run=False)
    assert wait_for_job(request, record)["stage"] == "awaiting_answer"
    wait_for_job_lock_release(session)
    before = json.loads(session.meta_path.read_text())
    assert before["index"]["participants"][0]["org"] == "Example A"

    answer = {"job_id": record["job_id"], "answers": [{"id": "q1", "answer": "Example"}]}
    if swap_when == "before_answer":
        (foreign / "pending_questions.json").write_bytes(b'{"questions":[{"id":"b"}]}')
        files = {p: p.read_bytes() for p in foreign.rglob("*") if p.is_file()}
        _swap(minutes, foreign, original)
        with mock.patch.object(author, "resume") as resume:
            assert request("answer", answer)[0] == 409
            assert wait_for_job(request, record)["stage"] == "awaiting_answer"
            wait_for_job_lock_release(session)
            resume.assert_not_called()
        _unswap(minutes, foreign, original)
        assert {p: p.read_bytes() for p in foreign.rglob("*") if p.is_file()} == files
        assert json.loads(session.meta_path.read_text()) == before

    save = session._save_metadata

    def swap_then_save(*args, **kwargs):
        _swap(minutes, foreign, original)
        return save(*args, **kwargs)

    def fail(*args, **kwargs):
        if swap_when in ("failure_save", "returned_failure_save"):
            monkeypatch.setattr(session, "_save_metadata", swap_then_save)
        else:
            _swap(minutes, foreign, original)
        if swap_when == "returned_failure_save":
            return {"ok": False, "error": "synthetic save failure"}
        raise RuntimeError("synthetic save failure")

    monkeypatch.setattr(author, "resume", fail)
    assert request("answer", answer)[0] == 202
    assert wait_for_job(request, record)["stage"] == "failed"
    wait_for_job_lock_release(session)
    _unswap(minutes, foreign, original)
    saved = json.loads(session.meta_path.read_text())
    assert saved["index"] == before["index"]
    assert saved["minutes_current_version"] == before["minutes_current_version"] == 1
    assert saved["pending_questions_version"] == before["pending_questions_version"]
    assert (minutes / "v1/minutes.md").read_text() == BASE_BODY
    assert saved["pending_questions"] == before["pending_questions"]


class CombinedAuthorShareTest(ShareCase):
    def _fresh_meeting(self, actor: str, shared: bool):
        sid = self.prepare(actor, title=TITLE)
        session = self.backend.session_manager.get_session(sid)
        session.project, session.project_source, session.project_id = "Demo project", "fixed", "p1"
        session._save_metadata()
        folder = Path(session.session_dir) / "minutes" / "v1"
        folder.mkdir(parents=True)
        (folder / "minutes.md").write_text(V1_BODY, encoding="utf-8")
        records = job.register_skill_outputs(
            session.session_dir, job.collect_minutes_outputs(session.session_dir), {}, None,
            expected_title=TITLE, auto_title=False)
        assert [r["version"] for r in records] == [1]
        share_brief.save_manual_share_brief(
            session.session_dir, 1, job.sha256_text(V1_BODY), SECRET)
        if shared:
            status, raw = self.post(actor, session_id=sid, user=OUT, role="outside", days=14, version=1)
            self.assertEqual(200, status, raw)
        return sid, session

    def _response(self, summary: str):
        body = V1_BODY.replace("- A 결정을 합의함", f"- {LATER_BODY}\n- A 결정을 합의함")
        tail = ("<<<확인 질문>>>\n```json\n " + json.dumps([QUESTION], ensure_ascii=False) + "\n```\n")
        if summary == "valid":
            tail += "<<<공유 요약>>>\n" + json.dumps(LATER_BRIEF, ensure_ascii=False)
        elif summary == "damaged":
            tail += "<<<공유 요약>>>\n\"잘린"
        answer = body + tail
        return TextRunner(lambda *_: answer, response_share_brief=True), body

    def test_decision_table_across_actor_summary_save_failure_and_shared_pin(self):
        for actor, summary, registration, shared in itertools.product(
            ("seojin", "minho"), ("valid", "missing", "damaged"),
            ("ok", "fail_then_recover"), (False, True),
        ):
            with self.subTest(actor=actor, summary=summary, registration=registration, shared=shared):
                sid, session = self._fresh_meeting(actor, shared)
                meta = {"title": TITLE, "title_source": "explicit"}
                status, initial = self.request(
                    actor, "GET", f"/api/meetings/minutes/share-brief?session_id={sid}&version=1")
                self.assertEqual(200, status, initial)
                self.assertEqual(SECRET, json.loads(initial)["brief"])

                runner, body = self._response(summary)
                result = runner.draft(session.bundle_path, meta, session.session_dir,
                                      memo="Synthetic memo", memo_only_reason="chosen")
                self.assertTrue(result["ok"], result)
                self.assertEqual([{**QUESTION, "id": "q1"}], result["questions"])
                self.assertEqual(body, (session.session_dir / "minutes/v2/minutes.md").read_text())

                if registration == "fail_then_recover":
                    write = MinutesArtifacts.write

                    def no_index(self, parts, name, data, **kwargs):
                        if name == "index.json":
                            raise OSError("synthetic registration failure")
                        return write(self, parts, name, data, **kwargs)

                    with mock.patch.object(MinutesArtifacts, "write", no_index):
                        self.assertEqual([], job.register_skill_outputs(
                            session.session_dir, result["output_files"], {}, None,
                            expected_title=TITLE, auto_title=False,
                            response_share_brief=result.get("response_share_brief")))
                    self.assertEqual(1, json.loads(
                        (session.session_dir / "minutes/index.json").read_text())["current_version"])
                    self.assertEqual([{**QUESTION, "id": "q1"}],
                                     job.read_pending_questions(session.session_dir))
                    self.assertFalse((session.session_dir / "minutes/v2/share_brief.json").exists())

                records = job.register_skill_outputs(
                    session.session_dir, job.collect_minutes_outputs(session.session_dir), {}, None,
                    expected_title=TITLE, auto_title=False,
                    response_share_brief=result.get("response_share_brief"))
                self.assertEqual([1, 2], [r["version"] for r in records])
                state = share_brief.read_share_brief_state(
                    session.session_dir / "minutes/v2", 2, job.sha256_text(body))
                self.assertEqual("ready" if summary == "valid" else "missing", state["status"])
                self.assertEqual(LATER_BRIEF if summary == "valid" else "", state["brief"])
                self.assertEqual(SECRET, share_brief.read_share_brief_state(
                    session.session_dir / "minutes/v1", 1, job.sha256_text(V1_BODY))["brief"])

                status, v2 = self.request(
                    actor, "GET", f"/api/meetings/minutes/share-brief?session_id={sid}&version=2")
                self.assertEqual(200, status, v2)
                self.assertEqual(state["brief"], json.loads(v2)["brief"])
                self.assertEqual([{**QUESTION, "id": "q1"}],
                                 job.read_pending_questions(session.session_dir))

                if shared:
                    status, outsider = self.request("outsider", "GET", "/api/meetings/shared")
                    self.assertEqual(200, status, outsider)
                    body_html = json.loads(outsider)["shares"][0]["ref"]
                    status, pinned = self.request("outsider", "GET", f"/api/meetings/shared?ref={body_html}")
                    self.assertEqual(200, status, pinned)
                    page = json.loads(pinned)
                    self.assertIn(SECRET, page["html"])
                    self.assertNotIn(LATER_BODY, page["html"])
                    self.assertNotIn(LATER_BRIEF, json.dumps(page))
                    status, denied = self.request(
                        "outsider", "GET", f"/api/meetings/minutes/share-brief?session_id={sid}&version=2")
                    self.assertEqual(404, status, denied)

    def test_joint_review_manual_brief_beats_a_concurrent_response_and_access_revocation_holds(self):
        sid, session = self._fresh_meeting("seojin", shared=True)
        runner, body = self._response("valid")
        result = runner.draft(session.bundle_path, {"title": TITLE, "title_source": "explicit"},
                              session.session_dir, memo="Synthetic memo", memo_only_reason="chosen")
        self.assertEqual([2], [r["version"] for r in job.register_skill_outputs(
            session.session_dir, result["output_files"], {}, None,
            expected_title=TITLE, auto_title=False,
            response_share_brief=result.get("response_share_brief"))])

        for who in ("seojin", "minho"):
            status, current = self.request(
                who, "GET", f"/api/meetings/minutes/share-brief?session_id={sid}&version=2")
            self.assertEqual(200, status, current)
            self.assertEqual(LATER_BRIEF, json.loads(current)["brief"])

        manual = "Synthetic joint review brief"
        status, saved = self.request("minho", "POST", "/api/meetings/minutes/share-brief", {
            "session_id": sid, "version": 2, "brief": manual,
            "source_sha256": job.sha256_text(body),
        })
        self.assertEqual(200, status, saved)
        self.assertEqual("manual", json.loads(saved)["source"])

        job.register_skill_outputs(
            session.session_dir, result["output_files"], {}, None,
            expected_title=TITLE, auto_title=False,
            response_share_brief=result.get("response_share_brief"))
        state = share_brief.read_share_brief_state(
            session.session_dir / "minutes/v2", 2, job.sha256_text(body))
        self.assertEqual((manual, "manual"), (state["brief"], state["source"]))
        self.assertEqual([{**QUESTION, "id": "q1"}], job.read_pending_questions(session.session_dir))

        from realminute import access
        access.change_projects(self.root(), lambda data: access.remove_member(
            self.root(), "p1", data["projects"]["p1"], MATE))
        status, denied = self.request("minho", "GET", f"/api/meetings/minutes/share-brief?session_id={sid}&version=2")
        self.assertEqual(404, status, denied)
        self.assertNotIn(manual, denied)
        status, allowed = self.request("seojin", "GET", f"/api/meetings/minutes/share-brief?session_id={sid}&version=2")
        self.assertEqual(200, status, allowed)
        self.assertEqual(manual, json.loads(allowed)["brief"])
        status, pinned = self.request("outsider", "GET", "/api/meetings/shared")
        self.assertEqual(200, status, pinned)
        ref = json.loads(pinned)["shares"][0]["ref"]
        status, page = self.request("outsider", "GET", f"/api/meetings/shared?ref={ref}")
        self.assertEqual(200, status, page)
        self.assertIn(SECRET, json.loads(page)["html"])
        self.assertNotIn(LATER_BODY, json.loads(page)["html"])
