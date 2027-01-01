#!/usr/bin/env python3
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from realminute.recording import SessionManager


WORD = "메콩강유역협력체결식"


class TestTrashMinutesTitle(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(base_dir=Path(self.temp_dir.name) / "sessions")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write_minutes_title(self, session, title):
        mdir = session.session_dir / "minutes" / "v1"
        mdir.mkdir(parents=True)
        (mdir / "minutes.md").write_text(f"# {title}\n\n본문.\n", encoding="utf-8")
        (session.session_dir / "minutes" / "index.json").write_text(
            json.dumps({"current_version": 1}), encoding="utf-8")
        session._save_metadata()

    def test_trash_keeps_minutes_fallback_title_and_search(self):
        session = self.mgr.create_session(status="completed")
        self._write_minutes_title(session, WORD)
        self.assertEqual(session.display_title(), WORD)

        _, live_total = self.mgr.search_sessions(query="메콩강유역")
        self.assertEqual(live_total, 1)

        self.assertTrue(self.mgr.delete_session(session.session_id)["ok"])

        trash_all, trash_total = self.mgr.search_sessions(status="deleted")
        self.assertEqual(trash_total, 1)
        self.assertEqual(trash_all[0].get("title"), WORD)

        trash_q, trash_q_total = self.mgr.search_sessions(
            query="메콩강유역", status="deleted")
        self.assertEqual(trash_q_total, 1)
        self.assertEqual(trash_q[0].get("title"), WORD)
        self.assertEqual(trash_q[0]["session_id"], session.session_id)

    def test_trash_keeps_explicit_title(self):
        session = self.mgr.create_session(
            title="대조군 " + WORD, status="completed")
        self._write_minutes_title(session, "다른제목")
        _, live_total = self.mgr.search_sessions(query="메콩강유역")
        self.assertEqual(live_total, 1)
        self.assertTrue(self.mgr.delete_session(session.session_id)["ok"])
        items, total = self.mgr.search_sessions(
            query="메콩강유역", status="deleted")
        self.assertEqual(total, 1)
        self.assertEqual(items[0].get("title"), "대조군 " + WORD)

    def test_trash_matches_live_for_legacy_missing_source(self):
        for source in ("missing", "empty"):
            with self.subTest(source=source):
                base = Path(self.temp_dir.name) / f"sessions-{source}"
                mgr = SessionManager(base_dir=base)
                session = mgr.create_session(
                    title="Planning review", status="completed")
                self._write_minutes_title(session, "Budget discussion")
                meta_path = session.session_dir / "metadata.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if source == "missing":
                    meta.pop("title_source", None)
                else:
                    meta["title_source"] = ""
                meta_path.write_text(json.dumps(meta), encoding="utf-8")
                sid = session.session_id
                reloaded = SessionManager(base_dir=base)
                live_session = reloaded.get_session(sid)
                self.assertEqual(live_session.display_title(), "Planning review")
                _, live_hit = reloaded.search_sessions(query="Planning")
                self.assertEqual(live_hit, 1)
                _, live_miss = reloaded.search_sessions(query="Budget")
                self.assertEqual(live_miss, 0)
                self.assertTrue(reloaded.delete_session(sid)["ok"])
                items, total = reloaded.search_sessions(
                    query="Planning", status="deleted")
                self.assertEqual(total, 1)
                self.assertEqual(items[0].get("title"), "Planning review")
                _, missed = reloaded.search_sessions(
                    query="Budget", status="deleted")
                self.assertEqual(missed, 0)


if __name__ == "__main__":
    unittest.main()
