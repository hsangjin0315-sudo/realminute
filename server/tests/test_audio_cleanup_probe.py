import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from realminute import transcribe as tr


def _seg(text: str, start_sec: float, end_sec: float, speaker: str = "spk_1") -> dict:
    return {
        "speaker": speaker,
        "start": tr.format_seconds_to_time(start_sec),
        "end": tr.format_seconds_to_time(end_sec),
        "start_sec": float(start_sec),
        "end_sec": float(end_sec),
        "text": text,
    }


def _make_quiet_wav(path: Path, duration_sec: float = 60.0) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=300:sample_rate=16000:duration={duration_sec}",
            "-af",
            "volume=0.04",
            "-c:a",
            "pcm_s16le",
            str(path),
        ],
        check=True,
    )
    return path


def _fake_copy(src_path, dest_path, quality=None):
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"cleaned")
    return dest


def test_probe_picks_lowest_density_active_chunk_and_skips_rest_when_not_better():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = root / "long.webm"
        src.write_bytes(b"fixture")
        quality = {
            "lufs": -45.0,
            "quiet": True,
            "noise_db": None,
            "noisy": False,
            "long_silences": [(480.0, 960.0)],
            "duration": 2400.0,
        }
        original = {
            "metadata": {
                "chunked": True,
                "chunks": [
                    {"index": 0, "offset_sec": 0.0, "segments": 1},
                    {"index": 1, "offset_sec": 480.0, "segments": 0},
                    {"index": 2, "offset_sec": 960.0, "segments": 1},
                    {"index": 3, "offset_sec": 1440.0, "segments": 1},
                    {"index": 4, "offset_sec": 1920.0, "segments": 0, "skipped": "trailing_silence"},
                ],
            },
            "segments": [
                _seg("A" * 120, 10.0, 210.0),
                _seg("B" * 20, 970.0, 1010.0),
                _seg("C" * 100, 1450.0, 1650.0),
            ],
        }
        once_calls: list[Path] = []
        probe_calls: list[tuple[int, float, float]] = []

        def fake_once(path: Path):
            once_calls.append(Path(path))
            if Path(path) == src:
                return original
            raise AssertionError("full cleaned pass must not run when probe is not better")

        def fake_probe(cleaned: Path, chunk_index: int, offset_sec: float, chunk_len: float):
            probe_calls.append((chunk_index, offset_sec, chunk_len))
            return {"segments": [_seg("B" * 20, 10.0, 50.0)], "finishReason": "STOP"}

        with patch.object(tr, "make_cleaned_audio_copy", side_effect=_fake_copy):
            out = tr.transcribe_with_audio_cleanup(
                src,
                fake_once,
                cleaned_dir=root / "work",
                quality=quality,
                probe_chunk=fake_probe,
                duration_sec=2400.0,
            )

    assert probe_calls == [(2, 960.0, 480.0)]
    assert once_calls == [src]
    assert out["used_cleaned"] is False
    assert out["tried_cleanup"] is True
    assert out["probe_chunk_index"] == 2
    assert out["probe_used_cleaned"] is False
    assert out["probe_only"] is True
    assert out["result"] is original
    assert {issue["kind"]: issue["outcome"] for issue in out["issues"]}["quiet_audio"] == "partial"


def test_probe_tie_picks_first_active_chunk_and_handles_probe_failure():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = root / "long.webm"
        src.write_bytes(b"fixture")
        quality = {
            "lufs": -45.0,
            "quiet": True,
            "noise_db": None,
            "noisy": False,
            "long_silences": [],
            "duration": 1440.0,
        }
        original = {
            "metadata": {
                "chunked": True,
                "chunks": [
                    {"index": 0, "offset_sec": 0.0, "segments": 1},
                    {"index": 1, "offset_sec": 480.0, "segments": 1},
                    {"index": 2, "offset_sec": 960.0, "segments": 1},
                ],
            },
            "segments": [
                _seg("A" * 50, 10.0, 30.0),
                _seg("B" * 50, 490.0, 510.0),
                _seg("C" * 50, 970.0, 990.0),
            ],
        }
        probed_indices: list[int] = []

        def fake_probe(cleaned: Path, chunk_index: int, offset_sec: float, chunk_len: float):
            probed_indices.append(chunk_index)
            raise RuntimeError("probe boom")

        with patch.object(tr, "make_cleaned_audio_copy", side_effect=_fake_copy):
            out = tr.transcribe_with_audio_cleanup(
                src,
                lambda p: original if Path(p) == src else pytest.fail("full cleanup must not run"),
                cleaned_dir=root / "work",
                quality=quality,
                probe_chunk=fake_probe,
                duration_sec=1440.0,
            )

    assert probed_indices == [0]
    assert out["used_cleaned"] is False
    assert out["tried_cleanup"] is True
    assert out["probe_chunk_index"] == 0
    assert out["probe_used_cleaned"] is False
    assert out["probe_only"] is True
    assert "probe boom" in out["probe_error"]
    assert out["result"] is original


