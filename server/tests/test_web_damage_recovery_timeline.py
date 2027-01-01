from __future__ import annotations

import datetime
import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

from realminute import web
from realminute.recording import RecordingServer, SessionManager
from test_web import _Host


class DamageRecoveryTimelineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base_dir = Path(cls.tmp.name) / "recordings"
        cls.backend = RecordingServer("127.0.0.1", 0, cls.base_dir, bind=False)
        cls.saved_backend = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        web._MEET_BACKEND = cls.saved_backend
        cls.tmp.cleanup()

    def request(self, path, body, *, binary=False):
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/octet-stream" if binary else "application/json",
        }
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            conn.request("POST", path, body=body if binary else json.dumps(body).encode(), headers=headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_replayed_audio_keeps_its_duration_bytes_and_metadata_after_stop_retry_and_reload(self):
        for timeline_seconds, expected_duration in ((0, 0), (120, 120)):
            with self.subTest(timeline_seconds=timeline_seconds):
                received_at = datetime.datetime.now().replace(microsecond=0)
                started_at = (received_at - datetime.timedelta(seconds=timeline_seconds)).astimezone().isoformat()
                status, started = self.request("/api/meetings/start", {
                    "title": "합성 음성 복구", "title_ui_snapshot": "합성 음성 복구",
                    "recording_started_at": started_at, "mime_type": "audio/webm",
                })
                self.assertEqual(status, 200, started)
                sid = started["session_id"]
                original = (b"synthetic original chunk zero", b"synthetic original chunk one")
                for seq, audio in enumerate(original):
                    query = urlencode({"session_id": sid, "seq": seq})
                    status, receipt = self.request(f"/api/meetings/chunk?{query}", audio, binary=True)
                    self.assertEqual(status, 200, receipt)
                session = self.backend.session_manager.get_session(sid)
                session.last_chunk_at = received_at.isoformat()
                session.last_audio_at = received_at.isoformat()
                body = {"session_id": sid, "duration_seconds": 120, "chunk_total": 2, "chunk_produced": 2}
                status, stopped = self.request("/api/meetings/stop", body)
                self.assertEqual(status, 200, stopped)
                self.assertTrue(stopped["ok"])
                self.assertNotIn("audio_damaged", stopped)
                self.assertEqual(stopped["session"]["session_id"], sid)
                self.assertEqual(stopped["session"]["status"], "completed")
                self.assertEqual(stopped["session"]["duration_seconds"], expected_duration)
                self.assertEqual(session.audio_path.read_bytes(), b"".join(original))
                status, repeated = self.request("/api/meetings/stop", body)
                self.assertEqual(status, 200, repeated)
                self.assertEqual(repeated["session"]["duration_seconds"], expected_duration)
                reloaded = SessionManager(base_dir=self.base_dir).get_session(sid)
                self.assertIsNotNone(reloaded)
                self.assertEqual(reloaded.audio_path.read_bytes(), b"".join(original))
                self.assertEqual(reloaded.recording_started_at, started_at)
                self.assertEqual(reloaded.duration_seconds, expected_duration)
                self.assertEqual(reloaded.expected_chunks, 2)
                self.assertEqual(reloaded.chunks_received, 2)
                self.assertTrue(reloaded.client_finalized)
                self.assertEqual(reloaded.chunk_gate()["missing"], [])
                self.assertEqual(reloaded.chunk_gate()["unassembled"], [])
