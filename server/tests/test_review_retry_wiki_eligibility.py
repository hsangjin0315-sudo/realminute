from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import realminute.job as _job_env
import realminute.publish as publish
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


class TestReviewRetryWikiEligibility(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_review_only_retry_leaves_review_pending_eligible_without_canonical_write(self):
        session = self.mgr.create_session(title="review retry meeting", project="IKCA")
        session.add_note(seconds=10.0, text="budget review")
        session.stop(duration_seconds=60.0)
        runner = FakeReviewRunner(minutes_text=VALID_MINUTES_A, review_invalid=True)
        server = RecordingServer(
            "127.0.0.1", 0, self.base_dir, authoring_runner=runner, bind=False)
        try:
            server.job_store.create("first_job", session.session_id, "minutes", {})
            with MockTranscription():
                server.run_minutes_job(
                    job_id="first_job", session_id=session.session_id, dry_run=False,
                    profile={
                        "usage": _job_env.USAGE_VALUES[0],
                        "style": _job_env.STYLE_VALUES[0],
                        "output": _job_env.OUTPUT_VALUES[1],
                    },
                    meeting_date="2026-09-16", reuse_transcript=False,
                )
            first = server.job_store.load("first_job")
            self.assertEqual(first["stage"], "review_pending")
            index = json.loads((session.session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(index["current_version"], 1)
            self.assertEqual(index["versions"][0]["stage"], "review_pending")
            self.assertNotIn("review", index["versions"][0].get("trace") or {})
            self.assertEqual(index["versions"][1]["stage"], "validation_failed")

            def valid_review(bundle_path, profile, meeting_meta, source_record, extra_inputs=(),
                             env=None, should_cancel=None):
                session_dir = Path(bundle_path).parent
                source = int(source_record["version"])
                version = max(int(p.name[1:]) for p in (session_dir / "minutes").iterdir()
                              if p.is_dir() and p.name[1:].isdigit()) + 1
                target = session_dir / "minutes" / f"v{version}" / "minutes.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                text = "# " + str(meeting_meta.get("title") or "") + "\n" + VALID_MINUTES_A.split("\n", 1)[1]
                target.write_text(text, encoding="utf-8")
                return {
                    "ok": True, "report_text": "review report", "review_model": "fake/review",
                    "review_skill_version": "rev-digest", "review_skill_files": ["a.md"],
                    "argv": ["review"], "questions": [],
                    "output_files": [{
                        "version": version, "name": "minutes.md", "kind": "main",
                        "rel": f"minutes/v{version}/minutes.md",
                        "path": str(target.resolve()),
                        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    }],
                }

            runner.review = valid_review
            server.job_store.create("retry_job", session.session_id, "minutes", {"kind": "review_only"})
            server.run_review_only_job(
                "retry_job", session.session_id, 1, server._version_file_sha(session, 1))
            retry = server.job_store.load("retry_job")
            self.assertEqual(retry["stage"], "review_pending")
            result = retry["result"]
            self.assertEqual(result["review_stage"], "review_pending")
            self.assertEqual(result["minutes_version"], 3)
            self.assertFalse(result.get("write_canonical_requested", False))
            self.assertFalse(result.get("canonical_written", False))

            live = server.session_manager.get_session(session.session_id)
            self.assertEqual(live.review_stage, "review_pending")
            self.assertEqual(live.minutes_current_version, 3)
            self.assertFalse(live.canonical_written)
            meta = json.loads((live.session_dir / "metadata.json").read_text(encoding="utf-8"))
            self.assertFalse(meta.get("canonical_written", False))
            index = json.loads((live.session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(index["current_version"], 3)
            current = next(r for r in index["versions"] if r["version"] == 3)
            self.assertEqual(current["stage"], "review_pending")
            self.assertIsInstance(current.get("trace", {}).get("review"), dict)
            self.assertEqual(current["validation_errors"], [])
            self.assertEqual(current["needs_confirmation"], [])

            snapshot = publish.build_snapshot(
                live.session_dir, live.session_id, 3, "record", "IKCA",
                meeting_date="2026-09-16")
            self.assertTrue(snapshot["ok"], snapshot)
            self.assertEqual(
                publish.check_eligibility(live.session_dir, snapshot["snapshot"]),
                (True, [], "ok"),
            )
            self.assertEqual(publish._load_state(live.session_dir)["records"], {})
        finally:
            server.shutdown()
