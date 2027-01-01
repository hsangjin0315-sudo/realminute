#!/usr/bin/env python3
"""Same-second deletions keep chronological restore order past suffix 9 (#629).

Trash entries share one second-precision timestamp with unpadded `-N`
suffixes, so lexical order puts `-9` after `-10`. Restoring must still
recover the latest deletion, and trash listing must lead with it.
"""
from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute.recording.manager import SessionManager


class TestTrashRestoreOrder629(unittest.TestCase):
    def test_restore_recovers_latest_of_eleven_same_second_deletes(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SessionManager(Path(tmp))
            frozen = datetime.datetime(2026, 10, 22, 15, 33, 0)
            with mock.patch("realminute.recording.manager.datetime") as dt:
                dt.datetime.now.return_value = frozen
                dt.timedelta = datetime.timedelta
                dt.timezone = datetime.timezone
                first = mgr.create_session(title="주간 회의", agenda="agenda-0")
                sid = first.session_id
                self.assertTrue(mgr.delete_session(sid)["ok"])
                for i in range(1, 11):
                    s = mgr.create_session(title="주간 회의", agenda=f"agenda-{i}")
                    self.assertEqual(s.session_id, sid)
                    r = mgr.delete_session(s.session_id)
                    self.assertTrue(r["ok"], r)
            entries = list((Path(tmp) / "_trash").glob(f"{sid}__*"))
            self.assertEqual(len(entries), 11)
            self.assertTrue(any(p.name.endswith("-10") for p in entries))
            res = mgr.restore_session(sid)
            self.assertTrue(res["ok"], res)
            restored = mgr.get_session(sid)
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(restored.agenda, "agenda-10")

    def test_list_trash_leads_with_latest_of_eleven_same_second_deletes(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SessionManager(Path(tmp))
            frozen = datetime.datetime(2026, 10, 22, 15, 33, 0)
            with mock.patch("realminute.recording.manager.datetime") as dt:
                dt.datetime.now.return_value = frozen
                dt.timedelta = datetime.timedelta
                dt.timezone = datetime.timezone
                first = mgr.create_session(title="주간 회의", agenda="agenda-0")
                sid = first.session_id
                self.assertTrue(mgr.delete_session(sid)["ok"])
                for i in range(1, 11):
                    s = mgr.create_session(title="주간 회의", agenda=f"agenda-{i}")
                    r = mgr.delete_session(s.session_id)
                    self.assertTrue(r["ok"], r)
            mine = [d for d in mgr.list_trash()
                    if d.get("session_id") == sid]
            self.assertEqual(len(mine), 11)
            self.assertEqual(mine[0].get("agenda"), "agenda-10")
            self.assertEqual(mine[-1].get("agenda"), "agenda-0")


if __name__ == "__main__":
    unittest.main()
