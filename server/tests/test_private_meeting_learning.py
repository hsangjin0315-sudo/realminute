from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import context, job, web
from realminute.recording import RecordingServer, pipeline, trigger_meeting_pipeline_integration
from reference_consent_fixture import reference_consent_given
from test_recording import FakeAuthoringRunner, MockTranscription, VALID_MINUTES_A


class PrivateMeetingLearningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.base), "MINUTES_VOCAB_PROVIDER": "glossary",
            "MINUTES_GLOSSARY_DIR": str(self.base / "glossary")})
        env.start()
        self.addCleanup(env.stop)
        review_runner, job.MINUTES_REVIEW_RUNNER = job.MINUTES_REVIEW_RUNNER, ""
        self.addCleanup(setattr, job, "MINUTES_REVIEW_RUNNER", review_runner)
        self.server = RecordingServer("127.0.0.1", 0, self.base, bind=False)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(web.configure_access, enabled=False)

    def _paths_reaching_glossary(self, access, source, project_id):
        web.configure_access(enabled=access)
        (self.base / "_access").mkdir(exist_ok=True)
        (self.base / "_access" / "projects.json").write_text(
            json.dumps({"projects": {"a": {"members": ["alice"]}}}), encoding="utf-8")
        session = self.server.session_manager.create_session(
            title="데모 회의", project="데모 사업", project_source=source, project_id=project_id,
            owner="alice" if project_id else None)
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)
        with MockTranscription():
            trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A))
        version = session.session_dir / "minutes" / "v1"
        (version / "glossary_learned.json").write_text(
            json.dumps([{"canonical": "Somchai", "kind": "인물"}]), encoding="utf-8")
        glossary = self.base / "glossary"
        reached = []
        for learn in (
            lambda: pipeline._harvest_glossary_for_records(session, [{"version": 1}]),
            lambda: pipeline._harvest_review_glossary(session, 1),
            lambda: self.server.backfill_user_edit(
                session.session_id, 1,
                (version / "minutes.md").read_text(encoding="utf-8").replace("홍길동", "홍길순", 1)),
        ):
            shutil.rmtree(glossary, ignore_errors=True)
            learn()
            reached.append(bool(context.GlossaryStore(glossary).load(include_retired=True)))
        return reached

    def test_private_meeting_learns_nothing(self):
        for source, project_id in (("etc", ""), ("", ""), ("fixed", "")):
            self.assertEqual(self._paths_reaching_glossary(True, source, project_id), [False] * 3, source)

    def test_project_meeting_still_learns(self):
        self.assertEqual(self._paths_reaching_glossary(True, "fixed", "a"), [True] * 3)

    def test_without_access_control_nothing_changes(self):
        self.assertEqual(self._paths_reaching_glossary(False, "etc", ""), [True] * 3)


if __name__ == "__main__":
    unittest.main()
