"""Synthetic minutes only: what the review changed, cleaned for people to read."""
import json
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from realminute import job
from realminute.job import build_review_prompt_text
from realminute.recording import SessionManager, trigger_meeting_pipeline_integration
from realminute.review_changes import MAX_CHANGES, clean_changes, diff_changes
from reference_consent_fixture import reference_consent_given
from test_recording import FakeReviewRunner, MockTranscription, VALID_MINUTES_A


class CleanChangesTest(unittest.TestCase):
    def test_bad_input_is_not_a_list(self):
        self.assertIsNone(clean_changes({"type": "사실 정정"}))
        self.assertEqual(clean_changes([]), [])

    def test_items_are_trimmed_masked_and_capped(self):
        items = clean_changes([
            {"type": "사실 정정", "section": "결정", "before": "x" * 300, "after": "10/14 청사/복지",
             "reason": "근거 /home/someone/rec/v1/minutes.md, token=abcd"},
            {"type": "모르는 유형", "after": "남김"},
            {"type": "사실 정정"},
            "not a dict",
        ])
        self.assertEqual(len(items), 2)
        first = items[0]
        self.assertLessEqual(len(first["before"]), 120)
        self.assertEqual(first["after"], "10/14 청사/복지")  # dates and slashes in text stay
        self.assertNotIn("/home/", first["reason"])
        self.assertNotIn("abcd", first["reason"])
        self.assertEqual(items[1]["type"], "")
        many = clean_changes([{"after": str(i)} for i in range(100)])
        self.assertEqual(len(many), MAX_CHANGES)


class DiffChangesTest(unittest.TestCase):
    def test_changed_paragraphs_carry_their_heading(self):
        old = "# 회의\n\n## 결정\n- 기준은 2024년 자료\n- 실사는 셋째 주\n\n## 향후 계획\n- 목록 송부\n"
        new = "# 회의\n\n## 결정\n- 기준은 2025년 자료\n- 실사는 셋째 주\n\n## 향후 계획\n- 목록 송부\n- 명단 확정\n"
        changes = diff_changes(old, new)
        self.assertEqual([(c["section"], c["before"], c["after"]) for c in changes], [
            ("결정", "기준은 2024년 자료", "기준은 2025년 자료"),
            ("향후 계획", "", "명단 확정"),
        ])
        self.assertEqual(diff_changes(old, old), [])


class ReviewPassHarvestTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(base_dir=Path(self.temp_dir.name))
        # The default review runner is the real Codex reviewer. Keep the fake runner's review path.
        patcher = mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "")
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _run(self, changes_text):
        session = self.mgr.create_session(
            title="검토회의", project="IKCA", meeting_date="2026-09-12",
            profile={"usage": "기록형", "style": "민간", "output": "미확인"})
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)

        class Runner(FakeReviewRunner):
            def review(self, bundle_path, *args, **kwargs):
                res = super().review(bundle_path, *args, **kwargs)
                if changes_text is not None and res.get("ok"):
                    target = Path(bundle_path).parent / "minutes" / f"v{res['output_files'][0]['version']}"
                    (target / "review_changes.json").write_text(changes_text, encoding="utf-8")
                return res

        with MockTranscription():
            trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=Runner(minutes_text=VALID_MINUTES_A))
        return json.loads((session.session_dir / "minutes" / "v2" / "meta.json").read_text(encoding="utf-8"))

    def test_reviewer_list_is_kept_in_the_trace(self):
        meta = self._run(json.dumps([{"type": "표기 정정", "section": "결정", "before": "가", "after": "나",
                                      "reason": "/home/x/y.md"}], ensure_ascii=False))
        changes = meta["trace"]["review"]["changes"]
        self.assertEqual(changes[0]["after"], "나")
        self.assertNotIn("/home/", changes[0]["reason"])

    def test_missing_or_broken_list_leaves_no_changes_key(self):
        self.assertNotIn("changes", self._run(None)["trace"]["review"])
        self.assertNotIn("changes", self._run("{not json")["trace"]["review"])

    def test_review_prompt_asks_for_the_list(self):
        prompt = build_review_prompt_text({}, {"title": "t"}, 1, 2, session_dir=Path(self.temp_dir.name))
        self.assertIn("/minutes/v2/review_changes.json", prompt)


if __name__ == "__main__":
    unittest.main()
