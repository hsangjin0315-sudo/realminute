"""realminute.transcribe 시험. 실제 전사 API를 부르지 않는다(urlopen·조각 분할·무음 검출은 모의)."""
import json
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import MagicMock, patch
from pathlib import Path

from realminute.transcribe import (
    parse_time_to_seconds,
    format_seconds_to_time,
    parse_offset_to_seconds,
    normalize_speaker_label,
    parse_timestamped_notes,
    align_notes_with_segments,
    extract_custom_vocabulary,
    format_meeting_input_markdown,
    format_transcript_srt,
    format_transcript_text,
    GeminiTranscribeClient,
    fetch_entity_context,
    run_transcription_pipeline,
    offset_segments,
    merge_chunk_segments,
    split_audio_chunks,
    transcribe_chunked,
    CHUNK_THRESHOLD_SEC,
    _quota_retry_delay_seconds,
    _raise_for_truncated_chunk,
    _raise_for_truncated_result,
    _looks_like_unparsed_transcript_json,
    resolve_audio_duration_sec,
    measure_audio_duration_sec,
    _transcribe_chunk_with_quota_retry,
    detect_silence_intervals,
    find_trailing_silent_chunks,
    CHECKPOINT_DIRNAME,
)


class TestGeminiTranscribe(unittest.TestCase):

    def test_audio_upload_does_not_use_video_mime(self):
        with tempfile.TemporaryDirectory() as folder:
            for suffix, expected in ((".webm", "audio/webm"), (".mp4", "audio/mp4")):
                with self.subTest(suffix=suffix):
                    audio = Path(folder) / ("audio" + suffix)
                    audio.write_bytes(b"test fixture")
                    start, finish = MagicMock(), MagicMock()
                    start.__enter__.return_value = start
                    finish.__enter__.return_value = finish
                    start.headers.get.return_value = "https://upload.test.invalid/fixture"
                    finish.read.return_value = json.dumps({"file": {"state": "ACTIVE", "mimeType": expected}}).encode()
                    with patch("realminute.transcribe.urllib.request.urlopen", side_effect=[start, finish]) as send:
                        result = GeminiTranscribeClient(api_key="test-placeholder").upload_file(audio)
                    request = send.call_args_list[0].args[0]
                    self.assertEqual(request.get_header("X-goog-upload-header-content-type"), expected)
                    self.assertEqual(result["mimeType"], expected)

    def test_missing_key_live_fails_without_mock_or_upload(self):
        client = GeminiTranscribeClient(api_key="test-placeholder")
        client.api_key = None
        with patch.object(client, "_mock_transcription") as mock, patch.object(client, "upload_file") as upload:
            with self.assertRaisesRegex(ValueError, "API 키"):
                client.transcribe(Path("/not-used.wav"), dry_run=False)
            mock.assert_not_called()
            upload.assert_not_called()
            client.transcribe(Path("/not-used.wav"), dry_run=True)
            mock.assert_called_once()
            upload.assert_not_called()

    def test_time_conversions(self):
        self.assertEqual(parse_time_to_seconds("00:15"), 15.0)
        self.assertEqual(parse_time_to_seconds("01:23:45"), 5025.0)
        self.assertEqual(parse_time_to_seconds("14분 20초"), 860.0)
        self.assertEqual(parse_time_to_seconds("2시간 5분"), 7500.0)
        self.assertEqual(format_seconds_to_time(860.0), "14:20")
        self.assertEqual(format_seconds_to_time(5025.0), "01:23:45")

    def test_colon_overflow_rejected_as_free_memo(self):
        """Clock-style MM:SS / HH:MM:SS with seconds (or minutes) >= 60 is invalid."""
        self.assertIsNone(parse_time_to_seconds("12:99"))
        self.assertIsNone(parse_time_to_seconds("12:34:99"))
        self.assertIsNone(parse_time_to_seconds("12:60:00"))
        self.assertIsNone(parse_time_to_seconds("12:34:60"))
        # Boundary stays valid.
        self.assertEqual(parse_time_to_seconds("12:59"), 779.0)
        self.assertEqual(parse_time_to_seconds("12:34:59"), 45299.0)
        notes = parse_timestamped_notes("[12:99] 예산 협의 마무리")
        self.assertEqual(len(notes), 1)
        self.assertIsNone(notes[0]["seconds"])
        self.assertEqual(notes[0]["note"], "예산 협의 마무리")

    def test_fractional_colon_timestamp_parsed_fully(self):
        """Fractional colon seconds in notes keep full precision and clean memo text."""
        notes = parse_timestamped_notes("[00:01:02.5] Synthetic memo")
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["seconds"], 62.5)
        self.assertEqual(notes[0]["note"], "Synthetic memo")
        notes = parse_timestamped_notes("[01:02.5] Synthetic memo")
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["seconds"], 62.5)
        self.assertEqual(notes[0]["note"], "Synthetic memo")

    def test_parse_offset_to_seconds(self):
        """'0.200s', '1s', '1.5s', 숫자, HH:MM:SS 등 다양한 오프셋 형식의 초 단위 파싱 검증."""
        self.assertEqual(parse_offset_to_seconds("0.200s"), 0.2)
        self.assertEqual(parse_offset_to_seconds("1s"), 1.0)
        self.assertEqual(parse_offset_to_seconds("1.5s"), 1.5)
        self.assertEqual(parse_offset_to_seconds("0s"), 0.0)
        self.assertEqual(parse_offset_to_seconds("10.25S"), 10.25)
        self.assertEqual(parse_offset_to_seconds(0.2), 0.2)
        self.assertEqual(parse_offset_to_seconds(5), 5.0)
        self.assertEqual(parse_offset_to_seconds("00:01:15"), 75.0)
        self.assertEqual(parse_offset_to_seconds(None), 0.0)
        self.assertEqual(parse_offset_to_seconds(""), 0.0)

    def test_parse_time_value_malformed_and_fractional(self):
        """_parse_time_value는 깨진 콜론 문자열에 예외 없이 0.0으로 degrade하고, 분수 초는 값을 보존하며 라벨과 초가 항상 일치한다."""
        for bad in ("12:ab", "ab:cd", "12:"):
            label, sec = GeminiTranscribeClient._parse_time_value(bad)
            self.assertEqual(label, "00:00:00")
            self.assertEqual(sec, 0.0)

        label, sec = GeminiTranscribeClient._parse_time_value("00:01:02.5")
        self.assertEqual(sec, 62.5)
        self.assertEqual(label, "00:01:02")
        self.assertEqual(label, GeminiTranscribeClient._format_hhmmss(sec))

        anns = [{"type": "word", "text": "hello", "start_offset": "12:ab",
                 "end_offset": "00:00:05", "speaker": "spk_1"}]
        segments = GeminiTranscribeClient._convert_word_annotations_to_segments(anns)
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0]["start_sec"], 0.0)
        self.assertEqual(segments[0]["start"], "00:00:00")

    def test_normalize_speaker_label(self):
        """spk:0 -> spk_1, spk:1 -> spk_2 (콜론을 언더스코어로, 번호 +1) 정규화 검증."""
        self.assertEqual(normalize_speaker_label("spk:0"), "spk_1")
        self.assertEqual(normalize_speaker_label("spk:1"), "spk_2")
        self.assertEqual(normalize_speaker_label("spk:2"), "spk_3")
        self.assertEqual(normalize_speaker_label("spk:10"), "spk_11")
        self.assertEqual(normalize_speaker_label("SPK:0"), "spk_1")
        self.assertEqual(normalize_speaker_label("spk_1"), "spk_1")
        self.assertEqual(normalize_speaker_label("spk_2"), "spk_2")
        self.assertEqual(normalize_speaker_label(1), "spk_1")
        self.assertEqual(normalize_speaker_label(2), "spk_2")
        self.assertEqual(normalize_speaker_label(0), "spk_1")
        self.assertEqual(normalize_speaker_label(None), "spk_1")
        self.assertEqual(normalize_speaker_label(""), "spk_1")

    def test_parse_timestamped_notes(self):
        """결함 2 신계약: 시간표시 없는 줄은 독립 자유 메모로 보존 (유실 금지)."""
        sample = """
        # 회의 메모
        [00:15] 박서연 팀장 착석, IKCA 후속연계 안건 논의 개시
        [01:30] 10월 3차 출장 일정 12~16일로 잠정 확정
        02:40 이도윤 팀장 발언
        부연 설명 추가 라인
        [2시간 5분] 장시간 회의 메모
        [30초] 초반 메모
        """
        notes = parse_timestamped_notes(sample)
        self.assertEqual(len(notes), 6)
        self.assertEqual(notes[0]["seconds"], 15.0)
        self.assertIn("IKCA", notes[0]["note"])
        self.assertEqual(notes[1]["seconds"], 90.0)
        self.assertEqual(notes[2]["seconds"], 160.0)
        self.assertEqual(notes[2]["note"], "이도윤 팀장 발언")
        # 시간표시 없는 줄은 앞 항목에 합치지 않고 독립 항목으로 보존
        self.assertIsNone(notes[3]["seconds"])
        self.assertEqual(notes[3]["note"], "부연 설명 추가 라인")
        self.assertEqual(notes[4]["seconds"], 7500.0)
        self.assertEqual(notes[5]["seconds"], 30.0)

    def test_parse_free_memo_only_never_empty(self):
        """결함 2 신계약: 시간표시 없는 메모 전체도 빈 목록이 되지 않는다."""
        notes = parse_timestamped_notes("첫 줄 자유 메모\n둘째 줄 후속 논의\n")
        self.assertEqual(len(notes), 2)
        self.assertTrue(all(n["seconds"] is None for n in notes))
        self.assertEqual(notes[0]["note"], "첫 줄 자유 메모")

    def test_free_memo_raw_section_preserved_in_bundle(self):
        """결함 2 신계약: 원문 전문이 번들의 별도 섹션에 그대로 실린다."""
        raw = "시간표시 없는 자유 메모 전문\n[00:15] 시간표시 메모"
        parsed = parse_timestamped_notes(raw)
        md = format_meeting_input_markdown(
            {"metadata": {}},
            [],
            parsed,
            context_cards=[],
            custom_vocab=[],
            memo_raw=raw,
        )
        self.assertIn("## [사용자 자유 메모 원문]", md)
        self.assertIn("시간표시 없는 자유 메모 전문", md)

    def test_align_notes_with_segments(self):
        segments = [
            {"speaker": "spk_1", "start": "00:00:00", "end": "00:00:30", "start_sec": 0.0, "end_sec": 30.0, "text": "첫번째 발언"},
            {"speaker": "spk_2", "start": "00:00:31", "end": "00:02:00", "start_sec": 31.0, "end_sec": 120.0, "text": "두번째 발언"},
        ]
        notes = [
            {"seconds": 15.0, "time_formatted": "00:15", "note": "메모 1"},
            {"seconds": 45.0, "time_formatted": "00:45", "note": "메모 2"},
        ]
        aligned = align_notes_with_segments(segments, notes)
        self.assertEqual(aligned[0]["matched_notes"], ["메모 1"])
        self.assertEqual(aligned[1]["matched_notes"], ["메모 2"])

    def test_extract_custom_vocabulary_uses_provider_terms(self):
        """가짜 공급자의 결과가 그대로 나오는지만 검사한다(네 공급원 자체 검사는 D의 test_minutes_context_ax.py가 맡는다)."""

        class FakeProvider:
            name = "fake"

            def __init__(self):
                self.seen = []

            def terms(self, project_hint="", limit=1000):
                self.seen.append((project_hint, limit))
                return ["NIDF", "MBWI", "홍길동"][:limit]

        fake = FakeProvider()
        vocab = extract_custom_vocabulary(project_hint="NIDF", limit=2, provider=fake)
        self.assertEqual(vocab, ["NIDF", "MBWI"])
        self.assertEqual(fake.seen, [("NIDF", 2)])

    def test_extract_custom_vocabulary_resolves_provider_when_not_given(self):
        import realminute.transcribe as gt

        class FakeProvider:
            name = "fake"

            def terms(self, project_hint="", limit=1000):
                return [f"{project_hint or 'none'}:{limit}"]

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(
            os.environ, {"MINUTES_GLOSSARY_DIR": tmpdir}
        ), patch.object(
            gt.minutes_context, "resolve_vocabulary_provider",
            return_value=FakeProvider(),
        ):
            self.assertEqual(
                extract_custom_vocabulary(project_hint="P", limit=7), ["P:7"]
            )

    def test_mock_transcription_and_markdown(self):
        client = GeminiTranscribeClient()
        res = client.transcribe(Path("/dummy.mp3"), custom_vocabulary=["NIDF"], dry_run=True)
        self.assertIn("segments", res)
        self.assertGreater(len(res["segments"]), 0)

        notes = [{"seconds": 15.0, "time_formatted": "00:15", "note": "테스트 메모"}]
        aligned = align_notes_with_segments(res["segments"], notes)
        md = format_meeting_input_markdown(
            res,
            aligned,
            notes,
            context_cards=[{"title": "테스트 문서", "path": "wiki/test.md", "snippet": "테스트 요약"}],
            custom_vocab=["NIDF"],
            project_hint="NIDF",
        )
        self.assertIn("# 회의 원시 전사록 및 통합 컨텍스트", md)
        self.assertIn("테스트 메모", md)
        self.assertIn("지식 검색 연계 맥락", md)

    @patch("urllib.request.urlopen")
    def test_transcribe_payload_structure(self, mock_urlopen):
        client = GeminiTranscribeClient()
        client.api_key = "dummy-test-key"
        client.upload_file = MagicMock(return_value={
            "uri": "https://generativelanguage.googleapis.com/v1beta/files/test_file",
            "mimeType": "audio/wav",
        })

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "candidates": [{
                "content": {
                    "parts": [{"text": '{"segments": []}'}]
                }
            }]
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        languages = ["ko-KR", "en-US"]
        vocab = ["NIDF", "MBWI", "탄소중립"] + [f"term_{i}" for i in range(1100)]
        client.transcribe(
            Path("/dummy.wav"),
            custom_vocabulary=vocab,
            language_codes=languages,
            dry_run=False,
        )

        self.assertTrue(mock_urlopen.called)
        req = mock_urlopen.call_args[0][0]
        payload = json.loads(req.data.decode("utf-8"))

        # 1. generationConfig: 주력 모델(gemini-3.5-transcribe)에는 response_mime_type 및 transcription_config 미포함, maxOutputTokens 65536 포함
        self.assertIn("generationConfig", payload)
        self.assertNotIn("response_mime_type", payload["generationConfig"])
        self.assertNotIn("transcription_config", payload["generationConfig"])
        self.assertEqual(payload["generationConfig"].get("maxOutputTokens"), 65536)

        # 2. generationConfig: 범용 모델(gemini-2.5-flash)을 직접 지정하면 response_mime_type 유지 및 maxOutputTokens 65536 포함
        client.transcribe(
            Path("/dummy.wav"),
            model="gemini-2.5-flash",
            dry_run=False,
        )
        req_fallback = mock_urlopen.call_args[0][0]
        payload_fallback = json.loads(req_fallback.data.decode("utf-8"))
        self.assertIn("generationConfig", payload_fallback)
        self.assertEqual(payload_fallback["generationConfig"].get("response_mime_type"), "application/json")
        self.assertNotIn("transcription_config", payload_fallback["generationConfig"])
        self.assertEqual(payload_fallback["generationConfig"].get("maxOutputTokens"), 65536)

        # 3. 프롬프트 텍스트에 언어 우선순위 및 전문용어 포함 (1000개 상한 유지)
        prompt_text = payload["contents"][0]["parts"][1]["text"]
        for lang in languages:
            self.assertIn(lang, prompt_text)
        self.assertIn("NIDF", prompt_text)
        self.assertIn("MBWI", prompt_text)
        self.assertIn("탄소중립", prompt_text)
        self.assertIn("term_996", prompt_text)
        self.assertNotIn("term_1000", prompt_text)

    def test_parse_api_response(self):
        client = GeminiTranscribeClient()
        # 1. JSON 정상 파싱
        valid_json_resp = {
            "candidates": [{
                "content": {
                    "parts": [{"text": '{"segments": [{"speaker": "spk_1", "start": "00:00:00", "end": "00:00:05", "text": "테스트"}]}'}]
                }
            }]
        }
        res = client._parse_api_response(valid_json_resp, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(len(res["segments"]), 1)
        self.assertEqual(res["segments"][0]["text"], "테스트")

        # 2. 일반 텍스트 응답 시 단일 세그먼트 폴백
        plain_text_resp = {
            "candidates": [{
                "content": {
                    "parts": [{"text": "안녕하세요 전체 텍스트 전사 결과입니다."}]
                }
            }]
        }
        res_plain = client._parse_api_response(plain_text_resp, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(len(res_plain["segments"]), 1)
        self.assertEqual(res_plain["segments"][0]["text"], "안녕하세요 전체 텍스트 전사 결과입니다.")
        self.assertEqual(res_plain["segments"][0]["speaker"], "spk_1")

    def test_parse_api_response_audio_transcription(self):
        """1) audioTranscription 내부의 words, segments, transcript 파싱 단위 테스트."""
        client = GeminiTranscribeClient()

        # (1) words 계열 배열 파싱
        words_resp = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "audioTranscription": {
                            "words": [
                                {"word": "안녕하세요", "startTime": "0s", "endTime": "1.5s", "speakerTag": 1},
                                {"word": "반갑습니다", "startTime": "1.5s", "endTime": "3.0s", "speakerTag": 2},
                            ]
                        }
                    }]
                }
            }]
        }
        res_words = client._parse_api_response(words_resp, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(len(res_words["segments"]), 2)
        self.assertEqual(res_words["segments"][0]["text"], "안녕하세요")
        self.assertEqual(res_words["segments"][0]["speaker"], "spk_1")
        self.assertEqual(res_words["segments"][0]["start_sec"], 0.0)
        self.assertEqual(res_words["segments"][0]["end_sec"], 1.5)
        self.assertEqual(res_words["segments"][1]["text"], "반갑습니다")
        self.assertEqual(res_words["segments"][1]["speaker"], "spk_2")
        self.assertEqual(res_words["segments"][1]["start_sec"], 1.5)
        self.assertEqual(res_words["segments"][1]["end_sec"], 3.0)
        self.assertIn("[spk_1] 안녕하세요", res_words["full_transcript"])
        self.assertIn("[spk_2] 반갑습니다", res_words["full_transcript"])
        self.assertNotIn("empty", res_words["metadata"])

        # (2) segments 계열 배열 파싱
        segs_resp = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "audioTranscription": {
                            "segments": [
                                {"text": "첫 발언입니다.", "start": "00:00:00", "end": "00:00:05", "speaker": "spk_1"},
                                {"text": "두 번째 발언입니다.", "start": "00:00:05", "end": "00:00:15", "speaker": "spk_2"},
                            ]
                        }
                    }]
                }
            }]
        }
        res_segs = client._parse_api_response(segs_resp, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(len(res_segs["segments"]), 2)
        self.assertEqual(res_segs["segments"][0]["text"], "첫 발언입니다.")
        self.assertEqual(res_segs["segments"][1]["text"], "두 번째 발언입니다.")
        self.assertEqual(res_segs["metadata"]["segments_count"], 2)

        # (3) transcript/text 단일 문자열 본문 파싱
        text_resp = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "audioTranscription": {
                            "transcript": "단일 회의 전사 본문 텍스트입니다."
                        }
                    }]
                }
            }]
        }
        res_text = client._parse_api_response(text_resp, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(len(res_text["segments"]), 1)
        self.assertEqual(res_text["segments"][0]["text"], "단일 회의 전사 본문 텍스트입니다.")
        self.assertEqual(res_text["full_transcript"], "[spk_1] 단일 회의 전사 본문 텍스트입니다.")

    def test_parse_api_response_empty(self):
        """2) text 및 audioTranscription이 비어 있을 때 빈 세그먼트 생성 금지 및 empty=True 검증."""
        client = GeminiTranscribeClient()

        # (1) audioTranscription 내부가 비어 있는 경우
        empty_at_resp = {
            "candidates": [{
                "content": {
                    "parts": [{"audioTranscription": {}}]
                }
            }]
        }
        res1 = client._parse_api_response(empty_at_resp, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(res1["segments"], [])
        self.assertEqual(res1["full_transcript"], "")
        self.assertTrue(res1["metadata"].get("empty"))
        self.assertEqual(res1["metadata"]["segments_count"], 0)

        # (2) text가 빈 문자열인 경우
        empty_text_resp = {
            "candidates": [{
                "content": {
                    "parts": [{"text": ""}]
                }
            }]
        }
        res2 = client._parse_api_response(empty_text_resp, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(res2["segments"], [])
        self.assertEqual(res2["full_transcript"], "")
        self.assertTrue(res2["metadata"].get("empty"))
        self.assertEqual(res2["metadata"]["segments_count"], 0)

        # (3) parts 배열 자체가 비어 있는 경우
        empty_parts_resp = {
            "candidates": [{
                "content": {
                    "parts": []
                }
            }]
        }
        res3 = client._parse_api_response(empty_parts_resp, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(res3["segments"], [])
        self.assertEqual(res3["full_transcript"], "")
        self.assertTrue(res3["metadata"].get("empty"))
        self.assertEqual(res3["metadata"]["segments_count"], 0)

    @patch("urllib.request.urlopen")
    def test_http_429_quota_exceeded_stops_immediately(self, mock_urlopen):
        """3) HTTP 429 발생 시 다른 모델 재시도 없이 즉시 중단 및 Retry-After 포함 RuntimeError 발생 검증."""
        client = GeminiTranscribeClient()
        client.api_key = "dummy-test-key"
        client.upload_file = MagicMock(return_value={
            "uri": "https://generativelanguage.googleapis.com/v1beta/files/test_file",
            "mimeType": "audio/wav",
        })

        err_429 = urllib.error.HTTPError(
            url="https://generativelanguage.googleapis.com",
            code=429,
            msg="Too Many Requests",
            hdrs={"Retry-After": "45"},
            fp=MagicMock(read=MagicMock(return_value=b'{"error": {"message": "Quota exceeded"}}')),
        )
        mock_urlopen.side_effect = err_429

        with self.assertRaises(RuntimeError) as ctx:
            client.transcribe(Path("/dummy.wav"), dry_run=False)

        err_str = str(ctx.exception)
        self.assertIn("429", err_str)
        self.assertIn("Retry-After", err_str)
        # 다른 모델로 재시도하지 않고 1회 호출 후 즉시 중단되었는지 확인
        self.assertEqual(mock_urlopen.call_count, 1)

    @patch("urllib.request.urlopen")
    def test_http_error_fails_without_switching_model(self, mock_urlopen):
        """전사 전용 모델의 HTTP 오류는 범용 모델로 넘어가지 않고 상태 번호를 맨 앞에 둔 한 줄로 실패한다(2026-10-07)."""
        client = GeminiTranscribeClient()
        client.api_key = "dummy-test-key"
        client.upload_file = MagicMock(return_value={
            "uri": "https://generativelanguage.googleapis.com/v1beta/files/test_file",
            "mimeType": "audio/wav",
        })
        body = b'{\n  "error": {\n    "code": 503,\n    "message": "The model is overloaded."\n  }\n}'
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://generativelanguage.googleapis.com", code=503, msg="Service Unavailable",
            hdrs={}, fp=MagicMock(read=MagicMock(return_value=body)),
        )

        with self.assertRaises(RuntimeError) as ctx:
            client.transcribe(Path("/dummy.wav"), dry_run=False)

        err_str = str(ctx.exception)
        self.assertTrue(err_str.startswith("API 호출 실패 (503, gemini-transcribe-1): "), err_str)
        self.assertIn("overloaded", err_str)
        self.assertNotIn("\n", err_str)
        self.assertEqual(mock_urlopen.call_count, 1)

    @patch("urllib.request.urlopen")
    def test_transcribe_mode_separation_and_probe_payload(self, mock_urlopen):
        """Mode B(화자분리+타임스탬프 기본) 및 Mode A(어휘힌트 옵션) 분리 및 확정된 페이로드 구조 검증."""
        client = GeminiTranscribeClient()
        client.api_key = "dummy-test-key"
        client.upload_file = MagicMock(return_value={
            "uri": "https://generativelanguage.googleapis.com/v1beta/files/test_file",
            "mimeType": "audio/wav",
        })

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "candidates": [{
                "content": {
                    "parts": [{"text": '{"segments": []}'}]
                }
            }]
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        vocab = ["NIDF", "MBWI", "탄소중립"]

        # 1. Mode B: diarized (기본값)
        client.transcribe(
            Path("/dummy.wav"),
            custom_vocabulary=vocab,
            mode="diarized",
            dry_run=False,
        )
        req_diarized = mock_urlopen.call_args[0][0]
        payload_diarized = json.loads(req_diarized.data.decode("utf-8"))

        gen_cfg_diarized = payload_diarized["generationConfig"]
        self.assertIn("audioTranscriptionConfig", gen_cfg_diarized)
        self.assertNotIn("transcription_config", gen_cfg_diarized)
        self.assertNotIn("response_mime_type", gen_cfg_diarized)

        atc_diarized = gen_cfg_diarized["audioTranscriptionConfig"]
        self.assertEqual(atc_diarized.get("mode"), "VERBATIM")
        self.assertTrue(atc_diarized.get("diarization"))
        self.assertTrue(atc_diarized.get("wordTimestamp"))
        # Mode B(Transcribe 1): 화자분리+단어시각과 어휘힌트를 함께 전달한다
        self.assertEqual(atc_diarized.get("customVocabulary"), vocab)
        self.assertNotIn("custom_vocabulary", atc_diarized)

        # 어휘가 비어 있으면 키를 넣지 않는다
        client.transcribe(
            Path("/dummy.wav"),
            custom_vocabulary=[],
            mode="diarized",
            dry_run=False,
        )
        req_empty = mock_urlopen.call_args[0][0]
        atc_empty = json.loads(req_empty.data.decode("utf-8"))["generationConfig"]["audioTranscriptionConfig"]
        self.assertNotIn("customVocabulary", atc_empty)

        # 어휘 1000개 초과분은 잘라서 전달한다
        big_vocab = [f"term{i}" for i in range(1005)]
        client.transcribe(
            Path("/dummy.wav"),
            custom_vocabulary=big_vocab,
            mode="diarized",
            dry_run=False,
        )
        req_big = mock_urlopen.call_args[0][0]
        atc_big = json.loads(req_big.data.decode("utf-8"))["generationConfig"]["audioTranscriptionConfig"]
        self.assertEqual(atc_big.get("customVocabulary"), big_vocab[:1000])

        # 2. Mode A: vocab
        client.transcribe(
            Path("/dummy.wav"),
            custom_vocabulary=vocab,
            mode="vocab",
            dry_run=False,
        )
        req_vocab = mock_urlopen.call_args[0][0]
        payload_vocab = json.loads(req_vocab.data.decode("utf-8"))

        gen_cfg_vocab = payload_vocab["generationConfig"]
        self.assertIn("audioTranscriptionConfig", gen_cfg_vocab)
        self.assertNotIn("transcription_config", gen_cfg_vocab)
        self.assertNotIn("response_mime_type", gen_cfg_vocab)

        atc_vocab = gen_cfg_vocab["audioTranscriptionConfig"]
        self.assertEqual(atc_vocab.get("customVocabulary"), vocab)
        # Mode A에서는 diarization 및 wordTimestamp가 포함되지 않아야 함
        self.assertNotIn("diarization", atc_vocab)
        self.assertNotIn("wordTimestamp", atc_vocab)
        self.assertNotIn("word_timestamp", atc_vocab)

    def test_parse_api_response_word_level_annotations(self):
        """word-level annotations 및 speaker label을 세그먼트로 변환 검증."""
        client = GeminiTranscribeClient()

        # 연속된 같은 화자의 단어들은 하나의 발화 세그먼트로 병합되고, 화자 전환 시 분리됨
        resp = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": "안녕하세요 반갑습니다 네 다음 안건입니다",
                        "annotations": [
                            {"type": "word_info", "text": "안녕하세요", "speaker": "spk_1", "start_offset": "0.100s", "end_offset": "0.800s"},
                            {"type": "word_info", "text": "반갑습니다", "speaker": "spk_1", "start_offset": "0.900s", "end_offset": "1.500s"},
                            {"type": "word_info", "text": "네", "speaker": "spk_2", "start_offset": "2.000s", "end_offset": "2.300s"},
                            {"type": "word_info", "text": "다음 안건입니다", "speaker": "spk_2", "start_offset": "2.400s", "end_offset": "3.500s"},
                        ]
                    }]
                }
            }]
        }

        res = client._parse_api_response(resp, "gemini-3.5-transcribe", Path("/test.mp3"))
        segments = res["segments"]
        self.assertEqual(len(segments), 2)

        # Segment 1 (spk_1)
        self.assertEqual(segments[0]["speaker"], "spk_1")
        self.assertEqual(segments[0]["text"], "안녕하세요 반갑습니다")
        self.assertEqual(segments[0]["start"], "00:00:00")
        self.assertEqual(segments[0]["end"], "00:00:02")
        self.assertEqual(segments[0]["start_sec"], 0.1)
        self.assertEqual(segments[0]["end_sec"], 1.5)
        self.assertEqual(len(segments[0]["words"]), 2)

        # Segment 2 (spk_2)
        self.assertEqual(segments[1]["speaker"], "spk_2")
        self.assertEqual(segments[1]["text"], "네 다음 안건입니다")
        self.assertEqual(segments[1]["start"], "00:00:02")
        self.assertEqual(segments[1]["end"], "00:00:04")
        self.assertEqual(segments[1]["start_sec"], 2.0)
        self.assertEqual(segments[1]["end_sec"], 3.5)
        self.assertEqual(len(segments[1]["words"]), 2)

        self.assertIn("[spk_1] 안녕하세요 반갑습니다", res["full_transcript"])
        self.assertIn("[spk_2] 네 다음 안건입니다", res["full_transcript"])

    def test_parse_api_response_steps_annotations(self):
        """Interactions API steps 형식 응답의 annotations 파싱 검증."""
        client = GeminiTranscribeClient()
        steps_resp = {
            "steps": [{
                "id": "step_001",
                "type": "model_output",
                "content": [{
                    "type": "text",
                    "text": "회의를 시작합니다",
                    "annotations": [
                        {"type": "word_info", "text": "회의를", "speaker": 1, "start_offset": "0.0s", "end_offset": "0.5s"},
                        {"type": "word_info", "text": "시작합니다", "speaker": 1, "start_offset": "0.6s", "end_offset": "1.2s"},
                    ]
                }]
            }]
        }
        res = client._parse_api_response(steps_resp, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(len(res["segments"]), 1)
        self.assertEqual(res["segments"][0]["speaker"], "spk_1")
        self.assertEqual(res["segments"][0]["text"], "회의를 시작합니다")
        self.assertEqual(res["segments"][0]["start_sec"], 0.0)
        self.assertEqual(res["segments"][0]["end_sec"], 1.2)

    @patch("realminute.transcribe.run_transcription_pipeline")
    def test_cli_mode_flag(self, mock_pipeline):
        """CLI runner에서 --mode 플래그 전달 검증."""
        from realminute.transcribe import main
        mock_pipeline.return_value = {
            "custom_vocabulary": [],
            "parsed_notes": [],
            "context_cards": [],
            "transcription_result": {"segments": []},
            "output_md": None,
            "output_json": None,
            "markdown": "",
        }

        # 1. 기본 모드: diarized
        with patch("sys.argv", ["realminute.transcribe.py", "transcribe", "--audio", "/tmp/dummy.mp3", "--dry-run"]):
            main()
            self.assertEqual(mock_pipeline.call_args[1].get("mode"), "diarized")

        # 2. 명시적 모드: vocab
        with patch("sys.argv", ["realminute.transcribe.py", "transcribe", "--audio", "/tmp/dummy.mp3", "--mode", "vocab", "--dry-run"]):
            main()
            self.assertEqual(mock_pipeline.call_args[1].get("mode"), "vocab")

    def test_parse_api_response_words_fixture_speaker_transition(self):
        """fixture: words 5개·화자 전환 포함, spk:0 정규화, offset 파싱, 단어 결합 및 타임스탬프 세그먼트 생성 검증."""
        client = GeminiTranscribeClient()
        resp = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": "안녕하세요 반갑습니다 네 다음 안건입니다",
                        "audioTranscription": {
                            "text": "안녕하세요 반갑습니다 네 다음 안건입니다",
                            "speakerLabel": "spk:0",
                            "words": [
                                {"word": "안녕하세요", "startOffset": "0.200s", "endOffset": "0.800s", "speakerLabel": "spk:0"},
                                {"word": "반갑습니다", "startOffset": "0.850s", "endOffset": "1.400s", "speakerLabel": "spk:0"},
                                {"word": "네", "startOffset": "1.500s", "endOffset": "1.900s", "speakerLabel": "spk:1"},
                                {"word": "다음", "startOffset": "2.000s", "endOffset": "2.400s", "speakerLabel": "spk:1"},
                                {"word": "안건입니다", "startOffset": "2.400s", "endOffset": "3.100s", "speakerLabel": "spk:1"},
                            ]
                        }
                    }]
                }
            }]
        }
        res = client._parse_api_response(resp, "gemini-3.5-transcribe", Path("/dummy.mp3"))
        segments = res["segments"]
        self.assertEqual(len(segments), 2)

        # 세그먼트 1: spk:0 -> spk_1 정규화, 2개 단어 결합, start=0.2, end=1.4
        self.assertEqual(segments[0]["speaker"], "spk_1")
        self.assertEqual(segments[0]["text"], "안녕하세요 반갑습니다")
        self.assertEqual(segments[0]["start_sec"], 0.2)
        self.assertEqual(segments[0]["end_sec"], 1.4)
        self.assertEqual(segments[0]["start"], "00:00:00")
        self.assertEqual(segments[0]["end"], "00:00:01")
        self.assertEqual(len(segments[0]["words"]), 2)

        # 세그먼트 2: spk:1 -> spk_2 정규화, 3개 단어 결합, start=1.5, end=3.1
        self.assertEqual(segments[1]["speaker"], "spk_2")
        self.assertEqual(segments[1]["text"], "네 다음 안건입니다")
        self.assertEqual(segments[1]["start_sec"], 1.5)
        self.assertEqual(segments[1]["end_sec"], 3.1)
        self.assertEqual(segments[1]["start"], "00:00:02")
        self.assertEqual(segments[1]["end"], "00:00:03")
        self.assertEqual(len(segments[1]["words"]), 3)

        self.assertIn("[spk_1] 안녕하세요 반갑습니다", res["full_transcript"])
        self.assertIn("[spk_2] 네 다음 안건입니다", res["full_transcript"])
        self.assertEqual(res["metadata"]["segments_count"], 2)

    def test_parse_api_response_no_words_fallback_to_text(self):
        """words가 없을 때 audioTranscription의 text 또는 part text로 단일 세그먼트 폴백 검증."""
        client = GeminiTranscribeClient()
        resp = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": "폴백 본문 텍스트입니다.",
                        "audioTranscription": {
                            "text": "오디오 전사 폴백 텍스트입니다.",
                            "words": []
                        }
                    }]
                }
            }]
        }
        res = client._parse_api_response(resp, "gemini-3.5-transcribe", Path("/dummy.mp3"))
        self.assertEqual(len(res["segments"]), 1)
        self.assertEqual(res["segments"][0]["text"], "오디오 전사 폴백 텍스트입니다.")
        self.assertEqual(res["segments"][0]["speaker"], "spk_1")

    @patch("urllib.request.urlopen")
    def test_transcribe_payload_max_output_tokens_all_modes(self, mock_urlopen):
        """transcribe 페이로드의 generationConfig에 maxOutputTokens=65536이 diarized, vocab, fallback 모두에 포함되는지 검증."""
        client = GeminiTranscribeClient()
        client.api_key = "dummy-test-key"
        client.upload_file = MagicMock(return_value={
            "uri": "https://generativelanguage.googleapis.com/v1beta/files/test_file",
            "mimeType": "audio/wav",
        })

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "candidates": [{
                "finishReason": "STOP",
                "content": {
                    "parts": [{"text": '{"segments": []}'}]
                }
            }]
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        # 1. Mode B: diarized (기본 모드)
        res_diarized = client.transcribe(Path("/dummy.wav"), mode="diarized", dry_run=False)
        payload_diarized = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        self.assertIn("generationConfig", payload_diarized)
        self.assertEqual(payload_diarized["generationConfig"].get("maxOutputTokens"), 65536)
        self.assertEqual(res_diarized["metadata"].get("finishReason"), "STOP")

        # 2. Mode A: vocab
        res_vocab = client.transcribe(Path("/dummy.wav"), mode="vocab", custom_vocabulary=["단어1"], dry_run=False)
        payload_vocab = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        self.assertIn("generationConfig", payload_vocab)
        self.assertEqual(payload_vocab["generationConfig"].get("maxOutputTokens"), 65536)
        self.assertEqual(res_vocab["metadata"].get("finishReason"), "STOP")

        # 3. Fallback: gemini-2.5-flash
        res_fallback = client.transcribe(Path("/dummy.wav"), model="gemini-2.5-flash", dry_run=False)
        payload_fallback = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
        self.assertIn("generationConfig", payload_fallback)
        self.assertEqual(payload_fallback["generationConfig"].get("maxOutputTokens"), 65536)
        self.assertEqual(res_fallback["metadata"].get("finishReason"), "STOP")

    def test_parse_api_response_finish_reason_metadata(self):
        """_parse_api_response가 응답의 finishReason(STOP, MAX_TOKENS, 기타)을 metadata에 기록하는지 검증."""
        client = GeminiTranscribeClient()

        # 1. STOP (정상 완료)
        resp_stop = {
            "candidates": [{
                "finishReason": "STOP",
                "content": {
                    "parts": [{"text": '{"segments": [{"speaker": "spk_1", "start": "00:00:00", "end": "00:00:05", "text": "정상 전사"}]}'}]
                }
            }]
        }
        res_stop = client._parse_api_response(resp_stop, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(res_stop["metadata"].get("finishReason"), "STOP")
        self.assertEqual(res_stop["metadata"].get("finish_reason"), "STOP")

        # 2. MAX_TOKENS (토큰 한도 초과 잘림)
        resp_max = {
            "candidates": [{
                "finishReason": "MAX_TOKENS",
                "content": {
                    "parts": [{"text": '{"segments": [{"speaker": "spk_1", "start": "00:00:00", "end": "00:00:05", "text": "중간에 잘린 전사"}]}'}]
                }
            }]
        }
        res_max = client._parse_api_response(resp_max, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(res_max["metadata"].get("finishReason"), "MAX_TOKENS")
        self.assertEqual(res_max["metadata"].get("finish_reason"), "MAX_TOKENS")

        # 3. 기타 (예: SAFETY)
        resp_safety = {
            "candidates": [{
                "finishReason": "SAFETY",
                "content": {
                    "parts": [{"text": '{"segments": []}'}]
                }
            }]
        }
        res_safety = client._parse_api_response(resp_safety, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(res_safety["metadata"].get("finishReason"), "SAFETY")
        self.assertEqual(res_safety["metadata"].get("finish_reason"), "SAFETY")

        # 4. steps 형식 (Interactions API) finish_reason
        resp_steps = {
            "steps": [{
                "id": "step_001",
                "type": "model_output",
                "finish_reason": "STOP",
                "content": [{
                    "type": "text",
                    "text": '{"segments": [{"speaker": "spk_1", "start": "00:00:00", "end": "00:00:03", "text": "스텝 완료"}]}',
                }]
            }]
        }
        res_steps = client._parse_api_response(resp_steps, "gemini-3.5-transcribe", Path("/test.mp3"))
        self.assertEqual(res_steps["metadata"].get("finishReason"), "STOP")
        self.assertEqual(res_steps["metadata"].get("finish_reason"), "STOP")

    def test_fetch_entity_context_matching_and_case_insensitivity(self):
        """임시 entities 디렉토리 fixture에서 파일명·title·description·tags·별칭(aka) 매칭 및 대소문자 무시 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            ent_dir = tmp_root / "entities"
            ent_dir.mkdir(parents=True)

            (ent_dir / "nidf.md").write_text(
                "---\n"
                "title: \"(재)가상예시개발재단 (NIDF)\"\n"
                "description: \"2026년 라오스 상수도 무수수량 저감 컨설팅 발주처\"\n"
                "tags: [발주처, 무수수량저감, 라오스]\n"
                "aka: [가상예시센터, GSDEMO]\n"
                "---\n"
                "# 가상예시개발재단\n"
                "## 1. 기본 정보\n"
                "기본 정보 내용\n"
                "## 2. 소속 임직원 및 담당자\n"
                "| 성명 | 직위 | 이메일 |\n"
                "| 박서연 | 실장 | sypark@nidf.example |\n",
                encoding="utf-8",
            )
            (ent_dir / "aka.md").write_text(
                "---\n"
                "title: \"가상예시상사 (AKA)\"\n"
                "description: \"가상자동차 협력사 배출량 산정\"\n"
                "tags: [컨소시엄, 협력사]\n"
                "legal_name: \"㈜가상예시상사\"\n"
                "---\n"
                "# 가상예시상사\n"
                "본문 내용입니다.\n",
                encoding="utf-8",
            )

            # 1. 파일명 매칭 (대소문자 무시)
            res1 = fetch_entity_context(query="AKA", wiki_root=tmp_root)
            self.assertEqual(len(res1), 1)
            self.assertEqual(res1[0]["path"], "entities/aka.md")
            self.assertEqual(res1[0]["title"], "가상예시상사 (AKA)")

            # 2. title 매칭
            res2 = fetch_entity_context(query="가상예시개발", wiki_root=tmp_root)
            self.assertEqual(len(res2), 1)
            self.assertEqual(res2[0]["path"], "entities/nidf.md")

            # 3. 별칭(aka) 매칭
            res3 = fetch_entity_context(query="gsdemo", wiki_root=tmp_root)
            self.assertEqual(len(res3), 1)
            self.assertEqual(res3[0]["path"], "entities/nidf.md")

            # 4. tags 및 description 매칭 (project_hint 활용)
            res4 = fetch_entity_context(query="회의", project_hint="무수수량저감", wiki_root=tmp_root)
            self.assertTrue(any(r["path"] == "entities/nidf.md" for r in res4))

            # 5. 매칭 결과 없음
            res5 = fetch_entity_context(query="존재하지않는조직", wiki_root=tmp_root)
            self.assertEqual(len(res5), 0)

    def test_fetch_entity_context_snippet_priority(self):
        """'소속 임직원' 절이 있으면 그 절 우선, 없으면 본문 앞 400자 snippet 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            ent_dir = tmp_root / "entities"
            ent_dir.mkdir(parents=True)

            # Case A: '소속 임직원' 절이 있는 경우
            emp_section = "| 성명 | 직위 |\n| 홍길동 | 팀장 |\n| 김철수 | 연구원 |"
            (ent_dir / "corp_a.md").write_text(
                "---\n"
                "title: \"회사 A\"\n"
                "---\n"
                "# 회사 A\n"
                "## 1. 개요\n"
                "회사 A 개요 텍스트\n"
                "## 2. 소속 임직원 및 담당자\n"
                f"{emp_section}\n"
                "## 3. 관련 프로젝트\n"
                "프로젝트 텍스트\n",
                encoding="utf-8",
            )

            # Case B: '소속 임직원' 절이 없는 경우 (본문 500자, Case A 질의와 겹치지 않는 명칭 사용)
            long_body = "이 문서는 직원 명단 절이 없는 긴 설명 문서입니다. " * 20
            (ent_dir / "corp_b.md").write_text(
                "---\n"
                "title: \"단체 B\"\n"
                "---\n"
                f"{long_body}\n",
                encoding="utf-8",
            )

            with patch("realminute.transcribe.WIKI_ROOT", tmp_root):
                res_a = fetch_entity_context(query="회사 A")
                self.assertEqual(len(res_a), 1)
                self.assertEqual(res_a[0]["snippet"], emp_section)

                res_b = fetch_entity_context(query="단체 B")
                self.assertEqual(len(res_b), 1)
                self.assertTrue(res_b[0]["snippet"].startswith("이 문서는"))
                self.assertIn(res_b[0]["snippet"], long_body)
                self.assertLessEqual(len(res_b[0]["snippet"]), 400)

    def test_fetch_entity_context_top_k_upper_bound(self):
        """top_k 상한(기본 3건) 및 점수 기반 정렬 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            ent_dir = tmp_root / "entities"
            ent_dir.mkdir(parents=True)

            for i in range(1, 6):
                (ent_dir / f"test_corp_{i}.md").write_text(
                    f"---\ntitle: \"테스트 법인 {i}\"\ntags: [공통태그]\n---\n본문 {i}",
                    encoding="utf-8",
                )

            # top_k=3 (기본값)
            res = fetch_entity_context(query="공통태그", wiki_root=tmp_root, top_k=3)
            self.assertEqual(len(res), 3)

            # top_k=2
            res2 = fetch_entity_context(query="공통태그", wiki_root=tmp_root, top_k=2)
            self.assertEqual(len(res2), 2)

    def test_transcribe_pipeline_entity_merge_and_deduplication(self):
        """transcribe 흐름에서 context_cards 뒤에 엔티티 카드가 병합되고, path 기준 중복제거 및 최대 3건 상한 검증."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            ent_dir = tmp_root / "entities"
            ent_dir.mkdir(parents=True)

            (ent_dir / "nidf.md").write_text(
                "---\ntitle: \"NIDF 정본\"\ntags: [NIDF]\n---\n## 소속 임직원\n박서연 실장\n",
                encoding="utf-8",
            )
            (ent_dir / "partner_a.md").write_text(
                "---\ntitle: \"파트너 A\"\ntags: [NIDF]\n---\n본문 A\n",
                encoding="utf-8",
            )
            (ent_dir / "partner_b.md").write_text(
                "---\ntitle: \"파트너 B\"\ntags: [NIDF]\n---\n본문 B\n",
                encoding="utf-8",
            )
            (ent_dir / "partner_c.md").write_text(
                "---\ntitle: \"파트너 C\"\ntags: [NIDF]\n---\n본문 C\n",
                encoding="utf-8",
            )

            # qw 검색 결과 모의: 이미 entities/nidf.md가 포함되어 있는 상황
            mock_qw_cards = [
                {"path": "projects/nidf/Home.md", "title": "NIDF 프로젝트 홈", "snippet": "프로젝트 개요"},
                {"path": "entities/nidf.md", "title": "기존 엔티티 카드", "snippet": "기존 요약"},
            ]

            with patch("realminute.transcribe.WIKI_ROOT", tmp_root), \
                 patch("realminute.transcribe.fetch_meeting_context", return_value=mock_qw_cards), \
                 patch.dict(os.environ, {"MINUTES_GLOSSARY_DIR": str(tmp_root / "gloss"),
                                         "MINUTES_VOCAB_PROVIDER": "none"}):

                res = run_transcription_pipeline(
                    audio_path=Path("/dummy.mp3"),
                    project="NIDF",
                    dry_run=True,
                    with_context=True,
                )

                cards = res["context_cards"]
                # 기존 qw 2건 + 신규 엔티티 카드 (entities/nidf.md 중복제거로 partner_a, partner_b, partner_c 추가, 최대 3건)
                paths = [c["path"] for c in cards]
                self.assertEqual(len(paths), len(set(paths)), "중복된 path가 존재하지 않아야 함")
                self.assertEqual(paths[0], "projects/nidf/Home.md")
                self.assertEqual(paths[1], "entities/nidf.md")
                self.assertIn("entities/partner_a.md", paths)
                self.assertIn("entities/partner_b.md", paths)
                self.assertIn("entities/partner_c.md", paths)
                self.assertEqual(len(cards), 5)  # 2 기존 + 3 신규

                # 마크다운 번들 내 (엔티티 정본) 표기 검증
                md = res["markdown"]
                self.assertIn("### NIDF 프로젝트 홈 (`projects/nidf/Home.md`)", md)
                self.assertIn("(엔티티 정본)", md)
                self.assertIn("### 파트너 A (엔티티 정본) (`entities/partner_a.md`)", md)

    def test_format_meeting_input_markdown_entity_labeling(self):
        """format_meeting_input_markdown에서 entity 카드 제목 뒤 (엔티티 정본) 라벨 부착 및 일반 카드/중복 부착 방지 검증."""
        context_cards = [
            {"path": "projects/demo/Home.md", "title": "일반 프로젝트 문서", "snippet": "프로젝트 내용"},
            {"path": "entities/nidf.md", "title": "가상예시센터", "snippet": "임직원 명단"},
            {"path": "wiki/other.md", "title": "수동 엔티티 (엔티티 정본)", "snippet": "내용", "is_entity": True},
        ]
        trans_res = {"metadata": {"audio_file": "test.wav", "model": "gemini-3.5-transcribe"}, "segments": []}
        md = format_meeting_input_markdown(
            transcription_result=trans_res,
            aligned_segments=[],
            parsed_notes=[],
            context_cards=context_cards,
            custom_vocab=[],
        )

        # 일반 카드는 (엔티티 정본) 미부착
        self.assertIn("### 일반 프로젝트 문서 (`projects/demo/Home.md`)", md)
        # entities/ 경로는 (엔티티 정본) 부착
        self.assertIn("### 가상예시센터 (엔티티 정본) (`entities/nidf.md`)", md)
        # 이미 (엔티티 정본)이 있는 카드는 중복 부착되지 않음
        self.assertIn("### 수동 엔티티 (엔티티 정본) (`wiki/other.md`)", md)
        self.assertNotIn("(엔티티 정본) (엔티티 정본)", md)

    # -- 장문 청크 분할 전사 --------------------------------------------
    def test_offset_segments_shifts_to_global_time(self) -> None:
        segs = [{
            "speaker": "spk_1", "start": "00:00:05", "end": "00:00:18",
            "start_sec": 5.0, "end_sec": 18.0, "text": "테스트",
            "words": [{"word": "테스트", "start_sec": 5.0, "end_sec": 6.0}],
        }]
        moved = offset_segments(segs, 480.0)
        self.assertEqual(moved[0]["start_sec"], 485.0)
        self.assertEqual(moved[0]["end_sec"], 498.0)
        self.assertEqual(moved[0]["words"][0]["start_sec"], 485.0)
        # 원본은 바꾸지 않는다
        self.assertEqual(segs[0]["start_sec"], 5.0)

    def test_merge_chunk_segments_sorts_and_dedupes(self) -> None:
        chunks = [
            {"offset_sec": 480.0, "segments": [
                {"speaker": "spk_1", "start_sec": 1.0, "end_sec": 2.0, "text": "둘째"},
            ]},
            {"offset_sec": 0.0, "segments": [
                {"speaker": "spk_1", "start_sec": 1.0, "end_sec": 2.0, "text": "첫째"},
                {"speaker": "spk_1", "start_sec": 1.0, "end_sec": 2.0, "text": "첫째"},
            ]},
        ]
        merged = merge_chunk_segments(chunks)
        self.assertEqual([s["text"] for s in merged], ["첫째", "둘째"])
        self.assertEqual(merged[1]["start_sec"], 481.0)

    def test_transcribe_chunked_merges_with_receipts(self) -> None:
        client = MagicMock()
        client.transcribe.side_effect = [
            {"metadata": {"finishReason": "STOP"},
             "segments": [{"speaker": "spk_1", "start_sec": 0.0, "end_sec": 2.0, "text": "앞"}]},
            {"metadata": {"finishReason": "STOP"},
             "segments": [{"speaker": "spk_1", "start_sec": 0.0, "end_sec": 2.0, "text": "뒤"}]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.m4a"
            audio.write_bytes(b"fixture")
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=[{"path": audio, "offset_sec": 0.0},
                                     {"path": audio, "offset_sec": 480.0}]):
                res = transcribe_chunked(client, audio)
        self.assertTrue(res["metadata"]["chunked"])
        self.assertEqual(res["metadata"]["segments_count"], 2)
        self.assertEqual([s["text"] for s in res["segments"]], ["앞", "뒤"])
        self.assertEqual(res["segments"][1]["start_sec"], 480.0)
        self.assertEqual(len(res["metadata"]["chunks"]), 2)
        self.assertIn("speaker_continuity", res["metadata"])

    def test_pipeline_skips_context_by_default(self) -> None:
        """T6 새 기본값: 번들에 qw 연계 맥락 절을 넣지 않고 조회도 하지 않는다."""
        with tempfile.TemporaryDirectory() as tmpdir, \
             patch.dict(os.environ, {"MINUTES_GLOSSARY_DIR": tmpdir,
                                     "MINUTES_VOCAB_PROVIDER": "none"}), \
             patch("realminute.transcribe.fetch_meeting_context") as mock_qw, \
             patch("realminute.transcribe.fetch_entity_context") as mock_ent:
            res = run_transcription_pipeline(
                audio_path=Path("/dummy.mp3"),
                project="NIDF",
                query="NIDF",
                dry_run=True,
            )
        mock_qw.assert_not_called()
        mock_ent.assert_not_called()
        self.assertEqual(res["context_cards"], [])
        self.assertNotIn("지식 검색 연계 맥락", res["markdown"])

    def test_pipeline_uses_chunked_path_over_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.m4a"
            audio.write_bytes(b"fixture")
            notes = Path(tmp) / "notes.txt"
            notes.write_text("[00:01] 테스트 메모", encoding="utf-8")
            fake_res = {"metadata": {"chunked": True, "chunks": []},
                        "segments": [{"speaker": "spk_1", "start": "00:00:01",
                                      "end": "00:00:02", "start_sec": 1.0,
                                      "end_sec": 2.0, "text": "합침"}],
                        "full_transcript": "합침"}
            with patch("realminute.transcribe.get_audio_duration_sec",
                       return_value=CHUNK_THRESHOLD_SEC + 1.0), \
                 patch("realminute.transcribe.transcribe_chunked",
                       return_value=fake_res) as chunked, \
                 patch("realminute.transcribe.extract_custom_vocabulary", return_value=[]), \
                 patch("realminute.transcribe.fetch_meeting_context", return_value=[]), \
                 patch("realminute.transcribe.fetch_entity_context", return_value=[]):
                res = run_transcription_pipeline(
                    audio_path=audio, notes_path=notes, output_json=Path(tmp) / "b.json")
            chunked.assert_called_once()
            self.assertEqual(len(res["aligned_segments"]), 1)

    def test_quota_retry_delay_parsing(self) -> None:
        err = RuntimeError('HTTP 429 할당량 초과 ... retryDelay": "52s" ...')
        self.assertEqual(_quota_retry_delay_seconds(err), 52.0)
        self.assertEqual(_quota_retry_delay_seconds(RuntimeError("boom")), 60.0)

    def test_transcribe_chunked_retries_429_then_merges(self) -> None:
        client = MagicMock()
        ok = {"metadata": {"finishReason": "STOP"},
              "segments": [{"speaker": "spk_1", "start_sec": 0.0, "end_sec": 1.0, "text": "뒤"}]}
        err = RuntimeError('HTTP 429 할당량 초과 ... retryDelay": "1s" ...')
        client.transcribe.side_effect = [err, err, ok]
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.m4a"
            audio.write_bytes(b"fixture")
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=[{"path": audio, "offset_sec": 0.0}]), \
                 patch("realminute.transcribe.time.sleep") as asleep:
                res = transcribe_chunked(client, audio)
        self.assertEqual(client.transcribe.call_count, 3)
        # time.sleep은 모듈 전역이라 ffmpeg/ffprobe 대기(subprocess가 1ms 단위로 잔다)도 섞인다.
        # 재시도 대기(1초 이상)만 센다.
        self.assertEqual(len([c for c in asleep.call_args_list if c.args[0] >= 1.0]), 2)
        self.assertEqual(res["metadata"]["segments_count"], 1)

    def test_transcribe_chunked_gives_up_after_max_retries(self) -> None:
        client = MagicMock()
        client.transcribe.side_effect = RuntimeError('HTTP 429 ... retryDelay": "1s" ...')
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.m4a"
            audio.write_bytes(b"fixture")
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=[{"path": audio, "offset_sec": 0.0}]), \
                 patch("realminute.transcribe.time.sleep"):
                with self.assertRaises(RuntimeError):
                    transcribe_chunked(client, audio, max_retries_per_chunk=2)
        self.assertEqual(client.transcribe.call_count, 3)

    def test_truncated_chunk_guard(self) -> None:
        with self.assertRaises(RuntimeError):
            _raise_for_truncated_chunk({"metadata": {"finishReason": "MAX_TOKENS"}}, 1)
        # STOP·없음·메타없음은 통과
        _raise_for_truncated_chunk({"metadata": {"finishReason": "STOP"}}, 0)
        _raise_for_truncated_chunk({"metadata": {}}, 0)
        _raise_for_truncated_chunk({}, 0)

    def test_transcribe_chunked_rejects_truncated_chunk(self) -> None:
        client = MagicMock()
        client.transcribe.return_value = {
            "metadata": {"finishReason": "SAFETY"},
            "segments": [{"speaker": "spk_1", "start_sec": 0.0, "end_sec": 1.0, "text": "x"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.m4a"
            audio.write_bytes(b"fixture")
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=[{"path": audio, "offset_sec": 0.0}]):
                with self.assertRaises(RuntimeError):
                    transcribe_chunked(client, audio)

    def test_transcribe_chunked_retries_truncated_chunk(self) -> None:
        """반복 루프로 잘린 청크는 같은 구간을 다시 불러 STOP이면 통과한다(2026-10-02)."""
        client = MagicMock()
        seg = [{"speaker": "spk_1", "start_sec": 0.0, "end_sec": 1.0, "text": "x"}]
        client.transcribe.side_effect = [
            {"metadata": {"finishReason": "MAX_TOKENS"}, "segments": seg},
            {"metadata": {"finishReason": "STOP"}, "segments": seg},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.m4a"
            audio.write_bytes(b"fixture")
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=[{"path": audio, "offset_sec": 0.0}]):
                res = transcribe_chunked(client, audio)
        self.assertEqual(client.transcribe.call_count, 2)
        self.assertEqual(res["metadata"]["chunks"][0]["finishReason"], "STOP")

    def test_transcribe_chunked_gives_up_after_three_truncations(self) -> None:
        client = MagicMock()
        client.transcribe.return_value = {
            "metadata": {"finishReason": "MAX_TOKENS"},
            "segments": [{"speaker": "spk_1", "start_sec": 0.0, "end_sec": 1.0, "text": "x"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.m4a"
            audio.write_bytes(b"fixture")
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=[{"path": audio, "offset_sec": 0.0}]):
                with self.assertRaises(RuntimeError) as ctx:
                    transcribe_chunked(client, audio)
        self.assertEqual(client.transcribe.call_count, 3)
        self.assertIn("청크 0 전사 미완료 종료", str(ctx.exception))

    def test_parse_llm_transcript_lines(self) -> None:
        from realminute.transcribe import parse_llm_transcript
        segs = parse_llm_transcript(
            "[00:05] 통역사: Сайн байна уу\n이어지는 줄\n잡담 머리말\n[01:10] 육서진: 네.", 120.0)
        self.assertEqual([s["speaker"] for s in segs], ["통역사", "육서진"])
        self.assertEqual(segs[0]["start_sec"], 5.0)
        self.assertEqual(segs[0]["end_sec"], 70.0)
        self.assertIn("이어지는 줄", segs[0]["text"])
        self.assertEqual(segs[1]["end_sec"], 120.0)
        self.assertEqual(segs[0]["start"], "00:00:05")

    def test_transcribe_chunked_llm_falls_back_when_blocked(self) -> None:
        """받아 적기 엔진: 첫 모델이 계속 차단하면 다음 모델로 넘어간다(2026-10-02)."""
        from realminute.transcribe import LLM_TRANSCRIBE_MODELS, TranscribeBlockedError
        client = MagicMock()
        ok = {"metadata": {"finishReason": "STOP", "model": LLM_TRANSCRIBE_MODELS[1]},
              "segments": [{"speaker": "화자1", "start_sec": 0.0, "end_sec": 1.0, "text": "x"}]}
        from realminute.transcribe import LLM_BLOCK_RETRIES_PER_MODEL as n
        client.transcribe_llm.side_effect = [TranscribeBlockedError("차단")] * n + [ok]
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.m4a"
            audio.write_bytes(b"fixture")
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=[{"path": audio, "offset_sec": 0.0}]):
                res = transcribe_chunked(client, audio, engine="llm", languages=["ko", "mn"])
        client.transcribe.assert_not_called()
        models = [c.kwargs["model"] for c in client.transcribe_llm.call_args_list]
        self.assertEqual(models, [LLM_TRANSCRIBE_MODELS[0]] * n + [LLM_TRANSCRIBE_MODELS[1]])
        self.assertEqual(res["metadata"]["engine"], "llm")
        self.assertEqual(res["metadata"]["chunks"][0]["model"], LLM_TRANSCRIBE_MODELS[1])

    def test_transcribe_llm_empty_reply_is_retried(self) -> None:
        """STOP인데 빈 줄만 온 응답은 쓰지 않고 다시 부른다."""
        from realminute.transcribe import TranscribeEmptyError, _transcribe_llm_chunk
        client = MagicMock()
        ok = {"metadata": {"finishReason": "STOP", "model": "m"},
              "segments": [{"speaker": "화자1", "start_sec": 0.0, "end_sec": 1.0, "text": "x"}]}
        client.transcribe_llm.side_effect = [TranscribeEmptyError("빈 응답"), ok]
        res = _transcribe_llm_chunk(client, Path("c.m4a"), ["ko", "mn"], None)
        self.assertIs(res, ok)
        self.assertEqual(client.transcribe_llm.call_count, 2)

    def test_transcribe_llm_all_empty_is_silent_chunk(self) -> None:
        from realminute.transcribe import (LLM_BLOCK_RETRIES_PER_MODEL, LLM_TRANSCRIBE_MODELS,
                                       TranscribeEmptyError, _transcribe_llm_chunk)
        client = MagicMock()
        client.transcribe_llm.side_effect = TranscribeEmptyError("빈 응답")
        res = _transcribe_llm_chunk(client, Path("c.m4a"), ["ko"], None)
        self.assertEqual(res["segments"], [])
        self.assertTrue(res["metadata"]["empty_after_retries"])
        self.assertEqual(client.transcribe_llm.call_count,
                         LLM_BLOCK_RETRIES_PER_MODEL * len(LLM_TRANSCRIBE_MODELS))

    def test_transcribe_llm_all_blocked_fails(self) -> None:
        from realminute.transcribe import TranscribeBlockedError, _transcribe_llm_chunk
        client = MagicMock()
        client.transcribe_llm.side_effect = TranscribeBlockedError("차단")
        with self.assertRaises(RuntimeError):
            _transcribe_llm_chunk(client, Path("c.m4a"), ["ko"], None)

    def test_llm_prompt_names_languages(self) -> None:
        from realminute.transcribe import build_llm_transcribe_prompt
        prompt = build_llm_transcribe_prompt(["ko", "mn"])
        self.assertIn("Mongolian", prompt)
        self.assertIn("[불명확]", prompt)

    def test_transcript_density_flags_overall_and_window(self) -> None:
        """말소리 1분당 글자 수: 전체 150자 미만 또는 8분 구간 60자 미만이면 미달."""
        from realminute.transcribe import transcript_density
        audio = Path("x.m4a")
        # 16분, 무음 없음. 앞 8분은 2,400자(300자/분), 뒤 8분은 80자(10자/분).
        segs = [{"start_sec": 10.0, "text": "가" * 2400}, {"start_sec": 500.0, "text": "나" * 80}]
        with patch("realminute.transcribe.detect_silence_intervals", return_value=[]):
            res = transcript_density(segs, audio, 960.0)
        self.assertTrue(res["low"])
        self.assertEqual(res["reasons"], ["window"])
        self.assertEqual([w["per_min"] for w in res["windows"]], [300, 10])
        # 같은 길이에 고르게 많이 말했으면 통과, 전체가 적으면 overall.
        with patch("realminute.transcribe.detect_silence_intervals", return_value=[]):
            ok = transcript_density([{"start_sec": 0.0, "text": "가" * 2400},
                                     {"start_sec": 500.0, "text": "나" * 2400}], audio, 960.0)
            thin = transcript_density([{"start_sec": 0.0, "text": "가" * 800},
                                       {"start_sec": 500.0, "text": "나" * 800}], audio, 960.0)
        self.assertFalse(ok["low"])
        self.assertEqual(thin["reasons"], ["overall"])

    def test_transcript_density_ignores_silence_and_short(self) -> None:
        from realminute.transcribe import transcript_density
        audio = Path("x.m4a")
        # 16분 중 뒤 8분이 무음이면 그 구간은 판정하지 않는다.
        with patch("realminute.transcribe.detect_silence_intervals", return_value=[(480.0, None)]):
            res = transcript_density([{"start_sec": 0.0, "text": "가" * 2400}], audio, 960.0)
        self.assertFalse(res["low"])
        self.assertEqual(len(res["windows"]), 1)
        with patch("realminute.transcribe.detect_silence_intervals", return_value=[]):
            short = transcript_density([], audio, 120.0)
        self.assertFalse(short["low"])
        with patch("realminute.transcribe.detect_silence_intervals", return_value=None):
            self.assertIsNone(transcript_density([], audio, 960.0))

    def test_transcript_density_flags_text_over_no_speech(self) -> None:
        """무음 녹음에 글이 나오면 지어낸 전사다 — 판정 보류가 아니라 미달."""
        from realminute.transcribe import transcript_density
        audio = Path("x.webm")
        with patch("realminute.transcribe.detect_silence_intervals", return_value=[(0.0, None)]):
            made_up = transcript_density([{"start_sec": 0.0, "text": "가" * 3457}], audio, 589.0)
            empty = transcript_density([], audio, 589.0)
        self.assertTrue(made_up["low"])
        self.assertEqual(made_up["reasons"], ["no_speech"])
        self.assertFalse(empty["low"])

    def test_silent_audio_is_not_sent(self) -> None:
        """최대 음량이 −80dB 이하인 녹음은 전사 서비스를 부르기 전에 멈춘다."""
        import realminute.transcribe as tr
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "audio.webm"
            audio.write_bytes(b"x")
            with patch.object(tr, "detect_max_volume_db", return_value=-91.0), \
                    patch.object(tr, "extract_custom_vocabulary", return_value=[]), \
                    patch.object(tr, "GeminiTranscribeClient") as client:
                with self.assertRaises(tr.SilentAudioError) as ctx:
                    tr.run_transcription_pipeline(audio, engine="llm", languages=["ko", "mn"])
            client.assert_not_called()
            self.assertIn(tr.SILENT_AUDIO_MESSAGE, str(ctx.exception))
            # 재지 못하면(None) 막지 않는다. 조용해도 소리가 있으면 통과.
            for peak in (None, -42.0):
                with patch.object(tr, "detect_max_volume_db", return_value=peak):
                    tr.check_audio_has_sound(audio)

    def test_max_volume_reads_real_silence_and_tone(self) -> None:
        import shutil
        import subprocess
        from realminute.transcribe import SILENT_AUDIO_MAX_DB, detect_max_volume_db
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg 없음")
        with tempfile.TemporaryDirectory() as tmp:
            peaks = {}
            for name, src in (("silent", "anullsrc=r=48000:cl=mono"), ("tone", "sine=frequency=440")):
                out = Path(tmp) / f"{name}.webm"
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-t", "3", "-i", src,
                                "-c:a", "libopus", str(out)], check=True)
                peaks[name] = detect_max_volume_db(out)
        self.assertLessEqual(peaks["silent"], SILENT_AUDIO_MAX_DB)
        self.assertGreater(peaks["tone"], -40.0)

    def test_audio_check_reports_silence_and_dropouts(self) -> None:
        import shutil
        import subprocess
        from realminute.transcribe import measure_audio_check
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg 없음")
        with tempfile.TemporaryDirectory() as tmp:
            silent = Path(tmp) / "silent.webm"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-t", "5", "-i",
                            "anullsrc=r=48000:cl=mono", "-c:a", "libopus", str(silent)], check=True)
            # 소리 5초 → 70초 끊김 → 소리 5초
            gap = Path(tmp) / "gap.webm"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=80",
                            "-af", "volume=enable='between(t,5,75)':volume=0",
                            "-c:a", "libopus", str(gap)], check=True)
            s, g = measure_audio_check(silent), measure_audio_check(gap)
        self.assertTrue(s["silent"])
        self.assertEqual(s["spans"], [])
        self.assertFalse(g["silent"])
        self.assertEqual(len(g["spans"]), 1)
        self.assertAlmostEqual(g["spans"][0][0], 5.0, delta=1.0)
        self.assertAlmostEqual(s["received_sec"], 5.0, delta=0.1)
        self.assertAlmostEqual(g["received_sec"], 80.0, delta=0.1)

    def test_audio_check_counts_received_samples_not_container_time(self) -> None:
        """#554: 빈 구간을 건너뛴 녹음은 컨테이너 시각이 늘어나도 받은 음성은 그만큼 적다."""
        import shutil
        import subprocess
        from realminute.transcribe import measure_audio_check
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg 없음")
        if shutil.which("ffprobe") is None:
            self.skipTest("ffprobe 없음")
        with tempfile.TemporaryDirectory() as tmp:
            holed = Path(tmp) / "holed.webm"
            filter_graph = (
                "[0:a]asplit=2[a0][a1];"
                "[a0]atrim=start=0:end=5,asetpts=PTS-STARTPTS[b0];"
                "[a1]atrim=start=15:end=20,asetpts=PTS-STARTPTS[b1];"
                "[b0][b1]concat=n=2:v=0:a=1,asetpts=PTS+gte(PTS\\,5/TB)*10/TB[out]"
            )
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=20", "-filter_complex", filter_graph,
                            "-map", "[out]", "-c:a", "libopus", str(holed)], check=True)
            container = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                        "-of", "default=nw=1:nk=1", str(holed)],
                                       capture_output=True, text=True, check=True)
            self.assertGreater(float(container.stdout.strip()), 19.5)
            result = measure_audio_check(holed)
        self.assertAlmostEqual(result["received_sec"], 10.0, delta=0.2)

    def test_split_chunks_use_m4a_container_for_aac(self) -> None:
        """2026-09-14 결함 수정 회귀: webm 입력도 청크는 aac용 .m4a 통으로."""
        import shutil
        import subprocess
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg/ffprobe 없음")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "tone.webm"
            proc = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                 "-i", "sine=frequency=440:duration=2",
                 "-c:a", "libopus", str(src)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                timeout=60,
            )
            if proc.returncode != 0 or not src.exists():
                self.skipTest("테스트톤 생성 불가")
            chunks = split_audio_chunks(src, tmp_dir=Path(tmp) / "out")
            self.assertTrue(chunks)
            for chunk in chunks:
                with self.subTest(chunk=chunk["path"]):
                    self.assertEqual(Path(chunk["path"]).suffix, ".m4a")
                    self.assertTrue(Path(chunk["path"]).exists())


