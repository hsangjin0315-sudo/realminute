from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from realminute import authoring_choices as ac
from realminute import desktop_cli, job
from realminute.recording import RecordingServer
from reference_consent_fixture import reference_consent_given
from test_recording import VALID_MINUTES_A, FakeAuthoringRunner, MockTranscription


def settings(root: Path, default: str = "", **items) -> None:
    ac.settings_path(root).write_text(json.dumps(
        {"default": default, "items": [{"id": k, **v} for k, v in items.items()]}), encoding="utf-8")


ISOLATED_MINUTES = VALID_MINUTES_A.replace("테스트 회의 A", "합성 회의")


def excerpts(allowed: bool):
    return mock.patch("realminute.recording.server.writer_for",
                      return_value=replace(ac.CATALOG["spark"], excerpts=allowed))


class ResolveTable(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def resolved(self, stored):
        choice = ac.resolve(self.root, stored)
        return choice and choice.id

    def test_without_a_file_the_team_keeps_spark_and_opus(self):
        self.assertEqual([self.resolved(v) for v in ("", "spark", "opus", "none")], ["spark", "spark", "opus", "none"])
        self.assertTrue(all(ac.resolve(self.root, v).excerpts for v in ("spark", "opus")))

    def test_rows_l1_to_l6(self):
        off = {"on": False}
        for row, items, default, stored, want in (
            ("L1", {"spark": off, "opus": off}, "", "", "none"),
            ("L2", {}, "opus", "", "opus"),
            ("L3", {"opus": off}, "opus", "", None),
            ("L4", {"spark": off, "opus": off}, "", "none", "none"),
            ("L5", {}, "", "opus", "opus"),
            ("L6", {"opus": off}, "", "opus", None),
            ("L6 unknown id", {}, "", "gpt", None),
        ):
            with self.subTest(row):
                settings(self.root, default, **items)
                self.assertEqual(self.resolved(stored), want)

    def test_an_unreadable_file_allows_no_ai(self):
        for text in ("{", '{"items": [{"id": "opus", "on": "false"}]}', "[]"):
            with self.subTest(text):
                ac.settings_path(self.root).write_text(text, encoding="utf-8")
                self.assertIsNone(ac.resolve(self.root, "opus"))
                self.assertIsNone(ac.resolve(self.root, ""))

    def test_a_misspelled_setting_allows_no_ai(self):
        for text in ('{"items": [{"id": "spark", "excerpt": false}]}',
                     '{"item": [{"id": "spark", "on": false}]}',
                     '{"items": [{"id": "Spark", "on": false}]}',
                     '{"items": [{"id": "none", "on": false}]}',
                     '{"default": "Opus"}'):
            with self.subTest(text):
                ac.settings_path(self.root).write_text(text, encoding="utf-8")
                self.assertIsNone(ac.resolve(self.root, "spark"))
                self.assertIsNone(ac.resolve(self.root, ""))

    def test_excerpts_off_keeps_the_choice_with_sources_disabled(self):
        for closed, open_ in (("spark", "opus"), ("opus", "spark")):
            with self.subTest(closed):
                settings(self.root, **{closed: {"excerpts": False}})
                self.assertFalse(ac.resolve(self.root, closed).excerpts)
                self.assertEqual(self.resolved(open_), open_)
                self.assertEqual(ac.refusal(self.root, "gpt"), ac.CHOOSE_AGAIN)
        settings(self.root, "opus", opus={"excerpts": False})
        self.assertEqual(self.resolved(""), "opus")
        self.assertFalse(ac.resolve(self.root, "").excerpts)

    def test_an_id_listed_twice_allows_no_ai(self):
        ac.settings_path(self.root).write_text(
            '{"items": [{"id": "spark", "on": false}, {"id": "spark"}]}', encoding="utf-8")
        self.assertIsNone(ac.resolve(self.root, "spark"))

    def test_runner_for(self):
        shared = object()
        self.assertIs(ac.runner_for(ac.CATALOG["spark"], shared), shared)
        self.assertIsNone(ac.runner_for(ac.CATALOG["spark"], None))
        self.assertIs(type(ac.runner_for(ac.CATALOG["opus"], shared)), job.ClaudeAuthoringAdapter)
        self.assertIsNone(ac.runner_for(ac.CATALOG["none"], shared))


class _Writer(FakeAuthoringRunner):
    def __init__(self, **kwargs):
        super().__init__(minutes_text=VALID_MINUTES_A, **kwargs)
        self.argvs = []

    def run(self, argv, *args, **kwargs):
        self.argvs.append(argv)
        return super().run([argv[0], "run", "prompt", "--agent"], *args, **kwargs)


class TeamServer(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runner = _Writer()
        self.server = RecordingServer("127.0.0.1", 0, self.root, authoring_runner=self.runner, bind=False)
        self.addCleanup(self.server.server_close)

    def session(self, author_model, project="P"):
        session = self.server.session_manager.create_session(
            title="합성 회의", project=project, author_model=author_model)
        session.stop(duration_seconds=60)
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        session.save_memo_blocks([{"id": "b1", "text": "합성 메모", "audio_sec": 10}])
        return session

    def run_job(self, session, **kwargs):
        job_id = f"j{len(list(self.root.rglob('j*.json')))}_{session.session_id}"
        self.server.job_store.create(job_id, session.session_id, "minutes", {})
        self.server.run_minutes_job(job_id, session.session_id, False, None, None, **kwargs)
        return self.server.job_store.load(job_id)

    def test_row_a2_an_unresolved_choice_sends_nothing(self):
        for stored, items in (("gpt", {}), ("opus", {"opus": {"on": False}})):
            for memo_only in (False, True):
                with self.subTest(stored=stored, memo_only=memo_only):
                    settings(self.root, **items)
                    session = self.session(stored)
                    with mock.patch.object(self.server, "_run_transcribe_process",
                                           side_effect=AssertionError("no voice leaves")), \
                            mock.patch("realminute.recording.server.authoring_reference",
                                       side_effect=AssertionError("no search query leaves")), \
                            mock.patch.object(ac, "build_authoring_runner_for",
                                              side_effect=AssertionError("no runner")):
                        done = self.run_job(session, memo_only=memo_only)
                    self.assertEqual((done["stage"], done["error"]), ("failed", ac.CHOOSE_AGAIN))
                    self.assertEqual(self.runner.argvs, [])
                    self.assertTrue(session.audio_path.is_file())

    def test_row_a7_transcribing_again_ignores_the_choice(self):
        heard = subprocess.CompletedProcess([], 1, "", "synthetic failure")
        with mock.patch.object(self.server, "_run_transcribe_process", return_value=heard) as transcribe:
            done = self.run_job(self.session("gpt"), operation="transcript_only")
        transcribe.assert_called_once()
        self.assertNotEqual(done["error"], ac.CHOOSE_AGAIN)
        self.assertEqual(self.runner.argvs, [])

    def test_excerpts_off_uses_isolated_writing_revising_answering_and_reviewing(self):
        for chosen in ("spark", "opus"):
            with self.subTest(chosen):
                settings(self.root)
                session = self.session(chosen)
                self.server.job_store.create("ask_" + chosen, session.session_id, "minutes", {})
                self.server.job_store.update("ask_" + chosen, stage="awaiting_answer", result={})
                settings(self.root, **{chosen: {"excerpts": False}})

                def complete(tool, env, system, material, send, **kw):
                    should_cancel, still_on = send.should_cancel, send.permit.allowed
                    self.assertIsNone(kw.get("source"))
                    return ISOLATED_MINUTES

                with mock.patch.object(self.server, "_run_transcribe_process",
                                       side_effect=AssertionError("no voice leaves")), \
                        mock.patch("realminute.recording.server.authoring_reference",
                                   side_effect=AssertionError("no search query leaves")), \
                        mock.patch.object(ac, "build_authoring_runner_for",
                                          side_effect=AssertionError("no legacy runner")), \
                        mock.patch.object(desktop_cli, "write", side_effect=complete) as isolated:
                    done = self.run_job(session, memo_only=True)
                    self.server.job_store.create("revise_" + chosen, session.session_id, "minutes", {})
                    self.server.run_revise_job("revise_" + chosen, session.session_id, "고쳐 주세요", None)
                    self.server.job_store.create("review_" + chosen, session.session_id, "minutes", {})
                    self.server.run_review_only_job("review_" + chosen, session.session_id, 1, "sha")
                    self.server.resume_minutes_job("ask_" + chosen, [{"id": "q1", "answer": "네"}])
                self.assertIn(done["stage"], ("review_pending", "completed"), done["error"])
                self.assertGreaterEqual(isolated.call_count, 3)
                self.assertEqual(self.runner.argvs, [])

    def test_answer_revision_and_review_are_refused_for_an_unresolved_choice(self):
        session = self.session("spark")
        with MockTranscription():
            self.run_job(session, memo_only=True)
        session = self.server.session_manager.get_session(session.session_id)
        session.author_model = "gpt"
        session._save_metadata()
        self.server.job_store.create("ask", session.session_id, "minutes", {})
        self.server.job_store.update("ask", stage="awaiting_answer", result={})
        for name, call in (
            ("answer", lambda: self.server.resume_minutes_job("ask", [{"id": "q1", "answer": "네"}])),
            ("revise", lambda: self.server.submit_revise_job(session.session_id, "고쳐 주세요")),
            ("review", lambda: self.server.submit_review_only_job(session.session_id, 1)),
        ):
            with self.subTest(name):
                got = call()
                self.assertEqual((got["ok"], got.get("status"), got["error"]), (False, 409, ac.CHOOSE_AGAIN), got)
        self.assertEqual(self.server.job_store.load("ask")["stage"], "awaiting_answer")

    def _reviewed_by(self, stored):
        seen = []

        def review_as(name):
            def review(_self, *args, **kwargs):
                seen.append(name)
                return {"ok": False, "error": "synthetic"}
            return review

        writer = _Writer()
        writer.review = self.runner.review = lambda *a, **k: {"ok": False, "error": "author"}
        with MockTranscription(), \
                mock.patch.object(job.CodexReviewAdapter, "review", review_as("codex")), \
                mock.patch.object(job.ClaudeReviewAdapter, "review", review_as("claude")), \
                mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"), \
                mock.patch.object(ac, "build_authoring_runner_for", return_value=writer):
            done = self.run_job(self.session(stored), memo_only=True)
        self.assertNotEqual(done["stage"], "failed", done)
        return seen

    def test_review_follows_the_choice(self):
        self.assertEqual(self._reviewed_by("opus"), ["claude"])
        self.assertEqual(self._reviewed_by("spark"), ["codex"])

    def _reviews_after(self, then, **writer_args):
        seen = []

        def review_as(name):
            def review(_self, *args, **kwargs):
                seen.append(name)
                return {"ok": False, "error": "synthetic"}
            return review

        writer = _Writer(**writer_args)
        writer.review = self.runner.review = lambda *a, **k: {"ok": False, "error": "author"}
        with MockTranscription(), \
                mock.patch.object(job.CodexReviewAdapter, "review", review_as("codex")), \
                mock.patch.object(job.ClaudeReviewAdapter, "review", review_as("claude")), \
                mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"), \
                mock.patch.object(ac, "build_authoring_runner_for", return_value=writer):
            session = self.session("opus")
            first = self.run_job(session, memo_only=True)
            then(session, first)
        return seen

    def test_an_answered_question_is_still_reviewed_by_the_choice(self):
        def answer(session, first):
            self.assertEqual(first["stage"], "awaiting_answer", first)
            got = self.server.resume_minutes_job(first["job_id"], [{"id": "q1", "answer": "네"}])
            self.assertTrue(got["ok"], got)

        self.assertEqual(self._reviews_after(answer, ask_first=True), ["claude"])

    def test_resuming_only_the_review_still_follows_the_choice(self):
        def review_again(session, first):
            sha = self.server._version_file_sha(self.server.session_manager.get_session(session.session_id), 1)
            self.server.job_store.create("again", session.session_id, "minutes", {})
            self.server.run_review_only_job("again", session.session_id, 1, sha)

        self.assertEqual(self._reviews_after(review_again), ["claude", "claude"])

    def test_row_b1_excerpts_off_keeps_company_documents_back(self):
        for allowed in (True, False):
            with self.subTest(allowed=allowed):
                session = self.session("spark")
                plan = session.session_dir / "inputs" / "weekly_plan.md"
                plan.parent.mkdir(parents=True, exist_ok=True)
                plan.write_text("합성 주간계획", encoding="utf-8")
                self.runner.argvs.clear()
                with MockTranscription(), excerpts(allowed), \
                        mock.patch("realminute.recording.pipeline.prepare_weekly_plan_input", return_value=plan), \
                        mock.patch.object(desktop_cli, "write", return_value=ISOLATED_MINUTES) as isolated, \
                        mock.patch("realminute.recording.server.authoring_reference", return_value="") as search:
                    done = self.run_job(session, memo_only=True)
                self.assertNotEqual(done["stage"], "failed", done)
                self.assertEqual(search.called, allowed)
                copied = session.session_dir.resolve() / ".model-work" / plan.relative_to(session.session_dir)
                self.assertEqual([str(copied) in argv for argv in self.runner.argvs[:1]], [True] if allowed else [])
                self.assertEqual(isolated.called, not allowed)
                self.assertNotIn("합성 주간계획", str(isolated.call_args_list))
                self.assertNotIn(str(plan), str(isolated.call_args_list))
                self.assertNotIn(str(copied), str(isolated.call_args_list))


    def test_row_b1_holds_for_a_later_revision_and_answer(self):
        plan = self.root / "inputs" / "weekly_plan.md"
        plan.parent.mkdir()
        plan.write_text("합성 주간계획", encoding="utf-8")
        session = self.session("spark")
        with MockTranscription():
            self.run_job(session, memo_only=True)
        closed = excerpts(False)
        closed.start()
        self.addCleanup(closed.stop)
        self.server.job_store.create("prior", session.session_id, "minutes", {})
        self.server.job_store.update("prior", stage="review_pending", result={"opencode_session": "with-excerpts"})
        self.runner.argvs.clear()
        self.server.job_store.create("revise", session.session_id, "minutes", {})
        with mock.patch("realminute.recording.server.prepare_weekly_plan_input", return_value=plan), \
                mock.patch.object(desktop_cli, "write", return_value=ISOLATED_MINUTES) as isolated:
            self.server.run_revise_job("revise", session.session_id, "고쳐 주세요", None)
        self.assertEqual(self.runner.argvs, [])
        isolated.assert_not_called()
        self.assertIn("사내 자료를 연결했습니다", self.server.job_store.load("revise")["error"])

        self.server.job_store.create("ask", session.session_id, "minutes", {})
        self.server.job_store.update("ask", stage="awaiting_answer",
                                     result={"pending_resume": {"extra_inputs": [str(plan)]}})
        with mock.patch.object(desktop_cli, "write", return_value=ISOLATED_MINUTES) as isolated:
            got = self.server.resume_minutes_job("ask", [{"id": "q1", "answer": "네"}])
        self.assertTrue(got["ok"], got)
        self.assertEqual(self.runner.argvs, [])
        sent = str(isolated.call_args_list)
        isolated.assert_called()
        self.assertNotIn("합성 주간계획", sent)
        self.assertNotIn(str(plan), sent)
        self.assertNotIn("<기존 회의록>", isolated.call_args_list[0].args[3])

    def test_row_b1_review_gets_no_cited_documents(self):
        cited = self.root / "cited.md"
        cited.write_text("합성 기준 문서", encoding="utf-8")
        for allowed in (True, False):
            with self.subTest(allowed=allowed):
                given = []

                def review(_self, *args, extra_inputs=(), **kwargs):
                    given.extend(extra_inputs)
                    return {"ok": False, "error": "synthetic"}

                self.runner.review = lambda *a, **k: {"ok": False, "error": "author"}
                with MockTranscription(), excerpts(allowed), \
                        mock.patch.object(job.CodexReviewAdapter, "review", review), \
                        mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"), \
                        mock.patch("realminute.recording.pipeline.gate_receipt_source_files", return_value=[cited]):
                    self.run_job(self.session("spark"), memo_only=True)
                self.assertEqual(cited in given, allowed)


if __name__ == "__main__":
    unittest.main()
