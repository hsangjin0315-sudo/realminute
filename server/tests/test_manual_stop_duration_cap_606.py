"""Manual stop must not store a client wall-clock duration far beyond the received audio (#606)."""
from __future__ import annotations

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute.recording import SessionManager


class ManualStopDurationCapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.manager = SessionManager(Path(self.tmp.name) / "rec")

    def tearDown(self):
        self.tmp.cleanup()

    def test_inflated_manual_duration_is_capped_at_last_audio(self):
        sess = self.manager.create_session(title="dur", project="demo",
                                           recording_source="portal_recording")
        sess.append_chunk_checked(b"Z" * 512, seq=0)
        cap = sess.recording_elapsed_sec(until=sess.last_audio_moment())
        sess.stop(duration_seconds=3600, reason="manual")
        self.assertLess(sess.duration_seconds, 60.0)
        self.assertLessEqual(sess.duration_seconds, cap + 5.0)
        self.assertLess(sess.duration_seconds, 3600.0)

    def test_smaller_claim_is_kept(self):
        sess = self.manager.create_session(title="dur", project="demo",
                                           recording_source="portal_recording")
        sess.recording_started_at = (
            datetime.datetime.now().astimezone() - datetime.timedelta(minutes=60)
        ).isoformat(timespec="seconds")
        sess.append_chunk_checked(b"Z" * 512, seq=0)
        sess.stop(duration_seconds=60, reason="manual")
        self.assertAlmostEqual(sess.duration_seconds, 60.0, delta=1.0)

    def test_no_audio_keeps_client_duration(self):
        sess = self.manager.create_session(title="dur", project="demo",
                                           recording_source="portal_recording")
        sess.stop(duration_seconds=3670.0, reason="manual")
        self.assertEqual(sess.duration_seconds, 3670.0)

    @staticmethod
    def _at(seconds):
        return datetime.datetime(2026, 1, 1, 10) + datetime.timedelta(seconds=seconds)

    def test_empty_resumed_portal_keeps_claim_after_reload(self):
        for relay in ("", "cloud"):
            with self.subTest(relay=relay):
                sess = self.manager.create_session(
                    title="Synthetic empty pause", project="demo",
                    recording_source="portal_recording",
                    recording_started_at=self._at(0).isoformat())
                sess.recording_relay = relay
                self.assertTrue(sess.set_paused(True, now=self._at(0))["ok"])
                self.assertTrue(sess.set_paused(False, now=self._at(1800))["ok"])
                self.assertEqual(sess.last_audio_at, self._at(1800).isoformat())
                with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
                    clock.datetime.now.return_value = self._at(1800)
                    if relay:
                        sess.note_relay(0)
                    self.assertEqual(sess.last_audio_moment(), self._at(1800))
                    clock.datetime.now.return_value = self._at(1870)
                    result = sess.stop(duration_seconds=3670, reason="manual", check_chunks=True)
                self.assertTrue(result["ok"], result)
                self.assertEqual(sess.duration_seconds, 3670.0)
                self.assertEqual(sess.bytes_written, 0)
                self.assertEqual(sess.chunk_index, {})
                loaded = self.manager._load_session_dir(sess.session_dir)
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded.duration_seconds, 3670.0)
                self.assertEqual(loaded.bytes_written, 0)
                self.assertEqual(loaded.chunk_index, {})
                self.assertEqual(loaded.audio_path.read_bytes(), b"")
                self.assertEqual(loaded.last_audio_at, self._at(1800).isoformat())
                self.assertEqual(loaded.paused_total_sec, 1800.0)
                self.assertEqual(loaded.pause_intervals, [(self._at(0), self._at(1800))])

    def test_zero_length_only_receipt_keeps_claim_after_reload(self):
        sess = self.manager.create_session(
            title="Synthetic empty receipt", project="demo",
            recording_source="portal_recording",
            recording_started_at=self._at(0).isoformat())
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = self._at(600)
            sess.append_chunk_checked(b"", seq=0)
        self.assertTrue(sess.set_expected_chunks(1, 1, "client"))
        receipts = dict(sess.chunk_index)
        self.assertEqual(receipts["0"]["len"], 0)
        loaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.bytes_written, 0)
        self.assertEqual(loaded.chunks_received, 1)
        self.assertEqual(loaded.last_audio_moment(), self._at(600))
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = self._at(1870)
            result = loaded.stop(duration_seconds=3670, reason="manual", check_chunks=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(loaded.duration_seconds, 3670.0)
        reloaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.duration_seconds, 3670.0)
        self.assertEqual(reloaded.bytes_written, 0)
        self.assertEqual(reloaded.chunk_index, receipts)
        self.assertEqual(reloaded.audio_path.read_bytes(), b"")

    def test_positive_out_of_order_receipt_caps_claim_after_reload(self):
        sess = self.manager.create_session(
            title="Synthetic retained receipt", project="demo",
            recording_source="portal_recording",
            recording_started_at=self._at(0).isoformat())
        audio = b"Z" * 512
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = self._at(600)
            sess.append_chunk_checked(audio, seq=1)
        self.assertEqual(sess.bytes_written, 0)
        self.assertEqual(sess.chunk_index["1"]["len"], len(audio))
        loaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.bytes_written, 0)
        self.assertEqual(loaded.last_audio_moment(), self._at(600))
        metadata = loaded.meta_path.read_bytes()
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = self._at(1870)
            blocked = loaded.stop(duration_seconds=3600, reason="manual", check_chunks=True)
            self.assertFalse(blocked["ok"], blocked)
            self.assertEqual(loaded.status, "recording")
            self.assertEqual(loaded.duration_seconds, 0.0)
            self.assertEqual(loaded.meta_path.read_bytes(), metadata)
            result = loaded.stop(duration_seconds=3600, reason="manual")
        self.assertTrue(result["ok"], result)
        self.assertEqual(loaded.duration_seconds, 600.0)
        reloaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.duration_seconds, 600.0)
        self.assertEqual(reloaded.bytes_written, 0)
        self.assertEqual(reloaded.chunk_index, sess.chunk_index)
        self.assertEqual(reloaded._chunk_part_path(1).read_bytes(), audio)
        self.assertEqual(reloaded.audio_path.read_bytes(), b"")

    def test_upload_keeps_client_duration(self):
        sess = self.manager.create_session(title="up", project="demo",
                                           recording_source="upload")
        sess.append_chunk_checked(b"Z" * 512, seq=0)
        sess.stop(duration_seconds=3600, reason="manual")
        self.assertEqual(sess.duration_seconds, 3600.0)


if __name__ == "__main__":
    unittest.main()
