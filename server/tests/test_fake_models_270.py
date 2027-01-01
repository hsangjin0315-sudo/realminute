#!/usr/bin/env python3
from __future__ import annotations

import math
import os
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import realminute.job as job
from realminute import transcribe as tr
from realminute.fake_models import (
    FAKE_MODELS_ENV,
    FAKE_SCENARIOS,
    FakeAuthoringRunner,
    FakeReviewRunner,
    FakeTranscribeClient,
    ScenarioFakeReviewRunner,
    build_fake_authoring_runner,
    fake_scenario,
    transcribe_client_if_fake,
)

os.environ["MINUTES_VOCAB_PROVIDER"] = "none"

_RATE = 8000


def _make_wav(path: Path, seconds: float, tone: bool) -> Path:
    frames = int(_RATE * seconds)
    with wave.open(str(path), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(_RATE)
        for i in range(frames):
            sample = int(12000 * math.sin(2 * math.pi * 440 * i / _RATE)) if tone else 0
            fh.writeframes(struct.pack("<h", sample))
    return path


def _env(**overrides):
    base = {k: v for k, v in os.environ.items() if k != FAKE_MODELS_ENV}
    base.update(overrides)
    return mock.patch.dict(os.environ, base, clear=True)


def _quiet_pipeline_patches():
    return (
        mock.patch.object(tr, "extract_custom_vocabulary", return_value=[]),
        mock.patch.object(tr, "fetch_meeting_context", return_value=[]),
        mock.patch.object(tr, "fetch_entity_context", return_value=[]),
    )


class TestFakeSwitchOffByDefault(unittest.TestCase):
    def test_unset_means_off(self) -> None:
        with _env():
            self.assertIsNone(fake_scenario())

    def test_empty_means_off(self) -> None:
        with _env(**{FAKE_MODELS_ENV: "  "}):
            self.assertIsNone(fake_scenario())

    def test_off_builds_real_runners(self) -> None:
        with _env():
            old_runner, old_review = job.MINUTES_RUNNER, job.MINUTES_REVIEW_RUNNER
            job.MINUTES_RUNNER, job.MINUTES_REVIEW_RUNNER = "server", "codex"
            try:
                self.assertIs(type(job.build_authoring_runner()), job.OpencodeServerRunner)
                self.assertIs(type(job.build_review_runner(object())), job.CodexReviewAdapter)
                self.assertIs(type(job.build_authoring_runner_for("opus")),
                              job.ClaudeAuthoringAdapter)
            finally:
                job.MINUTES_RUNNER, job.MINUTES_REVIEW_RUNNER = old_runner, old_review

    def test_off_transcribe_builds_real_client(self) -> None:
        with _env(), tempfile.TemporaryDirectory() as tmp:
            audio = _make_wav(Path(tmp) / "tone.wav", 3.0, tone=True)
            stub = {"segments": [{
                "speaker": "spk_1", "start": "00:00:00", "end": "00:00:03",
                "start_sec": 0.0, "end_sec": 3.0, "text": "짧은 확인 발언입니다",
            }], "full_transcript": "짧은 확인 발언입니다",
                "metadata": {"finishReason": "STOP"}}
            patches = _quiet_pipeline_patches()
            with mock.patch.object(tr.GeminiTranscribeClient, "transcribe",
                                    return_value=dict(stub)) as real_transcribe, \
                    mock.patch.object(tr, "check_audio_has_sound"), \
                    mock.patch.object(tr, "resolve_audio_duration_sec", return_value=3.0), \
                    mock.patch.object(tr, "detect_audio_quality", return_value=None), \
                    patches[0], patches[1], patches[2]:
                res = tr.run_transcription_pipeline(
                    audio_path=audio, engine="transcribe",
                    enable_audio_cleanup=False)
            real_transcribe.assert_called()
            self.assertEqual(
                res["transcription_result"]["full_transcript"], "짧은 확인 발언입니다")

    def test_fake_runners_have_no_ensure_server(self) -> None:
        with _env(**{FAKE_MODELS_ENV: "ok"}):
            authoring = job.build_authoring_runner()
            review = job.build_review_runner(authoring)
            self.assertIs(type(authoring), ScenarioFakeReviewRunner)
            self.assertIs(type(review), ScenarioFakeReviewRunner)
            self.assertFalse(hasattr(authoring, "ensure_server"))
            self.assertFalse(hasattr(review, "ensure_server"))
            for name in ("run", "resume", "continue_unwritten", "revise",
                         "request_cancel", "clear_cancel", "cancel_requested",
                         "cancel", "close"):
                self.assertTrue(callable(getattr(authoring, name, None)), name)
            self.assertTrue(callable(getattr(review, "review", None)))
            self.assertTrue(callable(getattr(authoring, "review", None)))


class TestUnknownScenarioFailsLoudly(unittest.TestCase):
    def test_unknown_names_raise_at_use_time(self) -> None:
        with _env(**{FAKE_MODELS_ENV: "bogus-model"}):
            with self.assertRaises(RuntimeError) as ctx:
                FakeTranscribeClient()
            self.assertIn("bogus-model", str(ctx.exception))
            with self.assertRaises(RuntimeError):
                transcribe_client_if_fake(object)
            with self.assertRaises(RuntimeError):
                job.build_authoring_runner()
            with self.assertRaises(RuntimeError):
                job.build_review_runner(object())
            with self.assertRaises(RuntimeError):
                job.build_authoring_runner_for("opus")
        with self.assertRaises(RuntimeError):
            FakeAuthoringRunner(scenario="bogus-model")


class TestFakeTranscriberScenarios(unittest.TestCase):
    def test_deterministic_per_scenario(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = _make_wav(Path(tmp) / "tone.wav", 20.0, tone=True)
            for scenario in FAKE_SCENARIOS:
                first = FakeTranscribeClient(scenario).transcribe(audio)
                second = FakeTranscribeClient(scenario).transcribe(audio)
                self.assertEqual(first, second, scenario)
                llm_first = FakeTranscribeClient(scenario).transcribe_llm(audio)
                llm_second = FakeTranscribeClient(scenario).transcribe_llm(audio)
                self.assertEqual(llm_first, llm_second, scenario)

    def test_ok_spans_full_duration_in_korean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = _make_wav(Path(tmp) / "tone.wav", 20.0, tone=True)
            res = FakeTranscribeClient("ok").transcribe(audio)
            self.assertTrue(res["segments"])
            self.assertAlmostEqual(max(s["end_sec"] for s in res["segments"]), 20.0)
            self.assertEqual(min(s["start_sec"] for s in res["segments"]), 0.0)
            self.assertIsNone(tr.detect_language_mismatch(res["segments"], ["ko"]))

    def test_silence_invented_invents_but_silence_guard_still_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            silent = _make_wav(Path(tmp) / "silent.wav", 10.0, tone=False)
            invented = FakeTranscribeClient("silence-invented").transcribe(silent)
            self.assertTrue(invented["segments"])
            self.assertTrue(any("새벼리" in s["text"] for s in invented["segments"]))
            with _env(**{FAKE_MODELS_ENV: "silence-invented"}), \
                    self.assertRaises(tr.SilentAudioError), \
                    _quiet_pipeline_patches()[0], \
                    _quiet_pipeline_patches()[1], \
                    _quiet_pipeline_patches()[2]:
                tr.run_transcription_pipeline(audio_path=silent, enable_audio_cleanup=False)

    def test_wrong_language_is_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = _make_wav(Path(tmp) / "tone.wav", 20.0, tone=True)
            res = FakeTranscribeClient("wrong-language").transcribe(audio)
            self.assertTrue(res["segments"])
            mismatch = tr.detect_language_mismatch(res["segments"], ["ko"])
            self.assertIsNotNone(mismatch)
            self.assertIn("en", mismatch["detected"])

    def test_partial_covers_only_first_part(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = _make_wav(Path(tmp) / "tone.wav", 20.0, tone=True)
            res = FakeTranscribeClient("partial").transcribe(audio)
            self.assertTrue(res["segments"])
            self.assertLess(max(s["end_sec"] for s in res["segments"]), 20.0 * 0.5)

    def test_empty_flows_into_empty_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = _make_wav(Path(tmp) / "tone.wav", 5.0, tone=True)
            res = FakeTranscribeClient("empty").transcribe(audio)
            self.assertEqual(res["segments"], [])
            self.assertEqual(res["full_transcript"], "")
            out_json = Path(tmp) / "bundle.json"
            with _env(**{FAKE_MODELS_ENV: "empty"}), \
                    _quiet_pipeline_patches()[0], \
                    _quiet_pipeline_patches()[1], \
                    _quiet_pipeline_patches()[2]:
                bundle = tr.run_transcription_pipeline(
                    audio_path=audio, output_json=out_json,
                    enable_audio_cleanup=False)
            self.assertEqual(bundle["transcription_result"]["segments"], [])

    def test_garbage_is_flagged_by_density_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = _make_wav(Path(tmp) / "tone.wav", 5.0, tone=True)
            res = FakeTranscribeClient("garbage").transcribe(audio)
            self.assertTrue(res["segments"])
            self.assertEqual(tr._speech_coverage_sec(res["segments"]), 0.0)
            with mock.patch.object(tr, "detect_silence_intervals",
                                    return_value=[(0.0, None)]), \
                    mock.patch.object(tr, "get_audio_duration_sec",
                                       return_value=589.0):
                flagged = tr.transcript_density(res["segments"], audio, 589.0)
                clean = tr.transcript_density([], audio, 589.0)
            self.assertTrue(flagged["low"])
            self.assertEqual(flagged["reasons"], ["no_speech"])
            self.assertFalse(clean["low"])


class TestFakeWriterScenarios(unittest.TestCase):
    def _run(self, runner, session_dir: Path):
        argv = ["opencode", "run", "bundle.json", "--agent", "minutes-skill"]
        return runner.run(argv, session_dir / "bundle.json", {"profile": "test"})

    def test_ok_writes_valid_demo_world_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            for scenario in ("ok", "silence-invented", "wrong-language", "partial"):
                res = self._run(FakeAuthoringRunner(scenario=scenario), session_dir)
                self.assertTrue(res["ok"], scenario)
            text = (session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
            self.assertIn("새벼리", text)
            ok, errors = job.validate_minutes_text(text)
            self.assertTrue(ok, errors)

    def test_empty_and_garbage_fail_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            self.assertEqual(
                self._run(FakeAuthoringRunner(scenario="empty"), session_dir)["ok"], True)
            empty_text = (session_dir / "minutes" / "v1" / "minutes.md").read_text(
                encoding="utf-8")
            ok, _ = job.validate_minutes_text(empty_text)
            self.assertFalse(ok)
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            self._run(FakeAuthoringRunner(scenario="garbage"), session_dir)
            garbage_text = (session_dir / "minutes" / "v1" / "minutes.md").read_text(
                encoding="utf-8")
            ok, _ = job.validate_minutes_text(garbage_text)
            self.assertFalse(ok)

    def test_review_roundtrip_and_invalid_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            bundle = session_dir / "bundle.json"
            bundle.write_text("{}", encoding="utf-8")
            runner = FakeAuthoringRunner(scenario="ok")
            self._run(runner, session_dir)
            review = FakeReviewRunner(scenario="ok")
            res = review.review(bundle, {"profile": "test"}, {"project": "demo"},
                                {"version": 1, "files": []})
            self.assertTrue(res["ok"])
            ok, errors = job.validate_minutes_text(
                (session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8"))
            self.assertTrue(ok, errors)
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            bundle = session_dir / "bundle.json"
            bundle.write_text("{}", encoding="utf-8")
            self._run(FakeAuthoringRunner(scenario="empty"), session_dir)
            res = FakeReviewRunner(scenario="empty").review(
                bundle, {"profile": "test"}, {}, {"version": 1, "files": []})
            self.assertTrue(res["ok"])
            ok, _ = job.validate_minutes_text(
                (session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8"))
            self.assertFalse(ok)

    def test_opus_claude_argv_completes_without_real_claude(self) -> None:
        with _env(**{FAKE_MODELS_ENV: "ok"}), tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            bundle = session_dir / "bundle.json"
            runner = job.build_authoring_runner_for("opus")
            self.assertIs(type(runner), ScenarioFakeReviewRunner)
            res = runner.run(["claude", "-p", "synthetic prompt", "--model", "opus"],
                             bundle, {"profile": "test"})
            self.assertTrue(res["ok"])
            ok, errors = job.validate_minutes_text(
                (session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8"))
            self.assertTrue(ok, errors)

    def test_revise_continue_and_cancel_contracts(self) -> None:
        with _env(**{FAKE_MODELS_ENV: "ok"}), tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            bundle = session_dir / "bundle.json"
            runner = build_fake_authoring_runner()
            self._run(runner, session_dir)
            resumed = runner.continue_unwritten(bundle, {}, {}, "fake-sess-1")
            self.assertTrue(resumed["ok"])
            revised = runner.revise(bundle, {}, {}, "다시 써줘", "fake-sess-1")
            self.assertTrue(revised["ok"])
            self.assertEqual({path.parent.name for path in session_dir.glob("minutes/*/minutes.md")},
                             {"v1", "v2", "v3"})
            runner.request_cancel(session_dir)
            self.assertTrue(runner.cancel_requested(session_dir))
            cancel_res = runner.cancel(session_dir, "fake-sess-1")
            self.assertTrue(cancel_res["ok"])
            runner.clear_cancel(session_dir)
            self.assertFalse(runner.cancel_requested(session_dir))
            runner.close()


if __name__ == "__main__":
    unittest.main()
