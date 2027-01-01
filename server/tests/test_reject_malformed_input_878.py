from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from realminute import web
from realminute.recording import RecordingServer


class MeetMalformedInput878Test(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer(
            "127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False
        )
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host878)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_address[1], timeout=10
        )
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_meet_chunk_without_seq_is_400(self):
        from urllib.parse import quote

        sess = self.backend.session_manager.create_session(title="seq 회의")
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/octet-stream",
        }
        status, raw = self.request(
            "POST",
            f"/api/meetings/chunk?session_id={quote(sess.session_id)}",
            body=b"WRONG",
            headers=headers,
        )
        self.assertEqual(status, 400, raw)
        self.assertFalse(json.loads(raw).get("ok"))
        self.assertEqual(sess.chunks_received, 0)
        status, raw = self.request(
            "POST",
            f"/api/meetings/chunk?session_id={quote(sess.session_id)}&seq=0",
            body=b"RIGHT",
            headers=headers,
        )
        self.assertEqual(status, 200, raw)
        self.assertEqual(sess.audio_path.read_bytes(), b"RIGHT")

    def test_meet_stop_nan_duration_is_400(self):
        sess = self.backend.session_manager.create_session(title="NaN 회의")
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/json",
        }
        raw = ('{"session_id": "%s", "duration_seconds": NaN}' % sess.session_id).encode()
        status, data = self.request("POST", "/api/meetings/stop", body=raw, headers=headers)
        self.assertEqual(status, 400, data)
        self.assertFalse(json.loads(data).get("ok"))
        self.assertEqual(sess.status, "recording")


class _Host878(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _write(self, status, body: bytes, content_type: str, **_kw) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status, payload) -> None:
        self._write(
            status,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _write_html(self, status, html: str, **_kw) -> None:
        self._write(status, html.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query or "", keep_blank_values=True)
        if self._route_meetings_get(parsed.path, params, parsed):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_POST(self):  # noqa: N802
        if self._route_meetings_post(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


if __name__ == "__main__":
    unittest.main()
