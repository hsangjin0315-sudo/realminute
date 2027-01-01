"""Slim session payloads must not embed the per-chunk receipt index.
"""
from __future__ import annotations

import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from meet_http import meet_http
from realminute.recording import RecordingServer

RECEIPTS = 300
MEETINGS = 3


class SessionsPayload556Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.server = RecordingServer("127.0.0.1", 0, Path(cls.temp_dir.name), bind=False)
        mgr = cls.server.session_manager
        cls.sids = []
        for m in range(MEETINGS):
            s = mgr.create_session(title=f"Demo 556 {m}")
            s.chunk_index = {str(i): {"len": 10, "sha": "a" * 64} for i in range(RECEIPTS)}
            s.chunks_received = RECEIPTS
            s._save_metadata()
            cls.sids.append(s.session_id)
        cls.http = meet_http(cls.server)
        cls.call = staticmethod(cls.http.__enter__())

    @classmethod
    def tearDownClass(cls):
        cls.http.__exit__(None, None, None)
        cls.server.shutdown()
        cls.temp_dir.cleanup()

    def test_detail_keeps_full_index(self):
        status, payload = self.call("GET", f"/api/meetings/session?id={urllib.parse.quote(self.sids[0])}")
        self.assertEqual(status, 200)
        detail = payload["session"]
        self.assertEqual(len(detail.get("chunk_index") or {}), RECEIPTS)

    def test_to_dict_default_keeps_index_for_compat(self):
        mgr = self.server.session_manager
        full = mgr.get_session(self.sids[0]).to_dict()
        slim = mgr.get_session(self.sids[0]).to_dict(include_chunk_index=False)
        self.assertEqual(len(full.get("chunk_index") or {}), RECEIPTS)
        self.assertNotIn("chunk_index", slim)
        self.assertEqual(slim["chunks_received"], RECEIPTS)
        listed = mgr.list_sessions(include_chunk_index=False)
        by_id = {r["session_id"]: r for r in listed}
        self.assertNotIn("chunk_index", by_id[self.sids[0]])
        items, _total = mgr.search_sessions(limit=30, offset=0, include_chunk_index=False)
        by_id = {r["session_id"]: r for r in items if isinstance(r, dict)}
        self.assertNotIn("chunk_index", by_id[self.sids[0]])


if __name__ == "__main__":
    unittest.main()
