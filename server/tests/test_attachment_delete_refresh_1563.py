from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from realminute.recording.inputs import refresh_session_inputs_bundle

from realminute import web
from realminute.recording import RecordingServer


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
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

    def do_DELETE(self):  # noqa: N802
        if self._route_meetings_delete(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


def _prepare_bundle(session) -> None:
    session.bundle_path.write_text("# base\n\n## [detail]\n", encoding="utf-8")
    (session.session_dir / "transcription_bundle.json").write_text(
        '{"metadata": {}, "segments": [], "notes": [], "context": []}',
        encoding="utf-8")
    assert refresh_session_inputs_bundle(session)


def _text_cache(session, name: str) -> Path:
    cache = session.inputs_dir / "attachment_text" / f"{name}.txt"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text("[head]\n\ncached text\n[tail]\n", encoding="utf-8")
    return cache


class AttachmentDeleteRefreshTest(unittest.TestCase):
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

    def _upload(self, sid, filename, body=b"synthetic reference"):
        return self.request(
            "POST",
            f"/api/meetings/attachment?session_id={quote(sid)}&filename={quote(filename)}",
            body=body,
            headers={"Content-Type": "application/octet-stream",
                     "X-Requested-With": "XMLHttpRequest"})

    def _delete(self, sid, attachment_id):
        return self.request(
            "DELETE", "/api/meetings/attachment",
            body=json.dumps({"session_id": sid,
                             "attachment_id": attachment_id}).encode(),
            headers={"Content-Type": "application/json",
                     "X-Requested-With": "XMLHttpRequest"})

    def test_delete_refreshes_bundle_and_evicts_text_cache(self):
        session = self.backend.session_manager.create_session(title="Synthetic delete refresh")
        status, raw = self._upload(session.session_id, "report.docx")
        self.assertEqual(status, 200, raw)
        _prepare_bundle(session)
        rel = "inputs/attachments/report.docx"
        self.assertIn(rel, session.bundle_path.read_text(encoding="utf-8"))
        cache = _text_cache(session, "report.docx")
        status, raw = self._delete(session.session_id, rel)
        self.assertEqual(status, 200, raw)
        self.assertEqual(session.list_attachments(), [])
        self.assertNotIn(rel, session.bundle_path.read_text(encoding="utf-8"))
        self.assertFalse(cache.exists())

    def test_delete_keeps_other_attachment_entry_and_cache(self):
        session = self.backend.session_manager.create_session(title="Synthetic delete keeps other")
        for name in ("keep.docx", "drop.docx"):
            status, raw = self._upload(session.session_id, name)
            self.assertEqual(status, 200, raw)
        _prepare_bundle(session)
        keep_cache = _text_cache(session, "keep.docx")
        drop_cache = _text_cache(session, "drop.docx")
        status, raw = self._delete(session.session_id, "inputs/attachments/drop.docx")
        self.assertEqual(status, 200, raw)
        self.assertEqual(session.list_attachments(), ["inputs/attachments/keep.docx"])
        bundle = session.bundle_path.read_text(encoding="utf-8")
        self.assertIn("inputs/attachments/keep.docx", bundle)
        self.assertNotIn("inputs/attachments/drop.docx", bundle)
        self.assertTrue(keep_cache.is_file())
        self.assertFalse(drop_cache.exists())

    def test_delete_without_bundle_still_succeeds(self):
        session = self.backend.session_manager.create_session(title="Synthetic delete no bundle")
        status, raw = self._upload(session.session_id, "report.docx")
        self.assertEqual(status, 200, raw)
        status, raw = self._delete(session.session_id, "inputs/attachments/report.docx")
        self.assertEqual(status, 200, raw)
        self.assertEqual(session.list_attachments(), [])


if __name__ == "__main__":
    unittest.main()
