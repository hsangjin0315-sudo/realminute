"""#218 wrong meeting language: detect once, retranscribe with auto-detection, record issue."""
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from realminute import transcribe as tr


def _segs(*texts):
    out = []
    for i, text in enumerate(texts):
        out.append({"speaker": "spk_1", "start": "00:00:00", "end": "00:00:01",
                    "start_sec": float(i), "end_sec": float(i + 1), "text": text})
    return out


WRONG_SCRIPT = (
    "Сайн байна уу, өнөөдрийн хурлаар төсвийн төлөвлөгөөг хэлэлцье "
    "and discuss the quarterly budget plan in English together"
)
KOREAN_SCRIPT = "안녕하세요, 오늘 회의에서는 분기 예산 계획을 함께 논의하겠습니다"


def test_mismatch_retranscribes_once_with_autodetect_and_records_fixed():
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
                        "segments": _segs(WRONG_SCRIPT), "full_transcript": WRONG_SCRIPT}
            rich = WRONG_SCRIPT + " нэмэлт тайлбар extended discussion notes"
            return {"metadata": {"finishReason": "STOP"},
                    "segments": _segs(rich), "full_transcript": rich}

        with patch.object(tr.GeminiTranscribeClient, "transcribe",
                           side_effect=fake_transcribe), \
             patch.object(tr, "transcribe_chunked",
                           side_effect=AssertionError("short audio must not chunk")), \
             patch.object(tr, "resolve_audio_duration_sec", return_value=6.0), \
             patch.object(tr, "detect_audio_quality", return_value=None), \
             patch.object(tr, "extract_custom_vocabulary", return_value=[]), \
             patch.object(tr, "fetch_meeting_context", return_value=[]), \
             patch.object(tr, "fetch_entity_context", return_value=[]):
            res = tr.run_transcription_pipeline(audio_path=src, output_json=out_json)

        # Exactly one retranscription, with detected languages plus the setting.
        assert len(calls) == 2
        assert calls[0]["language_codes"] is None  # first pass keeps the default hints
        retry_codes = calls[1]["language_codes"] or []
        assert "mn" in retry_codes and "en-US" in retry_codes and "ko-KR" in retry_codes
        meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]
        kinds = {i["kind"]: i for i in meta.get("recording_issues", [])}
        assert "language_mismatch" in kinds
        issue = kinds["language_mismatch"]
        assert issue["label"] == "언어 설정과 다른 말"
        assert issue["outcome"] == "fixed"
        assert "한국어" in issue["detail"]
        assert "몽골어" in issue["detail"] or "영어" in issue["detail"]
        # Better (longer) result kept, and the actual language stored.
        assert len(res["transcription_result"]["full_transcript"]) > len(WRONG_SCRIPT)
        assert meta["transcribed_language"] == "ko-mn-en"


def test_matching_transcript_triggers_nothing():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = root / "audio.webm"
        src.write_bytes(b"fixture")
        out_json = root / "bundle.json"
        calls = []

        def fake_transcribe(audio_path, **kwargs):
            calls.append({"path": str(audio_path), "language_codes": kwargs.get("language_codes")})
            return {"metadata": {"finishReason": "STOP"},
                    "segments": _segs(KOREAN_SCRIPT), "full_transcript": KOREAN_SCRIPT}

        with patch.object(tr.GeminiTranscribeClient, "transcribe",
                           side_effect=fake_transcribe), \
             patch.object(tr, "transcribe_chunked",
                           side_effect=AssertionError("must not retranscribe")), \
             patch.object(tr, "resolve_audio_duration_sec", return_value=6.0), \
             patch.object(tr, "detect_audio_quality", return_value=None), \
             patch.object(tr, "extract_custom_vocabulary", return_value=[]), \
             patch.object(tr, "fetch_meeting_context", return_value=[]), \
             patch.object(tr, "fetch_entity_context", return_value=[]):
            tr.run_transcription_pipeline(audio_path=src, output_json=out_json)

        assert len(calls) == 1
        assert calls[0]["language_codes"] is None
        meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]
        assert meta.get("recording_issues", []) == []
        assert meta["transcribed_language"] == "ko"


def test_retry_keeps_original_when_not_better():
    initial = {"segments": _segs(WRONG_SCRIPT)}
    seen = []

    def fake_retry():
        seen.append(1)
        return {"segments": _segs("Сайн")}  # shorter: not better

    out = tr.transcribe_with_language_fallback(
        initial, fake_retry, setting_codes=["ko"], detected_codes=["mn", "en"])
    assert len(seen) == 1
    assert out["result"] is initial
    assert out["issue"]["kind"] == "language_mismatch"
    assert out["issue"]["outcome"] == "unresolved"
