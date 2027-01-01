from __future__ import annotations

import json
import subprocess
import unittest
from unittest import mock

from realminute import authoring_choices as ac
from realminute import job, press
from reference_consent_fixture import reference_consent_given
from realminute.recording import RecordingServer
import test_authoring_choices
from test_authoring_choices import settings
from test_recording import MockTranscription

SPARK = {"choice": "spark", "sends_to": ["opencode", "codex", "gemini"]}
OPUS = {"choice": "opus", "sends_to": ["claude", "gemini"]}


class Table(unittest.TestCase):
    setUp = test_authoring_choices.ResolveTable.setUp

    def told(self, shown, *, stored="spark", write=True, transcribe=True, required=True):
        with mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"):
            return press.refusal(self.root, stored, shown, write=write, transcribe=transcribe, required=required)

    def test_rows(self):
        for row, shown, kwargs, want in (
            ("A1 no press", None, {}, press.NEEDS_PRESS),
            ("A1 before the switch", None, {"required": False}, None),
            ("A3 other choice", OPUS, {}, press.CHANGED_PLACES),
            ("A3 review place missing", {"choice": "spark", "sends_to": ["opencode", "gemini"]}, {}, press.CHANGED_PLACES),
            ("A3 voice place missing", {"choice": "spark", "sends_to": ["opencode", "codex"]}, {}, press.CHANGED_PLACES),
            ("A3 extra place", {"choice": "spark", "sends_to": SPARK["sends_to"] + ["claude"]}, {}, press.CHANGED_PLACES),
            ("A3 malformed", {"choice": "spark", "sends_to": "codex"}, {}, press.CHANGED_PLACES),
            ("A3 nothing shown", {}, {}, press.CHANGED_PLACES),
            ("A4 same", SPARK, {}, None),
            ("A4 transcript already there", {"choice": "spark", "sends_to": ["opencode", "codex"]},
             {"transcribe": False}, None),
            ("A7 only the voice place counts", {"sends_to": ["gemini"]}, {"write": False, "stored": "gpt"}, None),
            ("A7 voice place missing", SPARK | {"sends_to": ["opencode"]}, {"write": False}, press.CHANGED_PLACES),
            ("A2 unresolved", SPARK, {"stored": "gpt"}, ac.CHOOSE_AGAIN),
        ):
            with self.subTest(row):
                self.assertEqual(self.told(shown, **kwargs), want)

    def test_spark_names_claude_when_the_runner_switch_picks_it(self):
        with mock.patch.object(job, "MINUTES_RUNNER", "claude"), \
                mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"):
            self.assertEqual(press.writer_places("spark"), {"claude", "codex"})