def test_probe_better_reuses_probed_chunk_and_handles_full_failure():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = root / "long.webm"
        src.write_bytes(b"fixture")
        quality = {
            "lufs": -45.0,
            "quiet": True,
            "noise_db": None,
            "noisy": False,
            "long_silences": [],
            "duration": 1440.0,
        }
        original = {
            "metadata": {
                "chunked": True,
                "chunks": [
                    {"index": 0, "offset_sec": 0.0, "segments": 1},
                    {"index": 1, "offset_sec": 480.0, "segments": 1},
                ],
            },
            "segments": [
                _seg("A" * 60, 10.0, 40.0),
                _seg("B" * 10, 490.0, 500.0),
            ],
        }
        seen_precomputed: list[dict] = []

        def fake_probe(cleaned: Path, chunk_index: int, offset_sec: float, chunk_len: float):
            return {"segments": [_seg("B" * 80, 10.0, 90.0)], "finishReason": "STOP"}

        def fake_cleaned_fail(cleaned: Path, precomputed: dict):
            seen_precomputed.append(precomputed)
            raise RuntimeError("remaining failed")

        with patch.object(tr, "make_cleaned_audio_copy", side_effect=_fake_copy):
            out = tr.transcribe_with_audio_cleanup(
                src,
                lambda p: original,
                cleaned_dir=root / "work",
                quality=quality,
                probe_chunk=fake_probe,
                transcribe_cleaned=fake_cleaned_fail,
                duration_sec=1440.0,
            )

    assert len(seen_precomputed) == 1
    assert 1 in seen_precomputed[0]
    assert out["used_cleaned"] is False
    assert out["tried_cleanup"] is True
    assert out["probe_chunk_index"] == 1
    assert out["probe_used_cleaned"] is True
    assert out["probe_only"] is False
    assert out["result"] is original


def test_pipeline_6chunk_not_better_calls_only_one_cleaned_chunk():
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg/ffprobe unavailable")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = _make_quiet_wav(root / "meeting_60s.wav", duration_sec=60.0)
        out_json = root / "bundle.json"
        orig_calls: list[str] = []
        clean_calls: list[str] = []
        encode_calls: list[tuple[str, float]] = []
        cleaned_chunk_dirs: set[Path] = set()
        real_encode = tr._encode_chunk
        real_split = tr.split_audio_chunks

        def tracked_encode(audio_p, start, chunk_seconds, out):
            encode_calls.append((Path(audio_p).name, float(start)))
            return real_encode(audio_p, start, chunk_seconds, out)

        def tracked_split(audio_p, *args, **kwargs):
            chunks = real_split(audio_p, *args, **kwargs)
            if "cleaned" in str(audio_p) and chunks:
                cleaned_chunk_dirs.add(Path(chunks[0]["path"]).parent)
            return chunks

        def fake_transcribe(audio_path, **kwargs):
            p = Path(audio_path)
            if "ax-clean-probe-" in str(p):
                clean_calls.append(p.name)
                return {
                    "metadata": {"finishReason": "STOP"},
                    "segments": [_seg("한" * 8, 1.0, 2.0)],
                }
            if p.parent in cleaned_chunk_dirs:
                clean_calls.append(p.name)
                raise AssertionError("remaining cleaned chunks should not be transcribed")
            orig_calls.append(p.name)
            idx = len(orig_calls) - 1
            text = "한" * (8 if idx == 2 else 60)
            end = 2.0 if idx == 2 else 6.0
            return {
                "metadata": {"finishReason": "STOP"},
                "segments": [_seg(text, 1.0, end)],
            }

        with patch.object(tr, "CHUNK_THRESHOLD_SEC", 20.0), \
             patch.object(tr, "CHUNK_SECONDS", 10.0), \
             patch.object(tr, "_encode_chunk", side_effect=tracked_encode), \
             patch.object(tr, "split_audio_chunks", side_effect=tracked_split), \
             patch.object(tr.GeminiTranscribeClient, "transcribe", side_effect=fake_transcribe), \
             patch.object(tr, "extract_custom_vocabulary", return_value=[]):
            res = tr.run_transcription_pipeline(audio_path=src, output_json=out_json)

        meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]

    assert len(orig_calls) == 6
    assert len(clean_calls) == 1
    assert not cleaned_chunk_dirs
    cleaned_encodes = [c for c in encode_calls if "cleaned" in c[0]]
    assert cleaned_encodes == [("meeting_60s.cleaned.m4a", 20.0)]
    assert meta["audio_cleanup"]["used_cleaned"] is False
    assert meta["audio_cleanup"]["probe_chunk_index"] == 2
    assert meta["audio_cleanup"]["probe_used_cleaned"] is False
    assert meta["audio_cleanup"]["probe_only"] is True
    assert res["transcription_result"]["metadata"]["chunks"][2]["segments"] == 1
    issues = {i["kind"]: i for i in meta["recording_issues"]}
    assert issues["quiet_audio"]["outcome"] == "partial"


