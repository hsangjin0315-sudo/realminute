from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from realminute import web


def _entry(tmp: Path) -> dict:
    mixin = web.MeetingsHandlerMixin.__new__(web.MeetingsHandlerMixin)
    targets = {
        "hwpx": tmp / "v1_main_meeting_public_kr_v3.hwpx",
        "plan": tmp / "v1_main_meeting_public_kr_v3.plan.json",
        "verify": tmp / "v1_main_meeting_public_kr_v3.verify.json",
    }
    return mixin._meet_hwpx_entry(targets)


class HwpxStatusFailureCauseTest(unittest.TestCase):
    def test_blocked_render_keeps_error_and_last_log(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            (tmp / "v1_main_meeting_public_kr_v3.plan.json").write_text(
                json.dumps({"status": "blocked"}), encoding="utf-8")
            (tmp / "v1_main_meeting_public_kr_v3.verify.json").write_text(
                json.dumps({"verified": False, "plan_status": "blocked",
                            "log": "line one\nR-001 template blocked: no external source"},
                           ensure_ascii=False), encoding="utf-8")
            entry = _entry(tmp)
            self.assertFalse(entry["exists"])
            self.assertFalse(entry["verified"])
            self.assertEqual(entry["plan_status"], "blocked")
            self.assertIn("렌더 계획", entry["error"])
            self.assertIn("R-001 template blocked", entry["log"])

    def test_verify_failure_without_plan_file_still_has_cause(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            (tmp / "v1_main_meeting_public_kr_v3.verify.json").write_text(
                json.dumps({"verified": False, "plan_status": "failed",
                            "log": "verify failed: bad zip"}, ensure_ascii=False),
                encoding="utf-8")
            entry = _entry(tmp)
            self.assertFalse(entry["exists"])
            self.assertFalse(entry["verified"])
            self.assertIn("검증에 실패", entry["error"])
            self.assertIn("bad zip", entry["log"])

    def test_never_rendered_has_no_failure_cause(self):
        with tempfile.TemporaryDirectory() as name:
            entry = _entry(Path(name))
            self.assertFalse(entry["exists"])
            self.assertFalse(entry["verified"])
            self.assertIsNone(entry["plan_status"])
            self.assertIsNone(entry["error"])
            self.assertEqual(entry["log"], "")

    def test_verified_render_has_no_error(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            (tmp / "v1_main_meeting_public_kr_v3.hwpx").write_bytes(b"PK fake")
            (tmp / "v1_main_meeting_public_kr_v3.plan.json").write_text(
                json.dumps({"status": "ok"}), encoding="utf-8")
            (tmp / "v1_main_meeting_public_kr_v3.verify.json").write_text(
                json.dumps({"verified": True, "plan_status": "ok", "log": "ok"},
                           ensure_ascii=False), encoding="utf-8")
            entry = _entry(tmp)
            self.assertTrue(entry["exists"])
            self.assertTrue(entry["verified"])
            self.assertIsNone(entry["error"])


if __name__ == "__main__":
    unittest.main()