class TestUnknownDurationRegression(unittest.TestCase):
    """'음성 정리 실패(종료코드 1)' 회귀 시험.

    포털 녹음 webm은 컨테이너에 길이가 없어 ffprobe가 N/A를 돌려준다. 그
    None이 '짧은 파일'로 취급되면 분할이 통째로 건너뛰어져, 긴
    녹음이 단일 호출로 나가 타임아웃 또는 MAX_TOKENS 잘림을 낸다.
    """

    @staticmethod
    def _make_headerless_webm(folder: Path, seconds: int = 6) -> Path:
        """길이 헤더가 없는 webm을 만든다 (MediaRecorder 이어붙임 흉내)."""
        import subprocess
        src = folder / "headerless.webm"
        proc = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", f"sine=frequency=440:duration={seconds}",
             "-c:a", "libopus", "-f", "webm", "-live", "1", str(src)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120,
        )
        if proc.returncode != 0 or not src.exists():
            return Path()
        return src

    def test_resolve_duration_falls_back_to_decode_scan(self) -> None:
        import shutil
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg/ffprobe 없음")
        with tempfile.TemporaryDirectory() as tmp:
            src = self._make_headerless_webm(Path(tmp))
            if not src or not src.exists():
                self.skipTest("길이 헤더 없는 webm 생성 불가")
            from realminute.transcribe import get_audio_duration_sec
            if get_audio_duration_sec(src) is not None:
                self.skipTest("이 ffmpeg은 길이를 기록한다 — 재현 대상 아님")
            measured = measure_audio_duration_sec(src)
            self.assertIsNotNone(measured)
            self.assertAlmostEqual(measured, 6.0, delta=1.0)
            self.assertAlmostEqual(resolve_audio_duration_sec(src), 6.0, delta=1.0)

    def test_split_still_chunks_when_duration_unknown(self) -> None:
        """길이를 끝내 못 재도 원본을 통째로 돌려주지 않는다."""
        import shutil
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg/ffprobe 없음")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "tone.webm"
            import subprocess
            proc = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                 "-i", "sine=frequency=440:duration=25",
                 "-c:a", "libopus", str(src)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120,
            )
            if proc.returncode != 0 or not src.exists():
                self.skipTest("테스트톤 생성 불가")
            with patch("realminute.transcribe.resolve_audio_duration_sec", return_value=None):
                chunks = split_audio_chunks(src, chunk_seconds=10.0,
                                            tmp_dir=Path(tmp) / "out")
            self.assertGreaterEqual(len(chunks), 2)
            self.assertNotEqual(Path(chunks[0]["path"]), src)
            self.assertEqual([c["offset_sec"] for c in chunks][:2], [0.0, 10.0])

    def test_pipeline_chunks_when_duration_unknown(self) -> None:
        """핵심 회귀: 길이 미상이면 단일 호출이 아니라 분할로 간다."""
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "portal.webm"
            audio.write_bytes(b"fixture")
            notes = Path(tmp) / "notes.txt"
            notes.write_text("[00:01] 메모", encoding="utf-8")
            fake_res = {"metadata": {"chunked": True, "chunks": []},
                        "segments": [{"speaker": "spk_1", "start": "00:00:01",
                                      "end": "00:00:02", "start_sec": 1.0,
                                      "end_sec": 2.0, "text": "합침"}],
                        "full_transcript": "합침"}
            client = MagicMock()
            with patch("realminute.transcribe.resolve_audio_duration_sec", return_value=None), \
                 patch("realminute.transcribe.GeminiTranscribeClient", return_value=client), \
                 patch("realminute.transcribe.transcribe_chunked",
                       return_value=fake_res) as chunked, \
                 patch("realminute.transcribe.extract_custom_vocabulary", return_value=[]), \
                 patch("realminute.transcribe.fetch_meeting_context", return_value=[]), \
                 patch("realminute.transcribe.fetch_entity_context", return_value=[]):
                run_transcription_pipeline(
                    audio_path=audio, notes_path=notes, output_json=Path(tmp) / "b.json")
            chunked.assert_called_once()
            client.transcribe.assert_not_called()

    def test_single_call_max_tokens_is_a_failure(self) -> None:
        """단일 호출이 MAX_TOKENS로 잘리면 성공으로 통과시키지 않는다."""
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "short.m4a"
            audio.write_bytes(b"fixture")
            notes = Path(tmp) / "notes.txt"
            notes.write_text("[00:01] 메모", encoding="utf-8")
            client = MagicMock()
            client.transcribe.return_value = {
                "metadata": {"finishReason": "MAX_TOKENS", "segments_count": 1},
                "segments": [{"speaker": "spk_1", "start_sec": 0.0, "end_sec": 1.0,
                              "text": "잘린 원문"}],
                "full_transcript": "잘린 원문",
            }
            with patch("realminute.transcribe.resolve_audio_duration_sec", return_value=60.0), \
                 patch("realminute.transcribe.GeminiTranscribeClient", return_value=client), \
                 patch("realminute.transcribe.extract_custom_vocabulary", return_value=[]), \
                 patch("realminute.transcribe.fetch_meeting_context", return_value=[]), \
                 patch("realminute.transcribe.fetch_entity_context", return_value=[]):
                with self.assertRaises(RuntimeError) as ctx:
                    run_transcription_pipeline(
                        audio_path=audio, notes_path=notes,
                        output_json=Path(tmp) / "b.json")
            self.assertIn("MAX_TOKENS", str(ctx.exception))

    def test_truncated_result_guard_accepts_stop(self) -> None:
        _raise_for_truncated_result({"metadata": {"finishReason": "STOP"}}, "단일 호출")
        _raise_for_truncated_result({"metadata": {}}, "단일 호출")
        with self.assertRaises(RuntimeError):
            _raise_for_truncated_result({"metadata": {"finishReason": "MAX_TOKENS"}}, "단일 호출")

    def test_broken_transcript_json_is_not_dumped_as_a_segment(self) -> None:
        """잘린 JSON 원문이 '세그먼트 1개'로 둔갑하지 않는다."""
        client = GeminiTranscribeClient.__new__(GeminiTranscribeClient)
        broken = '{\n  "segments": [\n    {"speaker": "spk_1", "start": "00:00:04", "end": "00:0'
        self.assertTrue(_looks_like_unparsed_transcript_json(broken))
        resp = {"candidates": [{"finishReason": "MAX_TOKENS",
                                "content": {"parts": [{"text": broken}]}}]}
        with self.assertRaises(RuntimeError) as ctx:
            client._parse_api_response(resp, "gemini-2.5-flash", Path("a.webm"))
        self.assertIn("잘려", str(ctx.exception))

    def test_plain_text_fallback_still_works(self) -> None:
        """전사록 JSON이 아닌 평문 응답은 그대로 폴백으로 실린다."""
        client = GeminiTranscribeClient.__new__(GeminiTranscribeClient)
        resp = {"candidates": [{"finishReason": "STOP",
                                "content": {"parts": [{"text": "안녕하세요 회의를 시작하겠습니다."}]}}]}
        res = client._parse_api_response(resp, "gemini-2.5-flash", Path("a.webm"))
        self.assertEqual(len(res["segments"]), 1)
        self.assertIn("안녕하세요", res["segments"][0]["text"])

    def test_network_timeout_is_retried_not_fatal(self) -> None:
        """응답 대기 타임아웃은 즉시 전체 실패가 아니라 재시도 대상이다."""
        client = MagicMock()
        ok = {"metadata": {"finishReason": "STOP"},
              "segments": [{"speaker": "spk_1", "start_sec": 0.0, "end_sec": 1.0, "text": "ok"}]}
        client.transcribe.side_effect = [TimeoutError("read timed out"), ok]
        with patch("realminute.transcribe.time.sleep"):
            res = _transcribe_chunk_with_quota_retry(
                client, Path("chunk_00.m4a"), None, "gemini-2.5-flash", "diarized", 6)
        self.assertEqual(res, ok)
        self.assertEqual(client.transcribe.call_count, 2)

    def test_network_timeout_gives_up_after_backoff_list(self) -> None:
        client = MagicMock()
        client.transcribe.side_effect = TimeoutError("read timed out")
        with patch("realminute.transcribe.time.sleep"):
            with self.assertRaises(TimeoutError):
                _transcribe_chunk_with_quota_retry(
                    client, Path("chunk_00.m4a"), None, "gemini-2.5-flash", "diarized", 6)
        self.assertEqual(client.transcribe.call_count, 4)


