"""Meeting info as the single source of truth: validation, meeting_time default, participants priority,
and the model's info_update.json harvested without an extra version (synthetic data only)."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from realminute import meeting_info
from realminute.job import build_prompt_text, build_review_prompt_text, build_revise_message
from realminute.recording import SessionManager, trigger_meeting_pipeline_integration
from reference_consent_fixture import reference_consent_given
from test_recording import (
    VALID_MINUTES_A, FakeAuthoringRunner, FakeReviewRunner, MockTranscription,
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CleanersTest(unittest.TestCase):
    def test_time_accepts_closed_and_open_ranges(self):
        self.assertEqual(meeting_info.clean_time("14:00~15:30"), "14:00~15:30")
        self.assertEqual(meeting_info.clean_time("14:00~"), "14:00~")
        self.assertEqual(meeting_info.clean_time(" 09:30 ~ 10:00 "), "09:30~10:00")
        self.assertEqual(meeting_info.clean_time(""), "")
        self.assertEqual(meeting_info.clean_time(None), "")

    def test_time_rejects_bad_values(self):
        for bad in ("9:00~10:00", "24:00~25:00", "14:60~15:00", "14:00", "14:00-15:00", "abc", 1400, ["14:00~"]):
            self.assertIsNone(meeting_info.clean_time(bad), bad)

    def test_date(self):
        self.assertEqual(meeting_info.clean_date("2026-10-01"), "2026-10-01")
        self.assertEqual(meeting_info.clean_date(""), "")
        for bad in ("2026-13-01", "2026-02-30", "10/01/2026", 20261001):
            self.assertIsNone(meeting_info.clean_date(bad), bad)

    def test_clean_info_values_collects_bad_fields_and_maps_aliases(self):
        info, bad = meeting_info.clean_info_values({
            "title": " 새 제목 ", "date": "2026-10-01", "time": "14:00~", "venue": 5,
            "participants": ["가 기관: 김가 팀장", "", " 나 기관: 박나 대리 "], "evidence": "x", "unknown": 1})
        self.assertEqual(info["title"], "새 제목")
        self.assertEqual(info["meeting_date"], "2026-10-01")
        self.assertEqual(info["meeting_time"], "14:00~")
        self.assertEqual(info["participants_text"], "가 기관: 김가 팀장\n나 기관: 박나 대리")
        self.assertEqual(bad, ["venue"])
        self.assertNotIn("evidence", info)

    def test_web_info_cleaner_accepts_both_new_fields(self):
        from realminute import web
        cleaner = web.MeetingsHandlerMixin._meet_clean_info
        info, bad = cleaner(web.MeetingsHandlerMixin.__new__(web.MeetingsHandlerMixin),
                            {"meeting_date": "2026-10-01", "meeting_time": "14:00~15:00"})
        self.assertEqual((info, bad), ({"meeting_date": "2026-10-01", "meeting_time": "14:00~15:00"}, []))
        info, bad = cleaner(web.MeetingsHandlerMixin.__new__(web.MeetingsHandlerMixin),
                            {"meeting_date": "", "meeting_time": "nope"})
        self.assertEqual(info, {"meeting_date": ""})
        self.assertEqual(bad, ["meeting_time"])


class MeetingTimeDefaultTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(base_dir=Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _portal(self, started="2026-09-12T10:07:00+09:00", **kw):
        return self.mgr.create_session(
            title="시간 기본값", recording_source="portal_recording", recording_started_at=started,
            time_zone="Asia/Seoul", **kw)

    def test_stop_fills_the_default_rounded_to_thirty_minutes(self):
        session = self._portal()
        session.stop(duration_seconds=50 * 60)
        self.assertEqual(session.meeting_time, "10:00~11:00")
        self.assertEqual(session.meeting_time_source, "recording")
        self.assertEqual(session.to_dict()["meeting_time"], "10:00~11:00")

    def test_short_meeting_gets_at_least_thirty_minutes(self):
        session = self._portal(started="2026-09-12T10:00:00+09:00")
        session.stop(duration_seconds=4 * 60)
        self.assertEqual(session.meeting_time, "10:00~10:30")

    def test_start_is_converted_to_the_meeting_time_zone(self):
        session = self._portal(started="2026-09-12T01:10:00+00:00")
        session.stop(duration_seconds=60 * 60)
        self.assertEqual(session.meeting_time, "10:00~11:00")

    def test_upload_uses_modified_time_minus_duration(self):
        session = self.mgr.create_session(
            title="올린 파일", recording_source="upload", time_zone="Asia/Seoul",
            source_file_modified_at="2026-09-12T11:30:00+09:00")
        session.duration_seconds = 3600.0
        self.assertTrue(meeting_info.ensure_default_meeting_time(session))
        self.assertEqual(session.meeting_time, "10:30~11:30")

    def test_no_evidence_leaves_it_empty(self):
        session = self.mgr.create_session(title="근거 없음")
        session.stop(duration_seconds=600)
        self.assertEqual(session.meeting_time, "")

    def test_a_value_set_by_a_person_is_not_overwritten(self):
        session = self._portal()
        meeting_info.apply_info(session, {"meeting_time": "15:00~16:00"}, source="user")
        self.assertEqual(session.meeting_time_source, "user")
        session.stop(duration_seconds=50 * 60)
        self.assertEqual(session.meeting_time, "15:00~16:00")
        self.assertFalse(meeting_info.ensure_default_meeting_time(session))

    def test_default_is_refreshed_while_it_is_still_a_default(self):
        session = self._portal()
        session.stop(duration_seconds=50 * 60)
        session.duration_seconds = 100 * 60
        self.assertTrue(meeting_info.ensure_default_meeting_time(session))
        self.assertEqual(session.meeting_time, "10:00~12:00")

    def test_persisted_and_restored(self):
        session = self._portal()
        session.stop(duration_seconds=50 * 60)
        restored = SessionManager(base_dir=Path(self.tmp.name)).get_session(session.session_id)
        self.assertEqual(restored.meeting_time, "10:00~11:00")
        self.assertEqual(restored.meeting_time_source, "recording")

    def test_meeting_date_is_editable_and_clearable(self):
        session = self.mgr.create_session(title="날짜", meeting_date="2026-09-12")
        meeting_info.apply_info(session, {"meeting_date": "2026-10-02"}, source="user")
        self.assertEqual(session.meeting_date, "2026-10-02")
        meeting_info.apply_info(session, {"meeting_date": ""}, source="user")
        self.assertIsNone(session.meeting_date)
        session._save_metadata()
        self.assertIsNone(session.to_dict()["meeting_date"])


class ParticipantsPriorityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(base_dir=Path(self.tmp.name))
        self.session = self.mgr.create_session(title="참석자 우선")
        vdir = self.session.session_dir / "minutes" / "v1"
        vdir.mkdir(parents=True)
        (vdir / "minutes.md").write_text(VALID_MINUTES_A, encoding="utf-8")
        (self.session.session_dir / "minutes" / "index.json").write_text(
            json.dumps({"current_version": 1, "versions": [{"version": 1}]}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_minutes_are_the_fallback_when_there_is_no_input(self):
        people, source = self.session._derive_participants()
        self.assertEqual(source, "minutes")
        self.assertEqual(people[0]["org"], "테스트 기관")

    def test_input_wins_over_the_minutes(self):
        self.session.save_participants_text("가 기관: 김가 팀장")
        people, source = self.session._derive_participants()
        self.assertEqual(source, "input")
        self.assertEqual(people[0]["org"], "가 기관")
        self.assertEqual(self.session.compute_index()["participants_source"], "input")

    def test_effective_text_falls_back_to_the_minutes_roster(self):
        self.assertEqual(meeting_info.current_value(self.session, "participants_text"), "테스트 기관: 홍길동 본부장")


class AiInfoUpdateTest(unittest.TestCase):
    """The model writes info_update.json next to its version; the host applies it before the hash."""

    def setUp(self):
        from realminute import job
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(base_dir=Path(self.tmp.name))
        # Without this the default review runner (codex) would be started for real.
        self._review_runner = job.MINUTES_REVIEW_RUNNER
        job.MINUTES_REVIEW_RUNNER = ""

    def tearDown(self):
        from realminute import job
        job.MINUTES_REVIEW_RUNNER = self._review_runner
        self.tmp.cleanup()

    def _runner(self, author_update=None, review_update=None, review_text=None):
        outer = self

        class Runner(FakeReviewRunner):
            def _write_minutes_file(self, bundle_path):
                files = super()._write_minutes_file(bundle_path)
                if author_update is not None:
                    vdir = Path(files[0]["path"]).parent
                    (vdir / "info_update.json").write_text(json.dumps(author_update, ensure_ascii=False), encoding="utf-8")
                return files

            def review(self, bundle_path, profile, meeting_meta, source_record, extra_inputs=()):
                out = super().review(bundle_path, profile, meeting_meta, source_record, extra_inputs)
                if review_update is not None and out.get("ok"):
                    vdir = Path(out["output_files"][0]["path"]).parent
                    (vdir / "info_update.json").write_text(json.dumps(review_update, ensure_ascii=False), encoding="utf-8")
                return out

        runner = Runner(minutes_text=VALID_MINUTES_A, review_text=review_text or "")
        return runner

    def _run(self, runner, title="AI 정정", **create):
        session = self.mgr.create_session(title=title, project="테스트 사업", **create)
        session.add_note(seconds=10.0, text="budget")
        session.stop(duration_seconds=60.0)
        with MockTranscription():
            trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False, authoring_runner=runner)
        return session

    def _versions(self, session):
        index = json.loads((session.session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))
        return index, {v["version"]: v for v in index["versions"]}

    def test_author_update_is_applied_to_the_same_version_without_a_new_one(self):
        update = {"venue": "본사 3층", "meeting_time": "13:00~14:00",
                  "participants_text": "가 기관: 김가 팀장", "evidence": "전사 00:01 장소 언급"}
        session = self._run(self._runner(author_update=update))
        index, records = self._versions(session)
        self.assertEqual(sorted(records), [1, 2])  # author + review, no info_sync version
        for n in (1, 2):
            text = (session.session_dir / "minutes" / f"v{n}" / "minutes.md").read_text(encoding="utf-8")
            self.assertEqual(records[n]["sha256"], _sha(text))
            self.assertIn("- 장소: 본사 3층\n", text)
            self.assertIn("2026-09-12 13:00~14:00", text)
            self.assertIn("  - 가 기관: 김가 팀장\n", text)
            self.assertNotIn("origin", records[n])
        self.assertEqual(session.venue, "본사 3층")
        self.assertEqual(session.meeting_time, "13:00~14:00")
        self.assertEqual(session.meeting_time_source, "ai")
        self.assertEqual(session.participants_raw_path.read_text(encoding="utf-8"), "가 기관: 김가 팀장")
        changes = session.to_dict()["info_changes"]
        self.assertEqual({c["field"] for c in changes}, {"venue", "meeting_time", "participants_text"})
        for c in changes:
            self.assertEqual((c["by"], c["version"], c["state"]), ("ai", 1, "applied"))
            self.assertTrue(c["id"] and c["at"])
            self.assertEqual(c["evidence"], "전사 00:01 장소 언급")
        venue = next(c for c in changes if c["field"] == "venue")
        self.assertEqual((venue["before"], venue["after"]), ("", "본사 3층"))

    def test_chat_gets_an_info_update_record(self):
        session = self._run(self._runner(author_update={"venue": "본사 3층"}))
        lines = (session.session_dir / "chat" / "messages.jsonl").read_text(encoding="utf-8").splitlines()
        records = [json.loads(line) for line in lines]
        info = [r for r in records if r["kind"] == "info_update"]
        self.assertEqual(len(info), 1)
        self.assertEqual(info[0]["change_ids"], [c["id"] for c in session.info_changes])

    def test_ai_title_does_not_make_the_title_explicit(self):
        session = self._run(self._runner(author_update={"title": "새 회의 제목"}), title="회의")
        self.assertNotEqual(session.title_source, "explicit")
        self.assertEqual(session.display_title(), "새 회의 제목")
        _index, records = self._versions(session)
        text = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 새 회의 제목\n"))
        self.assertEqual(records[1]["sha256"], _sha(text))
        self.assertEqual(records[1]["validation_errors"], [])

    def test_ai_title_on_an_explicit_title_keeps_it_valid_and_explicit(self):
        session = self._run(self._runner(author_update={"title": "고친 제목"}), title_source="explicit")
        self.assertEqual(session.title_source, "explicit")
        self.assertEqual(session.title, "고친 제목")
        _index, records = self._versions(session)
        self.assertEqual(records[1]["validation_errors"], [])

    def test_invalid_and_noop_values_are_ignored(self):
        update = {"meeting_time": "25:99", "meeting_date": "2026-09-12", "evidence": "x"}
        session = self._run(self._runner(author_update=update), meeting_date="2026-09-12")
        self.assertEqual(session.info_changes, [])
        self.assertEqual(session.meeting_time_source, "")
        chat = session.session_dir / "chat" / "messages.jsonl"
        lines = chat.read_text(encoding="utf-8").splitlines() if chat.is_file() else []
        self.assertFalse(any(json.loads(line)["kind"] == "info_update" for line in lines))

    def test_malformed_file_is_ignored(self):
        runner = self._runner()
        orig = runner._write_minutes_file

        def write(bundle_path):
            files = orig(bundle_path)
            (Path(files[0]["path"]).parent / "info_update.json").write_text("not json", encoding="utf-8")
            return files
        runner._write_minutes_file = write
        session = self._run(runner)
        self.assertEqual(session.info_changes, [])
        self.assertEqual(session.minutes_current_version, 2)

    def test_review_update_is_applied_to_the_review_version(self):
        review_text = VALID_MINUTES_A.replace("- 장소: 화상회의", "- 장소: 화상회의")
        runner = self._runner(review_update={"venue": "별관 회의실", "evidence": "검토 중 확인"}, review_text=review_text)
        session = self._run(runner, title="회의")
        index, records = self._versions(session)
        self.assertEqual(sorted(records), [1, 2])
        v2 = (session.session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8")
        self.assertIn("- 장소: 별관 회의실\n", v2)
        self.assertEqual(records[2]["sha256"], _sha(v2))
        self.assertEqual(index["current_version"], 2)
        self.assertEqual([(c["field"], c["version"]) for c in session.info_changes], [("venue", 2)])
        # The author version was not touched by the review's correction.
        v1 = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
        self.assertIn("- 장소: 화상회의\n", v1)

    def test_review_update_that_would_break_the_structure_is_skipped(self):
        runner = self._runner(review_update={"title": "회의"})  # "회의" placeholder title is dropped, nothing breaks
        session = self._run(runner)
        self.assertEqual(session.info_changes, [])
        self.assertEqual(session.minutes_current_version, 2)

    def test_author_and_review_meta_see_the_updated_info(self):
        runner = self._runner(author_update={"venue": "본사 3층"})
        self._run(runner)
        self.assertEqual(runner.review_calls[0]["meeting_meta"]["venue"], "본사 3층")


class PromptLinesTest(unittest.TestCase):
    PROFILE = {"usage": "기록형", "style": "민간", "output": "미확인"}

    def test_author_prompt_carries_the_instruction(self):
        text = build_prompt_text(self.PROFILE, {"title": "가", "meeting_time": "10:00~11:00"},
                                 target_version=3, session_dir=Path("/tmp/s1"))
        self.assertIn("/tmp/s1/minutes/v3/info_update.json", text)
        self.assertIn("현재 회의 시간 정본: 10:00~11:00", text)

    def test_review_prompt_carries_the_instruction(self):
        text = build_review_prompt_text(self.PROFILE, {"title": "가"}, 1, 2, session_dir=Path("/tmp/s1"))
        self.assertIn("/tmp/s1/minutes/v2/info_update.json", text)

    def test_revise_message_carries_the_instruction(self):
        self.assertIn("minutes/v4/info_update.json", build_revise_message("고쳐 줘", 3, 4))


if __name__ == "__main__":
    unittest.main()
