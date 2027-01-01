"""Stalled recordings surface realtime + notify instead of auto-ending (#626).

The server never ends an abandoned stalled recording on its
own. The list and the meeting screen must show the stalled state clearly (in
realtime on other screens too) and send a notification; a human ends it with
the existing stop-stalled.
"""
from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import live
from realminute.recording import RecordingServer


class StallNotifyTest(unittest.TestCase):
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

    def test_stalled_fields_flow_through_live_summary(self):
        self.assertIn("recording_stalled", live.SUMMARY_KEYS)
        self.assertIn("audio_silence_sec", live.SUMMARY_KEYS)
        sess = self._session("live keys")
        sess.last_audio_at = (
            datetime.datetime.now() - datetime.timedelta(seconds=200)).isoformat()
        try:
            self.assertTrue(sess.recording_stalled())
            summary = live.summary_of(sess)
            self.assertTrue(summary["recording_stalled"])
            self.assertGreaterEqual(summary["audio_silence_sec"] or 0, 120)
        finally:
            sess.stop()

    def test_sweep_notifies_once_and_recovers(self):
        sess = self._session("sweep notify")
        sess.last_audio_at = (
            datetime.datetime.now() - datetime.timedelta(seconds=200)).isoformat()
        self.assertTrue(sess.recording_stalled())
        try:
            first = self.backend.sweep_stalled()
            self.assertIn(sess.session_id, first)
            # Notification landed in the meeting chat (the meeting-screen alert).
            from realminute.job import chat_path
            chat = chat_path(sess.session_dir).read_text(encoding="utf-8")
            self.assertIn("끊겼", chat)
            # Still stalled: no second notification (no spam).
            self.assertEqual(self.backend.sweep_stalled(), [])
            # Audio resumes: recovery clears the latch without new chat spam.
            before = chat_path(sess.session_dir).read_text(encoding="utf-8")
            sess.last_audio_at = datetime.datetime.now().isoformat()
            self.assertFalse(sess.recording_stalled())
            self.assertEqual(self.backend.sweep_stalled(), [])
            after = chat_path(sess.session_dir).read_text(encoding="utf-8")
            self.assertEqual(before, after)
            # Stalls again later: notify again.
            sess.last_audio_at = (
                datetime.datetime.now() - datetime.timedelta(seconds=200)).isoformat()
            self.assertIn(sess.session_id, self.backend.sweep_stalled())
        finally:
            sess.stop()

    def test_sweep_never_ends_the_session(self):
        sess = self._session("never auto-end")
        sess.last_audio_at = (
            datetime.datetime.now() - datetime.timedelta(seconds=5000)).isoformat()
        try:
            self.backend.sweep_stalled()
            self.assertEqual(sess.status, "recording")
            self.assertTrue(sess.recording_stalled())
        finally:
            sess.stop()


if __name__ == "__main__":
    unittest.main()