class TestTailSilenceAndCheckpoint(unittest.TestCase):
    """꼬리 무음 생략·청크 중간 저장 시험."""

    # 소리 구간(−35dB): 0~10번 청크 377~478초, 11~16번 5~52초.
    MEASURED_ACTIVE = [468, 470, 467, 478, 473, 476, 458, 449, 429, 448, 377,
                       5, 26, 22, 9, 12, 52]

    def _chunks(self, n, path=Path("/x.m4a")):
        return [{"path": path, "offset_sec": i * 480.0} for i in range(n)]

    def test_measured_case_skips_only_after_meeting(self):
        # 소리를 청크 한가운데에 두어 머리 규칙과 분리해 총량 규칙만 본다
        silences = []
        for i, act in enumerate(self.MEASURED_ACTIVE):
            a = i * 480.0
            silences += [(a, a + 200.0), (a + 200.0 + act, a + 480.0)]
        found = find_trailing_silent_chunks(self._chunks(17), silences, 480.0, 7877.5)
        self.assertEqual([f["index"] for f in found], list(range(11, 17)))

    def test_closing_words_at_chunk_head_are_kept(self):
        # 11번 청크 머리 30초만 소리
        silences = [(5310.0, None)]
        found = find_trailing_silent_chunks(self._chunks(13), silences, 480.0, 13 * 480.0)
        self.assertEqual([f["index"] for f in found], [12])

    def test_mid_meeting_silence_is_not_touched(self):
        silences = [(480.0, 960.0)]  # 1번 청크 통째 무음, 끝은 소리
        self.assertEqual(find_trailing_silent_chunks(self._chunks(3), silences), [])

    def test_all_silent_gives_up(self):
        self.assertEqual(find_trailing_silent_chunks(self._chunks(3), [(0.0, None)]), [])

    def _ok(self, text):
        return {"metadata": {"finishReason": "STOP"},
                "segments": [{"speaker": "spk_1", "start_sec": 1.0, "end_sec": 5.0, "text": text}]}

    def test_chunked_skips_trailing_silence_and_records_speech_end(self):
        client = MagicMock()
        client.transcribe.side_effect = [self._ok("앞"), self._ok("뒤")]
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.webm"
            audio.write_bytes(b"fixture")
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=self._chunks(4, audio)), \
                 patch("realminute.transcribe.detect_silence_intervals",
                       return_value=[(960.0, None)]):
                res = transcribe_chunked(client, audio, known_duration_sec=1920.0)
        self.assertEqual(client.transcribe.call_count, 2)
        tail = res["metadata"]["trailing_silence"]
        self.assertEqual(tail["skipped_chunks"], [2, 3])
        self.assertEqual(tail["from_sec"], 960.0)
        self.assertEqual(tail["speech_end_sec"], 485.0)
        skipped = [c for c in res["metadata"]["chunks"] if c.get("skipped")]
        self.assertEqual([c["index"] for c in skipped], [2, 3])
        md = format_meeting_input_markdown(res, res["segments"], [], [], [])
        self.assertIn("꼬리 무음", md)

    def test_silence_detection_failure_keeps_all_chunks(self):
        client = MagicMock()
        client.transcribe.side_effect = [self._ok("a"), self._ok("b")]
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.webm"
            audio.write_bytes(b"fixture")
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=self._chunks(2, audio)), \
                 patch("realminute.transcribe.detect_silence_intervals", return_value=None):
                res = transcribe_chunked(client, audio)
        self.assertEqual(client.transcribe.call_count, 2)
        self.assertNotIn("trailing_silence", res["metadata"])

    def test_resume_reuses_finished_chunks_after_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.webm"
            audio.write_bytes(b"fixture")
            ckpt = Path(tmp) / CHECKPOINT_DIRNAME
            (ckpt / "stale-other-audio").mkdir(parents=True)
            first = MagicMock()
            first.transcribe.side_effect = [self._ok("영"), self._ok("일"), RuntimeError("HTTP 500")]
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=self._chunks(3, audio)), \
                 patch("realminute.transcribe.detect_silence_intervals", return_value=[]):
                with self.assertRaises(RuntimeError):
                    transcribe_chunked(first, audio, checkpoint_dir=ckpt)
                self.assertFalse((ckpt / "stale-other-audio").exists())
                second = MagicMock()
                second.transcribe.side_effect = [self._ok("이")]
                res = transcribe_chunked(second, audio, checkpoint_dir=ckpt)
            self.assertEqual(second.transcribe.call_count, 1)
            self.assertEqual([s["text"] for s in res["segments"]], ["영", "일", "이"])
            self.assertEqual(res["metadata"]["chunks_from_checkpoint"], 2)
            # 음성이 바뀌면 이전 저장분을 쓰지 않는다
            audio.write_bytes(b"changed")
            third = MagicMock()
            third.transcribe.side_effect = [self._ok("x"), self._ok("y"), self._ok("z")]
            with patch("realminute.transcribe.split_audio_chunks",
                       return_value=self._chunks(3, audio)), \
                 patch("realminute.transcribe.detect_silence_intervals", return_value=[]):
                transcribe_chunked(third, audio, checkpoint_dir=ckpt)
            self.assertEqual(third.transcribe.call_count, 3)

    def test_llm_checkpoints_are_scoped_to_spoken_languages(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "demo.webm"
            audio.write_bytes(b"synthetic audio")
            chunk = Path(tmp) / "chunk.m4a"
            ckpt = Path(tmp) / "checkpoints"
            ok = {"metadata": {"finishReason": "STOP"},
                  "segments": [{"speaker": "spk_1", "start_sec": 0.0, "end_sec": 1.0, "text": "demo"}]}
            with patch("realminute.transcribe.split_audio_chunks", return_value=[
                    {"path": chunk, "offset_sec": 0.0}]), \
                    patch("realminute.transcribe._transcribe_llm_chunk", return_value=ok) as call:
                client = MagicMock()
                transcribe_chunked(client, audio, engine="llm", languages=["ko", "mn"], checkpoint_dir=ckpt)
                self.assertEqual(call.call_count, 1)
                transcribe_chunked(client, audio, engine="llm", languages=["mn", "ko"], checkpoint_dir=ckpt)
                self.assertEqual(call.call_count, 1)
                transcribe_chunked(client, audio, engine="llm", languages=["ko", "uz"], checkpoint_dir=ckpt)
                self.assertEqual(call.call_count, 2)
                self.assertEqual(call.call_args.args[2], ["ko", "uz"])

    def test_pipeline_clears_checkpoints_after_bundle_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "long.webm"
            audio.write_bytes(b"fixture")
            ckpt = Path(tmp) / CHECKPOINT_DIRNAME
            seen = {}

            def fake_chunked(*args, **kwargs):
                seen["ckpt"] = kwargs.get("checkpoint_dir")
                Path(kwargs["checkpoint_dir"]).mkdir(parents=True, exist_ok=True)
                return {"metadata": {"chunked": True, "chunks": []}, "segments": [],
                        "full_transcript": ""}

            with patch("realminute.transcribe.get_audio_duration_sec",
                       return_value=CHUNK_THRESHOLD_SEC + 1.0), \
                 patch("realminute.transcribe.transcribe_chunked", side_effect=fake_chunked), \
                 patch("realminute.transcribe.extract_custom_vocabulary", return_value=[]):
                run_transcription_pipeline(audio_path=audio, output_json=Path(tmp) / "b.json")
            self.assertEqual(Path(seen["ckpt"]), ckpt)
            self.assertFalse(ckpt.exists())
            self.assertTrue((Path(tmp) / "b.json").exists())

    def test_detect_silence_intervals_real_ffmpeg(self):
        import shutil
        import subprocess
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg 없음")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "tone_then_silence.webm"
            proc = subprocess.run(
                ["ffmpeg", "-y", "-v", "error",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                 "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=5",
                 "-filter_complex", "[0][1]concat=n=2:v=0:a=1", "-c:a", "libopus", str(src)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
            if proc.returncode != 0:
                self.skipTest("테스트음 생성 불가")
            intervals = detect_silence_intervals(src)
        self.assertTrue(intervals)
        self.assertAlmostEqual(intervals[-1][0], 3.0, delta=0.5)


class TestTranscriptDownloadFormat(unittest.TestCase):
    def test_text_lines_carry_timestamp_and_speaker(self):
        segments = [
            {"speaker": "spk_1", "start_sec": 135.0, "end_sec": 140.0, "text": "hello"},
            {"speaker": "spk_2", "start": "00:02:20", "end": "00:02:25",
             "start_sec": 140.0, "end_sec": 145.5, "text": "world"},
            {"speaker": "spk_1", "start_sec": 150.0, "end_sec": 151.0, "text": "   "},
        ]
        self.assertEqual(
            format_transcript_text(segments),
            "[00:02:15] spk_1: hello\n[00:02:20] spk_2: world\n",
        )

    def test_srt_cues_use_comma_milliseconds(self):
        segments = [
            {"speaker": "spk_1", "start_sec": 135.0, "end_sec": 140.5, "text": "hello"},
            {"speaker": "spk_2", "start_sec": 140.5, "end_sec": 140.5, "text": "world"},
        ]
        self.assertEqual(
            format_transcript_srt(segments),
            "1\n00:02:15,000 --> 00:02:20,500\nspk_1: hello\n"
            "\n"
            "2\n00:02:20,500 --> 00:02:21,500\nspk_2: world\n",
        )

    def test_empty_segments_format_to_empty(self):
        self.assertEqual(format_transcript_text([]), "")
        self.assertEqual(format_transcript_srt([{"speaker": "spk_1", "text": ""}]), "")


class TestAudioQualityCleanup(unittest.TestCase):
    """#219 작은 소리·잡음·중간 긴 무음 감지와 정리본 재전사 (합성 오디오, API 없음)."""

    @staticmethod
    def _make(root: Path, name: str, *args: str) -> Path:
        import subprocess
        out = root / name
        proc = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", *args, str(out)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120,
        )
        if proc.returncode != 0 or not out.exists():
            raise unittest.SkipTest(f"테스트 음원 생성 불가: {name}")
        return out

    def _fixtures(self, folder: Path) -> dict:
        import shutil
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg/ffprobe 없음")
        return {
            # 보통 크기 연속음: 아무것도 걸리지 않아야 한다.
            "normal": self._make(folder, "normal.webm",
                                 "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                                 "-c:a", "libopus"),
            # 작은 소리 연속음.
            "quiet": self._make(folder, "quiet.webm",
                                "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
                                "-af", "volume=0.05", "-c:a", "libopus"),
            # 중간 4초가 디지털 무음인 12초.
            "gapclean": self._make(folder, "gapclean.webm",
                                   "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                                   "-af", "volume=enable='between(t,4,8)':volume=0",
                                   "-c:a", "libopus"),
            # 중간 4초에 낮은 잡음이 남은 12초.
            "gapnoisy": self._make(folder, "gapnoisy.webm",
                                   "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                                   "-af", "volume=enable='between(t,4,8)':volume=0.08",
                                   "-c:a", "libopus"),
            # 중간 16초가 무음인 22초.
            "longgap": self._make(folder, "longgap.webm",
                                  "-f", "lavfi", "-i", "sine=frequency=440:duration=22",
                                  "-af", "volume=enable='between(t,3,19)':volume=0",
                                  "-c:a", "libopus"),
        }

    def test_quiet_detection(self) -> None:
        from realminute.transcribe import detect_audio_quality
        with tempfile.TemporaryDirectory() as tmp:
            clips = self._fixtures(Path(tmp))
            quiet = detect_audio_quality(clips["quiet"])
            self.assertTrue(quiet["quiet"])
            # 고르게 작은 소리는 잡음이 아니다.
            self.assertFalse(quiet["noisy"])
            self.assertFalse(detect_audio_quality(clips["normal"])["quiet"])

    def test_noisy_detection(self) -> None:
        from realminute.transcribe import detect_audio_quality
        with tempfile.TemporaryDirectory() as tmp:
            clips = self._fixtures(Path(tmp))
            self.assertTrue(detect_audio_quality(clips["gapnoisy"])["noisy"])
            self.assertFalse(detect_audio_quality(clips["gapclean"])["noisy"])

    def test_noisy_detection_without_silence_intervals(self) -> None:
        from realminute.transcribe import detect_audio_quality
        levels = [-20.0] * 8 + [-30.0] * 8 + [-20.0] * 8
        stderr = "\n".join(f"lavfi.astats.Overall.RMS_level={level}" for level in levels)
        proc = MagicMock(returncode=0, stderr=stderr)
        with patch("realminute.transcribe.measure_integrated_lufs", return_value=-22.0), \
             patch("realminute.transcribe.subprocess.run", return_value=proc):
            quality = detect_audio_quality("synthetic.wav", duration_sec=12.0, silences=[])
        self.assertFalse(quality["quiet"])
        self.assertTrue(quality["noisy"])
        self.assertEqual(quality["noise_db"], -30.0)
        self.assertEqual(quality["long_silences"], [])

    def test_background_noise_requires_sustained_speech_contrast(self) -> None:
        from realminute.transcribe import measure_background_noise_db
        cases = {
            "normal": [-21.0] * 24,
            "quiet": [-48.0] * 24,
            "silent": [float("-inf")] * 24,
            "brief_pause": [-20.0] * 8 + [-30.0] * 3 + [-20.0] * 8,
        }
        for name, levels in cases.items():
            with self.subTest(name=name):
                stderr = "\n".join(
                    f"lavfi.astats.Overall.RMS_level={level}" for level in levels)
                with patch("realminute.transcribe.subprocess.run",
                           return_value=MagicMock(returncode=0, stderr=stderr)):
                    self.assertIsNone(measure_background_noise_db("synthetic.wav"))

    def test_sparse_speech_noise_is_not_discarded_by_pause_share(self) -> None:
        from realminute.transcribe import detect_audio_quality
        cases = {
            "middle": [-20.0] * 4 + [-30.0] * 48 + [-20.0] * 4,
            "leading": [-30.0] * 48 + [-20.0] * 8,
            "trailing": [-20.0] * 8 + [-30.0] * 48,
        }
        for name, levels in cases.items():
            stderr = "\n".join(f"lavfi.astats.Overall.RMS_level={level}" for level in levels)
            for lufs in (-22.0, None):
                with self.subTest(pause=name, lufs=lufs), \
                     patch("realminute.transcribe.measure_integrated_lufs", return_value=lufs), \
                     patch("realminute.transcribe.subprocess.run",
                           return_value=MagicMock(returncode=0, stderr=stderr)):
                    quality = detect_audio_quality(
                        "synthetic.wav", duration_sec=28.0, silences=[])
                self.assertFalse(quality["quiet"])
                self.assertTrue(quality["noisy"])
                self.assertEqual(quality["noise_db"], -30.0)
                self.assertEqual(quality["long_silences"], [])

    def test_mostly_quiet_uses_integrated_loudness(self) -> None:
        from realminute.transcribe import (
            build_audio_quality_issues, build_cleanup_filter, detect_audio_quality,
        )
        # The former occupancy-only "mostly_quiet" case still classifies as
        # quiet, using measured LUFS rather than throwing away a valid floor.
        levels = [-20.0] * 2 + [-40.0] * 20
        stderr = "\n".join(f"lavfi.astats.Overall.RMS_level={level}" for level in levels)
        for lufs in (-31.0, -30.0):
            with self.subTest(lufs=lufs), \
                 patch("realminute.transcribe.measure_integrated_lufs", return_value=lufs), \
                 patch("realminute.transcribe.subprocess.run",
                       return_value=MagicMock(returncode=0, stderr=stderr)):
                quality = detect_audio_quality(
                    "synthetic.wav", duration_sec=11.0, silences=[])
            self.assertTrue(quality["quiet"])
            self.assertFalse(quality["noisy"])
            self.assertEqual(quality["noise_db"], -40.0)
            self.assertEqual(build_cleanup_filter(quality), "loudnorm=I=-16:TP=-1.5:LRA=11")
            self.assertEqual([issue["kind"] for issue in build_audio_quality_issues(quality)],
                             ["quiet_audio"])

    def test_dominant_gap_noise_survives_optional_window_failure(self) -> None:
        from realminute.transcribe import detect_audio_quality
        for lufs, quiet in ((-22.0, False), (-31.0, True)):
            with self.subTest(lufs=lufs), \
                 patch("realminute.transcribe.measure_integrated_lufs", return_value=lufs), \
                 patch("realminute.transcribe.measure_background_noise_db", return_value=None), \
                 patch("realminute.transcribe.measure_gap_noise_db", return_value=-40.0):
                quality = detect_audio_quality(
                    "synthetic.wav", duration_sec=28.0, silences=[(2.0, 26.0)])
            self.assertEqual(quality["quiet"], quiet)
            self.assertEqual(quality["noisy"], not quiet)
            self.assertEqual(quality["noise_db"], -40.0)
            self.assertEqual(quality["long_silences"], [(2.0, 26.0)])

    def test_background_noise_discards_speech_transition_windows(self) -> None:
        from realminute.transcribe import measure_background_noise_db
        levels = [-21.0] * 8 + [-40.0] + [-91.0] * 6 + [-40.0] + [-21.0] * 8
        stderr = "\n".join(f"lavfi.astats.Overall.RMS_level={level}" for level in levels)
        with patch("realminute.transcribe.subprocess.run",
                   return_value=MagicMock(returncode=0, stderr=stderr)):
            self.assertEqual(measure_background_noise_db("synthetic.wav"), -91.0)

    def test_background_noise_measurement_failure_is_optional(self) -> None:
        from realminute.transcribe import detect_audio_quality
        for proc in (MagicMock(returncode=1, stderr=""),
                     MagicMock(returncode=0, stderr="no audio statistics")):
            with self.subTest(returncode=proc.returncode), \
                 patch("realminute.transcribe.measure_integrated_lufs", return_value=-22.0), \
                 patch("realminute.transcribe.measure_gap_noise_db", return_value=-91.0), \
                 patch("realminute.transcribe.subprocess.run", return_value=proc):
                quality = detect_audio_quality(
                    "synthetic.wav", duration_sec=24.0, silences=[(4.0, 20.0)])
            self.assertFalse(quality["noisy"])
            self.assertEqual(quality["long_silences"], [(4.0, 20.0)])

    def test_pipeline_cleans_background_above_silence_threshold_once(self) -> None:
        import shutil
        from realminute import transcribe as tr
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg/ffprobe unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Seeded, band-limited speech-like noise surrounds a four-second
            # pause with a continuous background at approximately -30 dB RMS.
            src = self._make(
                root, "loud-background.wav",
                "-f", "lavfi", "-i",
                "anoisesrc=color=white:amplitude=0.5:sample_rate=48000:duration=12:seed=219",
                "-f", "lavfi", "-i",
                "anoisesrc=color=white:amplitude=0.055:sample_rate=48000:duration=12:seed=220",
                "-filter_complex",
                "[0:a]highpass=f=200,lowpass=f=3000,"
                "volume=enable='between(t,4,8)':volume=0[speech];"
                "[speech][1:a]amix=inputs=2:normalize=0",
                "-c:a", "pcm_s16le")
            original_bytes = src.read_bytes()
            self.assertEqual(tr.detect_silence_intervals(src), [])
            quality = tr.detect_audio_quality(src)
            self.assertGreater(quality["lufs"], tr.QUIET_LUFS_DB)
            self.assertGreater(quality["noise_db"], tr.TAIL_SILENCE_NOISE_DB)
            self.assertFalse(quality["quiet"])
            self.assertTrue(quality["noisy"])
            calls = []

            def fake_transcribe(audio_path, **kwargs):
                calls.append(Path(audio_path))
                text = "Synthetic transcription " * 30 if "cleaned" in str(audio_path) else "Thin"
                return {"metadata": {"finishReason": "STOP"},
                        "segments": self._segs(text), "full_transcript": text}

            out_json = root / "bundle.json"
            with patch.object(tr.GeminiTranscribeClient, "transcribe",
                              side_effect=fake_transcribe), \
                 patch("realminute.transcribe.extract_custom_vocabulary", return_value=[]), \
                 patch("realminute.transcribe.fetch_meeting_context", return_value=[]), \
                 patch("realminute.transcribe.fetch_entity_context", return_value=[]):
                run_transcription_pipeline(audio_path=src, output_json=out_json)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], src)
            self.assertNotEqual(calls[1], src)
            self.assertTrue(calls[1].is_file())
            self.assertEqual(src.read_bytes(), original_bytes)
            meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]
            self.assertEqual([issue["kind"] for issue in meta["recording_issues"]],
                             ["noisy_audio"])
            self.assertEqual(meta["recording_issues"][0]["outcome"], "fixed")
            self.assertIn("잡음 큼", meta["recording_issues"][0]["label"])
            self.assertTrue(meta["audio_cleanup"]["used_cleaned"])
            self.assertIn("afftdn", meta["audio_cleanup"]["filter"])

    def test_pipeline_cleans_sparse_speech_background_once_and_persists_issue(self) -> None:
        import shutil
        from realminute import transcribe as tr
        from realminute.recording import (
            RecordingSession, SessionManager, apply_transcript_audio_issues, session_meeting_meta,
        )
        if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
            self.skipTest("ffmpeg/ffprobe unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # A seeded 24-second noisy pause occupies 86% of the recording;
            # two seconds of louder speech-like noise remain at either end.
            src = self._make(
                root, "sparse-speech.wav",
                "-f", "lavfi", "-i",
                "anoisesrc=color=white:amplitude=0.5:sample_rate=48000:duration=28:seed=219",
                "-f", "lavfi", "-i",
                "anoisesrc=color=white:amplitude=0.055:sample_rate=48000:duration=28:seed=220",
                "-filter_complex",
                "[0:a]highpass=f=200,lowpass=f=3000,"
                "volume=enable='between(t,2,26)':volume=0[speech];"
                "[speech][1:a]amix=inputs=2:normalize=0",
                "-c:a", "pcm_s16le")
            original_bytes = src.read_bytes()
            self.assertEqual(tr.detect_silence_intervals(src), [])
            quality = tr.detect_audio_quality(src)
            self.assertGreater(quality["lufs"], tr.QUIET_LUFS_DB)
            self.assertGreater(quality["noise_db"], tr.TAIL_SILENCE_NOISE_DB)
            self.assertFalse(quality["quiet"])
            self.assertTrue(quality["noisy"])
            calls = []

            def fake_transcribe(audio_path, **kwargs):
                calls.append(Path(audio_path))
                text = "Synthetic transcription " * 30 if "cleaned" in str(audio_path) else "Thin"
                return {"metadata": {"finishReason": "STOP"},
                        "segments": self._segs(text), "full_transcript": text}

            out_json = root / "bundle.json"
            out_md = root / "bundle.md"
            with patch.object(tr.GeminiTranscribeClient, "transcribe",
                              side_effect=fake_transcribe), \
                 patch.object(tr, "extract_custom_vocabulary", return_value=[]), \
                 patch.object(tr, "fetch_meeting_context", return_value=[]), \
                 patch.object(tr, "fetch_entity_context", return_value=[]):
                run_transcription_pipeline(audio_path=src, output_json=out_json, output_md=out_md)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0], src)
            self.assertNotEqual(calls[1], src)
            self.assertTrue(calls[1].is_file())
            self.assertEqual(src.read_bytes(), original_bytes)
            meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]
            self.assertEqual([issue["kind"] for issue in meta["recording_issues"]],
                             ["noisy_audio"])
            self.assertEqual(meta["recording_issues"][0]["outcome"], "fixed")
            self.assertIn("잡음 큼", meta["recording_issues"][0]["label"])
            self.assertIn(meta["recording_issues"][0]["label"], out_md.read_text(encoding="utf-8"))
            self.assertTrue(meta["audio_cleanup"]["used_cleaned"])
            self.assertEqual(Path(meta["audio_cleanup"]["cleaned_file"]), calls[1])
            self.assertIn("afftdn", meta["audio_cleanup"]["filter"])
            # Feed the generated bundle metadata unchanged through the real
            # session importer and reload, including an idempotent retry.
            session = RecordingSession(
                session_id="sess-sparse-noise", session_dir=root / "sess-sparse-noise",
                title="Synthetic quality meeting", project="")
            added = apply_transcript_audio_issues(session, meta)
            self.assertEqual(len(added), 1)
            self.assertEqual(added[0]["kind"], "noisy_audio")
            self.assertEqual(added[0]["outcome"], "fixed")
            self.assertEqual(apply_transcript_audio_issues(session, meta), [])
            reloaded = SessionManager(root)._load_session_dir(session.session_dir, readonly=True)
            self.assertEqual(reloaded.recording_issues, added)
            self.assertEqual(reloaded.to_dict()["recording_issues"], added)
            self.assertEqual(session_meeting_meta(reloaded)["recording_issues"], added)

    def test_long_silence_reports_middle_range_only(self) -> None:
        from realminute.transcribe import detect_audio_quality
        with tempfile.TemporaryDirectory() as tmp:
            clips = self._fixtures(Path(tmp))
            found = detect_audio_quality(clips["longgap"])["long_silences"]
            self.assertEqual(len(found), 1)
            self.assertAlmostEqual(found[0][0], 3.0, delta=1.0)
            self.assertAlmostEqual(found[0][1], 19.0, delta=1.0)
            # 4초 끊김은 긴 침묵이 아니다.
            self.assertEqual(detect_audio_quality(clips["gapclean"])["long_silences"], [])

    def test_normal_clip_triggers_nothing(self) -> None:
        from realminute.transcribe import detect_audio_quality
        with tempfile.TemporaryDirectory() as tmp:
            clips = self._fixtures(Path(tmp))
            quality = detect_audio_quality(clips["normal"])
            self.assertFalse(quality["quiet"])
            self.assertFalse(quality["noisy"])
            self.assertEqual(quality["long_silences"], [])

    @staticmethod
    def _segs(text: str):
        return [{"speaker": "spk_1", "start": "00:00:00", "end": "00:00:01",
                 "start_sec": 0.0, "end_sec": 1.0, "text": text}]

    def test_cleanup_retranscribes_once_and_records_fixed_issue(self) -> None:
        from realminute.transcribe import detect_audio_quality, transcribe_with_audio_cleanup
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clips = self._fixtures(root)
            quality = detect_audio_quality(clips["quiet"])
            self.assertTrue(quality["quiet"])
            calls: list = []

            def fake_once(path: Path):
                calls.append(str(path))
                if "cleaned" in str(path):
                    return {"segments": self._segs("풍성한 전사 결과 " * 20)}
                return {"segments": self._segs("엷음")}

            out = transcribe_with_audio_cleanup(
                clips["quiet"], fake_once, cleaned_dir=root / "work", quality=quality)
            # 원본 1회 + 정리본 1회, 정리본만 쓴다.
            self.assertEqual(len(calls), 2)
            self.assertTrue(out["used_cleaned"])
            cleaned = Path(out["cleaned_path"])
            self.assertTrue(cleaned.is_file())
            self.assertNotEqual(cleaned.resolve(), clips["quiet"].resolve())
            kinds = {issue["kind"]: issue for issue in out["issues"]}
            self.assertIn("quiet_audio", kinds)
            self.assertEqual(kinds["quiet_audio"]["outcome"], "fixed")
            self.assertIn("소리 작음", kinds["quiet_audio"]["label"])

    def test_cleanup_keeps_original_when_not_better(self) -> None:
        from realminute.transcribe import transcribe_with_audio_cleanup
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src.webm"
            src.write_bytes(b"fixture")
            quality = {"lufs": -45.0, "quiet": True, "noise_db": None,
                       "noisy": False, "long_silences": [], "duration": 6.0}
            calls: list = []

            def fake_once(path: Path):
                calls.append(str(path))
                return {"segments": self._segs("같은 분량 전사 결과")}

            def fake_copy(src_path, dest_path, quality=None):
                dest = Path(dest_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"cleaned")
                return dest

            with patch("realminute.transcribe.make_cleaned_audio_copy",
                       side_effect=fake_copy):
                out = transcribe_with_audio_cleanup(
                    src, fake_once, cleaned_dir=root / "work", quality=quality)
            # 정리는 한 번만 시도하고, 나아지지 않으면 원본을 쓴다.
            self.assertEqual(len(calls), 2)
            self.assertFalse(out["used_cleaned"])
            kinds = {issue["kind"]: issue for issue in out["issues"]}
            self.assertEqual(kinds["quiet_audio"]["outcome"], "partial")

    def test_cleanup_failure_keeps_original_result(self) -> None:
        from realminute.transcribe import transcribe_with_audio_cleanup
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src.webm"
            src.write_bytes(b"fixture")
            quality = {"lufs": -45.0, "quiet": True, "noise_db": None,
                       "noisy": False, "long_silences": [], "duration": 6.0}
            original = {"segments": self._segs("원본 전사 결과")}

            def fake_once(path: Path):
                if "cleaned" in str(path):
                    raise RuntimeError("정리본 전사 실패")
                return original

            def fake_copy(src_path, dest_path, quality=None):
                dest = Path(dest_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"cleaned")
                return dest

            with patch("realminute.transcribe.make_cleaned_audio_copy",
                       side_effect=fake_copy):
                out = transcribe_with_audio_cleanup(
                    src, fake_once, cleaned_dir=root / "work", quality=quality)
            # 정리본이 실패해도 원본 결과를 버리지 않는다.
            self.assertEqual(out["result"], original)
            self.assertFalse(out["used_cleaned"])
            kinds = {issue["kind"]: issue for issue in out["issues"]}
            self.assertEqual(kinds["quiet_audio"]["outcome"], "partial")

    def test_pipeline_preserves_original_checkpoints_with_cleanup(self) -> None:
        from realminute import transcribe as tr
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "audio.webm"
            src.write_bytes(b"fixture")
            out_json = root / "out" / "bundle.json"
            quality = {"lufs": -45.0, "quiet": True, "noise_db": None,
                       "noisy": False, "long_silences": [], "duration": 4000.0}
            seen: dict = {}

            def fake_chunked(client, audio_path, **kwargs):
                seen[str(audio_path)] = kwargs.get("checkpoint_dir")
                text = "원본 전사 결과 " * 5
                return {"metadata": {"finishReason": "STOP"},
                        "segments": self._segs(text),
                        "full_transcript": text}

            def fake_copy(src_path, dest_path, quality=None):
                dest = Path(dest_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"cleaned")
                return dest

            with patch.object(tr, "transcribe_chunked", side_effect=fake_chunked), \
                patch.object(tr, "detect_audio_quality", return_value=quality), \
                patch.object(tr, "make_cleaned_audio_copy", side_effect=fake_copy), \
                patch("realminute.transcribe.extract_custom_vocabulary", return_value=[]):
                run_transcription_pipeline(
                    audio_path=src, output_json=out_json, engine="llm")
            original_keys = [k for k in seen if "cleaned" not in k]
            cleaned_keys = [k for k in seen if "cleaned" in k]
            self.assertEqual(len(original_keys), 1)
            self.assertEqual(len(cleaned_keys), 1)
            # 원본 패스는 이어받기를 쓰고 정리본만 끈다.
            self.assertIsNotNone(seen[original_keys[0]])
            self.assertIsNone(seen[cleaned_keys[0]])

    def test_pipeline_cleans_quiet_clip_without_api(self) -> None:
        from realminute import transcribe as tr
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clips = self._fixtures(root)
            out_json = root / "bundle.json"
            calls: list = []

            def fake_transcribe(audio_path, **kwargs):
                calls.append(str(audio_path))
                if "cleaned" in str(audio_path):
                    text = "풍성한 전사 결과 " * 30
                else:
                    text = "엷음"
                return {"metadata": {"finishReason": "STOP"},
                        "segments": self._segs(text),
                        "full_transcript": text}

            with patch.object(tr.GeminiTranscribeClient, "transcribe",
                              side_effect=fake_transcribe), \
                 patch("realminute.transcribe.extract_custom_vocabulary", return_value=[]), \
                 patch("realminute.transcribe.fetch_meeting_context", return_value=[]), \
                 patch("realminute.transcribe.fetch_entity_context", return_value=[]):
                res = run_transcription_pipeline(
                    audio_path=clips["quiet"], output_json=out_json)
            # 원본 1회 + 정리본 1회만 전사한다.
            self.assertEqual(len(calls), 2)
            meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]
            kinds = {issue["kind"]: issue for issue in meta.get("recording_issues", [])}
            self.assertIn("quiet_audio", kinds)
            self.assertEqual(kinds["quiet_audio"]["outcome"], "fixed")
            self.assertTrue(meta["audio_cleanup"]["used_cleaned"])

    def test_pipeline_leaves_normal_clip_alone(self) -> None:
        from realminute import transcribe as tr
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clips = self._fixtures(root)
            out_json = root / "bundle.json"
            calls: list = []

            def fake_transcribe(audio_path, **kwargs):
                calls.append(str(audio_path))
                text = "보통 전사 결과 " * 30
                return {"metadata": {"finishReason": "STOP"},
                        "segments": self._segs(text),
                        "full_transcript": text}

            with patch.object(tr.GeminiTranscribeClient, "transcribe",
                              side_effect=fake_transcribe), \
                 patch("realminute.transcribe.extract_custom_vocabulary", return_value=[]), \
                 patch("realminute.transcribe.fetch_meeting_context", return_value=[]), \
                 patch("realminute.transcribe.fetch_entity_context", return_value=[]):
                run_transcription_pipeline(
                    audio_path=clips["normal"], output_json=out_json)
            self.assertEqual(len(calls), 1)
            meta = json.loads(out_json.read_text(encoding="utf-8"))["metadata"]
            self.assertEqual(meta.get("recording_issues", []), [])


