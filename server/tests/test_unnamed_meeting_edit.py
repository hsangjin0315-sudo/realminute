import tempfile
import unittest
from pathlib import Path

from realminute.job import save_user_edit_version
from realminute.recording import RecordingServer
from realminute.recording.manager import SessionManager

MINUTES_V1 = (
    "# 회의\n\n2026-10-26. 데모 운영 현황을 점검함.\n\n"
    "## 회의 개요\n- 목적: 데모 운영 협의\n- 일시: 2026-10-26 10:00~10:30\n\n"
    "## 주요 결정사항 및 합의사항\n- 데모 점검 일정을 수요일로 합의함\n"
)
BODY_EDIT = MINUTES_V1.replace("수요일", "목요일")


class TestUnnamedMeetingEdit(unittest.TestCase):
    def _open(self, minutes):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        session = SessionManager(base_dir=base).create_session(title="회의")
        session.stop(duration_seconds=60.0)
        record = save_user_edit_version(session.session_dir, minutes, {"version": 0})
        session.minutes_current_version = record["version"]
        session._save_metadata()
        server = RecordingServer("127.0.0.1", 0, base, bind=False)
        self.addCleanup(server.shutdown)
        return server, server.session_manager.get_session_for_write(session.session_id)

    def test_body_edit_saves_without_a_meeting_name(self):
        server, session = self._open(MINUTES_V1)
        self.assertEqual(server.check_user_edit(session, BODY_EDIT), [])
        result = server.backfill_user_edit(session.session_id, 1, BODY_EDIT)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["version"], 2)

    def test_name_entered_while_editing_becomes_the_heading(self):
        server, session = self._open(MINUTES_V1)
        result = server.backfill_user_edit(
            session.session_id, 1, BODY_EDIT, {"title": "데모 점검 회의"})
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["title"], "데모 점검 회의")
        saved = Path(session.session_dir) / "minutes" / "v2" / "minutes.md"
        self.assertTrue(saved.read_text(encoding="utf-8").startswith("# 데모 점검 회의\n"))

    def test_replacing_a_real_heading_with_the_placeholder_stays_blocked(self):
        named = MINUTES_V1.replace("# 회의\n", "# 데모 점검 회의\n", 1)
        server, session = self._open(named)
        result = server.backfill_user_edit(session.session_id, 1, BODY_EDIT)
        self.assertEqual(result.get("status"), 422, result)
        self.assertIn("제목 미확정", result["errors"][0])


if __name__ == "__main__":
    unittest.main()
