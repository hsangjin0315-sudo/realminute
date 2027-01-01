import tempfile
import unittest
from pathlib import Path

from realminute.job import save_user_edit_version
from realminute.recording import RecordingServer
from realminute.recording.manager import SessionManager

MINUTES_V1 = (
    "# 데모 회의\n\n2026-10-26. 데모 운영 현황을 점검함.\n\n"
    "## 회의 개요\n- 목적: 데모 운영 협의\n- 일시: 2026-10-26 10:00~10:30\n- 장소: 데모 회의실\n"
    "- 참석자:\n  - 데모 기관: 김데모 과장\n\n"
    "## 주요 결정사항 및 합의사항\n- 데모 점검 일정을 수요일로 합의함\n\n"
    "## 향후 계획(안)\n- 데모 보고서 초안 작성 (데모 기관)\n  - 세부 내용\n\n"
    "## [붙임] 상세회의록\n### 안건 1: 데모 현황\n- 세부 내용\n"
)


class TestInfoConflict953(unittest.TestCase):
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

    def test_stale_info_base_same_field_returns_409(self):
        v1 = self._minutes(1)
        first = self.server.backfill_user_edit(self.session_id, 1, v1, {"venue": "데모 회의실-A"})
        self.assertTrue(first.get("ok"), first)
        self.assertEqual(first.get("version"), 2)
        v2 = self._minutes(2)
        self.assertIn("데모 회의실-A", v2)
        stale = self.server.backfill_user_edit(
            self.session_id, 2, v2,
            {"venue": "데모 회의실-B"}, {"venue": "데모 회의실"})
        self.assertFalse(stale.get("ok"), stale)
        self.assertEqual(stale.get("status"), 409, stale)
        self.assertEqual(stale.get("current_version"), 2, stale)
        self.assertIn("데모 회의실-A", stale.get("current_minutes") or "", stale)
        self.assertFalse((self.session_dir / "minutes" / "v3").exists())
        self.assertIn("데모 회의실-A", self._minutes(2))

    def test_fresh_info_base_same_field_saves_and_records_fields(self):
        v1 = self._minutes(1)
        first = self.server.backfill_user_edit(self.session_id, 1, v1, {"venue": "데모 회의실-A"})
        self.assertTrue(first.get("ok"), first)
        v2 = self._minutes(2)
        second = self.server.backfill_user_edit(
            self.session_id, 2, v2,
            {"venue": "데모 회의실-B"}, {"venue": "데모 회의실-A"})
        self.assertTrue(second.get("ok"), second)
        self.assertEqual(second.get("version"), 3, second)
        self.assertTrue(second.get("info_changed"), second)
        self.assertIn("venue", list(second.get("info_fields") or []), second)
        record = second.get("record") or {}
        trace = (record.get("trace") or {}).get("user_edit") or {}
        self.assertIn("venue", list(trace.get("info_fields") or []), record)
        self.assertIn("데모 회의실-B", self._minutes(3))

    def test_stale_base_other_field_does_not_clash(self):
        v1 = self._minutes(1)
        first = self.server.backfill_user_edit(self.session_id, 1, v1, {"venue": "데모 회의실-A"})
        self.assertTrue(first.get("ok"), first)
        v2 = self._minutes(2)
        second = self.server.backfill_user_edit(
            self.session_id, 2, v2,
            {"agenda": "데모 안건-B"}, {"venue": "데모 회의실"})
        self.assertTrue(second.get("ok"), second)
        self.assertEqual(second.get("version"), 3, second)
        self.assertIn("데모 회의실-A", self._minutes(3))


if __name__ == "__main__":
    unittest.main()