if __name__ == "__main__":
    unittest.main()


def test_service_5xx_uses_bounded_retry_for_short_and_chunk_callers():
    from unittest.mock import Mock, patch
    from realminute.transcribe import _transcribe_chunk_with_quota_retry
    client = Mock()
    client.transcribe.side_effect = [RuntimeError("API 호출 실패 (503, demo): temporary"), {"segments": []}]
    with patch("realminute.transcribe.time.sleep") as sleep:
        assert _transcribe_chunk_with_quota_retry(client, Path("synthetic.webm"), [], "demo", "diarized", 1) == {"segments": []}
    assert client.transcribe.call_count == 2 and sleep.call_count == 1


class TestRefineSuspectChunk(unittest.TestCase):
    @staticmethod
    def _segs(chars: int, start: float = 0.0, end: float = 5.0):
        return [{"speaker": "화자1", "start_sec": start, "end_sec": end, "text": "가" * chars}]

    @staticmethod
    def _make_audio(tmp: str) -> Path:
        import subprocess
        out = Path(tmp) / "chunk.m4a"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=240",
                        "-c:a", "aac", str(out)], check=True)
        return out

    def test_reason_flags_sparse_and_lumped_but_not_normal_or_quiet(self) -> None:
        from realminute.transcribe import suspect_chunk_reason
        self.assertEqual(suspect_chunk_reason(self._segs(970), 480.0, 480.0), "sparse")
        self.assertIsNone(suspect_chunk_reason(self._segs(5200), 480.0, 480.0))
        self.assertEqual(suspect_chunk_reason(self._segs(5375, 480.0, 960.0), 480.0, 480.0), "lumped")
        self.assertIsNone(suspect_chunk_reason(self._segs(10), 30.0, 480.0))

    def test_sparse_chunk_is_replaced_by_fuller_pieces_with_offsets(self) -> None:
        from realminute.transcribe import refine_suspect_chunk
        with tempfile.TemporaryDirectory() as tmp:
            audio = self._make_audio(tmp)
            calls = []

            def piece(path: Path):
                calls.append(path.name)
                return {"segments": [{"speaker": "화자1", "start_sec": 1.0, "end_sec": 2.0, "text": "나" * 1300}]}

            segs, rec = refine_suspect_chunk(audio, self._segs(500), 240.0, piece, piece_sec=120.0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(rec["outcome"], "used_refined")
        self.assertEqual([round(s["start_sec"]) for s in segs], [1, 121])

    def test_refined_not_better_keeps_original(self) -> None:
        from realminute.transcribe import refine_suspect_chunk
        with tempfile.TemporaryDirectory() as tmp:
            audio = self._make_audio(tmp)
            orig = self._segs(500)
            segs, rec = refine_suspect_chunk(
                audio, orig, 240.0,
                lambda p: {"segments": self._segs(300)}, piece_sec=120.0)
        self.assertIs(segs, orig)
        self.assertEqual(rec["outcome"], "kept_original")

    def test_piece_failure_keeps_original(self) -> None:
        from realminute.transcribe import refine_suspect_chunk
        with tempfile.TemporaryDirectory() as tmp:
            audio = self._make_audio(tmp)
            orig = self._segs(500)

            def boom(path: Path):
                raise RuntimeError("서비스 오류")
            segs, rec = refine_suspect_chunk(audio, orig, 240.0, boom, piece_sec=120.0)
        self.assertIs(segs, orig)
        self.assertEqual(rec["outcome"], "kept_original")

    def test_normal_chunk_is_not_touched(self) -> None:
        from realminute.transcribe import refine_suspect_chunk
        orig = self._segs(4000)
        segs, rec = refine_suspect_chunk(Path("x.m4a"), orig, 240.0, lambda p: self.fail("호출 금지"))
        self.assertIs(segs, orig)
        self.assertIsNone(rec)
