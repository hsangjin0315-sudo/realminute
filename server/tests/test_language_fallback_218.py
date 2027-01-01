"""#218 follow-up: chunked retry must carry language hints; comparison must weigh speech coverage."""
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from realminute import transcribe as tr


def _timed(text, start_sec, end_sec):
    return {"speaker": "spk_1", "start": "00:00:00", "end": "00:00:01",
            "start_sec": float(start_sec), "end_sec": float(end_sec), "text": text}


WRONG_SCRIPT = (
    "Сайн байна уу, өнөөдрийн хурлаар төсвийн төлөвлөгөөг хэлэлцье "
    "and discuss the quarterly budget plan in English together"
)


def test_chunked_retry_passes_detected_language_hints():
    """Long audio uses the real chunk dispatch; the retry chunks must carry
    the detected language plus the setting instead of the default hints."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = root / "audio.webm"
        src.write_bytes(b"fixture")
        out_json = root / "bundle.json"
        calls = []

        def fake_transcribe(audio_path, **kwargs):
            calls.append({"path": str(audio_path), "language_codes": kwargs.get("language_codes")})
            if len(calls) == 1:
                return {"metadata": {"finishReason": "STOP"},
                        "segments": [_timed(WRONG_SCRIPT, 0, 1)],
                        "full_transcript": WRONG_SCRIPT}
            rich = WRONG_SCRIPT + " нэмэлт тайлбар extended discussion notes"
            return {"metadata": {"finishReason": "STOP"},
                    "segments": [_timed(rich, 0, 1)], "full_transcript": rich}

        with patch.object(tr.GeminiTranscribeClient, "transcribe",
                           side_effect=fake_transcribe), \
             patch.object(tr, "split_audio_chunks",
                           return_value=[{"path": src, "offset_sec": 0.0}]), \
             patch.object(tr, "resolve_audio_duration_sec", return_value=700.0), \
             patch.object(tr, "detect_audio_quality", return_value=None), \
             patch.object(tr, "extract_custom_vocabulary", return_value=[]), \
             patch.object(tr, "fetch_meeting_context", return_value=[]), \
             patch.object(tr, "fetch_entity_context", return_value=[]):
            res = tr.run_transcription_pipeline(audio_path=src, output_json=out_json)

        # Exactly one retranscription through the chunk path.
        assert len(calls) == 2
        assert calls[0]["language_codes"] is None  # first pass keeps the default hints
        retry_codes = calls[1]["language_codes"] or []
        assert "mn" in retry_codes and "en-US" in retry_codes and "ko-KR" in retry_codes
        meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]
        kinds = {i["kind"]: i for i in meta.get("recording_issues", [])}
        assert "language_mismatch" in kinds
        assert kinds["language_mismatch"]["outcome"] == "fixed"
        assert len(res["transcription_result"]["full_transcript"]) > len(WRONG_SCRIPT)
        assert meta["transcribed_language"] == "ko-mn-en"


def test_fallback_rejects_retry_covering_less_speech():
    """More characters must not win when the retry drops later speech."""
    old = [_timed("А" * 30, 0, 10), _timed("Б" * 30, 50, 60)]
    new = [_timed("В" * 80, 0, 10)]
    assert tr.transcript_is_better(new, old) is False
    out = tr.transcribe_with_language_fallback(
        {"segments": old}, lambda: {"segments": new},
        setting_codes=["ko"], detected_codes=["mn", "en"])
    assert out["result"]["segments"] == old
    assert out["retried"] is True
    assert out["used_retry"] is False
    assert out["issue"]["outcome"] == "unresolved"


def test_fallback_accepts_retry_covering_more_speech():
    """Fewer characters still win when the retry recovers later speech."""
    old = [_timed("А" * 80, 0, 10)]
    new = [_timed("В" * 30, 0, 10), _timed("Г" * 30, 50, 60)]
    assert tr.transcript_is_better(new, old) is True
    out = tr.transcribe_with_language_fallback(
        {"segments": old}, lambda: {"segments": new},
        setting_codes=["ko"], detected_codes=["mn", "en"])
    assert out["result"]["segments"] == new
    assert out["used_retry"] is True
    assert out["issue"]["outcome"] == "fixed"
