#!/usr/bin/env python3
from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute.recording.manager import SessionManager


class TestTrashExactId1050(unittest.TestCase):
    def _make_prefixed_pair(self, mgr: SessionManager):
        fixed = datetime.datetime(2026, 11, 4, 8, 30, 0)
        with mock.patch("realminute.recording.manager.datetime") as dt:
            dt.datetime.now.return_value = fixed
            dt.timedelta = datetime.timedelta
            a = mgr.create_session(title="합성회의")
            b = mgr.create_session(title="합성회의__추가")
        self.assertTrue(b.session_id.startswith(a.session_id + "_"))
        self.assertNotEqual(a.session_id, b.session_id)
        return a, b

    def test_restore_shorter_id_returns_own_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mgr = SessionManager(base_dir=base)
            a, b = self._make_prefixed_pair(mgr)
            self.assertTrue(mgr.delete_session(a.session_id)["ok"])
            self.assertTrue(mgr.delete_session(b.session_id)["ok"])

            result = mgr.restore_session(a.session_id)
            self.assertTrue(result["ok"], result)
            restored = mgr.get_session(a.session_id)
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(restored.title, "합성회의")
            self.assertEqual(restored.session_id, a.session_id)

            trash_left = sorted(p.name for p in (base / "_trash").iterdir())
            self.assertEqual(len(trash_left), 1)
            self.assertTrue(trash_left[0].startswith(b.session_id + "__"))

            result_b = mgr.restore_session(b.session_id)
            self.assertTrue(result_b["ok"], result_b)
            restored_b = mgr.get_session(b.session_id)
            self.assertIsNotNone(restored_b)
            assert restored_b is not None
            self.assertEqual(restored_b.title, "합성회의__추가")

    def test_restore_longer_id_leaves_shorter_backup_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mgr = SessionManager(base_dir=base)
            a, b = self._make_prefixed_pair(mgr)
            self.assertTrue(mgr.delete_session(a.session_id)["ok"])
            self.assertTrue(mgr.delete_session(b.session_id)["ok"])

            result = mgr.restore_session(b.session_id)
            self.assertTrue(result["ok"], result)
            restored = mgr.get_session(b.session_id)
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(restored.title, "합성회의__추가")

            trash_left = sorted(p.name for p in (base / "_trash").iterdir())
            self.assertEqual(len(trash_left), 1)
            self.assertTrue(trash_left[0].startswith(a.session_id + "__"))


if __name__ == "__main__":
    unittest.main()
