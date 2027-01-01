from __future__ import annotations

import errno
import http.client
import json
import tempfile
import threading
import unittest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

from realminute import web
from realminute.recording import RecordingServer
from realminute.recording import backups
from realminute.recording.backups import BackupManager
from realminute.recording.manager import SessionManager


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
        if self._route_meetings_post(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


def _start_headers():
    return {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}


class LongTitleStartTest(unittest.TestCase):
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

    def _post_start(self, title, extra=None):
        payload = {"title": title}
        if extra:
            payload.update(extra)
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("POST", "/api/meetings/start",
                     json.dumps(payload, ensure_ascii=False).encode(),
                     _start_headers())
        resp = conn.getresponse()
        status, raw = resp.status, resp.read()
        conn.close()
        return status, raw

    def test_long_korean_titles_start_and_keep_full_title(self):
        for title in ("가" * 80, "가" * 200):
            with self.subTest(chars=len(title)):
                status, raw = self._post_start(title)
                self.assertEqual(status, 200, raw[:300])
                payload = json.loads(raw)
                self.assertTrue(payload.get("ok"))
                session_id = payload["session_id"]
                self.assertLessEqual(len(session_id.encode("utf-8")), 200)
                session = self.backend.session_manager.get_session(session_id)
                self.assertIsNotNone(session)
                self.assertEqual(session.title, title)
                self.assertTrue(Path(session.session_dir).is_dir())

    def test_ascii_120_char_title_is_unchanged(self):
        status, raw = self._post_start("a" * 120)
        self.assertEqual(status, 200, raw[:300])
        payload = json.loads(raw)
        self.assertTrue(payload.get("ok"))
        self.assertIn("a" * 100, payload["session_id"])

    def test_name_too_long_becomes_400_with_next_action(self):
        failing = OSError(errno.ENAMETOOLONG, "File name too long",
                          str(Path(self.tmp.name) / "recordings" / ("x" * 300)))
        with mock.patch.object(self.backend.session_manager, "create_session",
                               side_effect=failing):
            status, raw = self._post_start("가" * 80)
        self.assertEqual(status, 400, raw[:300])
        payload = json.loads(raw)
        self.assertFalse(payload.get("ok"))
        self.assertEqual(payload.get("block"), "title-too-long")
        self.assertIn("짧게", payload.get("error", ""))
        self.assertNotIn(self.tmp.name, raw.decode("utf-8"))
        self.assertTrue(payload.get("retryable") in (None, False))

    def test_backup_name_too_long_becomes_400_without_path(self):
        status, raw = self._post_start("가" * 200)
        self.assertEqual(status, 200, raw[:300])
        meeting_sid = json.loads(raw)["session_id"]
        failing = OSError(errno.ENAMETOOLONG, "File name too long",
                          str(Path(self.tmp.name) / "recordings" / "_backups" / ("x" * 300)))
        with mock.patch.object(self.backend.backup_manager, "create_session",
                               side_effect=failing):
            status, raw = self._post_start("가" * 200, {"backup_of": meeting_sid})
        self.assertEqual(status, 400, raw[:300])
        payload = json.loads(raw)
        self.assertFalse(payload.get("ok"))
        self.assertEqual(payload.get("block"), "title-too-long")
        self.assertIn("짧게", payload.get("error", ""))
        self.assertNotIn(self.tmp.name, raw.decode("utf-8"))
        self.assertTrue(payload.get("retryable") in (None, False))

    def test_unexpected_os_error_hides_server_paths(self):
        failing = OSError(errno.ENOSPC, "No space left on device",
                          str(Path(self.tmp.name) / "recordings" / "audio.webm"))
        with mock.patch.object(self.backend.session_manager, "create_session",
                               side_effect=failing):
            status, raw = self._post_start("가" * 80)
        self.assertEqual(status, 500, raw[:300])
        payload = json.loads(raw)
        self.assertEqual(payload.get("block"), "internal-error")
        body = raw.decode("utf-8")
        self.assertNotIn(self.tmp.name, body)
        self.assertNotIn("recordings", body)


class LongTitleSlugTest(unittest.TestCase):
    def test_session_id_stays_within_byte_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SessionManager(Path(tmp))
            cases = ["가" * 79, "가" * 80, "가" * 200, "a" * 120]
            for title in cases:
                with self.subTest(chars=len(title)):
                    session = mgr.create_session(title=title, status="recording")
                    self.assertLessEqual(len(session.session_id.encode("utf-8")), 200)
                    self.assertTrue(session.session_dir.is_dir())
                    self.assertEqual(session.title, title)

    def test_project_prefix_and_repeats_stay_unique_and_short(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = SessionManager(Path(tmp))
            first = mgr.create_session(title="가" * 200, project="나" * 100,
                                       status="recording")
            second = mgr.create_session(title="가" * 200, project="나" * 100,
                                        status="recording")
            self.assertNotEqual(first.session_id, second.session_id)
            for session in (first, second):
                self.assertLessEqual(len(session.session_id.encode("utf-8")), 200)
                self.assertTrue(session.session_dir.is_dir())

    def test_backup_of_long_title_meeting_is_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            main = SessionManager(Path(tmp) / "rec")
            backup_mgr = BackupManager(Path(tmp) / "rec" / "_backups", main)
            meeting = main.create_session(title="가" * 200,
                                          recording_source="portal_recording",
                                          status="recording")
            backup, reason = backups.start(
                main, backup_mgr, meeting.session_id, cloud=False)
            self.assertEqual(reason, "")
            self.assertIsNotNone(backup)
            self.assertLessEqual(len(backup.session_id.encode("utf-8")), 200)
            self.assertTrue(backup.session_dir.is_dir())
            self.assertEqual(backup.title, f"{'가' * 200} 예비 녹음")


if __name__ == "__main__":
    unittest.main()
