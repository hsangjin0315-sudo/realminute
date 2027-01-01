from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from realminute import meeting_info
from realminute.recording import SessionManager

MINUTES = "# 데모 회의\n-데모 사업\n\n## 회의 개요\n- 장소: 회의실\n"


def _session(base, project_id="a", source="fixed"):
    return SessionManager(base_dir=Path(base)).create_session(
        title="데모 회의", project="데모 사업", project_source=source, project_id=project_id)


class AiProjectChangeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _update(self, session):
        version = session.session_dir / "minutes" / "v1"
        version.mkdir(parents=True)
        (version / "minutes.md").write_text(MINUTES, encoding="utf-8")
        (version / "info_update.json").write_text(
            json.dumps({"project": "다른 사업", "venue": "큰 회의실"}, ensure_ascii=False), encoding="utf-8")
        changes = meeting_info.apply_ai_info_updates(session, [{"version": 1, "name": "minutes.md", "sha256": ""}])
        return [c["field"] for c in changes], (version / "minutes.md").read_text(encoding="utf-8")

    def test_fixed_project_is_kept_and_other_fields_still_change(self):
        session = _session(self.tmp.name)
        fields, text = self._update(session)
        self.assertEqual(fields, ["venue"])
        self.assertEqual((session.project, session.project_source, session.project_id), ("데모 사업", "fixed", "a"))
        self.assertIn("-데모 사업", text)

    def test_typed_project_still_changes(self):
        session = _session(self.tmp.name, project_id="", source="etc")
        fields, text = self._update(session)
        self.assertEqual(sorted(fields), ["project", "venue"])
        self.assertIn("-다른 사업", text)

    def test_direct_ai_apply_keeps_fixed_project(self):
        session = _session(self.tmp.name)
        self.assertEqual(meeting_info.apply_info(session, {"project": "다른 사업"}, source="ai"), [])
        self.assertEqual(session.project_id, "a")
        self.assertTrue(meeting_info.apply_info(session, {"project": "다른 사업"}, source="user"))


if __name__ == "__main__":
    unittest.main()
