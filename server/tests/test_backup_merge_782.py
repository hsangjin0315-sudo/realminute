import datetime
import subprocess
from pathlib import Path

import pytest
from realminute.recording import backup_merge

T0 = datetime.datetime(2026, 10, 23, 10, 0, 0)

LOUD_300 = "0.3*sin(2*PI*300*t)"
BURSTS = "0.3*sin(2*PI*440*t)*gt(sin(2.3*t)+sin(5.1*t)+sin(0.7*t),0.6)"


def _tone(path: Path, seconds: float, expr: str) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='{expr}':s=16000:d={seconds}", "-ac", "1", "-ar", "16000", str(path)],
                   check=True)
    return path


def _source(label, audio, started=T0, seqs=(), pauses=()):
    return {"label": label, "audio": audio, "started_at": started, "pauses": list(pauses), "seqs": list(seqs)}


def _wall_pause():
    return (T0 + datetime.timedelta(seconds=10), T0 + datetime.timedelta(seconds=20))


def test_positive_offset_keeps_what_the_backup_heard_during_the_main_pause_out(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_merge, "STRETCH_SEC", 1.0)
    wall = _tone(tmp_path / "wall.wav", 30, f"({BURSTS})*lt(t,10)+({LOUD_300})*gte(t,10)*lt(t,20)")
    main = _tone(tmp_path / "main.wav", 20, f"({BURSTS})*lt(t,10)")
    backup = tmp_path / "backup.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "0.37", "-i", str(wall),
                    "-t", "29.63", str(backup)], check=True)
    info = backup_merge.merge(
        [_source("main", main, seqs=range(20), pauses=[_wall_pause()]),
         _source("b1", backup, seqs=range(29))],
        tmp_path / "audio.merged.wav")
    assert info["sources"][1]["offset_sec"] == pytest.approx(0.37, abs=0.02)
    assert info["duration_sec"] == pytest.approx(20, abs=0.05)
    assert all(s["source"] == "main" for s in info["stretches"] if s["start_sec"] >= 10.0)


def test_negative_offset_keeps_what_the_backup_heard_during_the_main_pause_out(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_merge, "STRETCH_SEC", 1.0)
    monkeypatch.setattr(backup_merge, "measure_offset", lambda *args: -0.37)
    wall = _tone(tmp_path / "wall.wav", 30, f"({BURSTS})*lt(t,9)+({LOUD_300})*gte(t,10)*lt(t,20)")
    main = _tone(tmp_path / "main.wav", 20, f"({BURSTS})*lt(t,9)")
    sil = _tone(tmp_path / "sil.wav", 0.37, "0")
    pre = tmp_path / "pre.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(sil), "-i", str(wall),
                    "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1", "-t", "29.63", str(pre)],
                   check=True)
    backup = tmp_path / "backup.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(pre), "-af", "volume=0.5",
                    str(backup)], check=True)
    info = backup_merge.merge(
        [_source("main", main, seqs=range(20), pauses=[_wall_pause()]),
         _source("b1", backup, seqs=range(29))],
        tmp_path / "audio.merged.wav")
    assert info["duration_sec"] == pytest.approx(20, abs=0.05)
    assert all(s["source"] == "main" for s in info["stretches"] if s["end_sec"] > 9.63)
