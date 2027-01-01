from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from realminute import live, meeting_info
from realminute.job import validate_minutes_text
from realminute.minutes_header import apply_info_header
from realminute.recording.inputs import refresh_session_inputs_bundle, store_optional_inputs
from realminute.recording import parse_participants_from_minutes
from realminute.recording.manager import SessionManager
from realminute.recording.session import RecordingSession

ROSTER = "데모기관: 김하나, 이두리"
MINUTES = (
    "# 데모 회의\n-데모 사업\n\n2026-11-10. 데모 작성;\n\n"
    "## 회의 개요\n- 목적: 데모 협의 — 쟁점 확인\n- 일시: 2026-11-10 10:00~10:30\n- 장소: 화상회의\n"
    "- 참석자:\n\n"
    "## 주요 결정사항 및 합의사항\n- 데모 결정을 합의함\n\n"
    "## [붙임] 상세회의록\n### 안건 1: 데모\n- 세부 내용\n"
)


def _session(tmp: str, status: str = "planned") -> RecordingSession:
    session = RecordingSession(session_id="s", session_dir=Path(tmp) / "s", title="t", project="", participants_status=status)
    store_optional_inputs(session, participants_text=ROSTER)
    return session


def _bundle(session: RecordingSession) -> str:
    session.bundle_path.write_text("# bundle\n", encoding="utf-8")
    (session.session_dir / "transcription_bundle.json").write_text(json.dumps({"segments": []}), encoding="utf-8")
    assert refresh_session_inputs_bundle(session)
    return session.bundle_path.read_text(encoding="utf-8")


class PlannedParticipantsTest(unittest.TestCase):
    def test_writing_input_says_the_copied_list_is_unconfirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = _bundle(_session(tmp))
            self.assertIn("참석 여부는 확인되지 않았다", bundle)
            self.assertIn(ROSTER, bundle)

    def test_confirmed_list_is_written_as_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = _bundle(_session(tmp, ""))
            self.assertNotIn("참석 여부는 확인되지 않았다", bundle)
            self.assertIn(ROSTER, bundle)

    def test_export_header_does_not_assert_a_planned_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _session(tmp)
            self.assertNotIn("participants_text", meeting_info.session_header_info(session))
            session.participants_status = ""
            self.assertEqual(meeting_info.session_header_info(session)["participants_text"], ROSTER)

    def test_a_changed_list_is_no_longer_planned(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _session(tmp)
            meeting_info.apply_info(session, {"participants_text": "데모기관: 김하나"}, source="ai")
            self.assertEqual(session.participants_status, "")

    def test_saving_the_same_list_keeps_it_planned(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _session(tmp)
            meeting_info.apply_info(session, {"participants_text": ROSTER}, source="user")
            self.assertEqual(session.participants_status, "planned")

    def test_model_confirming_the_same_list_ends_planned_and_fills_the_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _session(tmp)
            version = session.session_dir / "minutes" / "v1"
            version.mkdir(parents=True)
            (version / "minutes.md").write_text(MINUTES, encoding="utf-8")
            (version / "info_update.json").write_text(
                json.dumps({"participants_text": ROSTER, "evidence": "메모"}, ensure_ascii=False), encoding="utf-8")
            meeting_info.apply_ai_info_updates(session, [{"version": 1, "name": "minutes.md", "sha256": ""}])
            self.assertEqual(session.participants_status, "")
            self.assertIn("- 참석자:\n  - 데모기관: 김하나, 이두리\n", (version / "minutes.md").read_text(encoding="utf-8"))
            saved = json.loads((session.session_dir / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["participants_status"], "")

    def test_header_with_no_confirmed_people_is_valid_and_can_be_filled_later(self):
        ok, errors = validate_minutes_text(MINUTES, "데모 회의", False)
        self.assertTrue(ok, errors)
        self.assertEqual(parse_participants_from_minutes(MINUTES), [])
        self.assertIn("- 참석자:\n  - 데모기관: 김하나, 이두리\n", apply_info_header(MINUTES, {"participants_text": ROSTER}))

    def test_only_known_statuses_are_accepted(self):
        self.assertEqual(meeting_info.clean_participants_status("planned"), "planned")
        self.assertEqual(meeting_info.clean_participants_status(""), "")
        self.assertIsNone(meeting_info.clean_participants_status("maybe"))

    def test_other_screens_learn_the_status_from_the_live_summary(self):
        self.assertIn("participants_status", live.SUMMARY_KEYS)

    def test_status_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SessionManager(base_dir=Path(tmp))
            session = manager.create_session(title="t", status="preparing", participants_status="planned")
            restored = SessionManager(base_dir=Path(tmp)).get_session(session.session_id)
            self.assertEqual(restored.participants_status, "planned")
            self.assertEqual(restored.to_dict()["participants_status"], "planned")


if __name__ == "__main__":
    unittest.main()