def test_pipeline_6chunk_better_reuses_probed_chunk_without_duplicate_call():
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg/ffprobe unavailable")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = _make_quiet_wav(root / "meeting_60s.wav", duration_sec=60.0)
        out_json = root / "bundle.json"
        orig_calls: list[str] = []
        probe_calls: list[str] = []
        cleaned_chunk_calls: list[str] = []
        cleaned_chunk_dirs: set[Path] = set()
        real_split = tr.split_audio_chunks

        def tracked_split(audio_p, *args, **kwargs):
            chunks = real_split(audio_p, *args, **kwargs)
            if "cleaned" in str(audio_p) and chunks:
                cleaned_chunk_dirs.add(Path(chunks[0]["path"]).parent)
            return chunks

        def fake_transcribe(audio_path, **kwargs):
            p = Path(audio_path)
            if "ax-clean-probe-" in str(p):
                probe_calls.append(p.name)
                return {
                    "metadata": {"finishReason": "STOP"},
                    "segments": [_seg("정리 후 선명한 한국어 회의 발화입니다 " * 3, 1.0, 8.0)],
                }
            if p.parent in cleaned_chunk_dirs:
                cleaned_chunk_calls.append(p.name)
                return {
                    "metadata": {"finishReason": "STOP"},
                    "segments": [_seg("정리 후 선명한 한국어 회의 발화입니다 " * 3, 1.0, 8.0)],
                }
            orig_calls.append(p.name)
            idx = len(orig_calls) - 1
            text = "희미함" if idx == 3 else "보통 원본 발화 내용입니다"
            end = 2.0 if idx == 3 else 4.0
            return {
                "metadata": {"finishReason": "STOP"},
                "segments": [_seg(text, 1.0, end)],
            }

        with patch.object(tr, "CHUNK_THRESHOLD_SEC", 20.0), \
             patch.object(tr, "CHUNK_SECONDS", 10.0), \
             patch.object(tr, "split_audio_chunks", side_effect=tracked_split), \
             patch.object(tr.GeminiTranscribeClient, "transcribe", side_effect=fake_transcribe), \
             patch.object(tr, "extract_custom_vocabulary", return_value=[]):
            res = tr.run_transcription_pipeline(audio_path=src, output_json=out_json)

        meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]

    assert len(orig_calls) == 6
    assert probe_calls == ["chunk_03.m4a"]
    assert len(cleaned_chunk_calls) == 5
    assert "chunk_03.m4a" not in cleaned_chunk_calls
    assert meta["audio_cleanup"]["used_cleaned"] is True
    assert meta["audio_cleanup"]["probe_chunk_index"] == 3
    assert meta["audio_cleanup"]["probe_used_cleaned"] is True
    assert meta["audio_cleanup"]["probe_only"] is False
    chunks_by_index = {c["index"]: c for c in meta["chunks"]}
    assert chunks_by_index[3]["from_probe"] is True
    assert all("from_probe" not in chunks_by_index[i] for i in range(6) if i != 3)
    assert len(res["transcription_result"]["segments"]) == 6
    assert [round(s["start_sec"], 1) for s in res["transcription_result"]["segments"]] == [
        1.0, 11.0, 21.0, 31.0, 41.0, 51.0
    ]
    issues = {i["kind"]: i for i in meta["recording_issues"]}
    assert issues["quiet_audio"]["outcome"] == "fixed"


