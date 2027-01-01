from __future__ import annotations

import json
import os
import statistics
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from realminute import transcribe as tr


def _seg(text: str, start_sec: float = 0.0, end_sec: float = 2.0, speaker: str = "spk_1") -> dict:
    return {
        "speaker": speaker,
        "start": tr.format_seconds_to_time(start_sec),
        "end": tr.format_seconds_to_time(end_sec),
        "start_sec": float(start_sec),
        "end_sec": float(end_sec),
        "text": text,
    }


def _ok(text: str, start_sec: float = 0.0, end_sec: float = 2.0) -> dict:
    return {
        "metadata": {"finishReason": "STOP"},
        "segments": [_seg(text, start_sec=start_sec, end_sec=end_sec)],
    }


def _rich(label: str) -> str:
    return f"{label}:" + ("가" * 1200)


def test_resolve_chunk_concurrency_parsing_and_clamping() -> None:
    env_key = "AX_TRANSCRIBE_CONCURRENCY"
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop(env_key, None)
        assert tr._resolve_chunk_concurrency() == 1
        assert tr._resolve_chunk_concurrency(default=tr.TRANSCRIBE_CHUNK_CONCURRENCY) == 3
        assert tr.TRANSCRIBE_CHUNK_CONCURRENCY == 3
        assert tr.TRANSCRIBE_CHUNK_CONCURRENCY_MAX == 6

    cases = [
        ("0", 1),
        ("-5", 1),
        ("1", 1),
        ("4", 4),
        ("6", 6),
        ("99", 6),
        ("", 3),
        ("   ", 3),
        ("invalid", 3),
        ("3.5", 3),
    ]
    for raw, expected in cases:
        with patch.dict(os.environ, {env_key: raw}):
            assert tr._resolve_chunk_concurrency(default=tr.TRANSCRIBE_CHUNK_CONCURRENCY) == expected

    with patch.dict(os.environ, {env_key: "5"}):
        assert tr._resolve_chunk_concurrency(max_workers=2) == 2
        assert tr._resolve_chunk_concurrency(max_workers=0) == 1
        assert tr._resolve_chunk_concurrency(max_workers=99) == 6


def test_cli_main_passes_default_and_explicit_concurrency() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        audio = Path(tmp) / "sample.m4a"
        audio.write_bytes(b"audio")
        captured: list[int | None] = []

        def fake_pipeline(**kwargs):
            captured.append(kwargs.get("max_workers"))
            return {
                "custom_vocabulary": [],
                "parsed_notes": [],
                "context_cards": [],
                "transcription_result": {"segments": []},
                "markdown": "",
                "output_md": None,
                "output_json": None,
            }

        with patch.dict(os.environ, {}, clear=False), \
             patch.object(tr, "run_transcription_pipeline", side_effect=fake_pipeline):
            os.environ.pop("AX_TRANSCRIBE_CONCURRENCY", None)
            with patch("sys.argv", ["transcribe", "transcribe", "--audio", str(audio)]):
                assert tr.main() == 0
            with patch("sys.argv", ["transcribe", "transcribe", "--audio", str(audio), "--concurrency", "5"]):
                assert tr.main() == 0
        assert captured == [3, 5]