class Server(unittest.TestCase):
    session = test_authoring_choices.TeamServer.session
    run_job = test_authoring_choices.TeamServer.run_job

    def setUp(self):
        for patch in (mock.patch.object(RecordingServer, "always_needs_press", True),
                      mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex")):
            patch.start()
            self.addCleanup(patch.stop)
        test_authoring_choices.TeamServer.setUp(self)
        self.runner.review = lambda *a, **k: {"ok": False, "error": "author"}
        self.reviews = []
        patch = mock.patch.object(job.CodexReviewAdapter, "review",
                                  lambda *a, **k: self.reviews.append(1) or {"ok": False, "error": "synthetic"})
        patch.start()
        self.addCleanup(patch.stop)

    def nothing_leaves(self):
        return (mock.patch.object(self.server, "_run_transcribe_process", side_effect=AssertionError("voice left")),
                mock.patch("realminute.recording.server.authoring_reference",
                           side_effect=AssertionError("query left")))

    def test_without_a_press_no_job_calls_out(self):
        for kwargs in ({}, {"memo_only": True}, {"operation": "transcript_only"}, {"operation": "author_only"}):
            with self.subTest(**kwargs):
                session = self.session("spark")
                voice, query = self.nothing_leaves()
                with voice, query:
                    done = self.run_job(session, **kwargs)
                self.assertEqual((done["stage"], done["error"]), ("failed", press.NEEDS_PRESS))
                self.assertEqual((self.runner.argvs, self.reviews), ([], []))
                self.assertTrue(session.audio_path.is_file())

    def test_a_matching_press_writes_and_reviews(self):
        with MockTranscription():
            done = self.run_job(self.session("spark"), memo_only=True, press=SPARK)
        self.assertEqual(done["stage"], "review_pending", done)
        self.assertEqual((len(self.runner.argvs), len(self.reviews)), (1, 1))

    def test_a_place_that_changed_while_writing_gets_no_review(self):
        real = self.runner.run

        def run(*args, **kwargs):
            job.MINUTES_REVIEW_RUNNER = "opus"
            return real(*args, **kwargs)

        self.runner.run = run
        with MockTranscription():
            done = self.run_job(self.session("spark"), memo_only=True, press=SPARK)
        self.assertEqual(self.reviews, [])
        self.assertEqual(done["result"]["review"]["error"], press.CHANGED_PLACES)

    def test_a_choice_changed_before_writing_gets_nothing(self):
        session = self.session("spark")
        with MockTranscription():
            done = self.run_job(session, memo_only=True, press=OPUS)
        self.assertEqual((done["stage"], done["error"], self.runner.argvs),
                         ("failed", press.CHANGED_PLACES, []))

    def test_answer_revision_and_review_need_a_press(self):
        session = self.session("spark")
        with MockTranscription():
            self.run_job(session, memo_only=True, press=SPARK)
        self.server.job_store.create("ask", session.session_id, "minutes", {})
        self.server.job_store.update("ask", stage="awaiting_answer", result={})
        self.runner.argvs.clear()
        for name, call in (
            ("answer", lambda: self.server.resume_minutes_job("ask", [{"id": "q1", "answer": "네"}])),
            ("revise", lambda: self.server.submit_revise_job(session.session_id, "고쳐 주세요")),
            ("review", lambda: self.server.submit_review_only_job(session.session_id, 1)),
        ):
            with self.subTest(name):
                got = call()
                self.assertEqual((got["ok"], got.get("status"), got["error"]), (False, 409, press.NEEDS_PRESS), got)
        self.assertEqual(self.runner.argvs, [])
        self.assertEqual(self.server.job_store.load("ask")["stage"], "awaiting_answer")


class ChoiceChangedWhileComparing(unittest.TestCase):
    session = test_authoring_choices.TeamServer.session
    run_job = test_authoring_choices.TeamServer.run_job
    setUp = Server.setUp

    def opus_runner(self):
        patch = mock.patch.object(ac, "build_authoring_runner_for")
        self.addCleanup(patch.stop)
        return patch.start()

    def test_a_change_after_the_comparison_keeps_the_compared_writer(self):
        session = self.session("spark")

        def saved_meanwhile(found):
            session.author_model = "opus"
            return ("", "")

        opus = self.opus_runner()
        with MockTranscription(), mock.patch("realminute.recording.server.project_identity", saved_meanwhile):
            self.run_job(session, memo_only=True, press=SPARK)
        opus.assert_not_called()
        self.assertEqual(len(self.runner.argvs), 1)

    def test_a_change_before_the_comparison_sends_nothing(self):
        session = self.session("spark")
        with MockTranscription():
            self.run_job(session, memo_only=True, press=SPARK)
        store = self.server.job_store
        real = self.server._refusal

        def saved_just_before(found, *args, **kwargs):
            found.author_model = "spark"
            return real(found, *args, **kwargs)

        def answer():
            store.create("ask", session.session_id, "minutes", {})
            store.update("ask", stage="awaiting_answer", result={})
            self.server.resume_minutes_job("ask", [{"id": "q1", "answer": "네"}], press=SPARK)

        def revise():
            store.create("revise", session.session_id, "minutes", {})
            self.server.run_revise_job("revise", session.session_id, "고쳐 주세요", None, press=SPARK)

        def review():
            sha = self.server._reviewable_version_record(self.server.session_manager.get_session_for_write(
                session.session_id), 1)[0]["sha256"]
            store.create("review", session.session_id, "minutes", {})
            self.server.run_review_only_job("review", session.session_id, 1, sha, press=SPARK)

        for name, call in (("answer", answer), ("revise", revise), ("review", review)):
            with self.subTest(name):
                opus = self.opus_runner()
                self.runner.argvs.clear()
                self.reviews.clear()
                self.server.session_manager.get_session_for_write(session.session_id).author_model = "opus"
                with mock.patch.object(self.server, "_refusal", saved_just_before):
                    call()
                opus.assert_not_called()
                self.assertEqual((self.runner.argvs, self.reviews), ([], []))


class Relay(unittest.TestCase):
    def test_a_stored_or_relayed_request_cannot_carry_a_press(self):
        from realminute import intake
        self.assertNotIn("author_choice", intake.FOLLOW_UP_FIELDS["/api/meetings/transcribe"])


if __name__ == "__main__":
    unittest.main()
