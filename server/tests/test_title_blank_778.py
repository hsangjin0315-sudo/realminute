#!/usr/bin/env python3
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from realminute.recording.manager import SessionManager


class TestBlankTitle778(unittest.TestCase):
    def test_blank_title_stays_blank_but_session_id_keeps_the_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SessionManager(Path(tmp))
            for blank in ("", "   "):
                with self.subTest(blank=blank):
                    session = mgr.create_session(title=blank, status="preparing")
                    self.assertEqual(session.title, "")
                    self.assertEqual(session.to_dict()["title"], "")
                    self.assertIn("회의", session.session_id)

    def test_whitespace_only_title_is_not_stored_as_a_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SessionManager(Path(tmp))
            session = mgr.create_session(title=None, status="preparing")
            self.assertEqual(session.title, "")

    def test_explicit_title_is_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SessionManager(Path(tmp))
            session = mgr.create_session(title="주간 회의", status="preparing")
            self.assertEqual(session.title, "주간 회의")
            self.assertIn("주간", session.session_id)


if __name__ == "__main__":
    unittest.main()
