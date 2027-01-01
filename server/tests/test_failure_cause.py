from __future__ import annotations

import unittest

from realminute.failure_cause import DETAIL_MAX, classify_failure, failure_fields, stored_error_for_reply


class ClassifyFailureTest(unittest.TestCase):
    def test_cause_table(self):
        cases = {
            "작성 실행 시간 초과 (600s)": "timeout",
            "검토 실행 시간 초과 (300s)": "timeout",
            "실행기 없음: [Errno 2] No such file": "executor_missing",
            "codex 실행파일 없음": "executor_missing",
            "상주 실행기 사용 불가: refused": "executor_missing",
            "출력 길이 초과 (90000자 > 80000자)": "output_truncated",
            "최종 종료(step_finish) 이벤트 없음 — 출력 잘림 가능": "output_truncated",
            "사용자 취소": "cancelled",
            "서버 재시작 전 실행 중이던 작업": "restart",
            "ffmpeg decode error at 00:01": "audio_decode",
            "녹음 파일에 소리가 없습니다": "silent",
            "작성 실행 실패 (returncode=1): boom": "unknown",
            "": "unknown",
        }
        for err, code in cases.items():
            with self.subTest(err=err):
                self.assertEqual(classify_failure(err)["code"], code)

    def test_user_text_and_hints(self):
        c = classify_failure("작성 실행 시간 초과 (600s)")
        self.assertEqual((c["cause"], c["hint"]),
                         ("작성이 시간 안에 끝나지 않았습니다.", "다시 작성을 누르세요."))
        c = classify_failure("실행기 없음: x")
        self.assertEqual((c["cause"], c["hint"]),
                         ("작성 도구를 찾지 못했습니다.", "운영자에게 알려 주세요."))
        self.assertIn("자세히", classify_failure("weird")["hint"])

    def test_transcribe_failure_kinds(self):
        self.assertEqual(classify_failure("전사 실패: x", "silent")["code"], "silent")
        self.assertEqual(classify_failure("전사 실패: x", "loop")["code"], "transcribe")

    def test_detail_is_sanitized_and_truncated(self):
        err = ("작성 실행 실패 (returncode=1): Traceback in /home/demo/app/run.py "
               "C:\\Users\\demo\\x.log token=abcdef123456 sk-ABCDEFGH12345678 " + "x " * 500)
        c = classify_failure(err)
        for leaked in ("/home/demo", "C:\\Users", "abcdef123456", "sk-ABCDEFGH"):
            self.assertNotIn(leaked, c["detail"])
            self.assertNotIn(leaked, c["cause"] + c["hint"])
        self.assertLessEqual(len(c["detail"]), DETAIL_MAX)

    def test_detail_masks_spaces_usernames_relative_unc_and_speech(self):
        from realminute.failure_cause import sanitize_detail

        raw = "\n".join([
            r"open C:\Users\Jane Doe\My Meetings\rec 1.webm failed",
            "open /Users/Jane Doe/My Meetings/rec 1.webm failed",
            r"model ..\bin\ggml-base.bin missing",
            r"share \\server\my share\dir\file.wav denied",
            "[00:00:00.000 --> 00:00:02.000] 비밀 회의 발언입니다",
        ])
        cleaned = " | ".join(sanitize_detail(line) for line in raw.splitlines())
        for leaked in ("Jane Doe", "My Meetings", "ggml-base.bin", r"\\server", "비밀 회의 발언"):
            self.assertNotIn(leaked, cleaned)
        self.assertIn("[path]", cleaned)
        self.assertIn("[speech redacted]", cleaned)
        self.assertIn("failed", cleaned)
        self.assertIn("denied", cleaned)

    def test_fields_are_prefixed(self):
        self.assertEqual(set(failure_fields("x")),
                         {"fail_code", "fail_cause", "fail_hint", "fail_detail"})


if __name__ == "__main__":
    unittest.main()


def test_quota_needs_a_rate_limit_signal_not_any_429():
    assert classify_failure("작성 실행 실패 (returncode=1): HTTP 429 Too Many Requests")["code"] == "quota"
    assert classify_failure("작성 실행 실패 (returncode=1): error at line 429")["code"] == "unknown"


def test_rejected_transcription_requires_operator_without_exposing_service_detail():
    error = "전사 실패: 음성 인식 서비스가 요청을 거부했습니다(HTTP 400)"
    fields = failure_fields(error, "rejected")
    assert fields["fail_code"] == "transcribe"
    assert fields["fail_transcription_rejected"] is True
    for kind in (None, "loop", "broken", "split", "transient", "quota"):
        assert "fail_transcription_rejected" not in failure_fields(error, kind)
    assert "fail_transcription_rejected" not in failure_fields("HTTP 400", "rejected")
    assert "운영자" in fields["fail_hint"]
    assert "다시" not in fields["fail_hint"]
    assert "거부" in fields["fail_cause"]
    assert "HTTP" not in str(fields)
    assert classify_failure("HTTP 400")["code"] == "unknown"
    assert "다시 작성" in classify_failure("전사 실패: 일시 오류(HTTP 503)", "transient")["hint"]
    assert classify_failure("전사 실패: 사용 한도", "quota")["code"] == "quota"


def test_rejected_transcription_with_a_foreign_path_keeps_the_generic_cause():
    error = "전사 실패: /etc/demo 음성 인식 서비스가 요청을 거부했습니다(HTTP 401)"
    record = {"error": error}
    fields = failure_fields(error, "rejected")
    assert fields["fail_code"] == "transcribe"
    assert fields["fail_cause"] == "음성을 글로 옮기지 못했습니다."
    assert "fail_transcription_rejected" not in fields
    assert stored_error_for_reply(record, "rejected") == "전사 실패: 음성을 글로 옮기지 못했습니다"
