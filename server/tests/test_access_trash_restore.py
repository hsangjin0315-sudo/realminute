from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

from realminute import access, web
from test_access_rollout import AUDIO, GUEST, RolloutCase, ids


class ExpiredRecordingTest(RolloutCase):
    def expired(self, sid, **meta):
        root = self.root() / "_backups" if meta.get("backup_of") else self.root()
        folder = root / "_trash" / f"{sid}__20010101T000000"
        folder.mkdir(parents=True)
        (folder / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        (folder / "audio.webm").write_bytes(AUDIO)
        return folder

    def test_only_the_matching_meeting_has_a_member_who_can_restore_it(self):
        guest = GUEST["id"]
        member = ids("minho")[0]
        meta = dict(owner=guest, created_at="2000-01-01T00:00:00", project_source="fixed", project_id="p1")
        old = self.expired("old", **meta)
        other = self.expired("other", session_id="other", **meta)
        key = access.ownerless_key("old", meta["created_at"], guest)
        access.change_projects(self.root(), lambda data: data.update(
            ownerless=[guest], ownerless_meetings=[key], projects={"p1": {"members": [guest, member]}}))
        with mock.patch.object(web, "_INACTIVE", lambda: [member]):
            self.assertEqual([], self.backend.sweep_expired_trash())
        self.assertEqual(AUDIO, (old / "audio.webm").read_bytes())
        self.assertEqual([old.name], self.backend.sweep_expired_trash())
        self.assertEqual(AUDIO, (other / "audio.webm").read_bytes())

    def test_a_resumed_legacy_migration_does_not_make_the_missing_owner_a_restorer(self):
        lead = ids("outsider")[0]
        entry = self.expired("legacy", session_id="legacy", owner=lead)
        access.change_projects(self.root(), lambda data: data.update(ownerless=[lead], ownerless_meetings=[]))
        self.assertEqual([], self.backend.sweep_expired_trash())
        self.assertEqual(AUDIO, (entry / "audio.webm").read_bytes())
        with mock.patch.object(web, "_PEOPLE", lambda: [{"id": lead, "status": "active"}]):
            self.assertEqual([entry.name], self.backend.sweep_expired_trash())

    def test_unclaimed_handover_requires_a_known_active_admin(self):
        entry = self.expired("unclaimed", handed_to={"id": ""})
        admin = {"id": ids("admin")[0], "status": "active", "groups": ["admins"]}
        self.assertEqual([], self.backend.sweep_expired_trash())
        with mock.patch.object(web, "_PEOPLE", lambda: [admin]):
            with mock.patch.object(web, "_INACTIVE", lambda: [admin["id"]]):
                self.assertEqual([], self.backend.sweep_expired_trash())
            self.assertEqual([entry.name], self.backend.sweep_expired_trash())

    def test_an_occupied_destination_and_an_invalid_owner_both_prevent_purge(self):
        collision = self.expired(self.sid, owner=ids("minho")[0])
        invalid = self.expired("invalid", owner=32)
        for sid, status in ((self.sid, 409), ("invalid", 404)):
            self.assertEqual(status, self.request("minho", "POST", "/api/meetings/restore", {"session_id": sid})[0])
        self.assertEqual([], self.backend.sweep_expired_trash())
        for folder in (collision, invalid):
            self.assertEqual(AUDIO, (folder / "audio.webm").read_bytes())

    def test_backup_owner_can_restore_as_editor_of_the_latest_main(self):
        member = ids("minho")[0]
        access.change_projects(self.root(), lambda data: data.update(
            ownerless=[GUEST["id"]], projects={"p1": {"members": [member]}}))
        for suffix, project in ((9, "p0"), (10, "p1")):
            folder = self.root() / "_trash" / f"main__20990101T000000-{suffix}"
            folder.mkdir(parents=True)
            meta = {"owner": GUEST["id"], "project_source": "fixed", "project_id": project}
            (folder / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        backup = self.expired("backup", owner=member, backup_of="main")
        access.set_grant(self.root(), "main", "user", member, "none")
        self.assertEqual([], self.backend.sweep_expired_trash())
        access.set_grant(self.root(), "main", "user", member, None)
        self.assertEqual([backup.name], self.backend.sweep_expired_trash())

    def test_damaged_entry_is_not_empty_when_its_audio_cannot_be_checked(self):
        entry = self.expired("damaged")
        (entry / "metadata.json").write_text("{", encoding="utf-8")
        stat = Path.stat

        def unavailable(path, *args, **kwargs):
            if path == entry / "audio.webm":
                raise PermissionError
            return stat(path, *args, **kwargs)

        with mock.patch.object(Path, "stat", unavailable):
            self.assertEqual([], self.backend.sweep_expired_trash())
        self.assertEqual(AUDIO, (entry / "audio.webm").read_bytes())
