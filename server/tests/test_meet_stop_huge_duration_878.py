from __future__ import annotations

import tempfile
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest import mock

from realminute import web
from realminute.recording import SessionManager


class MeetStopHugeDuration878Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.manager = SessionManager(Path(self.tmp.name) / "rec")

    def tearDown(self):
        self.tmp.cleanup()

    def test_rejects_nonfinite_and_oversized_lengths_without_touching_session(self):
        sess = self.manager.create_session(title="huge claim", project="demo")
        original_metadata = sess.meta_path.read_bytes()
        handler = web.MeetingsHandlerMixin()
        claims = (-1, 86401, 10 ** 400, -(10 ** 400),
                  float("inf"), float("-inf"), float("nan"))
        for claim in claims:
            with self.subTest(claim=repr(claim)[:20]), \
                    mock.patch.object(handler, "_meet_backend_or_503", return_value=self.manager), \
                    mock.patch.object(handler, "_meet_session", return_value=sess), \
                    mock.patch.object(handler, "_meet_read_json", return_value={
                        "session_id": sess.session_id, "duration_seconds": claim}), \
                    mock.patch.object(handler, "_write_json", create=True) as response:
                handler._handle_meet_stop()
                response.assert_called_once_with(HTTPStatus.BAD_REQUEST, {
                    "ok": False, "error": "녹음 길이가 올바르지 않습니다."})
                self.assertEqual(sess.status, "recording")
                self.assertEqual(sess.meta_path.read_bytes(), original_metadata)


if __name__ == "__main__":
    unittest.main()
