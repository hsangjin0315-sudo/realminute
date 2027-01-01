"""apply_info_header: the minutes header is generated from the meeting info (synthetic text only)."""
from __future__ import annotations

import unittest

from realminute.minutes_header import apply_info_header, minutes_issuer

MINUTES = (
    "# 테스트 회의 A\n-테스트 사업\n\n2026-09-13. 테스트 작성;\n\n"
    "## 회의 개요\n- 목적: A 협의 — 쟁점 확인\n- 일시: 2026-09-12 10:00~10:30\n- 장소: 화상회의\n"
    "- 참석자:\n  - 테스트 기관: 홍길동 본부장\n\n"
    "## 주요 결정사항 및 합의사항\n- A 결정을 합의함\n\n"
    "## [붙임] 상세회의록\n### 안건 1: A\n- 세부 내용\n"
)


def test_minutes_issuer_reads_only_the_header():
    assert minutes_issuer(MINUTES) == "테스트 작성"
    assert minutes_issuer("\ufeff---\nsource: example\n---\n" + MINUTES) == "테스트 작성"
    no_issuer = MINUTES.replace("2026-09-13. 테스트 작성;\n", "")
    assert minutes_issuer(no_issuer + "\n2026-11-01. Example Decision;\n") == ""


class ApplyInfoHeaderTest(unittest.TestCase):
    def test_empty_info_changes_nothing(self):
        self.assertEqual(apply_info_header(MINUTES, {}), MINUTES)
        self.assertEqual(apply_info_header(MINUTES, {"title": "", "venue": "  ", "participants_text": ""}), MINUTES)

    def test_title_and_project(self):
        out = apply_info_header(MINUTES, {"title": "새 제목", "project": "새 사업"})
        self.assertTrue(out.startswith("# 새 제목\n-새 사업\n\n2026-09-13. 테스트 작성;\n"))
        self.assertIn("- 목적: A 협의 — 쟁점 확인", out)

    def test_project_subtitle_is_inserted_when_missing(self):
        text = MINUTES.replace("-테스트 사업\n", "")
        out = apply_info_header(text, {"project": "사업 가"})
        self.assertTrue(out.startswith("# 테스트 회의 A\n-사업 가\n"))
        self.assertEqual(apply_info_header(out, {"project": "사업 가"}), out)

    def test_subtitle_with_space_keeps_its_style(self):
        text = MINUTES.replace("-테스트 사업", "- 테스트 사업")
        out = apply_info_header(text, {"project": "사업 나"})
        self.assertIn("\n- 사업 나\n", out)

    def test_date_line_and_datetime(self):
        out = apply_info_header(MINUTES, {"meeting_date": "2026-10-01", "meeting_time": "14:00~15:30"})
        self.assertIn("\n2026-10-01. 테스트 작성;\n", out)
        self.assertIn("- 일시: 2026-10-01 14:00~15:30\n", out)

    def test_open_ended_time(self):
        out = apply_info_header(MINUTES, {"meeting_date": "2026-10-01", "meeting_time": "14:00~"})
        self.assertIn("- 일시: 2026-10-01 14:00~\n", out)

    def test_date_only_keeps_the_time_part(self):
        out = apply_info_header(MINUTES, {"meeting_date": "2026-10-01"})
        self.assertIn("- 일시: 2026-10-01 10:00~10:30\n", out)

    def test_time_only_keeps_the_date_part(self):
        out = apply_info_header(MINUTES, {"meeting_time": "11:00~12:00"})
        self.assertIn("- 일시: 2026-09-12 11:00~12:00\n", out)

    def test_time_only_without_a_date_in_the_line_is_left_alone(self):
        text = MINUTES.replace("2026-09-12 10:00~10:30", "미확인")
        self.assertEqual(apply_info_header(text, {"meeting_time": "11:00~12:00"}), text)

    def test_venue(self):
        out = apply_info_header(MINUTES, {"venue": "본사 3층 회의실"})
        self.assertIn("- 장소: 본사 3층 회의실\n", out)

    def test_participants_replace_the_sub_list(self):
        out = apply_info_header(MINUTES, {"participants_text": "가 기관: 김가 팀장, 이나 과장\n나 기관(약칭): 박다 대리"})
        self.assertIn("- 참석자:\n  - 가 기관: 김가 팀장, 이나 과장\n  - 나 기관(약칭): 박다 대리\n\n## 주요", out)
        self.assertNotIn("홍길동", out)

    def test_participant_line_without_a_colon_is_kept_as_written(self):
        out = apply_info_header(MINUTES, {"participants_text": "외부 인사 1명"})
        self.assertIn("- 참석자:\n  - 외부 인사 1명\n", out)

    def test_participants_when_the_field_has_an_inline_value(self):
        text = MINUTES.replace("- 참석자:\n  - 테스트 기관: 홍길동 본부장\n", "- 참석자: 홍길동 본부장\n")
        out = apply_info_header(text, {"participants_text": "가 기관: 김가 팀장"})
        self.assertIn("- 참석자:\n  - 가 기관: 김가 팀장\n\n## 주요", out)

    def test_idempotent(self):
        info = {"title": "새 제목", "project": "새 사업", "meeting_date": "2026-10-01",
                "meeting_time": "14:00~15:00", "venue": "본사", "participants_text": "가 기관: 김가 팀장"}
        once = apply_info_header(MINUTES, info)
        self.assertNotEqual(once, MINUTES)
        self.assertEqual(apply_info_header(once, info), once)

    def test_body_below_the_overview_is_never_touched(self):
        info = {"title": "새 제목", "venue": "본사", "participants_text": "가 기관: 김가 팀장"}
        out = apply_info_header(MINUTES, info)
        self.assertEqual(out[out.index("## 주요 결정사항"):], MINUTES[MINUTES.index("## 주요 결정사항"):])

    def test_fields_outside_the_overview_are_not_rewritten(self):
        text = MINUTES + "\n- 장소: 붙임에 적힌 장소\n"
        out = apply_info_header(text, {"venue": "본사"})
        self.assertIn("- 장소: 붙임에 적힌 장소", out)

    def test_no_overview_means_untouched(self):
        text = "# 공문형 제목\n-사업\n\n□ 결과\n○ 항목\n"
        self.assertEqual(apply_info_header(text, {"title": "다른 제목", "venue": "본사"}), text)

    def test_unknown_shape_means_untouched(self):
        text = "본문이 H1 없이 시작함\n\n## 회의 개요\n- 장소: 가\n"
        self.assertEqual(apply_info_header(text, {"venue": "나"}), text)

    def test_overview_without_the_field_does_not_invent_one(self):
        text = MINUTES.replace("- 장소: 화상회의\n", "")
        out = apply_info_header(text, {"venue": "본사"})
        self.assertNotIn("본사", out)

    def test_external_variant_has_the_same_header_shape(self):
        external = MINUTES.replace("A 결정을 합의함", "협력 사안: 합의").replace("## [붙임] 상세회의록\n### 안건 1: A\n- 세부 내용\n", "")
        out = apply_info_header(external, {"title": "외부 제목", "meeting_time": "13:00~14:00", "venue": "본사"})
        self.assertTrue(out.startswith("# 외부 제목\n"))
        self.assertIn("- 일시: 2026-09-12 13:00~14:00\n- 장소: 본사\n", out)
        self.assertIn("협력 사안: 합의", out)

    def test_front_matter_is_skipped(self):
        text = "---\nsource: synthetic\n---\n" + MINUTES
        out = apply_info_header(text, {"title": "새 제목"})
        self.assertTrue(out.startswith("---\nsource: synthetic\n---\n# 새 제목\n"))

    def test_crlf_is_preserved(self):
        text = MINUTES.replace("\n", "\r\n")
        out = apply_info_header(text, {"venue": "본사"})
        self.assertIn("- 장소: 본사\r\n", out)
        self.assertNotIn("\r\r", out)
        self.assertEqual(out.count("\n"), out.count("\r\n"))

    def test_non_string_input_is_returned_as_is(self):
        self.assertEqual(apply_info_header("", {"title": "x"}), "")
        self.assertEqual(apply_info_header(MINUTES, None), MINUTES)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
