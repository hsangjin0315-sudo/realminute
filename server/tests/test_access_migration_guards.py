from __future__ import annotations

import contextlib
import io
import json
from unittest import mock

from realminute import access
from test_access_rollout import AUDIO, RolloutCase, ids


class MigrationGuardTest(RolloutCase):
    def refuse_without_changes(self, *args):
        def snapshot():
            return {p: p.read_bytes() for p in self.root().rglob("*") if p.is_file()}

        before = snapshot()
        with self.assertRaises(SystemExit) as error, contextlib.redirect_stderr(io.StringIO()):
            self.migrate(*args)
        self.assertEqual(2, error.exception.code)
        self.assertEqual(before, snapshot())

    def interrupt_before_membership(self):
        with mock.patch.object(access, "change_projects", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.migrate()
        (self.root() / self.sid / "metadata.json").write_text("{", encoding="utf-8")

    def test_member_cannot_delete_a_new_meeting_by_a_formerly_unknown_lead(self):
        with self.access_off():
            old = self.prepare("outsider")
        self.migrate()
        self.restart()
        added = {"project_id": "p1", "user": ids("outsider")[0], "member": True}
        self.assertEqual(200, self.request("admin", "POST", "/api/meetings/projects/members", added)[0])
        new = self.prepare("outsider", project="Demo project", project_source="fixed", project_id="p1")
        self.assertEqual(200, self.request("yuna", "GET", f"/api/meetings/access?session_id={old}")[0])
        self.assertEqual(200, self.status("yuna", new))
        self.assertEqual(403, self.request("yuna", "POST", "/api/meetings/delete",
                                           {"session_id": new, "confirm_title": "Demo review"})[0])

    def test_stale_count_after_repair_writes_nothing(self):
        self.refuse_without_changes("--confirm-unreadable", "1")

    def test_refused_resume_keeps_the_other_meeting_private(self):
        private = self.prepare("minho")
        self.interrupt_before_membership()
        self.refuse_without_changes()
        self.refuse_without_changes("--confirm-unreadable", "1")
        self.refuse_without_changes("--confirm-unreadable", "1", "--orphan-owner", ids("outsider")[0])
        self.restart()
        self.assertEqual(404, self.status("yuna", private))

    def test_new_manager_on_resume_is_effective_and_undoable(self):
        self.interrupt_before_membership()
        manager = ids("yuna")[0]
        self.migrate("--confirm-unreadable", "1", "--orphan-owner", manager)
        self.restart()
        self.assertEqual(200, self.status("yuna", self.sid))
        self.cli("undo")
        self.assertNotIn("orphan_owner", access.read_projects(self.root()))
        self.assertEqual(404, self.status("yuna", self.sid))

    def test_expired_damaged_audio_survives_when_its_manager_is_blocked(self):
        folder = self.root() / "_trash" / "20000101_000000_demo__20010101T000000"
        folder.mkdir(parents=True)
        (folder / "metadata.json").write_text("{", encoding="utf-8")
        (folder / "audio.webm").write_bytes(AUDIO)
        manager = ids("yuna")[0]
        self.migrate("--orphan-owner", manager, "--confirm-unreadable", "1")
        grant = self.root() / "_access" / "20000101_000000_demo.json"
        grant.write_text(json.dumps({"grants": [{"role": "none", "user": manager}]}), encoding="utf-8")
        self.assertEqual([], self.backend.sweep_expired_trash())
        self.assertEqual(AUDIO, (folder / "audio.webm").read_bytes())
        grant.unlink()
        self.assertEqual([folder.name], self.backend.sweep_expired_trash())
