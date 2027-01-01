"""#83: a client confirmation closes late-chunk recovery of an auto-stopped
session, while the historical stop_reason stays "auto"."""
from __future__ import annotations

import datetime
import http.client
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from realminute import web
from realminute.recording import RecordingServer, SessionManager

_HDR = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
_BIN = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/octet-stream"}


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
        from urllib.parse import urlparse
        if not self._route_meetings_post(urlparse(self.path)):
            self._write_json(404, {"ok": False})


class LateChunkAfterConfirmationTest(unittest.TestCase):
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

    def _post(self, path, body, headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data)

    def _chunk(self, sess, seq, data):
        return self._post(f"/api/meetings/chunk?session_id={sess.session_id}&seq={seq}",
                          data, _BIN)

    def _stop(self, sess):
        return self._post("/api/meetings/stop", json.dumps(
            {"session_id": sess.session_id, "duration_seconds": 5.0,
             "chunk_total": 2, "chunk_produced": 2}).encode(), _HDR)

    def _auto_stopped(self, title):
        sess = self.backend.session_manager.create_session(title=title, project="Demo")
        sess.append_chunk_checked(b"\x1a\x45\xdf\xa3" + b"\x00" * 50, seq=0)
        sess.append_chunk_checked(b"\x42\x86" + b"\x01" * 50, seq=1)
        past = datetime.datetime.now() - datetime.timedelta(seconds=4 * 3600 + 60)
        sess.created_at = past
        sess.recording_started_at = past.isoformat()
        self.assertTrue(sess.auto_stop_if_overdue())
        return sess

    def _reloaded(self, sess):
        return SessionManager(
            base_dir=self.backend.session_manager.base_dir).get_session(sess.session_id)

    def _snapshot(self, s):
        return (s.audio_path.read_bytes(), s.expected_chunks, s.expected_source,
                s.duration_seconds, s.stop_reason, s.stopped_at)

    def test_recovery_before_confirmation_still_works(self):
        sess = self._auto_stopped("Late before confirm")
        status, payload = self._chunk(sess, 2, b"\x01" * 40)
        self.assertEqual(status, 200, payload)
        self.assertEqual(sess.expected_chunks, 3)
        self.assertEqual(sess.expected_source, "auto")

    def test_new_chunk_after_confirmation_is_refused(self):
        sess = self._auto_stopped("Late after confirm")
        status, payload = self._stop(sess)
        self.assertEqual(status, 200, payload)
        self.assertEqual(sess.stop_reason, "auto")
        self.assertEqual(sess.expected_source, "client")
        before = self._snapshot(sess)
        status, payload = self._chunk(sess, 2, b"\x02" * 40)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["block"], "session-completed")
        self.assertEqual(self._snapshot(sess), before)
        self.assertEqual(sess.chunk_index.keys(), {"0", "1"})
        # The same holds across a reload (expected_source is persisted).
        reloaded = self._reloaded(sess)
        self.assertEqual(reloaded.expected_source, "client")
        self.assertFalse(reloaded.late_chunk_recovery_open())
        res = reloaded.append_chunk_checked(b"\x02" * 40, seq=2, recover_auto_stop=True)
        self.assertTrue(res["stopped"])
        self.assertFalse(res.get("recovered"))
        self.assertEqual(self._snapshot(reloaded)[:3], before[:3])
        self.assertIsNone(web.MeetingsHandlerMixin._meet_transcribe_blocked(self.server, reloaded))

    def test_chunk_racing_confirmation_cannot_reopen_transcription(self):
        """A chunk that passed the handler check just before the confirmation
        is refused under the append lock, and its post-append bookkeeping
        cannot reset expected_source or the duration."""
        sess = self._auto_stopped("Late racing confirm")
        self.assertTrue(sess.late_chunk_recovery_open())  # handler check passes
        status, payload = self._stop(sess)  # confirmation lands in between
        self.assertEqual(status, 200, payload)
        before = self._snapshot(sess)
        res = sess.append_chunk_checked(b"\x02" * 40, seq=2, recover_auto_stop=True)
        self.assertTrue(res["stopped"])
        self.assertFalse(res.get("recovered"))
        sess.absorb_late_chunks()
        self.assertEqual(self._snapshot(sess), before)
        self.assertEqual(sess.expected_source, "client")
        self.assertIsNone(web.MeetingsHandlerMixin._meet_transcribe_blocked(self.server, sess))

    def test_rejected_provisional_client_stop_recovers_after_auto_or_stalled_reload(self):
        for policy in ("auto", "stalled"):
            for restart_before_stop in (False, True):
                with self.subTest(policy=policy, restart=restart_before_stop):
                    sess = self.backend.session_manager.create_session(
                        title="Demo provisional confirmation", recording_source="portal_recording")
                    first, last = b"demo first chunk", b"demo missing tail"
                    self.assertEqual(self._chunk(sess, 0, first)[0], 200)
                    status, payload = self._stop(sess)
                    self.assertEqual(status, 409, payload)
                    self.assertEqual(payload["block"], "chunk-gap")
                    self.assertEqual(sess.status, "recording")
                    self.assertEqual(sess.expected_source, "client")
                    self.assertFalse(sess.client_finalized)
                    if restart_before_stop:
                        sess = self._reloaded(sess)
                        self.backend.session_manager.sessions[sess.session_id] = sess
                    with mock.patch.object(sess, "recording_elapsed_sec", return_value=18000.0), \
                            mock.patch.object(sess, "audio_silence_sec", return_value=180.0):
                        if policy == "auto":
                            self.assertTrue(sess.auto_stop_if_overdue())
                        else:
                            status, payload = self._post("/api/meetings/stop-stalled",
                                json.dumps({"session_id": sess.session_id}).encode(), _HDR)
                            self.assertEqual(status, 200, payload)
                    first_stop = (sess.stopped_at, sess.duration_seconds, sess.stop_reason)
                    sess = self._reloaded(sess)
                    self.backend.session_manager.sessions[sess.session_id] = sess
                    self.assertEqual(sess.expected_source, "client")
                    self.assertFalse(sess.client_finalized)
                    self.assertTrue(sess.late_chunk_recovery_open())
                    status, payload = self._stop(sess)
                    self.assertEqual(status, 409, payload)
                    self.assertEqual(payload["missing"], [1])
                    self.assertEqual(self._chunk(sess, 1, last)[0], 200)
                    self.assertEqual(sess.audio_path.read_bytes(), first + last)
                    blocked = web.MeetingsHandlerMixin._meet_transcribe_blocked(self.server, sess)
                    self.assertEqual(blocked["block"], "auto-stop-unconfirmed")
                    self.assertEqual((sess.stopped_at, sess.duration_seconds, sess.stop_reason), first_stop)
                    status, payload = self._stop(sess)
                    self.assertEqual(status, 200, payload)
                    self.assertTrue(payload["session"]["client_finalized"])
                    self.assertEqual(self._chunk(sess, 2, b"demo stray")[0], 409)
                    reloaded = self._reloaded(sess)
                    self.assertTrue(reloaded.client_finalized)
                    self.assertFalse(reloaded.late_chunk_recovery_open())
                    self.assertIsNone(web.MeetingsHandlerMixin._meet_transcribe_blocked(self.server, reloaded))
                    self.assertEqual((reloaded.stopped_at, reloaded.duration_seconds, reloaded.stop_reason), first_stop)

    def test_real_http_chunk_paused_before_append_cannot_cross_confirmation(self):
        sess = self._auto_stopped("Demo in-flight finalization")
        entered, release = threading.Event(), threading.Event()
        append = sess.append_chunk_checked

        def paused_append(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Demo upload was not released")
            return append(*args, **kwargs)

        with mock.patch.object(sess, "append_chunk_checked", side_effect=paused_append), \
                ThreadPoolExecutor(max_workers=1) as pool:
            upload = pool.submit(self._chunk, sess, 2, b"demo racing chunk")
            try:
                self.assertTrue(entered.wait(5))
                status, payload = self._stop(sess)
                self.assertEqual(status, 200, payload)
                before = self._snapshot(sess)
            finally:
                release.set()
            status, payload = upload.result(timeout=5)
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["block"], "session-completed")
        self.assertEqual(self._snapshot(sess), before)
        self.assertTrue(self._reloaded(sess).client_finalized)

    def test_failed_final_confirmation_write_keeps_recovery_open_until_retry(self):
        sess = self._auto_stopped("Demo unsaved finalization")
        before = self._snapshot(sess)
        save = sess._save_metadata

        def fail_final_write(*args, **kwargs):
            if sess.client_finalized:
                raise OSError("Demo finalization write failed")
            return save(*args, **kwargs)

        with mock.patch.object(sess, "_save_metadata", side_effect=fail_final_write):
            status, payload = self._stop(sess)
        self.assertEqual(status, 500, payload)
        self.assertEqual(payload["block"], "stop-unsaved")
        self.assertFalse(sess.client_finalized)
        reloaded = self._reloaded(sess)
        self.assertFalse(reloaded.client_finalized)
        self.assertTrue(reloaded.late_chunk_recovery_open())
        self.assertEqual(reloaded.expected_source, "client")
        self.backend.session_manager.sessions[sess.session_id] = reloaded
        self.assertEqual(self._stop(reloaded)[0], 200)
        self.assertTrue(self._reloaded(reloaded).client_finalized)
        self.assertEqual(self._snapshot(reloaded)[3:], before[3:])

    def test_legacy_provisional_client_marker_does_not_close_recovery(self):
        sess = self._auto_stopped("Demo legacy provisional marker")
        meta = json.loads(sess.meta_path.read_text())
        meta["expected_source"] = "client"
        meta.pop("client_finalized")
        sess.meta_path.write_text(json.dumps(meta))
        reloaded = self._reloaded(sess)
        self.assertTrue(reloaded.late_chunk_recovery_open())
        self.assertTrue(reloaded.client_stop_unconfirmed())


if __name__ == "__main__":
    unittest.main()
