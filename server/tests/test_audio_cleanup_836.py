import tempfile
from pathlib import Path
from unittest.mock import patch

from realminute import transcribe as tr


def _timed(text, start_sec, end_sec):
    return {"speaker": "spk_1", "start": "00:00:00", "end": "00:00:01",
            "start_sec": float(start_sec), "end_sec": float(end_sec), "text": text}


def test_cleanup_rejects_retry_covering_less_speech():
    old = [_timed("A" * 30, 0, 10), _timed("B" * 30, 50, 60)]
    new = [_timed("C" * 80, 0, 10)]
    assert tr.transcript_is_better(new, old) is False
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = root / "src.webm"
        src.write_bytes(b"fixture")
        quality = {"lufs": -45.0, "quiet": True, "noise_db": None,
                   "noisy": False, "long_silences": [], "duration": 6.0}

        def fake_once(path: Path):
            if "cleaned" in str(path):
                return {"segments": new}
            return {"segments": old}

        def fake_copy(src_path, dest_path, quality=None):
            dest = Path(dest_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"cleaned")
            return dest

        with patch.object(tr, "make_cleaned_audio_copy", side_effect=fake_copy):
            out = tr.transcribe_with_audio_cleanup(
                src, fake_once, cleaned_dir=root / "work", quality=quality)
    assert out["result"]["segments"] == old
    assert out["used_cleaned"] is False
    kinds = {issue["kind"]: issue for issue in out["issues"]}
    assert kinds["quiet_audio"]["outcome"] == "partial"


def test_cleanup_accepts_retry_covering_more_speech():
    old = [_timed("A" * 80, 0, 10)]
    new = [_timed("B" * 30, 0, 10), _timed("C" * 30, 50, 60)]
    assert tr.transcript_is_better(new, old) is True
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = root / "src.webm"
        src.write_bytes(b"fixture")
        quality = {"lufs": -45.0, "quiet": True, "noise_db": None,
                   "noisy": False, "long_silences": [], "duration": 6.0}

        def fake_once(path: Path):
            if "cleaned" in str(path):
                return {"segments": new}
            return {"segments": old}

        def fake_copy(src_path, dest_path, quality=None):
            dest = Path(dest_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"cleaned")
            return dest

        with patch.object(tr, "make_cleaned_audio_copy", side_effect=fake_copy):
            out = tr.transcribe_with_audio_cleanup(
                src, fake_once, cleaned_dir=root / "work", quality=quality)
    assert out["result"]["segments"] == new
    assert out["used_cleaned"] is True
    kinds = {issue["kind"]: issue for issue in out["issues"]}
    assert kinds["quiet_audio"]["outcome"] == "fixed"
