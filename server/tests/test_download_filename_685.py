from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from realminute import web
from realminute.recording import RecordingServer

TITLE = "메콩 수자원 역량강화 사업 착수 회의"
MEETING_DATE = "2026-10-20"


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _write(self, status, body: bytes, content_type: str, headers=None, **_kw) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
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


class DownloadFilename685Test(unittest.TestCase):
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

    def request(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("GET", path)
        resp = conn.getresponse()
        data = resp.read()
        headers = dict(resp.getheaders())
        status = resp.status
        conn.close()
        return status, data, headers

    def _session_with_minutes(self, title=TITLE, meeting_date=MEETING_DATE):
        session = self.backend.session_manager.create_session(
            title=title, meeting_date=meeting_date)
        session.title_source = "explicit"
        session.title = title
        session.meeting_date = meeting_date
        session._save_metadata()
        minutes_dir = Path(session.session_dir) / "minutes" / "v2"
        minutes_dir.mkdir(parents=True)
        (minutes_dir / "minutes.md").write_text("# demo\n", encoding="utf-8")
        (minutes_dir.parent / "index.json").write_text(
            json.dumps({"current_version": 2, "versions": [{"version": 2}]},
                       ensure_ascii=False), encoding="utf-8")
        trace_dir = minutes_dir / "trace"
        trace_dir.mkdir(parents=True, exist_ok=True)
        (trace_dir / "author.md").write_text("# trace\n", encoding="utf-8")
        (Path(session.session_dir) / "transcription_bundle.json").write_text(
            json.dumps({"metadata": {}, "segments": [
                {"speaker": "spk_1", "start_sec": 1.0, "end_sec": 2.0, "text": "hello"},
            ]}), encoding="utf-8")
        return session

    @staticmethod
    def _parse_disposition(value):
        parts = [p.strip() for p in value.split(";")]
        out = {}
        for part in parts[1:]:
            if "=" in part:
                key, _, val = part.partition("=")
                out[key.strip()] = val.strip().strip('"')
        return parts[0], out

    def _assert_korean_filename(self, disposition, ascii_hint, suffix, ext):
        self.assertIn("attachment", disposition)
        kind, params = self._parse_disposition(disposition)
        self.assertEqual(kind, "attachment")
        fallback = params.get("filename", "")
        self.assertIn(ascii_hint, fallback)
        self.assertTrue(fallback.endswith(f"{suffix}.{ext}"), fallback)
        self.assertRegex(fallback, r"^[A-Za-z0-9_.\-]+$")
        encoded = params.get("filename*", "")
        self.assertTrue(encoded.startswith("UTF-8''"), encoded)
        display = unquote(encoded[len("UTF-8''"):], encoding="utf-8")
        self.assertTrue(display.startswith(f"{MEETING_DATE}_{TITLE}"), display)
        self.assertTrue(display.endswith(f"{suffix}.{ext}"), display)
        for bad in '<>:"/\\|?*':
            self.assertNotIn(bad, display)
        return display

    def test_minutes_download_carries_date_and_title(self):
        session = self._session_with_minutes()
        status, body, headers = self.request(
            f"/api/meetings/minutes/download?session_id={quote(session.session_id, safe='')}&version=2")
        self.assertEqual(status, 200, body)
        self._assert_korean_filename(
            headers.get("Content-Disposition", ""), "meeting_", "_v2", "md")

    def test_transcript_download_carries_date_and_title(self):
        session = self._session_with_minutes()
        for fmt in ("txt", "srt"):
            status, body, headers = self.request(
                f"/api/meetings/transcript/download?session_id={quote(session.session_id, safe='')}&format={fmt}")
            self.assertEqual(status, 200, body)
            self._assert_korean_filename(
                headers.get("Content-Disposition", ""), "meeting_", "_transcript", fmt)

    def test_trace_download_carries_date_and_title(self):
        session = self._session_with_minutes()
        status, body, headers = self.request(
            f"/api/meetings/minutes/trace?session_id={quote(session.session_id, safe='')}&version=2&kind=author")
        self.assertEqual(status, 200, body)
        self._assert_korean_filename(
            headers.get("Content-Disposition", ""), "meeting_", "_v2_trace_author", "md")

    def test_windows_characters_are_stripped(self):
        session = self._session_with_minutes(title='보고: "1/2" <최종>? *확인* | 초안')
        status, body, headers = self.request(
            f"/api/meetings/minutes/download?session_id={quote(session.session_id, safe='')}&version=2")
        self.assertEqual(status, 200, body)
        _, params = self._parse_disposition(headers.get("Content-Disposition", ""))
        display = unquote(params["filename*"][len("UTF-8''"):], encoding="utf-8")
        for bad in '<>:"/\\|?*':
            self.assertNotIn(bad, display)
        self.assertIn("보고", display)

    def test_meeting_date_is_used_not_created_day(self):
        session = self._session_with_minutes()
        self.assertNotEqual(session.created_at.strftime("%Y-%m-%d"), MEETING_DATE)
        status, _, headers = self.request(
            f"/api/meetings/minutes/download?session_id={quote(session.session_id, safe='')}&version=2")
        self.assertEqual(status, 200)
        _, params = self._parse_disposition(headers.get("Content-Disposition", ""))
        display = unquote(params["filename*"][len("UTF-8''"):], encoding="utf-8")
        self.assertTrue(display.startswith(f"{MEETING_DATE}_"), display)
