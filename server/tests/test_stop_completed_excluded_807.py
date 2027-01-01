from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from realminute import web
from realminute.recording import RecordingServer
from test_web import _Host


def _recording_post(base_url, path, data, content_type="application/json"):
    url = f"{base_url}{path}"
    body = json.dumps(data).encode("utf-8") if isinstance(data, dict) else data
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": content_type}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


class CompletedExcludedStopMeetingsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls.saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        web._MEET_BACKEND = cls.saved
        cls.tmp.cleanup()

    def _request(self, path, body):
        raw = json.dumps(body).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            conn.request("POST", path, body=raw,
                         headers={"Content-Type": "application/json",
                                  "X-Requested-With": "XMLHttpRequest"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_counted_retry_with_produced_above_total_stays_completed(self):
        session = self.backend.session_manager.create_session(title="Demo 807 meetings")
        for seq in range(2):
            result = session.append_chunk_checked(b"Y" * 32, seq=seq)
            self.assertFalse(result.get("rejected"), result)
        status, payload = self._request("/api/meetings/stop", {
            "session_id": session.session_id, "chunk_total": 2, "chunk_produced": 2})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["session"]["status"], "completed")

        status, payload = self._request("/api/meetings/stop", {
            "session_id": session.session_id, "chunk_total": 2, "chunk_produced": 4})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload.get("ok"))
        self.assertEqual(payload["session"]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
