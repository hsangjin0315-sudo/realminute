from __future__ import annotations

import errno
import http.client
import io
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from realminute import web
from realminute.recording import (
    ATTACHMENT_FILENAME_BYTES_MAX,
    AttachmentNameTooLongError,
    RecordingServer,
    RecordingSession,
    SessionManager,
)

# 122 chars (passes the 200-char check) but ~370 bytes (fails on most filesystems).
KOREAN_NAME = (
    "2026년_메콩_수자원_역량강화_사업_교육_커리큘럼_초안_내부_검토_회의록_첨부자료_최종본_수정반영_완료_"
    * 2 + ".pdf"
)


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

    def do_POST(self):  # noqa: N802
        from urllib.parse import urlparse
        if self._route_meetings_post(urlparse(self.path)):
            return
        self._write_json(404, {"ok": False})


class AttachmentFilenameLimitTest(unittest.TestCase):
    def test_save_rejects_long_multibyte_name_without_touching_disk(self):
        self.assertLessEqual(len(KOREAN_NAME), 200)
        with tempfile.TemporaryDirectory() as tmp:
            session = SessionManager(Path(tmp)).create_session(title="주간 회의")
            with self.assertRaises(AttachmentNameTooLongError):
                session.save_attachment_stream(KOREAN_NAME, lambda n: b"")
            self.assertEqual(session.list_attachments(), [])
            self.assertEqual(list(session.attachment_staging_dir.glob("*.part")), [])

    def test_save_byte_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = SessionManager(Path(tmp)).create_session(title="주간 회의")
            ok_name = "a" * (ATTACHMENT_FILENAME_BYTES_MAX - 4) + ".pdf"
            self.assertEqual(len(ok_name.encode("utf-8")), ATTACHMENT_FILENAME_BYTES_MAX)
            target = session.save_attachment_stream(ok_name, io.BytesIO(b"x"))
            self.assertTrue(target.exists())
            too_long = "a" * (ATTACHMENT_FILENAME_BYTES_MAX - 3) + ".pdf"
            with self.assertRaises(AttachmentNameTooLongError):
                session.save_attachment_stream(too_long, io.BytesIO(b"x"))


class AttachmentFilenameHttpTest(unittest.TestCase):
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

    def _upload(self, session_id, filename, body=b"synthetic attachment"):
        return self.request(
            "POST",
            f"/api/meetings/attachment?session_id={quote(session_id)}&filename={quote(filename)}",
            body=body,
            headers={"Content-Type": "application/octet-stream",
                     "X-Requested-With": "XMLHttpRequest"})

    def test_long_korean_filename_is_400_with_rename_hint(self):
        session = self.backend.session_manager.create_session(title="주간 회의")
        status, raw = self._upload(session.session_id, KOREAN_NAME)
        self.assertEqual(status, 400, raw)
        payload = json.loads(raw)
        self.assertFalse(payload["ok"])
        self.assertIn("너무 깁니다", payload["error"])
        self.assertIn("짧게", payload["error"])
        self.assertNotIn(str(session.session_dir), payload["error"])
        self.assertNotIn(session.session_id, payload["error"])
        self.assertEqual(session.list_attachments(), [])

    def test_empty_and_huge_names_stay_400(self):
        session = self.backend.session_manager.create_session(title="주간 회의")
        for name in ("", "a" * 500 + ".pdf"):
            status, raw = self._upload(session.session_id, name)
            self.assertEqual(status, 400, raw)
            self.assertFalse(json.loads(raw)["ok"])

    def test_enametoolong_from_disk_is_400_without_path(self):
        session = self.backend.session_manager.create_session(title="주간 회의")
        boom = OSError(errno.ENAMETOOLONG, "File name too long")
        with mock.patch.object(RecordingSession, "save_attachment_stream", side_effect=boom):
            status, raw = self._upload(session.session_id, "short.pdf")
        self.assertEqual(status, 400, raw)
        payload = json.loads(raw)
        self.assertIn("너무 깁니다", payload["error"])
        self.assertNotIn(str(session.session_dir), payload["error"])

    def test_other_oserror_stays_500(self):
        session = self.backend.session_manager.create_session(title="주간 회의")
        boom = OSError(errno.EIO, "synthetic disk failure")
        with mock.patch.object(RecordingSession, "save_attachment_stream", side_effect=boom):
            status, raw = self._upload(session.session_id, "short.pdf")
        self.assertEqual(status, 500, raw)


if __name__ == "__main__":
    unittest.main()
