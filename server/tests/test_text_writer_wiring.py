from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from realminute import authoring_choices as ac
from realminute import desktop_authoring, job, share_brief
from realminute.ai import engines
from realminute.text_runner import TextRunner
import test_authoring_choices
from test_authoring_choices import settings
from test_recording import VALID_MINUTES_A, MockTranscription


class GeminiChoice(unittest.TestCase):
    session = test_authoring_choices.TeamServer.session
    run_job = test_authoring_choices.TeamServer.run_job

    def setUp(self):
        test_authoring_choices.TeamServer.setUp(self)
        self.sent = []
        self.answer = lambda material: "# 합성 회의\n" + VALID_MINUTES_A.strip().partition("\n")[2]
        self.during = lambda session: None
        self.current = None

        def write(_key, system, material, _stop):
            self.sent.append((system, material))
            if self.current is not None:
                self.during(self.current)
            return self.answer(material)

        for patch in (mock.patch.dict("os.environ", {"GEMINI_API_KEY": "synthetic-key"}),
                      mock.patch.object(desktop_authoring, "write_gemini", write),
                      mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"),
                      mock.patch.object(job.CodexReviewAdapter, "review",
                                        side_effect=AssertionError("codex was not chosen")),
                      mock.patch.object(job.ClaudeReviewAdapter, "review",
                                        side_effect=AssertionError("claude was not chosen"))):
            patch.start()
            self.addCleanup(patch.stop)
        settings(self.root, gemini={"on": True})

    def settle(self, session):
        for _ in range(600):
            if self.server.job_store.find_active(session.session_id, "minutes") is None \
                    and not self.server.job_runner.session_running(session.session_id):
                return
            time.sleep(0.02)
        self.fail("the job did not finish")

    def written(self):
        session = self.session("gemini")
        with MockTranscription():
            done = self.run_job(session, memo_only=True)
        self.assertEqual(done["stage"], "review_pending", (done.get("error"), done.get("result")))
        return self.server.session_manager.get_session(session.session_id), done

    def versions(self, session):
        return [v["version"] for v in job._load_minutes_index(session.session_dir / "minutes")["versions"]]

    def test_it_is_off_until_switched_on_and_needs_a_key(self):
        self.assertIsInstance(ac.runner_for(ac.resolve(self.root, "gemini"), None), TextRunner)
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}):
            self.assertIsNone(ac.resolve(self.root, "gemini"))
        ac.settings_path(self.root).unlink()
        self.assertIsNone(ac.resolve(self.root, "gemini"))
        self.assertEqual(ac.resolve(self.root, "").id, "spark")

    def test_no_company_excerpts_even_when_the_administrator_allows_them(self):
        settings(self.root, gemini={"on": True, "excerpts": True})
        self.assertFalse(ac.resolve(self.root, "gemini").excerpts)

    def test_w1_the_draft_and_its_review_go_to_gemini_only(self):
        session, done = self.written()
        self.assertEqual(done["stage"], "review_pending", done)
        self.assertEqual((len(self.sent), self.versions(session), self.runner.argvs), (2, [1, 2], []))

    def test_w5_a_revision_sends_the_users_own_words(self):
        session, _ = self.written()
        self.sent.clear()
        got = self.server.submit_revise_job(session.session_id, "일정 문장만 고쳐 주세요")
        self.assertTrue(got["ok"], got)
        self.settle(session)
        self.assertIn("일정 문장만 고쳐 주세요", self.sent[0][1])
        self.assertNotIn(str(session.session_dir), self.sent[0][1])
        self.assertEqual(self.versions(session)[:3], [1, 2, 3])

    def appears_during_the_run(self, session):
        def write(_session):
            left = session.session_dir / "minutes" / "v3"
            if not left.exists():
                left.mkdir()
                (left / "minutes.md").write_text(self.answer(""), encoding="utf-8")

        self.current, self.during = session, write

    def test_w6_only_the_reported_version_is_registered(self):
        session, _ = self.written()
        self.appears_during_the_run(session)
        self.server.submit_revise_job(session.session_id, "고쳐 주세요")
        self.settle(session)
        self.assertEqual(self.versions(session)[:3], [1, 2, 4])

    def test_w6_a_failed_revision_registers_nothing_another_wrote(self):
        session, _ = self.written()
        self.appears_during_the_run(session)
        good = self.answer
        self.answer = lambda material: "" if material else good(material)
        self.server.submit_revise_job(session.session_id, "고쳐 주세요")
        self.settle(session)
        self.assertEqual(self.versions(session), [1, 2])

    def test_w7_a_memo_changed_while_writing_discards_the_answer(self):
        self.current = self.session("gemini")
        self.during = lambda s: s.save_memo_blocks([{"id": "b1", "text": "바뀐 메모", "audio_sec": 10}])
        with MockTranscription():
            done = self.run_job(self.current, memo_only=True)
        self.assertEqual(done["stage"], "failed", done)
        self.assertEqual(self.versions(self.current), [])
        self.assertEqual(done["result"]["author_error"], "작성하는 동안 녹취·메모·참석자·회의 정보·회의록이 "
                                                         "바뀌어 AI 결과를 버렸습니다. 다시 눌러 주세요.")

    def test_w7_a_save_in_progress_blocks_registration(self):
        held = job.SessionLock
        self.current = self.session("gemini")
        locks = []

        def hold(session):
            if not locks:
                locks.append(held(session.session_dir / "edit.lock"))
                self.assertTrue(locks[0].acquire())

        self.during = hold
        with MockTranscription():
            self.run_job(self.current, memo_only=True)
        locks[0].release()
        self.assertEqual(self.versions(self.current), [])

    def test_w11_a_meeting_headed_only_with_the_placeholder_can_still_be_revised(self):
        session, _ = self.written()
        current = session.session_dir / "minutes" / "v2" / "minutes.md"
        plain = "# 회의\n" + current.read_text(encoding="utf-8").partition("\n")[2]
        current.write_text(plain, encoding="utf-8")
        got = TextRunner(lambda *_: plain).revise(
            session.bundle_path, {"title": "회의", "title_source": "default"}, session.session_dir,
            request="그대로", base_version=2, memo="합성 메모", participants="")
        self.assertTrue(got["ok"], got)


