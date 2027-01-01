"""Stall alerts must reach a visible consumer, not only the chat file (#626).

The sweep's one-time alert is claimed to surface on the recording device and
on other screens in realtime. The meeting chat is hidden while an ordinary
recording runs, so the delivery path is the broadcast/live events: the
recorder page consumes `recording_status`, and the portal consumes the live
session summary. This test pins the wire payloads both consumers rely on.
"""
from __future__ import annotations

import datetime
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import live
from realminute.recording import RecordingServer


def _stall(sess, seconds=200):
    sess.last_audio_at = (
        datetime.datetime.now() - datetime.timedelta(seconds=seconds)).isoformat()


def _drain(q):
    out = []
    try:
        while True:
            out.append(q.get_nowait())
    except queue.Empty:
        pass
    return out


def _statuses(events, sid):
    return [p for ev, p in events
            if ev == "recording_status" and p.get("session_id") == sid]


class StallDeliveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        with mock.patch.object(RecordingServer, "_sweep_loop", lambda self: None):
            cls.backend = RecordingServer(
                "127.0.0.1", 0, Path(cls.tmp.name) / "rec", bind=False)

    @classmethod
    def tearDownClass(cls):
        cls.backend._closing = True
        cls.tmp.cleanup()

    def _session(self, title):
        return self.backend.session_manager.create_session(
            title=title, recording_source="portal_recording")

    def test_first_stall_broadcasts_visible_status_once(self):
        sess = self._session("stall wire")
        sub = self.backend.broadcaster.subscribe()
        try:
            _stall(sess)
            self.assertTrue(sess.recording_stalled())
            self.assertIn(sess.session_id, self.backend.sweep_stalled())
            stalled = _statuses(_drain(sub), sess.session_id)
            self.assertEqual(len(stalled), 1)
            # What the recorder page renders instead of plain "recording".
            self.assertEqual(stalled[0]["status"], "recording")
            self.assertTrue(stalled[0]["recording_stalled"])
            self.assertGreaterEqual(stalled[0].get("audio_silence_sec") or 0, 120)
            self.assertTrue(str(stalled[0].get("message") or "").strip())
            # The portal's live channel carries the same stall for its alert.
            summary = live.summary_of(sess)
            self.assertTrue(summary["recording_stalled"])
            self.assertGreaterEqual(summary["audio_silence_sec"] or 0, 120)
            # Still stalled: the wire stays quiet too (no duplicate alert).
            self.assertEqual(self.backend.sweep_stalled(), [])
            self.assertEqual(_statuses(_drain(sub), sess.session_id), [])
        finally:
            self.backend.broadcaster.unsubscribe(sub)
            sess.stop()

    def test_recovery_broadcast_clears_and_restall_realerts(self):
        sess = self._session("stall recover wire")
        sub = self.backend.broadcaster.subscribe()
        try:
            _stall(sess)
            self.backend.sweep_stalled()
            _drain(sub)
            sess.last_audio_at = datetime.datetime.now().isoformat()
            self.assertFalse(sess.recording_stalled())
            self.assertEqual(self.backend.sweep_stalled(), [])
            recovered = _statuses(_drain(sub), sess.session_id)
            self.assertEqual(len(recovered), 1)
            self.assertFalse(recovered[0]["recording_stalled"])
            self.assertEqual(sess.status, "recording")
            _stall(sess)
            self.assertIn(sess.session_id, self.backend.sweep_stalled())
            again = _statuses(_drain(sub), sess.session_id)
            self.assertEqual(len(again), 1)
            self.assertTrue(again[0]["recording_stalled"])
            self.assertEqual(sess.status, "recording")
        finally:
            self.backend.broadcaster.unsubscribe(sub)
            sess.stop()


if __name__ == "__main__":
    unittest.main()
