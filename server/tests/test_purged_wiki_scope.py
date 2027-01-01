from __future__ import annotations

import json
from unittest import mock

import test_access
import test_access_rollout as rollout
from realminute import access, search_scope

A, B, C = rollout.ids("seojin", "minho", "yuna")
DOC = "meetings/2026-01-02_Quiet-merger.md"


class PurgedWikiScopeTest(rollout.RolloutCase):
    def setUp(self):
        super().setUp()
        access.change_projects(self.root(), lambda data: data["projects"].update(
            p1={"members": [A, B]}, p2={"members": [A, C]}))
        self.meeting = self.prepare("seojin", project="Beta", project_source="fixed", project_id="p2")
        ingest = self.root() / self.meeting / "ingest"
        ingest.mkdir()
        (ingest / "state.json").write_text(json.dumps({"records": {}, "applied": [{"id": DOC}]}), encoding="utf-8")
        kb = self.root().parent / "kb"
        (kb / "meetings").mkdir(parents=True)
        (kb / DOC).write_text("synthetic", encoding="utf-8")
        self.kb = kb

    def seen(self):
        found = {}
        for name in ("seojin", "minho", "yuna"):
            scope = search_scope.for_person(test_access.ACCOUNTS[name], self.root())
            found[name] = (scope.shows(DOC), self.kb / DOC not in scope.hidden_under(self.kb))
        return found

    def purge(self):
        self.assertTrue(self.backend.session_manager.delete_session(self.meeting)["ok"])
        for meta in (self.root() / "_trash").glob("*/metadata.json"):
            data = json.loads(meta.read_text(encoding="utf-8"))
            meta.write_text(json.dumps({**data, "purge_after": "2020-01-01T00:00:00"}), encoding="utf-8")
        return self.backend.sweep_expired_trash()

    def test_a_purge_changes_nobodys_view_of_the_wiki_copy(self):
        before = self.seen()
        self.assertEqual((False, False), before["minho"])
        self.assertEqual((True, True), before["yuna"])
        self.assertEqual(1, len(self.purge()))
        self.assertEqual([], list((self.root() / "_trash").iterdir()))
        self.assertEqual(before, self.seen())
        self.assertTrue((self.kb / DOC).is_file())

    def test_a_purge_of_a_damaged_meeting_shows_its_copy_to_nobody_new(self):
        access.set_grant(self.root(), self.meeting, "user", B, "viewer")
        self.assertTrue(self.backend.session_manager.delete_session(self.meeting)["ok"])
        entry = next((self.root() / "_trash").iterdir())
        entry = entry.rename(entry.with_name(f"{self.meeting}__20200101T000000"))
        (entry / "metadata.json").write_text("{", encoding="utf-8")
        before = self.seen()
        self.assertEqual((False, False), before["minho"])
        self.assertEqual(1, len(self.backend.sweep_expired_trash()))
        after = self.seen()
        for name, views in after.items():
            self.assertEqual((False, False), tuple(now and not was for now, was in zip(views, before[name])), name)

    def test_without_access_control_a_purge_keeps_no_record(self):
        with mock.patch.object(access, "enabled", lambda: False):
            self.assertEqual(1, len(self.purge()))
        self.assertFalse((self.root() / "_access" / "_purged").exists())

    def test_what_stays_behind_names_neither_the_meeting_nor_the_document(self):
        self.purge()
        kept = [path.read_text(encoding="utf-8") for path in (self.root() / "_access" / "_purged").iterdir()]
        self.assertEqual(1, len(kept))
        self.assertNotIn(self.meeting, kept[0])
        self.assertNotIn("Quiet-merger", kept[0])

    def test_a_record_that_cannot_be_read_shows_nothing(self):
        self.purge()
        next((self.root() / "_access" / "_purged").iterdir()).write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            search_scope.for_person(test_access.ACCOUNTS["yuna"], self.root())

    def test_a_meeting_is_not_purged_before_the_record_is_kept(self):
        with mock.patch.object(search_scope, "atomic_write_text", side_effect=OSError("disk full")):
            self.assertEqual([], self.purge())
        self.assertEqual(1, len(list((self.root() / "_trash").glob("*/ingest/state.json"))))
        self.assertFalse(self.seen()["minho"][0])
