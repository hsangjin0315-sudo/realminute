"""#576: the unparameterised full meeting list must slim rows like the paged list.

GET /api/meetings/sessions without search or pagination parameters returned
every chunk receipt (`chunk_index` and friends), so long completed recordings
enlarged each fetch of that endpoint. The paged list already drops those
fields via `slim_list_rows`; this test pins the same shape on the full list
while the single-session detail keeps everything.
"""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from realminute import web
from realminute.recording import RecordingServer

from test_web import _Host


class FullListSlimTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_full_list_omits_internal_fields_but_detail_keeps_them(self):
        headers = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
        status, raw = self.request("POST", "/api/meetings/start",
                                   json.dumps({"title": "Synthetic full list slimming"}).encode(),
                                   headers)
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session"]["session_id"]
        sess = self.backend.session_manager.get_session(sid)
        sess.chunk_index = {str(i): {"len": 10, "sha": "0" * 64} for i in range(50)}
        sess._save_metadata()
        status, raw = self.request("GET", "/api/meetings/sessions")
        self.assertEqual(status, 200, raw)
        rows = [r for r in json.loads(raw)["sessions"] if r["session_id"] == sid]
        self.assertEqual(len(rows), 1)
        for key in web.LIST_ROW_OMIT:
            self.assertNotIn(key, rows[0])
        for key in ("session_id", "status", "chunks_received", "assembled_seq", "chunk_mode", "index"):
            self.assertIn(key, rows[0])
        self.assertIn("queue", rows[0])
        status, raw = self.request("GET", f"/api/meetings/session?id={sid}")
        self.assertEqual(status, 200, raw)
        detail = json.loads(raw)["session"]
        self.assertIn("chunk_index", detail)
        self.assertEqual(len(detail["chunk_index"]), 50)


if __name__ == "__main__":
    unittest.main()
