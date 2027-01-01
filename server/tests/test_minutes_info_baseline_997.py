import tempfile
import unittest
from pathlib import Path

from realminute.job import save_user_edit_version
from realminute.recording import RecordingServer
from realminute.recording.manager import SessionManager

MINUTES_V1 = (
    "# 데모 회의\n\n2026-10-26. 데모 운영 현황을 점검함.\n\n"
    "## 회의 개요\n- 목적: 데모 운영 협의\n- 일시: 2026-10-26 10:00~10:30\n- 장소: 데모 회의실\n"
    "- 참석자:\n  - 테스트 기관: 홍길동 본부장\n\n"
    "## 주요 결정사항 및 합의사항\n- 데모 점검 일정을 수요일로 합의함\n\n"
    "## 향후 계획(안)\n- 데모 보고서 초안 작성 (데모 기관)\n  - 세부 내용\n\n"
    "## [붙임] 상세회의록\n### 안건 1: 데모 현황\n- 세부 내용\n"
)


class TestInfoBaseline997(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        mgr = SessionManager(base_dir=self.base_dir)
        session = mgr.create_session(title="데모 회의", project="demo", venue="데모 회의실")
        session.add_note(seconds=10.0, text="데모 이야기")
        session.stop(duration_seconds=60.0)
        rec = save_user_edit_version(session.session_dir, MINUTES_V1, {"version": 0})
        session.minutes_current_version = rec["version"]
        session._save_metadata()
        self.session_id = session.session_id
        self.session_dir = Path(session.session_dir)
        self.server = RecordingServer("127.0.0.1", 0, self.base_dir, bind=False)

    def tearDown(self):
        self.server.shutdown()
        self.temp_dir.cleanup()

    def _minutes(self, version):
        return (self.session_dir / "minutes" / f"v{version}" / "minutes.md").read_text(
            encoding="utf-8")

    def test_stale_empty_baseline_reports_info_cause_not_new_version(self):
        v1 = self._minutes(1)
        res = self.server.backfill_user_edit(
            self.session_id, 1, v1,
            {"participants_text": "김철수"}, {"participants_text": ""})
        self.assertFalse(res.get("ok"), res)
        self.assertEqual(res.get("status"), 409, res)
        self.assertEqual(res.get("current_version"), 1, res)
        self.assertEqual(res.get("block"), "info-changed", res)
        self.assertEqual(res.get("field"), "participants_text", res)
        self.assertNotIn("새 판본", res.get("error") or "", res)
        self.assertIn("참석자", res.get("error") or "", res)
        self.assertFalse((self.session_dir / "minutes" / "v2").exists())

    def test_fresh_baseline_matching_header_saves(self):
        from realminute import meeting_info
        session = self.server.session_manager.get_session_for_write(self.session_id)
        current = meeting_info.current_value(session, "participants_text")
        self.assertTrue(current, "header carries attendees")
        v1 = self._minutes(1)
        res = self.server.backfill_user_edit(
            self.session_id, 1, v1,
            {"participants_text": current + "\n데모 기관: 김철수 대리"},
            {"participants_text": current})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("version"), 2, res)


if __name__ == "__main__":
    unittest.main()
