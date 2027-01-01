"""Finishing a stalled recording from the screen when the recording device never sends its stop."""
from __future__ import annotations

import datetime
import http.client
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

from realminute import web
from realminute.recording import RecordingServer, SessionManager

_HDR = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
_BIN = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/octet-stream"}
OWNER = {"id": "owner@example.com", "name": "Owner"}
OTHER = {"id": "other@example.com", "name": "Other"}


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _write_json(self, status, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        if not self._route_meetings_post(urlparse(self.path)):
            self._write_json(404, {"ok": False})


class FinalizeReceivedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "rec", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def _post(self, path, body, headers=_HDR, who=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        with mock.patch.object(web, "_IDENTITY", (lambda h: who) if who else None):
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        conn.close()
        return resp.status, json.loads(data)

    def _finalize(self, sess, who=OWNER, headers=_HDR):
        return self._post("/api/meetings/finalize-received",
                          json.dumps({"session_id": sess.session_id}).encode(), headers, who)

    def _stalled(self, title, seqs=(0, 1), stopper=OWNER):
        sess = self.backend.session_manager.create_session(
            title=title, owner=OWNER["id"], recording_source="portal_recording")
        for seq in seqs:
            status, payload = self._post(
                f"/api/meetings/chunk?session_id={sess.session_id}&seq={seq}",
                b"\x1a\x45\xdf\xa3" + bytes([seq]) * 50, _BIN, OWNER)
            self.assertEqual(status, 200, payload)
        sess.last_audio_at = (datetime.datetime.now() - datetime.timedelta(minutes=5)).isoformat()
        sess._save_metadata()
        status, payload = self._post(
            "/api/meetings/stop-stalled", json.dumps({"session_id": sess.session_id}).encode(),
            _HDR, stopper)
        self.assertEqual(status, 200, payload)
        return sess

    def _gate(self, sess):
        return web.MeetingsHandlerMixin._meet_transcribe_blocked(self.server, sess)

    def test_wording_differs_for_owner_and_someone_else(self):
        mine = self._stalled("Demo owner stop", stopper=OWNER)
        theirs = self._stalled("Demo other stop", stopper=OTHER)
        self.assertIs(mine.stopped_by_owner(), True)
        self.assertIs(theirs.stopped_by_owner(), False)
        mine_msg = self._gate(mine)["error"]
        theirs_msg = self._gate(theirs)["error"]
        self.assertNotIn("다른 사람", mine_msg)
        self.assertIn("음성이 끊겨", mine_msg)
        self.assertIn("다른 사람이 끝낸", theirs_msg)
        self.assertIn("「받은 음성으로 회의록 만들기」", mine_msg)
        self.assertEqual(self._gate(mine)["block"], "auto-stop-unconfirmed")
        live = mine.to_dict()
        self.assertIs(live["stopped_by_owner"], True)
        self.assertTrue(live["finalize_received_open"])

    def test_finalize_opens_the_transcribe_gate_and_records_who(self):
        sess = self._stalled("Demo finalize")
        self.assertIsNotNone(self._gate(sess))
        status, payload = self._finalize(sess, OTHER)
        self.assertEqual(status, 200, payload)
        self.assertIsNone(self._gate(sess))
        self.assertTrue(sess.client_finalized)
        self.assertEqual((sess.expected_chunks, sess.expected_source), (2, "client"))
        self.assertEqual(sess.finalized_by["id"], OTHER["id"])
        self.assertTrue(sess.finalized_by["at"])
        reloaded = SessionManager(
            base_dir=self.backend.session_manager.base_dir).get_session(sess.session_id)
        self.assertEqual(reloaded.finalized_by["id"], OTHER["id"])
        self.assertTrue(reloaded.client_finalized)
        self.assertFalse(reloaded.finalize_received_open())
        # The device's later chunk is refused like for any finalized session.
        status, payload = self._post(
            f"/api/meetings/chunk?session_id={sess.session_id}&seq=2", b"\x07" * 40, _BIN, OWNER)
        self.assertEqual(status, 409, payload)
        self.assertEqual(set(sess.chunk_index), {"0", "1"})
        # A second confirmation is refused.
        status, payload = self._finalize(sess)
        self.assertEqual((status, payload["block"]), (409, "not-unconfirmed"))

    def test_refused_with_gaps(self):
        sess = self._stalled("Demo gap", seqs=(0, 1, 3, 4))
        status, payload = self._finalize(sess)
        self.assertEqual((status, payload["block"]), (409, "chunk-gap"))
        self.assertIn("2", payload["error"])
        self.assertFalse(sess.client_finalized)
        self.assertIsNotNone(self._gate(sess))

    def test_refused_while_still_recording(self):
        sess = self.backend.session_manager.create_session(
            title="Demo live", owner=OWNER["id"], recording_source="portal_recording")
        status, payload = self._post(
            f"/api/meetings/chunk?session_id={sess.session_id}&seq=0",
            b"\x1a\x45\xdf\xa3" + b"\x00" * 50, _BIN, OWNER)
        self.assertEqual(status, 200, payload)
        status, payload = self._finalize(sess)
        self.assertEqual((status, payload["block"]), (409, "not-unconfirmed"))
        self.assertEqual(sess.status, "recording")

    def test_refused_before_the_quiet_period(self):
        sess = self._stalled("Demo racing device")
        sess.last_audio_at = datetime.datetime.now().isoformat()  # the device just sent again
        status, payload = self._finalize(sess)
        self.assertEqual((status, payload["block"]), (409, "still-active"))
        self.assertFalse(sess.client_finalized)
        self.assertFalse(sess.to_dict()["finalize_received_open"])

    def test_refused_when_already_client_finalized(self):
        sess = self._stalled("Demo device finished")
        status, payload = self._post("/api/meetings/stop", json.dumps(
            {"session_id": sess.session_id, "chunk_total": 2, "chunk_produced": 2,
             "duration_seconds": 5.0}).encode(), _HDR, OWNER)
        self.assertEqual(status, 200, payload)
        status, payload = self._finalize(sess)
        self.assertEqual((status, payload["block"]), (409, "not-unconfirmed"))
        self.assertEqual(sess.finalized_by, {})

    def test_requires_the_write_guard_header(self):
        sess = self._stalled("Demo csrf")
        status, payload = self._finalize(sess, headers={"Content-Type": "application/json"})
        self.assertGreaterEqual(status, 400)
        self.assertFalse(sess.client_finalized)


if __name__ == "__main__":
    unittest.main()
