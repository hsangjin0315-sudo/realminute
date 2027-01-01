#!/usr/bin/env python3
"""Same-second delete of a re-created same-title meeting keeps its own trash entry (#629)."""
from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute.recording.inputs import _trash_deletion_time
from realminute.recording.manager import SessionManager


class TestTrashCollision629(unittest.TestCase):
    def test_recreated_same_title_same_second_deletes_to_own_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SessionManager(Path(tmp))
            frozen = datetime.datetime(2026, 10, 22, 15, 33, 0)
            with mock.patch("realminute.recording.manager.datetime") as dt:
                dt.datetime.now.return_value = frozen
                dt.timedelta = datetime.timedelta
                dt.timezone = datetime.timezone
                s1 = mgr.create_session(title="주간 회의")
                self.assertTrue(mgr.delete_session(s1.session_id)["ok"])
                s2 = mgr.create_session(title="주간 회의")
                self.assertEqual(s2.session_id, s1.session_id)
                r2 = mgr.delete_session(s2.session_id)
                self.assertTrue(r2["ok"], r2)
            entries = sorted((Path(tmp) / "_trash").glob(f"{s1.session_id}__*"))
            self.assertEqual(len(entries), 2)
            self.assertNotEqual(entries[0].name, entries[1].name)
            self.assertNotIn(s1.session_id, mgr.sessions)

    def test_suffixed_trash_name_keeps_deletion_time(self):
        entry = Path("/tmp/_trash/example__20261022T153300-1")
        self.assertEqual(
            _trash_deletion_time(entry),
            datetime.datetime(2026, 10, 22, 15, 33, 0),
        )


if __name__ == "__main__":
    unittest.main()
