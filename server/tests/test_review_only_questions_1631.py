from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import realminute.job as _job_env
from realminute.fake_models import FakeReviewRunner
from realminute.recording import RecordingServer, SessionManager
from reference_consent_fixture import reference_consent_given
from test_recording import MockTranscription, VALID_MINUTES_A


_saved_review_runner_env = None


def setUpModule():
    global _saved_review_runner_env
    _saved_review_runner_env = _job_env.MINUTES_REVIEW_RUNNER
    _job_env.MINUTES_REVIEW_RUNNER = ""


def tearDownModule():
    _job_env.MINUTES_REVIEW_RUNNER = _saved_review_runner_env


class QuestionEmittingReview(FakeReviewRunner):
    def review(self, bundle_path, *args, **kwargs):
        result = super().review(bundle_path, *args, **kwargs)
        (Path(bundle_path).parent / "minutes/pending_questions.json").write_text(
            json.dumps({"questions": [{"id": "q9", "question": "When is the meeting?"}]}),
            encoding="utf-8",
        )
        return result


class TestReviewOnlyQuestionReconciliation(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _unreviewed_version(self, server, session):
        server.job_store.create("setup_job", session.session_id, "minutes", {})
        with MockTranscription():
            server.run_minutes_job(
                job_id="setup_job", session_id=session.session_id, dry_run=False,
                profile=None, meeting_date=None, reuse_transcript=False,
            )
        server.authoring_runner.review_fail = True
        server.job_store.create("setup_revise", session.session_id, "minutes", {})
        server.run_revise_job("setup_revise", session.session_id, "reword a heading", None)
        server.authoring_runner.review_fail = False
        versions = [
            int(d.name[1:]) for d in (session.session_dir / "minutes").iterdir()
            if d.is_dir() and d.name[1:].isdigit()
            and ((session.session_dir / "minutes" / d.name / "minutes.md").is_file())
        ]
        return max(versions)

    def test_recovered_review_questions_reach_session_and_result(self):
        session = self.mgr.create_session(title="recovery questions", project="IKCA")
        session.add_note(seconds=10.0, text="budget review")
        session.stop(duration_seconds=60.0)
        server = RecordingServer(
            "127.0.0.1", 0, self.base_dir,
            authoring_runner=FakeReviewRunner(minutes_text=VALID_MINUTES_A),
            bind=False)
        try:
            target = self._unreviewed_version(server, session)
            server.authoring_runner = QuestionEmittingReview(minutes_text=VALID_MINUTES_A)
            server.job_store.create("recover_job", session.session_id, "minutes", {})
            server.run_review_only_job(
                "recover_job", session.session_id, target,
                server._version_file_sha(session, target))
            record = server.job_store.load("recover_job")
            self.assertEqual(record["stage"], "awaiting_answer")
            result = record["result"]
            self.assertEqual([q["id"] for q in result["questions"]], ["q9"])
            self.assertEqual(result["review_stage"], "awaiting_answer")
            live = server.session_manager.get_session(session.session_id)
            self.assertEqual(live.review_stage, "awaiting_answer")
            self.assertEqual([q["id"] for q in live.pending_questions], ["q9"])
            self.assertEqual(live.pending_questions_version, result["minutes_version"])
            self.assertIsNotNone(server.job_store.find_active(session.session_id, "minutes"))
            resumed = server.dismiss_minutes_questions(session.session_id)
            self.assertTrue(resumed["ok"])
            self.assertEqual(resumed["stage"], "review_pending")
        finally:
            server.shutdown()

    def test_recovered_review_after_answered_round_keeps_single_round(self):
        session = self.mgr.create_session(title="recovery after answer", project="IKCA")
        session.add_note(seconds=10.0, text="budget review")
        session.stop(duration_seconds=60.0)
        asking = FakeReviewRunner(minutes_text=VALID_MINUTES_A, ask_with_files=True)
        server = RecordingServer(
            "127.0.0.1", 0, self.base_dir, authoring_runner=asking, bind=False)
        try:
            server.job_store.create("first_job", session.session_id, "minutes", {})
            with MockTranscription():
                server.run_minutes_job(
                    job_id="first_job", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            self.assertEqual(server.job_store.load("first_job")["stage"], "awaiting_answer")
            asking._ask_with_files = False
            self.assertTrue(server.resume_minutes_job(
                "first_job", [{"id": "q1", "answer": "2026-09-22"}])["ok"])
            self.assertEqual(server.job_store.load("first_job")["stage"], "review_pending")
            server.authoring_runner.review_fail = True
            server.job_store.create("second_revise", session.session_id, "minutes", {})
            server.run_revise_job("second_revise", session.session_id, "reword a heading", None)
            server.authoring_runner.review_fail = False
            stored = server.session_manager.get_session(session.session_id)
            versions = [
                int(d.name[1:]) for d in (stored.session_dir / "minutes").iterdir()
                if d.is_dir() and d.name[1:].isdigit()
                and ((stored.session_dir / "minutes" / d.name / "minutes.md").is_file())]
            target = max(versions)
            server.authoring_runner = QuestionEmittingReview(minutes_text=VALID_MINUTES_A)
            server.job_store.create("recover_job", session.session_id, "minutes", {})
            server.run_review_only_job(
                "recover_job", session.session_id, target,
                server._version_file_sha(stored, target))
            record = server.job_store.load("recover_job")
            self.assertEqual(record["stage"], "review_pending")
            self.assertEqual(record["result"]["questions"], [])
            live = server.session_manager.get_session(session.session_id)
            self.assertEqual(live.pending_questions, [])
            self.assertEqual(
                json.loads((stored.session_dir / "minutes/pending_questions.json").read_text()),
                {"questions": []})
        finally:
            server.shutdown()