def test_transcribe_chunked_respects_env_and_explicit_worker_cap() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        audio = root / "long.m4a"
        audio.write_bytes(b"fixture")
        chunks = [{"path": root / f"chunk_{i:02d}.m4a", "offset_sec": i * 480.0} for i in range(4)]
        for c in chunks:
            c["path"].write_bytes(b"chunk")

        active = 0
        max_seen = 0
        lock = threading.Lock()

        def fake_transcribe(chunk_path, **kwargs):
            nonlocal active, max_seen
            with lock:
                active += 1
                max_seen = max(max_seen, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return _ok(_rich(Path(chunk_path).stem))

        client = MagicMock()
        client.transcribe.side_effect = fake_transcribe

        with patch.dict(os.environ, {"AX_TRANSCRIBE_CONCURRENCY": "2"}), \
             patch.object(tr, "split_audio_chunks", return_value=chunks), \
             patch.object(tr, "detect_silence_intervals", return_value=[]), \
             patch.object(tr, "get_audio_duration_sec", return_value=480.0):
            tr.transcribe_chunked(client, audio)
        assert max_seen == 2

        max_seen = 0
        with patch.dict(os.environ, {"AX_TRANSCRIBE_CONCURRENCY": "5"}), \
             patch.object(tr, "split_audio_chunks", return_value=chunks), \
             patch.object(tr, "detect_silence_intervals", return_value=[]), \
             patch.object(tr, "get_audio_duration_sec", return_value=480.0):
            tr.transcribe_chunked(client, audio, max_workers=1)
        assert max_seen == 1


def test_parallel_equivalence_across_sources_even_with_out_of_order_completion() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        audio = root / "meeting.m4a"
        audio.write_bytes(b"full-audio")

        def run_with_workers(workers: int, tag: str) -> tuple[dict, list[str]]:
            run_dir = root / tag
            run_dir.mkdir()
            chunks = []
            for i in range(6):
                p = run_dir / f"chunk_{i:02d}.m4a"
                p.write_bytes(f"audio-bytes-{i}".encode("utf-8"))
                chunks.append({"path": p, "offset_sec": i * 480.0})

            ckpt_root = run_dir / tr.CHECKPOINT_DIRNAME
            key = tr._checkpoint_key(audio, "", tr._checkpoint_mode("transcribe", "diarized", None), tr.CHUNK_SECONDS)
            ckpt_dir = tr._prepare_checkpoint_dir(ckpt_root, key)
            tr._save_chunk_checkpoint(ckpt_dir, 1, 480.0, [_seg(_rich("chunk-1-ckpt"))], "STOP")

            pre_dir = run_dir / tr.PRETRANSCRIBE_DIRNAME
            pre_dir.mkdir(parents=True, exist_ok=True)
            pre_key = tr._pretranscribe_key(
                chunks[2]["path"], 2, 960.0, tr.CHUNK_SECONDS, "", "transcribe", "diarized", None, None,
            )
            tr._save_chunk_checkpoint(pre_dir, pre_key, 960.0, [_seg(_rich("chunk-2-pre"))], "STOP")

            precomputed = {
                0: {
                    "offset_sec": 0.0,
                    "segments": [_seg(_rich("chunk-0-probe"))],
                    "finishReason": "STOP",
                    "metadata": {},
                }
            }

            completion_order: list[str] = []
            order_lock = threading.Lock()
            chunk4_done = threading.Event()

            def fake_transcribe(chunk_path, **kwargs):
                name = Path(chunk_path).name
                if name == "chunk_03.m4a" and workers > 1:
                    chunk4_done.wait(timeout=2.0)
                    time.sleep(0.02)
                elif name == "chunk_04.m4a":
                    time.sleep(0.01)
                with order_lock:
                    completion_order.append(name)
                if name == "chunk_04.m4a":
                    chunk4_done.set()
                return _ok(_rich(f"fresh-{name}"))

            client = MagicMock()
            client.transcribe.side_effect = fake_transcribe
            silences = [(2400.0, None)]
            tail = [{"index": 5, "offset_sec": 2400.0, "active_sec": 0.0}]

            with patch.object(tr, "split_audio_chunks", return_value=list(chunks)), \
                 patch.object(tr, "detect_silence_intervals", return_value=silences), \
                 patch.object(tr, "find_trailing_silent_chunks", return_value=tail), \
                 patch.object(tr, "get_audio_duration_sec", return_value=480.0):
                res = tr.transcribe_chunked(
                    client,
                    audio,
                    known_duration_sec=2880.0,
                    checkpoint_dir=ckpt_root,
                    precache_dir=pre_dir,
                    precomputed_chunks=precomputed,
                    max_workers=workers,
                )
            return res, completion_order

        seq_res, seq_order = run_with_workers(1, "seq")
        par_res, par_order = run_with_workers(3, "par")

    assert seq_order == ["chunk_03.m4a", "chunk_04.m4a"]
    assert par_order == ["chunk_04.m4a", "chunk_03.m4a"]

    assert par_res["segments"] == seq_res["segments"]
    assert par_res["full_transcript"] == seq_res["full_transcript"]
    assert par_res["metadata"]["chunks"] == seq_res["metadata"]["chunks"]
    assert par_res["metadata"]["chunks_from_checkpoint"] == seq_res["metadata"]["chunks_from_checkpoint"] == 1
    assert par_res["metadata"]["chunks_from_pretranscribe"] == seq_res["metadata"]["chunks_from_pretranscribe"] == 1
    assert par_res["metadata"]["trailing_silence"] == seq_res["metadata"]["trailing_silence"]

    receipts = par_res["metadata"]["chunks"]
    assert [r["index"] for r in receipts] == [0, 1, 2, 3, 4, 5]
    assert receipts[0].get("from_probe") is True
    assert receipts[1].get("from_checkpoint") is True
    assert receipts[2].get("from_pretranscribe") is True
    assert receipts[5].get("skipped") == "trailing_silence"


def test_progress_file_updates_monotonically_under_concurrency() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        audio = root / "long.m4a"
        audio.write_bytes(b"fixture")
        progress_path = root / "progress" / "transcribe_progress.json"
        chunks = [{"path": root / f"chunk_{i:02d}.m4a", "offset_sec": i * 480.0} for i in range(6)]
        for c in chunks:
            c["path"].write_bytes(b"chunk")

        delays = {
            "chunk_00.m4a": 0.09,
            "chunk_01.m4a": 0.01,
            "chunk_02.m4a": 0.06,
            "chunk_03.m4a": 0.01,
            "chunk_04.m4a": 0.05,
            "chunk_05.m4a": 0.02,
        }

        def fake_transcribe(chunk_path, **kwargs):
            name = Path(chunk_path).name
            time.sleep(delays[name])
            return _ok(_rich(name))

        client = MagicMock()
        client.transcribe.side_effect = fake_transcribe

        observed_on_disk: list[int] = []
        stop_polling = threading.Event()
        poll_errors: list[Exception] = []

        def poll_progress() -> None:
            while not stop_polling.is_set():
                if progress_path.exists():
                    try:
                        data = json.loads(progress_path.read_text(encoding="utf-8"))
                        assert data["total"] == 6
                        observed_on_disk.append(int(data["done"]))
                    except Exception as exc:
                        poll_errors.append(exc)
                time.sleep(0.001)

        poller = threading.Thread(target=poll_progress, daemon=True)
        poller.start()
        written_done: list[int] = []
        real_atomic_write = tr.atomic_write_text

        def tracked_atomic_write(path, text, **kwargs):
            if Path(path) == progress_path:
                data = json.loads(text)
                written_done.append(int(data["done"]))
            return real_atomic_write(path, text, **kwargs)

        try:
            with patch.dict(os.environ, {"AX_TRANSCRIBE_PROGRESS_FILE": str(progress_path)}), \
                 patch.object(tr, "split_audio_chunks", return_value=chunks), \
                 patch.object(tr, "detect_silence_intervals", return_value=[]), \
                 patch.object(tr, "get_audio_duration_sec", return_value=480.0), \
                 patch.object(tr, "atomic_write_text", side_effect=tracked_atomic_write):
                tr.transcribe_chunked(client, audio, max_workers=3)
        finally:
            stop_polling.set()
            poller.join(timeout=2.0)

        assert not poll_errors
        assert written_done == [0, 1, 2, 3, 4, 5, 6]
        assert observed_on_disk == sorted(observed_on_disk)
        final_data = json.loads(progress_path.read_text(encoding="utf-8"))
        assert final_data["done"] == 6
        assert final_data["total"] == 6
        assert list(progress_path.parent.glob("*.tmp")) == []


def test_fatal_chunk_error_cancels_pending_chunks_and_propagates() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        audio = root / "long.m4a"
        audio.write_bytes(b"fixture")
        workdir = root / "ax-transcribe-chunks-test"
        workdir.mkdir()
        chunks = [{"path": workdir / f"chunk_{i:02d}.m4a", "offset_sec": i * 480.0} for i in range(6)]
        for c in chunks:
            c["path"].write_bytes(b"chunk")

        started: list[str] = []
        started_lock = threading.Lock()
        both_started = threading.Event()
        chunk0_failed = threading.Event()

        def fake_transcribe(chunk_path, **kwargs):
            name = Path(chunk_path).name
            with started_lock:
                started.append(name)
                if len(started) >= 2:
                    both_started.set()
            if name == "chunk_00.m4a":
                both_started.wait(timeout=2.0)
                chunk0_failed.set()
                raise RuntimeError("fatal chunk error")
            chunk0_failed.wait(timeout=2.0)
            time.sleep(0.05)
            return _ok(_rich(name))

        client = MagicMock()
        client.transcribe.side_effect = fake_transcribe

        with patch.object(tr, "split_audio_chunks", return_value=chunks), \
             patch.object(tr, "detect_silence_intervals", return_value=[]), \
             patch.object(tr, "get_audio_duration_sec", return_value=480.0):
            with pytest.raises(RuntimeError, match="fatal chunk error"):
                tr.transcribe_chunked(client, audio, max_workers=2)

        assert len(started) == 2
        assert "chunk_00.m4a" in started
        assert not any(c["path"].exists() for c in chunks)
        assert not workdir.exists()


def test_benchmark_parallel_vs_sequential_6chunks() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        audio = root / "bench.m4a"
        audio.write_bytes(b"fixture")
        chunks = [{"path": root / f"chunk_{i:02d}.m4a", "offset_sec": i * 480.0} for i in range(6)]
        for c in chunks:
            c["path"].write_bytes(b"chunk")

        def fake_transcribe(chunk_path, **kwargs):
            time.sleep(0.20)
            return _ok(_rich(Path(chunk_path).stem))

        seq_times: list[float] = []
        par_times: list[float] = []
        errors = 0

        for round_idx in range(5):
            order = (1, 3) if round_idx % 2 == 0 else (3, 1)
            outputs: dict[int, dict] = {}
            for workers in order:
                client = MagicMock()
                client.transcribe.side_effect = fake_transcribe
                t0 = time.perf_counter()
                try:
                    with patch.object(tr, "split_audio_chunks", return_value=list(chunks)), \
                         patch.object(tr, "detect_silence_intervals", return_value=[]), \
                         patch.object(tr, "get_audio_duration_sec", return_value=480.0):
                        res = tr.transcribe_chunked(client, audio, max_workers=workers)
                    outputs[workers] = res
                except Exception:
                    errors += 1
                    raise
                dt = time.perf_counter() - t0
                if workers == 1:
                    seq_times.append(dt)
                else:
                    par_times.append(dt)
            assert outputs[3]["segments"] == outputs[1]["segments"]
            assert outputs[3]["full_transcript"] == outputs[1]["full_transcript"]

        med_seq = statistics.median(seq_times)
        med_par = statistics.median(par_times)
        speedup = med_seq / med_par
        print(
            f"\n[bench] 6 chunks x 0.20s (5 interleaved runs, errors={errors}): "
            f"seq median={med_seq:.3f}s range=({min(seq_times):.3f}..{max(seq_times):.3f}s), "
            f"par(3) median={med_par:.3f}s range=({min(par_times):.3f}..{max(par_times):.3f}s), "
            f"speedup={speedup:.2f}x"
        )
        assert errors == 0
        assert med_par < med_seq * 0.6
