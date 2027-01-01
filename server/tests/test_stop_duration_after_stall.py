"""A recording finished without its device must not count the wait after audio stopped as recording time."""
from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import transcribe
from realminute.recording import SessionManager


class StopDurationAfterStallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.manager = SessionManager(Path(self.tmp.name) / "rec")

    def tearDown(self):
        self.tmp.cleanup()

    def _session(self, started_min_ago: float, relay: str = ""):
        sess = self.manager.create_session(title="Synthetic stall", owner="owner@example.com",
                                           recording_source="portal_recording")
        start = datetime.datetime.now().astimezone() - datetime.timedelta(minutes=started_min_ago)
        sess.recording_started_at = start.isoformat(timespec="seconds")
        if relay:
            sess.recording_relay = relay
        sess.chunk_mode = "chunked"
        sess.chunk_index = {"0": {"len": 1, "sha": "x"}}
        return sess

    def test_stalled_stop_ends_at_last_audio(self):
        sess = self._session(started_min_ago=60)
        sess.last_audio_at = (datetime.datetime.now() - datetime.timedelta(minutes=30)).isoformat()
        self.assertTrue(sess.stop_stalled({"id": "owner@example.com", "name": "Owner"}))
        self.assertAlmostEqual(sess.duration_seconds, 30 * 60, delta=5)

    def test_cloud_stalled_stop_ends_at_last_cloud_chunk(self):
        sess = self._session(started_min_ago=60, relay="cloud")
        # Server got the last chunk late (relay lag); the cloud saw it 35 minutes ago.
        sess.last_audio_at = (datetime.datetime.now() - datetime.timedelta(minutes=34)).isoformat()
        sess.relay_seen = (datetime.datetime.now(), 35 * 60.0)
        self.assertTrue(sess.stop_stalled({"id": "owner@example.com", "name": "Owner"}))
        self.assertAlmostEqual(sess.duration_seconds, 25 * 60, delta=5)

    def test_pause_before_last_audio_is_still_subtracted(self):
        sess = self._session(started_min_ago=60)
        sess.paused_total_sec = 10 * 60.0
        sess.last_audio_at = (datetime.datetime.now() - datetime.timedelta(minutes=20)).isoformat()
        self.assertTrue(sess.stop_stalled({"id": "owner@example.com", "name": "Owner"}))
        self.assertAlmostEqual(sess.duration_seconds, 30 * 60, delta=5)

    def test_unknown_last_audio_keeps_wall_clock(self):
        sess = self._session(started_min_ago=60)
        sess.last_audio_at = None
        self.assertAlmostEqual(sess.recording_elapsed_sec(until=sess.last_audio_moment()), 60 * 60, delta=5)


class DensityPastAudioEndTest(unittest.TestCase):
    def test_recorded_length_longer_than_audio_does_not_flag_after_the_end(self):
        segments = [{"start_sec": float(t), "text": "가" * 400} for t in range(0, 3600, 60)]
        with mock.patch.object(transcribe, "get_audio_duration_sec", return_value=3600.0), \
                mock.patch.object(transcribe, "detect_silence_intervals", return_value=[]):
            check = transcribe.transcript_density(segments, "synthetic.m4a", duration_sec=5400.0)
        self.assertIsNotNone(check)
        self.assertAlmostEqual(check["active_min"], 60.0, delta=0.2)
        self.assertFalse(check["low"], check)
        for window in check.get("windows") or []:
            self.assertLessEqual(window["start_sec"], 3600.0)


if __name__ == "__main__":
    unittest.main()