class TeamLocalShareBrief(unittest.TestCase):
    session = test_authoring_choices.TeamServer.session
    run_job = test_authoring_choices.TeamServer.run_job

    def setUp(self):
        test_authoring_choices.TeamServer.setUp(self)
        settings(self.root, local={"on": True, "url": "http://127.0.0.1:11434", "model": "synthetic"})

    def test_draft_and_review_use_one_completion_each_and_register_distinct_briefs(self):
        session = self.session("local")
        draft = "# 합성 회의\n" + VALID_MINUTES_A.strip().partition("\n")[2] + "\n- 금요일 개최 확정. 장소 보류.\n"
        reviewed = draft.replace("금요일 개최 확정. 장소 보류.", "금요일 개최 보류. 장소 확정.")
        replies = iter([
            (draft, "금요일 개최 확정\n장소 보류", "장소가 정해졌나요?"),
            (reviewed, "장소 확정\n금요일 개최 보류", "개최일이 정해졌나요?"),
        ])
        seen = []
        draft_questions = []

        def complete(task, send):
            if seen:
                draft_questions.extend(job.read_pending_questions(session.session_dir))
            seen.append(task.system)
            body, brief, question = next(replies)
            return (body + "<<<확인 질문>>>\n" + json.dumps([{"question": question}], ensure_ascii=False)
                    + "\n<<<공유 요약>>>\n" + json.dumps(brief, ensure_ascii=False))

        with mock.patch.dict(engines.WRITE, {"local": complete}), MockTranscription():
            done = self.run_job(session, memo_only=True)

        self.assertEqual(len(seen), 2)
        for version, body, brief in ((2, reviewed, "장소 확정\n금요일 개최 보류"),
                                     (1, draft, "금요일 개최 확정\n장소 보류")):
            with self.subTest(version=version):
                folder = session.session_dir / "minutes" / f"v{version}"
                actual = (folder / "minutes.md").read_text(encoding="utf-8")
                state = share_brief.read_share_brief_state(folder, version, job.sha256_text(actual))
                self.assertEqual((actual, state["status"], state["brief"]), (body, "ready", brief))
        self.assertEqual([[q["question"] for q in questions]
                          for questions in (done["result"]["questions"], draft_questions)],
                         [["개최일이 정해졌나요?"], ["장소가 정해졌나요?"]])
        self.assertTrue(all("<<<공유 요약>>>" in prompt for prompt in seen))
        self.assertFalse(list(session.session_dir.glob("minutes/v*/share_brief.txt")))


if __name__ == "__main__":
    unittest.main()
