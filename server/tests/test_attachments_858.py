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
from unittest import mock

from realminute import live, web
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


class AttachmentsApiTest(unittest.TestCase):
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

    def test_list_returns_uploaded_attachments(self):
        session = self.backend.session_manager.create_session(title="Synthetic list 858")
        status, raw = self.request("GET", f"/api/meetings/attachments?session_id={session.session_id}")
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["attachments"], [])
        status, raw = self._upload(session.session_id, "agenda.txt")
        self.assertEqual(status, 200, raw)
        status, raw = self.request("GET", f"/api/meetings/attachments?session_id={session.session_id}")
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["session_id"], session.session_id)
        self.assertEqual(payload["attachments"], ["inputs/attachments/agenda.txt"])

    def test_list_unknown_session_is_404(self):
        status, raw = self.request("GET", "/api/meetings/attachments?session_id=no-such-858")
        self.assertEqual(status, 404, raw)

    def test_upload_broadcasts_attachments_to_other_screens(self):
        session = self.backend.session_manager.create_session(title="Synthetic broadcast 858a")
        with mock.patch.object(live.HUB, "broadcast") as broadcast:
            status, raw = self._upload(session.session_id, "brief.txt")
        self.assertEqual(status, 200, raw)
        self.assertEqual(broadcast.call_count, 1)
        message = broadcast.call_args[0][0]
        self.assertEqual(message["t"], "attachments")
        self.assertEqual(message["session_id"], session.session_id)
        self.assertEqual(message["attachments"], ["inputs/attachments/brief.txt"])
        self.assertIn("v", message)

    def test_delete_broadcasts_attachments_to_other_screens(self):
        session = self.backend.session_manager.create_session(title="Synthetic broadcast 858b")
        status, raw = self._upload(session.session_id, "drop.txt")
        self.assertEqual(status, 200, raw)
        with mock.patch.object(live.HUB, "broadcast") as broadcast:
            status, raw = self.request(
                "DELETE", "/api/meetings/attachment",
                body=json.dumps({"session_id": session.session_id,
                                 "attachment_id": "inputs/attachments/drop.txt"}).encode(),
                headers={"Content-Type": "application/json",
                         "X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(status, 200, raw)
        self.assertEqual(broadcast.call_count, 1)
        message = broadcast.call_args[0][0]
        self.assertEqual(message["t"], "attachments")
        self.assertEqual(message["session_id"], session.session_id)
        self.assertEqual(message["attachments"], [])

    def test_download_returns_original_bytes(self):
        session = self.backend.session_manager.create_session(title="Synthetic download 858")
        body = "synthetic download body".encode("utf-8")
        status, raw = self._upload(session.session_id, "source.txt", body=body)
        self.assertEqual(status, 200, raw)
        status, raw = self.request(
            "GET",
            f"/api/meetings/attachment?session_id={quote(session.session_id)}"
            f"&attachment_id={quote('inputs/attachments/source.txt')}")
        self.assertEqual(status, 200, raw)
        self.assertEqual(raw, body)
        korean = "회의 자료.txt"
        status, raw = self._upload(session.session_id, korean, body=body)
        self.assertEqual(status, 200, raw)
        payload = json.loads(raw)
        status, raw = self.request(
            "GET",
            f"/api/meetings/attachment?session_id={quote(session.session_id)}"
            f"&attachment_id={quote(payload['attachment_id'])}")
        self.assertEqual(status, 200, raw)
        self.assertEqual(raw, body)

    def test_download_streams_large_and_empty_files(self):
        session = self.backend.session_manager.create_session(title="Synthetic download 858 large")
        big = bytes(range(256)) * (3 * 1024)
        empty = b""
        for name, body in (("big.bin", big), ("empty.bin", empty)):
            target = session.attachments_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            status, raw = self.request(
                "GET",
                f"/api/meetings/attachment?session_id={quote(session.session_id)}"
                f"&attachment_id={quote('inputs/attachments/' + name)}")
            self.assertEqual(status, 200)
            self.assertEqual(raw, body)

    def test_broadcast_reads_the_list_while_holding_the_version_lock(self):
        session = self.backend.session_manager.create_session(title="Synthetic broadcast 858 lock")
        held = []
        original = session.list_attachments

        def spy():
            held.append(web._ATTACHMENTS_LOCK.locked())
            return original()

        session.list_attachments = spy
        with mock.patch.object(live.HUB, "broadcast"):
            web.MeetingsHandlerMixin._meet_broadcast_attachments(None, session.session_id, session)
        self.assertEqual(held, [True])

    def test_download_missing_file_is_404(self):
        session = self.backend.session_manager.create_session(title="Synthetic download 858 miss")
        status, raw = self.request(
            "GET",
            f"/api/meetings/attachment?session_id={quote(session.session_id)}"
            f"&attachment_id={quote('inputs/attachments/absent.txt')}")
        self.assertEqual(status, 404, raw)

    def test_download_rejects_escape(self):
        session = self.backend.session_manager.create_session(title="Synthetic download 858 escape")
        status, raw = self.request(
            "GET",
            f"/api/meetings/attachment?session_id={quote(session.session_id)}"
            f"&attachment_id={quote('../session.json')}")
        self.assertIn(status, (400, 404), raw)


if __name__ == "__main__":
    unittest.main()