def test_pipeline_short_single_chunk_keeps_single_pass_behavior():
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg/ffprobe unavailable")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = _make_quiet_wav(root / "short_4s.wav", duration_sec=4.0)
        out_json = root / "bundle.json"
        calls: list[Path] = []

        def fake_transcribe(audio_path, **kwargs):
            calls.append(Path(audio_path))
            if "cleaned" in str(audio_path):
                return {"metadata": {"finishReason": "STOP"}, "segments": [_seg("정리본 발화 " * 10, 0.0, 3.0)]}
            return {"metadata": {"finishReason": "STOP"}, "segments": [_seg("원본", 0.0, 1.0)]}

        with patch.object(tr.GeminiTranscribeClient, "transcribe", side_effect=fake_transcribe), \
             patch.object(tr, "extract_custom_vocabulary", return_value=[]):
            tr.run_transcription_pipeline(audio_path=src, output_json=out_json)

        meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]

    assert len(calls) == 2
    assert calls[0] == src
    assert meta["audio_cleanup"]["used_cleaned"] is True
    assert "probe_chunk_index" not in meta["audio_cleanup"]
    assert "probe_only" not in meta["audio_cleanup"]


def test_pipeline_llm_engine_probe_passes_languages_and_reuses_receipt():
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        pytest.skip("ffmpeg/ffprobe unavailable")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = _make_quiet_wav(root / "meeting_llm.wav", duration_sec=60.0)
        out_json = root / "bundle.json"
        probe_calls: list[tuple[str, list]] = []
        remaining_calls: list[tuple[str, list]] = []
        cleaned_chunk_dirs: set[Path] = set()
        real_split = tr.split_audio_chunks

        def tracked_split(audio_p, *args, **kwargs):
            chunks = real_split(audio_p, *args, **kwargs)
            if "cleaned" in str(audio_p) and chunks:
                cleaned_chunk_dirs.add(Path(chunks[0]["path"]).parent)
            return chunks

        def fake_llm(chunk_path, *, model="", languages=None, custom_vocabulary=None):
            p = Path(chunk_path)
            if "ax-clean-probe-" in str(p):
                probe_calls.append((p.name, list(languages or [])))
                return {
                    "metadata": {"finishReason": "STOP", "engine": "llm", "model": model or "gemini-3.6-flash"},
                    "segments": [_seg("개선된 다국어 발화 " * 4, 1.0, 8.0)],
                }
            if p.parent in cleaned_chunk_dirs:
                remaining_calls.append((p.name, list(languages or [])))
                return {
                    "metadata": {"finishReason": "STOP", "engine": "llm", "model": model or "gemini-3.6-flash"},
                    "segments": [_seg("개선된 다국어 발화 " * 4, 1.0, 8.0)],
                }
            return {
                "metadata": {"finishReason": "STOP", "engine": "llm", "model": model or "gemini-3.6-flash"},
                "segments": [_seg("짧음", 1.0, 2.0)],
            }

        with patch.object(tr, "CHUNK_THRESHOLD_SEC", 20.0), \
             patch.object(tr, "CHUNK_SECONDS", 10.0), \
             patch.object(tr, "split_audio_chunks", side_effect=tracked_split), \
             patch.object(tr.GeminiTranscribeClient, "transcribe_llm", side_effect=fake_llm), \
             patch.object(tr, "extract_custom_vocabulary", return_value=[]):
            tr.run_transcription_pipeline(
                audio_path=src, output_json=out_json, engine="llm", languages=["ko", "mn"]
            )

        meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]

    assert probe_calls == [("chunk_00.m4a", ["ko", "mn"])]
    assert len(remaining_calls) == 5
    assert all(langs == ["ko", "mn"] for _, langs in remaining_calls)
    assert meta["audio_cleanup"]["used_cleaned"] is True
    assert meta["chunks"][0]["from_probe"] is True
    assert meta["chunks"][0]["model"] == "gemini-3.6-flash"
