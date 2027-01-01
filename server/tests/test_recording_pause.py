"""Pausing a recording: no stall while paused, a cap for abandoned pauses, the endpoint and the cloud report."""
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

from realminute import recording, web
from realminute.recording import RecordingServer

_HDR = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
OWNER = {"id": "owner@example.com", "name": "Owner"}
OTHER = {"id": "other@example.com", "name": "Other"}
MIN = datetime.timedelta(minutes=1)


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


class PauseTest(unittest.TestCase):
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

    def _post(self, path, payload, headers=_HDR, who=OWNER):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        with mock.patch.object(web, "_IDENTITY", (lambda h: who) if who else None):
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        conn.close()
        return resp.status, json.loads(data)

    def _pause(self, sess, paused, **kw):
        return self._post("/api/meetings/pause", {"session_id": sess.session_id, "paused": paused}, **kw)

    def _session(self, title, minutes_quiet=5, **kw):
        sess = self.backend.session_manager.create_session(
            title=title, owner=OWNER["id"], recording_source="portal_recording", **kw)
        sess.last_audio_at = (datetime.datetime.now() - minutes_quiet * MIN).isoformat()
        sess._save_metadata()
        return sess

    # -- session state -------------------------------------------------

    def test_paused_session_is_not_stalled_and_resume_restarts_the_clock(self):
        sess = self._session("direct")
        self.assertTrue(sess.recording_stalled())
        self.assertTrue(sess.set_paused(True)["changed"])
        self.assertFalse(sess.recording_stalled())
        self.assertTrue(sess.to_dict()["paused"])
        self.assertFalse(sess.to_dict()["recording_stalled"])
        # Resume: the old last-chunk time must not make the session stalled at once.
        self.assertTrue(sess.set_paused(False)["changed"])
        self.assertFalse(sess.recording_stalled())
        self.assertFalse(sess.to_dict()["paused"])
        # Still silent three minutes later: stalled again.
        sess.last_audio_at = (datetime.datetime.now() - 3 * MIN).isoformat()
        self.assertTrue(sess.recording_stalled())

    def test_repeat_calls_are_idempotent(self):
        sess = self._session("idem")
        self.assertTrue(sess.set_paused(True)["changed"])
        since = sess.paused_since
        self.assertFalse(sess.set_paused(True)["changed"])
        self.assertEqual(sess.paused_since, since)
        self.assertTrue(sess.set_paused(False)["changed"])
        self.assertFalse(sess.set_paused(False)["changed"])

    def test_pause_longer_than_the_cap_is_stalled_again(self):
        sess = self._session("cap")
        inside = datetime.datetime.now() - datetime.timedelta(seconds=recording.RECORDING_PAUSE_MAX_SEC - 60)
        sess.set_paused(True, now=inside)
        self.assertFalse(sess.recording_stalled())
        self.assertTrue(sess.to_dict()["paused"])
        beyond = datetime.datetime.now() - datetime.timedelta(seconds=recording.RECORDING_PAUSE_MAX_SEC + 60)
        sess.paused_since = beyond.isoformat()
        self.assertTrue(sess.recording_stalled())
        self.assertFalse(sess.to_dict()["paused"])
        # Someone else can finish it, and the stop closes the pause.
        self.assertTrue(sess.stop_stalled(OTHER))
        self.assertEqual(sess.status, "completed")
        self.assertIsNone(sess.paused_since)

    def test_pause_survives_a_restart(self):
        sess = self._session("persist")
        sess.set_paused(True)
        loaded = self.backend.session_manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(loaded.paused_since)
        self.assertTrue(loaded.paused_now())
        self.assertFalse(loaded.recording_stalled())
        sess.set_paused(False)
        loaded = self.backend.session_manager._load_session_dir(sess.session_dir)
        self.assertIsNone(loaded.paused_since)
        self.assertGreaterEqual(loaded.paused_total_sec, 0.0)
        self.assertIsNotNone(loaded.pause_ended_at)

    def test_paused_time_is_not_recorded_time(self):
        sess = self._session("elapsed")
        sess.recording_started_at = (datetime.datetime.now() - datetime.timedelta(hours=5)).isoformat()
        self.assertGreaterEqual(sess.recording_elapsed_sec(), recording.RECORDING_AUTO_STOP_SEC)
        # Four hours of the five were a pause: the recording is one hour long and is not auto-stopped.
        sess.paused_total_sec = 4 * 3600
        self.assertAlmostEqual(sess.recording_elapsed_sec(), 3600, delta=5)
        self.assertFalse(sess.auto_stop_if_overdue())
        self.assertEqual(sess.status, "recording")
        # A pause that is still going on counts too.
        sess.paused_total_sec = 0
        sess.paused_since = (datetime.datetime.now() - datetime.timedelta(hours=4)).isoformat()
        self.assertAlmostEqual(sess.recording_elapsed_sec(), 3600, delta=5)
        self.assertFalse(sess.auto_stop_if_overdue())
        # Recorded time over the limit still stops it.
        sess.paused_since = None
        sess.recording_started_at = (datetime.datetime.now() - datetime.timedelta(hours=4, minutes=5)).isoformat()
        sess.paused_total_sec = 600
        self.assertFalse(sess.auto_stop_if_overdue())
        sess.paused_total_sec = 60
        self.assertTrue(sess.auto_stop_if_overdue())

    def test_stopping_while_paused_books_the_pause_out_of_the_duration(self):
        sess = self._session("stopdur", minutes_quiet=0)
        sess.created_at = datetime.datetime.now() - datetime.timedelta(hours=2)
        sess.set_paused(True, now=datetime.datetime.now() - datetime.timedelta(hours=1))
        before = sess.last_audio_at
        sess.stop()
        self.assertIsNone(sess.paused_since)
        self.assertEqual(sess.last_audio_at, before)
        self.assertAlmostEqual(sess.duration_seconds, 3600, delta=5)
        self.assertAlmostEqual(sess.paused_total_sec, 3600, delta=5)

    # -- direct endpoint -----------------------------------------------

    def test_endpoint_pauses_and_resumes_for_the_recorder(self):
        sess = self._session("endpoint")
        status, payload = self._pause(sess, True)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["paused"])
        self.assertTrue(payload["session"]["paused"])
        self.assertFalse(payload["session"]["recording_stalled"])
        status, payload = self._pause(sess, True)  # repeat
        self.assertEqual((status, payload["paused"]), (200, True))
        status, payload = self._pause(sess, False)
        self.assertEqual((status, payload["paused"]), (200, False))
        self.assertFalse(payload["session"]["paused"])

    def test_endpoint_refuses_other_people_missing_csrf_and_bad_input(self):
        sess = self._session("auth")
        status, payload = self._pause(sess, True, who=OTHER)
        self.assertEqual((status, payload.get("block")), (403, "not-recorder"))
        self.assertIsNone(sess.paused_since)
        status, _ = self._pause(sess, True, headers={"Content-Type": "application/json"})
        self.assertIn(status, (400, 403))
        self.assertIsNone(sess.paused_since)
        status, _ = self._post("/api/meetings/pause", {"session_id": sess.session_id, "paused": "yes"})
        self.assertEqual(status, 400)
        status, _ = self._post("/api/meetings/pause", {"session_id": "../x", "paused": True})
        self.assertEqual(status, 400)
        status, _ = self._post("/api/meetings/pause", {"session_id": "nope-nope", "paused": True})
        self.assertEqual(status, 404)

    def test_endpoint_refuses_finished_cloud_and_upload_sessions(self):
        done = self._session("done")
        done.stop()
        status, payload = self._pause(done, True)
        self.assertEqual((status, payload.get("block")), (409, "not-recording"))
        cloud = self._session("cloud")
        cloud.recording_relay = "cloud"
        status, payload = self._pause(cloud, True)
        self.assertEqual((status, payload.get("block")), (409, "relayed"))
        upload = self.backend.session_manager.create_session(title="up", recording_source="upload")
        status, payload = self._pause(upload, True, who=None)
        self.assertEqual((status, payload.get("block")), (409, "not-recording"))

    def test_late_chunk_does_not_resume(self):
        sess = self._session("late")
        sess.set_paused(True)
        status, _ = self._post(f"/api/meetings/chunk?session_id={sess.session_id}&seq=0", b"\x1a\x45\xdf\xa3" + b"\0" * 40,
                               headers={"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/octet-stream"})
        self.assertEqual(status, 200)
        self.assertIsNotNone(sess.paused_since)
        self.assertFalse(sess.recording_stalled())

    # -- cloud relay ---------------------------------------------------

    def _cloud(self, title):
        sess = self._session(title)
        sess.recording_relay = "cloud"
        return sess

    def _seen(self, sess, quiet, **extra):
        return self._post("/api/meetings/relay-seen", {"session_id": sess.session_id, "quiet_sec": quiet, **extra})

    def test_relay_seen_with_paused_stops_stall_judgement(self):
        sess = self._cloud("relay")
        status, payload = self._seen(sess, 600)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["recording_stalled"])
        status, payload = self._seen(sess, 600, paused=True)
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload["recording_stalled"])
        self.assertTrue(payload["paused"])
        self.assertTrue(sess.to_dict()["paused"])
        status, _ = self._post("/api/meetings/stop-stalled", {"session_id": sess.session_id}, who=OTHER)
        self.assertEqual(status, 409)
        # Resumed: the cloud's last new part is old, but the clock restarts at the resume.
        status, payload = self._seen(sess, 600, paused=False)
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload["recording_stalled"])
        self.assertFalse(payload["paused"])
        self.assertLess(sess.cloud_quiet_sec(), 60)
        # Still nothing three minutes after the resume: stalled.
        sess.pause_ended_at = (datetime.datetime.now() - 3 * MIN).isoformat()
        status, payload = self._seen(sess, 900, paused=False)
        self.assertTrue(payload["recording_stalled"])

    def test_relay_seen_without_paused_leaves_the_state_alone(self):
        sess = self._cloud("old-puller")
        sess.set_paused(True)
        status, payload = self._seen(sess, 600)  # an old puller never sends the field
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload["recording_stalled"])
        self.assertIsNotNone(sess.paused_since)

    def test_relay_seen_rejects_a_non_boolean_paused_and_ignores_finished_sessions(self):
        sess = self._cloud("bad")
        status, _ = self._seen(sess, 5, paused="true")
        self.assertEqual(status, 400)
        sess.stop()
        status, payload = self._seen(sess, 5, paused=True)
        self.assertEqual(status, 200, payload)
        self.assertIsNone(sess.paused_since)

    def test_cloud_pause_over_the_cap_is_judged_from_quiet_again(self):
        sess = self._cloud("cloudcap")
        over = recording.RECORDING_PAUSE_MAX_SEC + 60
        sess.set_paused(True, now=datetime.datetime.now() - datetime.timedelta(seconds=over))
        status, payload = self._seen(sess, over, paused=True)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["recording_stalled"])
        self.assertFalse(payload["paused"])


if __name__ == "__main__":
    unittest.main()
