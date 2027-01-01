#!/usr/bin/env python3
"""Issue 458: the meeting list row must read in-progress while a fresh
minutes job is authoring.

Ordinary flow: record -> stop -> "make minutes" -> transcription finishes ->
authoring runs for minutes. The authoring phase only moved the job record to
stage=authoring and left session.review_stage at "idle" until the pipeline
ended, so GET /api/meetings/session and the list payload carried
review_stage=idle + transcribe_status=completed and the row rendered as a
finished audio-only meeting for the whole authoring run.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace

os.environ["MINUTES_VOCAB_PROVIDER"] = "none"

from realminute.recording import RecordingServer


class TestFreshAuthoringMarksSession458(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = RecordingServer(
            "127.0.0.1", 0, Path(self.tmp.name),
            authoring_runner=SimpleNamespace(), bind=False,
        )
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.session = self.server.session_manager.create_session(
            title="Example authoring row")
        # A stopped 10-minute portal recording whose transcription just finished.
        self.session.status = "completed"
        self.session.duration_seconds = 600.0
        self.session.transcribe_status = "completed"
        self.session.review_stage = "idle"
        self.session._save_metadata()
        self.session.bundle_path.write_text("# Synthetic input\n", encoding="utf-8")
        (self.session.session_dir / "transcription_bundle.json").write_text(
            json.dumps({"segments": [{"text": "Synthetic transcript"}]}), encoding="utf-8")
        patcher = unittest.mock.patch.object(
            self.server, "_hold_for_low_transcript", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run_authoring(self, dry_run=False):
        sid = self.session.session_id
        record = self.server.job_store.create(
            "minutes_%s_458" % sid, sid, "minutes", {"dry_run": dry_run})
        job_id = record["job_id"]
        seen = {}

        def fake_pipeline(**kwargs):
            # What the session metadata says while authoring actually runs.
            seen["review_stage"] = kwargs["session"].review_stage
            seen["job_stage"] = (self.server.job_store.load(job_id) or {}).get("stage")
            return {"review_stage": "review_pending"}

        with unittest.mock.patch(
                "realminute.recording.trigger_meeting_pipeline_integration",
                side_effect=fake_pipeline) as pipeline:
            self.server._run_minutes_authoring_phase(
                job_id, self.session, dry_run=dry_run, profile=None,
                meeting_date=None, output="test fixture output",
                transcript_reused=True, memo_only_used=False, mode="live",
            )
        self.assertEqual(pipeline.call_count, 1)
        return job_id, seen

    def test_authoring_entry_marks_session_before_pipeline_runs(self):
        job_id, seen = self._run_authoring(dry_run=False)
        self.assertEqual(seen["job_stage"], "authoring")
        self.assertEqual(
            seen["review_stage"], "authoring",
            "session metadata must follow the running authoring job, "
            "not stay idle until the pipeline ends")
        reloaded = self.server.session_manager.get_session_for_write(
            self.session.session_id).to_dict()
        self.assertEqual(reloaded["review_stage"], "authoring")
        self.assertEqual(
            json.loads(self.session.meta_path.read_text(encoding="utf-8"))["review_stage"],
            "authoring")
        self.assertEqual(
            (self.server.job_store.load(job_id) or {}).get("stage"), "review_pending")

    def test_dry_run_leaves_session_stage_untouched(self):
        job_id, seen = self._run_authoring(dry_run=True)
        self.assertEqual(seen["review_stage"], "idle")
        self.assertEqual(self.session.review_stage, "idle")


if __name__ == "__main__":
    unittest.main()
