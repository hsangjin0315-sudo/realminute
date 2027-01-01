"""Stopping while paused with a client duration must cap at the pause boundary (#606 review)."""
from __future__ import annotations

import datetime
import json
import tempfile
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest import mock

from realminute import web
from realminute.recording import RECORDING_AUTO_STOP_SEC
from realminute.recording import SessionManager


class ManualStopPausedCapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.manager = SessionManager(Path(self.tmp.name) / "rec")

    def tearDown(self):
        self.tmp.cleanup()

    def _paused_session(self, title="paused"):
        sess = self.manager.create_session(title=title, project="demo",
                                           recording_source="portal_recording")
        sess.append_chunk_checked(b"Z" * 512, seq=0)
        now = datetime.datetime.now()
        # 10 minutes of audio, then a 20-minute pause with no further audio.
        sess.recording_started_at = (
            now.astimezone() - datetime.timedelta(minutes=30)
        ).isoformat(timespec="seconds")
        sess.last_audio_at = (now - datetime.timedelta(minutes=20)).isoformat()
        sess.paused_since = (now - datetime.timedelta(minutes=20)).isoformat()
        sess.paused_total_sec = 0
        sess._save_metadata()
        return sess

    def test_stop_while_paused_keeps_valid_claim(self):
        sess = self._paused_session()
        before = sess.last_audio_at
        sess.stop(duration_seconds=600, reason="manual")
        self.assertIsNone(sess.paused_since)
        self.assertEqual(sess.last_audio_at, before)
        # The 20-minute pause happened after the last audio, so it must not
        # zero out the 10 minutes of recorded audio.
        self.assertAlmostEqual(sess.duration_seconds, 600.0, delta=15.0)

    def test_stop_while_paused_still_caps_inflated_claim(self):
        sess = self._paused_session(title="paused-inflated")
        sess.stop(duration_seconds=3600, reason="manual")
        self.assertLess(sess.duration_seconds, 900.0)
        self.assertGreater(sess.duration_seconds, 0.0)

    @staticmethod
    def _at(seconds):
        return datetime.datetime(2026, 1, 1, 10) + datetime.timedelta(seconds=seconds)

    def _cloud_session(self):
        sess = self.manager.create_session(
            title="Synthetic cloud pause", project="demo",
            recording_source="portal_recording",
            recording_started_at=self._at(0).isoformat())
        sess.recording_relay = "cloud"
        sess.append_chunk_checked(b"Z" * 512, seq=0)
        self.assertTrue(sess.set_expected_chunks(1, 1, "client"))
        return sess

    def _relay(self, sess, seen, anchor, paused=None):
        # Use the same ordering as relay-seen: update pause state, then quiet.
        moment = self._at(seen)
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = moment
            if paused is not None:
                self.assertTrue(sess.set_paused(paused)["ok"])
            sess.note_relay(seen - anchor)

    def _stop_cloud(self, sess, claim, at=1800):
        moment = self._at(at)
        with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
            clock.datetime.now.return_value = moment
            result = sess.stop(duration_seconds=claim, reason="manual", check_chunks=True)
        self.assertTrue(result["ok"], result)

    def _resumed_cloud(self):
        sess = self._cloud_session()
        self._relay(sess, seen=600, anchor=600, paused=True)
        self._relay(sess, seen=1800, anchor=600, paused=False)
        self.assertEqual(sess.paused_total_sec, 1200.0)
        self.assertEqual(sess.last_audio_moment(), self._at(600))
        self.assertEqual(sess.last_audio_at, self._at(1800).isoformat())
        return sess

    def test_cloud_resume_without_new_audio_keeps_valid_claim(self):
        sess = self._resumed_cloud()
        self._stop_cloud(sess, 600)
        self.assertEqual(sess.duration_seconds, 600.0)
        self.assertEqual(sess.to_dict()["duration_formatted"], "10:00")
        self.assertEqual(sess.meeting_time, "10:00~10:30")
        saved = json.loads(sess.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["duration_seconds"], 600.0)
        self.assertEqual(saved["meeting_time"], sess.meeting_time)

    def test_cloud_resume_without_new_audio_caps_large_and_keeps_small_claims(self):
        for claim, expected in ((3600, 600.0), (86400, 600.0), (1e300, 600.0),
                                (300, 300.0), (0, 0.0), (-1, 0.0)):
            with self.subTest(claim=claim):
                sess = self._resumed_cloud()
                self._stop_cloud(sess, claim)
                self.assertEqual(sess.duration_seconds, expected)

    def test_cloud_pause_before_anchor_is_still_subtracted(self):
        sess = self._cloud_session()
        self._relay(sess, seen=120, anchor=120, paused=True)
        self._relay(sess, seen=420, anchor=120, paused=False)
        # More audio after the first pause, then a completed pause after it.
        self._relay(sess, seen=900, anchor=900, paused=True)
        self._relay(sess, seen=1800, anchor=900, paused=False)
        self.assertEqual(sess.paused_total_sec, 1200.0)
        self._stop_cloud(sess, 3600)
        self.assertEqual(sess.duration_seconds, 600.0)

    def test_cloud_new_audio_after_resume_counts_the_completed_pause(self):
        sess = self._resumed_cloud()
        self._relay(sess, seen=2100, anchor=2100)
        self._stop_cloud(sess, 3600, at=2100)
        self.assertEqual(sess.duration_seconds, 900.0)

    def test_cloud_anchor_inside_completed_pause_subtracts_only_overlap(self):
        sess = self._cloud_session()
        self._relay(sess, seen=600, anchor=600, paused=True)
        self._relay(sess, seen=1800, anchor=900, paused=False)
        self._stop_cloud(sess, 3600)
        self.assertEqual(sess.duration_seconds, 600.0)

    def test_multiple_completed_pauses_after_cloud_anchor_are_excluded(self):
        sess = self._resumed_cloud()
        self._relay(sess, seen=1900, anchor=600, paused=True)
        self._relay(sess, seen=2200, anchor=600, paused=False)
        self.assertEqual(sess.paused_total_sec, 1500.0)
        self._stop_cloud(sess, 3600, at=2200)
        self.assertEqual(sess.duration_seconds, 600.0)

    def test_cloud_stop_during_another_pause_keeps_the_audio_boundary(self):
        sess = self._resumed_cloud()
        self._relay(sess, seen=1900, anchor=600, paused=True)
        self._stop_cloud(sess, 3600, at=2200)
        self.assertIsNone(sess.paused_since)
        self.assertEqual(sess.paused_total_sec, 1500.0)
        self.assertEqual(sess.duration_seconds, 600.0)
        self.assertEqual(sess.last_audio_at, self._at(1800).isoformat())

    def test_cloud_pause_intervals_survive_reload_before_manual_stop(self):
        sess = self._resumed_cloud()
        original_audio = sess.audio_path.read_bytes()
        loaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.paused_total_sec, 1200.0)
        # Relay state is intentionally volatile, so refresh it after reload.
        self._relay(loaded, seen=1800, anchor=600, paused=False)
        self._stop_cloud(loaded, 600)
        reloaded = self.manager._load_session_dir(sess.session_dir)
        self.assertEqual(reloaded.duration_seconds, 600.0)
        self.assertEqual(reloaded.paused_total_sec, 1200.0)
        self.assertEqual(reloaded.audio_path.read_bytes(), original_audio)
        self.assertEqual(reloaded.pause_intervals, [(self._at(600), self._at(1800))])

    def test_legacy_pause_total_is_kept_alongside_new_intervals(self):
        sess = self._cloud_session()
        sess.paused_total_sec = 120.0
        sess._save_metadata()
        saved = json.loads(sess.meta_path.read_text(encoding="utf-8"))
        saved.pop("pause_intervals")
        sess.meta_path.write_text(json.dumps(saved), encoding="utf-8")
        loaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(loaded)
        self._relay(loaded, seen=600, anchor=600, paused=True)
        self._relay(loaded, seen=1800, anchor=600, paused=False)
        self._stop_cloud(loaded, 3600)
        self.assertEqual(loaded.paused_total_sec, 1320.0)
        self.assertEqual(loaded.duration_seconds, 480.0)

    def _load_aggregate_only(self, sess):
        saved = json.loads(sess.meta_path.read_text(encoding="utf-8"))
        saved.pop("pause_intervals")
        sess.meta_path.write_text(json.dumps(saved), encoding="utf-8")
        loaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.pause_intervals, [])
        return loaded

    def test_aggregate_only_pause_after_audio_keeps_valid_and_caps_inflated_claim(self):
        for claim in (600, 3600):
            with self.subTest(claim=claim):
                sess = self._resumed_cloud()
                audio = sess.audio_path.read_bytes()
                receipts = dict(sess.chunk_index)
                loaded = self._load_aggregate_only(sess)
                self.assertEqual(loaded.paused_total_sec, 1200.0)
                self.assertEqual(loaded.pause_ended_at, self._at(1800).isoformat())
                self._relay(loaded, seen=1800, anchor=600, paused=False)
                self.assertEqual(loaded.relay_seen, (self._at(1800), 1200.0))
                self.assertEqual(loaded.recording_elapsed_sec(until=self._at(600)), 600.0)
                self._stop_cloud(loaded, claim)
                self.assertEqual(loaded.duration_seconds, 600.0)
                reloaded = self.manager._load_session_dir(sess.session_dir)
                self.assertIsNotNone(reloaded)
                self.assertEqual(reloaded.duration_seconds, 600.0)
                self.assertEqual(reloaded.paused_total_sec, 1200.0)
                self.assertEqual(reloaded.pause_ended_at, self._at(1800).isoformat())
                self.assertEqual(reloaded.pause_intervals, [])
                self.assertEqual(reloaded.bytes_written, len(audio))
                self.assertEqual(reloaded.chunk_index, receipts)
                self.assertEqual(reloaded.audio_path.read_bytes(), audio)

    def test_aggregate_only_pause_wholly_before_audio_is_subtracted(self):
        sess = self._cloud_session()
        self._relay(sess, seen=120, anchor=120, paused=True)
        self._relay(sess, seen=420, anchor=120, paused=False)
        self._relay(sess, seen=600, anchor=600)
        loaded = self._load_aggregate_only(sess)
        self.assertEqual(loaded.paused_total_sec, 300.0)
        self._relay(loaded, seen=1800, anchor=600)
        self._stop_cloud(loaded, 3600)
        self.assertEqual(loaded.duration_seconds, 300.0)
        reloaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.duration_seconds, 300.0)
        self.assertEqual(reloaded.paused_total_sec, 300.0)
        self.assertEqual(reloaded.pause_ended_at, self._at(420).isoformat())
        self.assertEqual(reloaded.audio_path.read_bytes(), sess.audio_path.read_bytes())

    def test_aggregate_only_residual_subtracts_only_guaranteed_overlap(self):
        sess = self._cloud_session()
        self._relay(sess, seen=120, anchor=120, paused=True)
        self._relay(sess, seen=1800, anchor=600, paused=False)
        loaded = self._load_aggregate_only(sess)
        # Of 1680 seconds, at most 1200 fit between the anchor and resume.
        self.assertEqual(loaded.paused_total_sec, 1680.0)
        self._relay(loaded, seen=1800, anchor=600)
        self._stop_cloud(loaded, 3600)
        self.assertEqual(loaded.duration_seconds, 120.0)
        self.assertEqual(loaded.paused_total_sec, 1680.0)

    def test_aggregate_only_load_then_new_pause_and_reload_preserves_residual(self):
        for anchor, expected in ((600, 600.0), (2100, 900.0), (2400, 900.0)):
            with self.subTest(anchor=anchor):
                sess = self._resumed_cloud()
                audio = sess.audio_path.read_bytes()
                receipts = dict(sess.chunk_index)
                loaded = self._load_aggregate_only(sess)
                self._relay(loaded, seen=2100, anchor=anchor, paused=True)
                self._relay(loaded, seen=2400, anchor=anchor, paused=False)
                self.assertEqual(loaded.paused_total_sec, 1500.0)
                reloaded = self.manager._load_session_dir(sess.session_dir)
                self.assertIsNotNone(reloaded)
                self.assertEqual(reloaded.paused_total_sec, 1500.0)
                self.assertEqual(reloaded.pause_intervals, [(self._at(2100), self._at(2400))])
                self.assertEqual(reloaded.pause_ended_at, self._at(2400).isoformat())
                self.assertEqual(reloaded.paused_sec(self._at(2400)), 1500.0)
                self._relay(reloaded, seen=2400, anchor=anchor)
                self._stop_cloud(reloaded, 3600, at=2400)
                self.assertEqual(reloaded.duration_seconds, expected)
                final = self.manager._load_session_dir(sess.session_dir)
                self.assertIsNotNone(final)
                self.assertEqual(final.duration_seconds, expected)
                self.assertEqual(final.paused_total_sec, 1500.0)
                self.assertEqual(final.pause_intervals, [(self._at(2100), self._at(2400))])
                self.assertEqual(final.bytes_written, len(audio))
                self.assertEqual(final.chunk_index, receipts)
                self.assertEqual(final.audio_path.read_bytes(), audio)

    def test_missing_or_invalid_legacy_endpoint_keeps_current_accounting(self):
        for endpoint in (None, "invalid"):
            with self.subTest(endpoint=endpoint):
                sess = self._resumed_cloud()
                sess.pause_ended_at = endpoint
                sess._save_metadata()
                loaded = self._load_aggregate_only(sess)
                self.assertIsNone(loaded.pause_ended_at)
                with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
                    clock.datetime.now.return_value = self._at(2100)
                    self.assertEqual(loaded.paused_sec(), 1200.0)
                    self.assertEqual(loaded.recording_elapsed_sec(), 900.0)
                    self.assertFalse(loaded.auto_stop_if_overdue())
                self._relay(loaded, seen=1800, anchor=600)
                self._stop_cloud(loaded, 3600)
                self.assertEqual(loaded.duration_seconds, 600.0)
                self.assertEqual(loaded.paused_total_sec, 1200.0)

    def test_endpoint_before_known_pause_cannot_locate_legacy_residual(self):
        sess = self._resumed_cloud()
        sess.paused_total_sec += 120.0
        sess.pause_ended_at = self._at(500).isoformat()
        sess._save_metadata()
        loaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(loaded)
        self._relay(loaded, seen=1800, anchor=600)
        self.assertEqual(loaded.paused_sec(self._at(1800)), 1320.0)
        self._stop_cloud(loaded, 3600)
        self.assertEqual(loaded.duration_seconds, 600.0)
        self.assertEqual(loaded.paused_total_sec, 1320.0)

    def test_endpoint_after_active_pause_start_cannot_locate_legacy_residual(self):
        sess = self._resumed_cloud()
        loaded = self._load_aggregate_only(sess)
        self._relay(loaded, seen=1900, anchor=1900, paused=True)
        loaded.pause_ended_at = self._at(2200).isoformat()
        loaded._save_metadata()
        reloaded = self.manager._load_session_dir(sess.session_dir)
        self.assertIsNotNone(reloaded)
        self._relay(reloaded, seen=2400, anchor=2100)
        # The active pause contributes exactly 200 seconds before the anchor;
        # its conflicting completed endpoint cannot locate the old residual.
        self.assertEqual(reloaded.recording_elapsed_sec(until=self._at(2100)), 1900.0)
        self.assertEqual(reloaded.paused_sec(self._at(2400)), 1700.0)
        self._stop_cloud(reloaded, 3600, at=2400)
        self.assertEqual(reloaded.duration_seconds, 1900.0)
        self.assertEqual(reloaded.paused_total_sec, 1700.0)

    def test_legacy_automatic_stops_without_endpoint_keep_existing_estimate(self):
        for stop_kind in ("stalled", "automatic"):
            with self.subTest(stop_kind=stop_kind):
                sess = self._cloud_session()
                sess.recording_relay = ""
                sess.last_audio_at = self._at(600).isoformat()
                sess.paused_total_sec = 120.0
                sess._save_metadata()
                loaded = self._load_aggregate_only(sess)
                self.assertIsNone(loaded.pause_ended_at)
                # The cap cannot prove where the legacy pause occurred, but
                # server-generated claims keep their existing aggregate policy.
                self.assertEqual(loaded.recording_elapsed_sec(until=self._at(600)), 600.0)
                with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
                    clock.datetime.now.return_value = self._at(1800 + RECORDING_AUTO_STOP_SEC)
                    stopped = loaded.stop_stalled() if stop_kind == "stalled" \
                        else loaded.auto_stop_if_overdue()
                self.assertTrue(stopped)
                self.assertEqual(loaded.duration_seconds, 480.0)
                reloaded = self.manager._load_session_dir(sess.session_dir)
                self.assertIsNotNone(reloaded)
                self.assertEqual(reloaded.duration_seconds, 480.0)
                self.assertEqual(reloaded.paused_total_sec, 120.0)
                self.assertEqual(reloaded.pause_intervals, [])

    def test_repeat_stop_and_late_relay_do_not_change_completed_duration(self):
        sess = self._resumed_cloud()
        self._stop_cloud(sess, 600)
        stopped_at = sess.stopped_at
        self._relay(sess, seen=2400, anchor=2400)
        self.assertFalse(sess.set_paused(True, now=self._at(2400))["ok"])
        self._stop_cloud(sess, 86400, at=2400)
        self.assertEqual(sess.stopped_at, stopped_at)
        self.assertEqual(sess.duration_seconds, 600.0)
        self.assertEqual(sess.paused_total_sec, 1200.0)

    def test_stalled_and_automatic_cloud_stops_use_the_same_pause_boundary(self):
        for stop_kind, elapsed in (("stalled", 200), ("automatic", RECORDING_AUTO_STOP_SEC)):
            with self.subTest(stop_kind=stop_kind):
                sess = self._resumed_cloud()
                seen = 1800 + elapsed
                self._relay(sess, seen=seen, anchor=600)
                moment = self._at(seen)
                with mock.patch("realminute.recording.session.datetime", wraps=datetime) as clock:
                    clock.datetime.now.return_value = moment
                    stopped = sess.stop_stalled() if stop_kind == "stalled" \
                        else sess.auto_stop_if_overdue()
                self.assertTrue(stopped)
                self.assertEqual(sess.stop_reason, "auto")
                self.assertEqual(sess.duration_seconds, 600.0)

    def test_portal_rejects_negative_and_extreme_lengths_without_closing_pause(self):
        sess = self._resumed_cloud()
        self._relay(sess, seen=1900, anchor=600, paused=True)
        original_metadata = sess.meta_path.read_bytes()
        handler = web.MeetingsHandlerMixin()
        for claim in (-1, 86401, 10 ** 400, -(10 ** 400), float("inf")):
            with self.subTest(claim=claim), \
                    mock.patch.object(handler, "_meet_backend_or_503", return_value=self.manager), \
                    mock.patch.object(handler, "_meet_session", return_value=sess), \
                    mock.patch.object(handler, "_meet_read_json", return_value={
                        "session_id": sess.session_id, "duration_seconds": claim}), \
                    mock.patch.object(handler, "_write_json", create=True) as response:
                handler._handle_meet_stop()
                response.assert_called_once_with(HTTPStatus.BAD_REQUEST, {
                    "ok": False, "error": "녹음 길이가 올바르지 않습니다."})
                self.assertEqual(sess.status, "recording")
                self.assertEqual(sess.paused_since, self._at(1900).isoformat())
                self.assertEqual(sess.paused_total_sec, 1200.0)
                self.assertEqual(sess.meta_path.read_bytes(), original_metadata)


if __name__ == "__main__":
    unittest.main()
