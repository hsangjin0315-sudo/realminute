from __future__ import annotations

import array
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from realminute.recording.audio import EBML_MAGIC, WEBM_CLUSTER_ID
from realminute.recording.recovery_candidate import analyze_recovery_candidate
from realminute.recording.session import RecordingSession


def _tone(freq: int) -> bytes:
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
         f"sine=frequency={freq}:sample_rate=48000:duration=2",
         "-c:a", "libopus", "-b:a", "24k", "-cluster_time_limit", "400",
         "-f", "webm", "-live", "1", "pipe:1"],
        timeout=30,
    )


@pytest.fixture(scope="module")
def tones():
    return _tone(440), _tone(880)


def _snapshot(root: Path):
    return {
        path.relative_to(root): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
        for path in root.rglob("*") if path.is_file()
    }


def _packets(path: Path):
    report = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_packets", "-show_data_hash", "sha256",
         "-show_entries", "packet=pts_time,data_hash", "-of", "json", str(path)],
        timeout=30,
    )
    return json.loads(report)["packets"]


def _decode(path: Path, *seek: str):
    data = subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", *seek, "-i", str(path),
         "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"],
        timeout=30,
    )
    samples = array.array("h")
    samples.frombytes(data)
    return samples


def _run(tmp_path: Path, prefix: bytes, export: bytes, *, backup: bool = False, wrong_target: bool = False):
    meetings = tmp_path / "meetings"
    main = RecordingSession("meeting-a", meetings / "a", "Synthetic", "Demo")
    track = main
    if backup:
        track = RecordingSession("track-a", meetings / "_backups" / "a", "Synthetic", "Demo")
        track.backup_of = main.session_id
        assert main.stop()["ok"]
    if prefix:
        assert track.append_chunk_checked(prefix, seq=0)["bytes_written"] == len(prefix)
    assert track.stop()["ok"]
    staging = tmp_path / "staging"
    staging.mkdir()
    device = tmp_path / "device.webm"
    device.write_bytes(export)
    device.chmod(0o400)
    track.audio_path.chmod(0o400)
    original = _snapshot(meetings)
    device_before = (hashlib.sha256(export).hexdigest(), device.stat().st_mtime_ns)
    state = (track.status, track.assembled_seq, track.assembled_bytes, dict(track.chunk_index))
    with device.open("rb") as stream:
        result = analyze_recovery_candidate(
            track, stream, staging, meeting_id="meeting-b" if wrong_target else main.session_id,
        )
    assert _snapshot(meetings) == original
    assert (hashlib.sha256(device.read_bytes()).hexdigest(), device.stat().st_mtime_ns) == device_before
    assert (track.status, track.assembled_seq, track.assembled_bytes, track.chunk_index) == state
    assert set(staging.iterdir()) == ({result.candidate_path} if result.candidate_path else set())
    if not wrong_target:
        assert result.export_sha256 == device_before[0]
        assert result.server_prefix_sha256 == hashlib.sha256(prefix).hexdigest()
        assert result.server_prefix_bytes == len(prefix)
    return result


def _prefix(data: bytes):
    return data[:data.index(WEBM_CLUSTER_ID, data.index(WEBM_CLUSTER_ID) + 4)]


def _unknown_first_cluster(data: bytes):
    at = data.index(WEBM_CLUSTER_ID) + len(WEBM_CLUSTER_ID)
    width = 9 - data[at].bit_length()
    unknown = ((1 << (7 * width + 1)) - 1).to_bytes(width, "big")
    return data[:at] + unknown + b"\xec\x84" + EBML_MAGIC + data[at + width:]


@pytest.mark.parametrize("restart", [False, True])
def test_candidate_preserves_packets_and_tail(tmp_path, tones, restart):
    parts = [_unknown_first_cluster(tones[0]), tones[1]] if restart else [tones[0]]
    result = _run(tmp_path, _prefix(parts[0]), b"".join(parts), backup=restart)
    assert result.status == "verified"
    assert result.reason == "server-prefix-match"
    assert result.meeting_id == "meeting-a"
    assert result.track_id == ("track-a" if restart else "meeting-a")
    assert result.capture_time == "unknown"
    assert [segment.export_offset for segment in result.segments] == (
        [0, len(parts[0])] if restart else [0]
    )
    assert result.candidate_path is not None
    assert result.candidate_sha256 == hashlib.sha256(result.candidate_path.read_bytes()).hexdigest()
    assert result.media_duration_seconds == pytest.approx(2 * len(parts), abs=0.06)
    expected = []
    for index, part in enumerate(parts):
        standalone = tmp_path / f"input-{index}.webm"
        standalone.write_bytes(part)
        expected.extend(packet["data_hash"] for packet in _packets(standalone))
    actual = _packets(result.candidate_path)
    assert [packet["data_hash"] for packet in actual] == expected
    timestamps = [float(packet["pts_time"]) for packet in actual]
    assert all(a < b for a, b in zip(timestamps, timestamps[1:]))
    assert len(_decode(result.candidate_path)) / 8000 == pytest.approx(2 * len(parts), abs=0.06)
    tail = _decode(result.candidate_path, "-ss", str(2 * len(parts) - 0.3))
    assert len(tail) > 1600
    tail_frequency = sum(a <= 0 < b for a, b in zip(tail, tail[1:])) * 8000 / len(tail)
    assert tail_frequency == pytest.approx(880 if restart else 440, abs=25)


@pytest.mark.parametrize(
    ("case", "status", "reason"),
    [
        ("truncated", "invalid", "invalid-webm"),
        ("wrong-audio", "mismatch", "server-prefix-differs"),
        ("wrong-target", "mismatch", "track-outside-meeting"),
        ("empty-prefix", "inconclusive", "empty-server-prefix"),
        ("header-only", "inconclusive", "server-prefix-without-audio"),
        ("no-extension", "no-extension", "no-new-audio-blocks"),
    ],
)
def test_rejected_candidate_preserves_recording(tmp_path, tones, case, status, reason):
    tone, other = tones
    prefix, export = {
        "truncated": (_prefix(tone), tone[:-11]),
        "wrong-audio": (_prefix(tone), other),
        "wrong-target": (_prefix(tone), tone),
        "empty-prefix": (b"", tone),
        "header-only": (tone[:tone.index(WEBM_CLUSTER_ID)], tone),
        "no-extension": (tone, tone),
    }[case]
    result = _run(tmp_path, prefix, export, wrong_target=case == "wrong-target")
    assert (result.status, result.reason) == (status, reason)
    assert result.candidate_path is None
