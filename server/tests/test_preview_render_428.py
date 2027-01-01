"""Regression test for #428: preview render failure must not return success with null HTML."""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

from realminute import web
from realminute.recording import RecordingServer


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep test output quiet
        pass

    def _write(self, status, body: bytes, content_type: str, **_kw) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status, payload) -> None:
        self._write(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8")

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


class PreviewRenderFailureTest(unittest.TestCase):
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

    def post_preview(self, session_id, minutes):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("POST", "/api/meetings/minutes/preview",
                     body=json.dumps({"session_id": session_id, "minutes": minutes}).encode(),
                     headers={"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
        conn.close()
        return status, json.loads(raw)

    def test_render_exception_is_a_failure_not_success_with_null_html(self):
        session = self.backend.session_manager.create_session(title="Synthetic preview 428")

        class BoomRender:
            @staticmethod
            def render(_text):
                raise RuntimeError("synthetic render boom")

        class Clean:
            @staticmethod
            def sanitize_html(html):
                return html

        with mock.patch.object(web, "meet_markdown_render", BoomRender), \
                mock.patch.object(web, "meet_security", Clean):
            status, data = self.post_preview(session.session_id, "# Synthetic minutes")

        self.assertEqual(status, 500, data)
        self.assertFalse(data["ok"])
        self.assertIn("error", data)
        self.assertTrue(data["error"], data)
        # Must not look like the old successful null preview.
        self.assertNotIn("html", data)

    def test_sanitize_exception_is_a_failure_not_success_with_null_html(self):
        session = self.backend.session_manager.create_session(title="Synthetic preview 428b")

        class Render:
            @staticmethod
            def render(_text):
                return type("R", (), {"html": "<p>synthetic</p>"})()

        class BoomClean:
            @staticmethod
            def sanitize_html(_html):
                raise RuntimeError("synthetic sanitize boom")

        with mock.patch.object(web, "meet_markdown_render", Render), \
                mock.patch.object(web, "meet_security", BoomClean):
            status, data = self.post_preview(session.session_id, "# Synthetic minutes")

        self.assertEqual(status, 500, data)
        self.assertFalse(data["ok"])
        self.assertTrue(data.get("error"), data)
        self.assertNotIn("html", data)

    def test_successful_preview_still_returns_html(self):
        session = self.backend.session_manager.create_session(title="Synthetic preview 428c")

        class Render:
            @staticmethod
            def render(_text):
                return type("R", (), {"html": "<p>synthetic</p>"})()

        class Clean:
            @staticmethod
            def sanitize_html(html):
                return html

        with mock.patch.object(web, "meet_markdown_render", Render), \
                mock.patch.object(web, "meet_security", Clean):
            status, data = self.post_preview(session.session_id, "# Synthetic minutes")

        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        self.assertEqual(data["html"], "<p>synthetic</p>")


if __name__ == "__main__":
    unittest.main()
