#!/usr/bin/env python3
"""Trash (deleted) search applies the same filters as live search (#536)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from realminute.recording import SessionManager


class TestTrashSearchFilters(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(base_dir=Path(self.temp_dir.name) / "sessions")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _trash(self, title, **kwargs):
        session = self.mgr.create_session(title=title, status="completed", **kwargs)
        self.assertTrue(self.mgr.delete_session(session.session_id)["ok"])
        return session.session_id

    def test_query_filters_deleted(self):
        self._trash("Alpha Budget Review")
        beta = self._trash("Beta Picnic Planning")
        items, total = self.mgr.search_sessions(query="Picnic", status="deleted")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["session_id"], beta)
        self.assertEqual(items[0]["title"], "Beta Picnic Planning")

    def test_kind_project_participant_since_and_sort(self):
        self.mgr.create_session(
            title="Old Ops Sync", status="completed", meeting_date="2026-01-05")
        old_sid = self.mgr.list_sessions()[0]["session_id"]
        self.mgr.delete_session(old_sid)
        proj = self.mgr.create_session(
            title="New Project Kickoff", status="completed",
            project="Riverbed", meeting_date="2026-09-20")
        proj.save_participants_text("Acme Corp 김철수")
        proj._save_metadata()
        proj_sid = proj.session_id
        self.mgr.delete_session(proj_sid)

        items, total = self.mgr.search_sessions(status="deleted", kind="project")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["session_id"], proj_sid)

        items, total = self.mgr.search_sessions(status="deleted", project="riverbed")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["session_id"], proj_sid)

        items, total = self.mgr.search_sessions(status="deleted", participant="김철수")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["session_id"], proj_sid)

        items, total = self.mgr.search_sessions(status="deleted", since="2026-06-01")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["session_id"], proj_sid)

        items, total = self.mgr.search_sessions(
            status="deleted", sort="date_asc", limit=1, offset=0)
        self.assertEqual(total, 2)
        self.assertEqual(items[0]["session_id"], old_sid)
        items, total = self.mgr.search_sessions(
            status="deleted", sort="date_asc", limit=1, offset=1)
        self.assertEqual(total, 2)
        self.assertEqual(items[0]["session_id"], proj_sid)


if __name__ == "__main__":
    unittest.main()
