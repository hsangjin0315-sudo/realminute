from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

from realminute import attendee_directory, web


class DirectoryHandler(web.MeetingsHandlerMixin):
    command = "GET"

    def __init__(self):
        self.status = None
        self.headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.headers[key] = value

    def end_headers(self):
        pass

    def _write_json(self, status, payload):
        self._meet_write_bytes(status, "application/json", json.dumps(payload).encode())


class AttendeeDirectoryTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.base / "roster.json"
        self.enterContext(mock.patch.object(web, "_ensure_host"))

    def get(self, path):
        handler = DirectoryHandler()
        parsed = urlparse("/api/meetings/attendee-directory?path=ignored")
        with mock.patch.dict(os.environ, MINUTES_ATTENDEE_DIRECTORY=str(path)):
            self.assertTrue(handler._route_meetings_get(parsed.path, {"path": ["ignored"]}, parsed))
        return handler.status, handler.headers, json.loads(handler.wfile.getvalue())

    def test_unset_empty_and_configured(self):
        status, headers, body = self.get("")
        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(body, {"ok": True, "directory": None})
        self.assertEqual(headers["Cache-Control"], "private, no-store")
        self.path.write_text(json.dumps({"organization": " 예시기관 ", "people": []}), encoding="utf-8")
        self.assertEqual(self.get(self.path)[2]["directory"], {"organization": "예시기관", "people": []})
        self.path.write_text(json.dumps({
            "organization": "예시기관",
            "people": [{"department": " 기획 ", "name": " 예시 가람 ", "role": " 담당 "}],
        }), encoding="utf-8")
        self.assertEqual(self.get(self.path)[2]["directory"], {
            "organization": "예시기관",
            "people": [{"department": "기획", "name": "예시 가람", "role": "담당"}],
        })

    def test_invalid_or_unreadable_source_does_not_expose_details(self):
        invalid = [
            b"",
            b"\xff",
            b"[" * 2000 + b"]" * 2000,
            b"x" * (attendee_directory.MAX_BYTES + 1),
            json.dumps({"organization": "Example, Org", "people": []}).encode(),
            json.dumps({"organization": "Example", "people": [
                {"department": "Demo", "name": "Example\u2028Line"},
            ]}).encode(),
            json.dumps({"organization": "Example", "people": [
                {"department": "Demo", "name": "Cafe\u0301", "role": "Lead"},
                {"department": "Other", "name": "Café Lead"},
            ]}).encode(),
        ]
        error = "조직도를 불러오지 못했습니다. 운영자에게 문의해 주세요."
        for data in invalid:
            with self.subTest(length=len(data)):
                self.path.write_bytes(data)
                status, _, body = self.get(self.path)
                self.assertEqual((status, body), (HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": error}))
        self.assertEqual(self.get(self.base / "missing.json")[2], {"ok": False, "error": error})
        self.assertEqual(self.get(self.base)[2], {"ok": False, "error": error})
