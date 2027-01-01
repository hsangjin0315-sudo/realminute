from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

import test_access
import test_access_rollout as rollout
from realminute import access, job, markdown_context, publish


class _WikiFolder:
    projects_dir = "projects"

    def __init__(self, root):
        self.root = Path(root)

    def list_projects(self):
        return {"projects": [{"id": "p1", "name": "Demo project"}]}

    def get_project(self, project_id):
        return {"id": project_id, "past_minutes": sorted(f"meetings/{p.name}" for p in self.root.glob("meetings/*.md"))}


class ReferenceAudienceTest(rollout.RolloutCase):
    def setUp(self):
        super().setUp()
        wiki = tempfile.TemporaryDirectory()
        self.addCleanup(wiki.cleanup)
        self.wiki = Path(wiki.name).resolve()
        (self.wiki / "meetings").mkdir()
        for patch in (
            mock.patch.dict(os.environ, {"MINUTES_PROJECT_REGISTRY": "markdown",
                                         "MINUTES_MARKDOWN_ROOT": str(self.wiki),
                                         "MINUTES_REFERENCE_DIRS": str(self.root())}),
            mock.patch.object(markdown_context, "_build_adapter", _WikiFolder),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        access.change_projects(self.root(), lambda data: data["projects"].update(
            p1={"members": rollout.ids("seojin", "minho")}))

    def meeting(self, marker, **project):
        sid = self.prepare("seojin", **project)
        session_dir = Path(self.backend.session_manager.get_session(sid).session_dir)
        version = session_dir / "minutes" / "v1"
        version.mkdir(parents=True)
        (version / "minutes.md").write_text(test_access.MINUTES + f"\n{marker}\n", encoding="utf-8")
        (version.parent / "index.json").write_text(json.dumps({"current_version": 1}), encoding="utf-8")
        return sid, session_dir

    def publish(self, sid, session_dir):
        def write(request, checkpoint):
            shutil.copy(request["staged_path"], self.wiki / "meetings" / "published.md")
            return {"state": "done", "result": {}}

        snapshot = publish.build_snapshot(session_dir, sid, 1, "record", "일반 회의")["snapshot"]
        state = publish._load_state(session_dir)
        state["records"]["r1"] = publish._new_record("r1", snapshot)
        publish._save_state(session_dir, state)
        return publish.run_once(session_dir, "r1", mock.Mock(publish=write))["record"].get("block")

    def test_writing_reads_only_the_minutes_everyone_may_read(self):
        in_p1 = {"project": "Demo project", "project_source": "fixed", "project_id": "p1"}
        shared = self.meeting("SHARED-MARKER", **in_p1)
        private = self.meeting("PRIVATE-MARKER", project_source="etc")
        self.assertIsNone(self.publish(*shared))
        self.assertEqual("private_meeting", self.publish(*private))

        _, current = self.meeting("CURRENT-MARKER", **in_p1)
        meta = json.loads((current / "metadata.json").read_text(encoding="utf-8"))
        prompt = job.build_prompt_text(job.profile_for_audience(job.DEFAULT_AUDIENCE), meta, 2, session_dir=current)
        documents = job._model_documents(current)
        files = [str(path) for path in job.review_reference_folders(meta, current) if path.is_file()]
        folders = [path for path in (*documents.originals, *job.review_reference_folders(meta, current)) if path.is_dir()]
        argv = " ".join(map(str, job.build_claude_authoring_argv(
            current / "transcription_bundle.json", dict(job.DEFAULT_PROFILE), meta, current)))

        self.assertEqual(1, len(files), files)
        self.assertIn("SHARED-MARKER", Path(files[-1]).read_text(encoding="utf-8"))
        self.assertIn(files[-1], prompt)
        readable = [p.read_text(encoding="utf-8", errors="ignore") for p in self.wiki.rglob("*.md")]
        self.assertNotIn("PRIVATE-MARKER", "".join(readable))
        for other in (shared[1], private[1]):
            self.assertNotIn(other.name, prompt)
            self.assertNotIn(other.name, argv.replace(files[-1], ""))
            self.assertFalse([f for f in folders if other.is_relative_to(f)], folders)
