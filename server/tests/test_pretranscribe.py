#!/usr/bin/env python3
"""Pre-transcription of finished chunks while a recording is still in progress.

Audio is synthetic (ffmpeg sine/anullsrc generated into a temp folder); no real API is called.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import realminute.transcribe as tr
from realminute.job import JobStore

from realminute.pretranscribe import PRETRANSCRIBE_ENV, PretranscribeWorker, pretranscribe_enabled

CHUNK = 5.0  # shrink the 480 s boundary so a few synthetic seconds exercise it


def _ffmpeg_ok() -> bool:
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    except OSError:
        return False
    return "libopus" in out


def _make_webm(path: Path, seconds: int, silent: bool = False) -> None:
    """A header-less (live) webm like the browser recorder produces."""
    src = "anullsrc=r=48000:cl=mono" if silent else "sine=frequency=440"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", src, "-t", str(seconds),
                    "-c:a", "libopus", "-f", "webm", "-live", "1", str(path)], check=True)


def _ok(text: str) -> dict:
    return {"metadata": {"finishReason": "STOP"},
            "segments": [{"speaker": "spk_1", "start_sec": 0.0, "end_sec": 1.0, "text": text}]}


@unittest.skipUnless(_ffmpeg_ok(), "ffmpeg with libopus is required")
class PretranscribeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        p = patch.object(tr, "CHUNK_SECONDS", CHUNK)
        p.start()
        self.addCleanup(p.stop)
        self.full = self.tmp / "full.webm"
        _make_webm(self.full, 28)
        data = self.full.read_bytes()
        self.prefix = self.tmp / "audio.webm"  # the file as it looks mid-recording
        self.prefix.write_bytes(data[: int(len(data) * 0.6)])  # about 17 s of 28 s
        self.pre = self.tmp / tr.PRETRANSCRIBE_DIRNAME

    def _pre(self, client, index, **kw):
        kw.setdefault("custom_vocabulary", ["alpha"])
        return tr.pretranscribe_chunk(client, self.prefix, index, self.pre, **kw)

    def _final(self, client, audio=None, **kw):
        kw.setdefault("custom_vocabulary", ["alpha"])
        with patch.object(tr, "detect_silence_intervals", return_value=[]):
            return tr.transcribe_chunked(client, audio or self.full, known_duration_sec=28.0,
                                         precache_dir=self.pre, **kw)

    def test_final_run_does_not_resend_chunks_done_during_recording(self) -> None:
        early = MagicMock()
        early.transcribe.side_effect = [_ok("c0"), _ok("c1"), _ok("c2")]
        self.assertEqual([self._pre(early, i) for i in range(3)], ["new"] * 3)
        # chunk 3 is only partly recorded (about 2 s of 5 s): not stored
        self.assertEqual(self._pre(early, 3), "short")
        self.assertEqual(early.transcribe.call_count, 3)

        final = MagicMock()
        final.transcribe.side_effect = [_ok("c3"), _ok("c4"), _ok("c5")]
        res = self._final(final)
        self.assertEqual(final.transcribe.call_count, 3)  # only chunks 3, 4, 5
        self.assertEqual([s["text"] for s in res["segments"]], ["c0", "c1", "c2", "c3", "c4", "c5"])
        self.assertEqual(res["metadata"]["chunks_from_pretranscribe"], 3)
        self.assertEqual([c["index"] for c in res["metadata"]["chunks"] if c.get("from_pretranscribe")], [0, 1, 2])

    def test_early_chunk_bytes_equal_final_chunk_bytes(self) -> None:
        a, b = self.tmp / "a.m4a", self.tmp / "b.m4a"
        for i in range(3):
            tr._encode_chunk(self.prefix, i * CHUNK, CHUNK, a)
            tr._encode_chunk(self.full, i * CHUNK, CHUNK, b)
            self.assertEqual(a.read_bytes(), b.read_bytes(), f"chunk {i}")

    def test_rerun_of_same_chunk_is_a_noop(self) -> None:
        c = MagicMock()
        c.transcribe.side_effect = [_ok("c0")]
        self.assertEqual(self._pre(c, 0), "new")
        self.assertEqual(self._pre(c, 0), "exists")
        self.assertEqual(c.transcribe.call_count, 1)

    def test_changed_vocabulary_invalidates_early_chunks(self) -> None:
        early = MagicMock()
        early.transcribe.side_effect = [_ok("old0")]
        self._pre(early, 0)
        final = MagicMock()
        final.transcribe.side_effect = [_ok(f"n{i}") for i in range(6)]
        res = self._final(final, custom_vocabulary=["alpha", "beta"])
        self.assertEqual(final.transcribe.call_count, 6)
        self.assertNotIn("chunks_from_pretranscribe", res["metadata"])
        self.assertEqual(res["segments"][0]["text"], "n0")

    def test_changed_model_or_mode_invalidates_early_chunks(self) -> None:
        early = MagicMock()
        early.transcribe.side_effect = [_ok("old0")]
        self._pre(early, 0)
        for kw in ({"model": "other-model"}, {"mode": "plain"}):
            final = MagicMock()
            final.transcribe.side_effect = [_ok(f"n{i}") for i in range(6)]
            self._final(final, **kw)
            self.assertEqual(final.transcribe.call_count, 6, kw)

    def test_llm_engine_keys_on_languages_not_vocabulary(self) -> None:
        early = MagicMock()
        early.transcribe_llm.return_value = _ok("ko0")
        self._pre(early, 0, engine="llm", languages=["ko", "mn"], custom_vocabulary=["x"])
        same = MagicMock()
        same.transcribe_llm.return_value = _ok("zz")
        res = self._final(same, engine="llm", languages=["mn", "ko"], custom_vocabulary=["y"])
        self.assertEqual(res["metadata"]["chunks_from_pretranscribe"], 1)
        self.assertEqual(same.transcribe_llm.call_count, 5)
        other = MagicMock()
        other.transcribe_llm.return_value = _ok("zz")
        self._final(other, engine="llm", languages=["ko", "uz"])
        self.assertEqual(other.transcribe_llm.call_count, 6)

    def test_changed_audio_is_simply_a_miss(self) -> None:
        early = MagicMock()
        early.transcribe.side_effect = [_ok("old0")]
        self._pre(early, 0)
        other = self.tmp / "other.webm"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(self.full), "-af", "volume=0.5",
                        "-c:a", "libopus", "-f", "webm", str(other)], check=True)
        final = MagicMock()
        final.transcribe.side_effect = [_ok(f"n{i}") for i in range(6)]
        self._final(final, audio=other)
        self.assertEqual(final.transcribe.call_count, 6)


@unittest.skipUnless(_ffmpeg_ok(), "ffmpeg with libopus is required")
class PretranscribeWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        for p in (patch.object(tr, "CHUNK_SECONDS", CHUNK),
                  patch.dict(os.environ, {PRETRANSCRIBE_ENV: "1"}),
                  patch.object(tr, "extract_custom_vocabulary", return_value=["alpha"])):
            p.start()
            self.addCleanup(p.stop)
        self.sdir = self.tmp / "s1"
        self.sdir.mkdir()
        self.audio = self.sdir / "audio.webm"
        _make_webm(self.audio, 17)
        self.saved = []
        self.session = SimpleNamespace(
            session_id="s1", status="recording", audio_path=self.audio, session_dir=self.sdir,
            project="", speech_language="ko", metadata_damaged=False, audio_damaged=None,
            early_silence=False, _lock=threading.RLock(), elapsed=1000.0,
            _save_metadata=lambda: self.saved.append(True))
        self.session.recording_elapsed_sec = lambda: self.session.elapsed
        self.jobs = JobStore(self.tmp / "_jobs")
        self.client = MagicMock()
        self.client.transcribe.side_effect = [_ok(f"c{i}") for i in range(10)]
        self.manager = SimpleNamespace(sessions={"s1": self.session},
                                         get_session_for_write=lambda sid: self.session)
        self.worker = PretranscribeWorker(
            self.manager, self.jobs, self.tmp, lambda: tr, lambda lang: "transcribe",
            client_factory=lambda: self.client)

    def test_walks_forward_one_chunk_per_step_and_waits_for_the_audio(self) -> None:
        got = [self.worker.run_once() for _ in range(5)]
        self.assertEqual(got, ["new", "new", "new", "short", "short"])
        self.assertEqual(self.client.transcribe.call_count, 3)

    def test_waits_until_chunk_plus_margin_has_been_recorded(self) -> None:
        with patch.object(tr, "CHUNK_THRESHOLD_SEC", 600.0):
            self.session.elapsed = 610.0  # still inside the single-call range of the final run
            self.assertEqual(self.worker.run_once(), "idle")
            self.session.elapsed = 616.0
            self.assertEqual(self.worker.run_once(), "new")

    def test_switch_off_and_busy_and_not_recording(self) -> None:
        with patch.dict(os.environ, {PRETRANSCRIBE_ENV: "0"}):
            self.assertEqual(self.worker.run_once(), "off")
        self.jobs.jobs_dir.mkdir(parents=True, exist_ok=True)
        (self.jobs.jobs_dir / "j1.json").write_text(json.dumps({"stage": "running"}), encoding="utf-8")
        self.assertEqual(self.worker.run_once(), "busy")
        (self.jobs.jobs_dir / "j1.json").unlink()
        self.session.status = "completed"
        self.assertEqual(self.worker.run_once(), "idle")
        self.assertEqual(self.client.transcribe.call_count, 0)

    def test_silent_first_two_minutes_sets_flag_and_sends_nothing(self) -> None:
        _make_webm(self.audio, 17, silent=True)
        self.assertEqual(self.worker.run_once(), "silence")
        self.assertTrue(self.session.early_silence)
        self.assertTrue(self.saved)
        self.assertEqual(self.worker.run_once(), "idle")
        self.assertEqual(self.client.transcribe.call_count, 0)

    def test_sound_leaves_flag_off(self) -> None:
        self.worker.run_once()
        self.assertFalse(self.session.early_silence)

    def test_vocabulary_is_read_fresh_each_step(self) -> None:
        self.worker.run_once()
        with patch.object(tr, "extract_custom_vocabulary", return_value=["alpha", "beta"]) as ex:
            self.worker.run_once()
        ex.assert_called_once()

    def test_custom_module_without_flag_stays_off(self) -> None:
        custom = SimpleNamespace(
            pretranscribe_chunk=tr.pretranscribe_chunk,
            detect_max_volume_db=tr.detect_max_volume_db,
            SILENT_AUDIO_MAX_DB=tr.SILENT_AUDIO_MAX_DB,
            CHUNK_SECONDS=tr.CHUNK_SECONDS,
            CHUNK_THRESHOLD_SEC=tr.CHUNK_THRESHOLD_SEC,
            extract_custom_vocabulary=tr.extract_custom_vocabulary,
            GeminiTranscribeClient=tr.GeminiTranscribeClient,
            PRETRANSCRIBE_DIRNAME=tr.PRETRANSCRIBE_DIRNAME,
            DEFAULT_MODEL=tr.DEFAULT_MODEL,
        )
        self.assertFalse(hasattr(custom, "PRETRANSCRIBE_COMPATIBLE"))
        worker = PretranscribeWorker(
            self.manager, self.jobs, self.tmp, lambda: custom, lambda lang: "transcribe",
            client_factory=lambda: self.client)
        self.assertEqual(worker.run_once(), "off")
        self.assertEqual(self.client.transcribe.call_count, 0)


class PretranscribeSwitchTests(unittest.TestCase):
    def _enabled(self, **env):
        with patch.dict(os.environ, env, clear=False):
            if PRETRANSCRIBE_ENV not in env:
                os.environ.pop(PRETRANSCRIBE_ENV, None)
            return pretranscribe_enabled()

    def test_on_by_default(self) -> None:
        self.assertTrue(self._enabled())

    def test_off_switch_turns_it_off(self) -> None:
        for value in ("0", "false", "off", "no"):
            self.assertFalse(self._enabled(**{PRETRANSCRIBE_ENV: value}), value)

    def test_a_retired_until_date_no_longer_turns_it_off(self) -> None:
        self.assertTrue(self._enabled(MINUTES_PRETRANSCRIBE_UNTIL="2020-01-01"))


if __name__ == "__main__":
    unittest.main()
