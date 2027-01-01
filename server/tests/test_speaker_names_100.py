"""#100: transcript speaker labels (spk_N) mapped to real attendee names.

The mapping is stored on the session, applied when rendering transcript
segments/downloads, and bound into the minutes-writer input bundle with
candidates pre-filled from the participants input.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from realminute import speaker_names
from realminute.speaker_names import (
    apply_speaker_names_to_segments,
    format_speaker_mapping,
    load_speaker_mapping,
    parse_speaker_mapping,
    resolve_speaker_name,
    speaker_candidates_from_participants,
    speaker_mapping_clause,
)
from realminute.recording.session import RecordingSession
from realminute.recording.inputs import refresh_session_inputs_bundle, store_optional_inputs
from realminute.transcribe import format_transcript_srt, format_transcript_text


def _make_session(tmp: str) -> RecordingSession:
    return RecordingSession(
        session_id="s", session_dir=Path(tmp) / "s", title="t", project="")


class TestParseSpeakerMapping(unittest.TestCase):
    def test_equals_and_colon_forms(self):
        mapping = parse_speaker_mapping("spk_1=김철수\nspk_2: 이영희\n")
        self.assertEqual(mapping, {"spk_1": "김철수", "spk_2": "이영희"})

    def test_zero_based_colon_normalized(self):
        self.assertEqual(parse_speaker_mapping("spk:0=김철수"), {"spk_1": "김철수"})

    def test_comments_blanks_and_garbage_skipped(self):
        text = "# comment\n\nspk_1=김철수\nnot-a-mapping\nspk_9=\n =이름\n"
        self.assertEqual(parse_speaker_mapping(text), {"spk_1": "김철수"})

    def test_first_entry_wins_and_chains_refused(self):
        mapping = parse_speaker_mapping("spk_1=김철수\nspk_1=이영희\nspk_2=spk_3\n")
        self.assertEqual(mapping, {"spk_1": "김철수"})

    def test_non_string_is_empty(self):
        self.assertEqual(parse_speaker_mapping(None), {})
        self.assertEqual(parse_speaker_mapping(123), {})

    def test_zero_negative_and_huge_inputs(self):
        self.assertEqual(parse_speaker_mapping(""), {})
        self.assertEqual(parse_speaker_mapping("spk_0=이름"), {})
        self.assertEqual(parse_speaker_mapping("spk_1=" + "가" * 51), {})
        huge = "\n".join(f"spk_{i}=이름{i}" for i in range(1, 500))
        self.assertLessEqual(len(parse_speaker_mapping(huge)), 64)


class TestResolveAndApply(unittest.TestCase):
    def test_resolve_mapped_unmapped_and_passthrough(self):
        mapping = {"spk_1": "김철수"}
        self.assertEqual(resolve_speaker_name("spk_1", mapping), "김철수")
        self.assertEqual(resolve_speaker_name("spk:0", mapping), "김철수")
        self.assertEqual(resolve_speaker_name("spk_2", mapping), "spk_2")
        self.assertEqual(resolve_speaker_name("김철수", mapping), "김철수")

    def test_apply_replaces_speaker_and_keeps_label(self):
        segments = [
            {"speaker": "spk_1", "start_sec": 0.0, "end_sec": 1.0, "text": "안녕"},
            {"speaker": "spk_2", "start_sec": 1.0, "end_sec": 2.0, "text": "응"},
        ]
        out = apply_speaker_names_to_segments(segments, {"spk_1": "김철수"})
        self.assertEqual(out[0]["speaker"], "김철수")
        self.assertEqual(out[0]["speaker_label"], "spk_1")
        self.assertEqual(out[0]["text"], "안녕")
        # Unmapped segments are untouched (same object, no added keys).
        self.assertIs(out[1], segments[1])
        self.assertNotIn("speaker_label", out[1])
        # Input segments are never mutated.
        self.assertEqual(segments[0]["speaker"], "spk_1")

    def test_apply_empty_mapping_returns_input(self):
        segments = [{"speaker": "spk_1", "text": "a"}]
        self.assertIs(apply_speaker_names_to_segments(segments, {}), segments)


class TestCandidatesAndClause(unittest.TestCase):
    def test_candidates_from_participants_in_order(self):
        text = "새벼리: 김철수 대표, 이영희 대리\n외부: 박서연 팀장\n"
        candidates = speaker_candidates_from_participants(text)
        self.assertEqual(candidates, ["김철수 대표", "이영희 대리", "박서연 팀장"])

    def test_candidates_reject_bad_input(self):
        self.assertEqual(speaker_candidates_from_participants(""), [])
        self.assertEqual(speaker_candidates_from_participants(None), [])
        self.assertEqual(speaker_candidates_from_participants("줄바꿈 없는 문장"), [])

    def test_clause_binds_labels_and_lists_pending(self):
        clause = speaker_mapping_clause(
            {"spk_1": "김철수"}, ["김철수", "이영희"], ["spk_1", "spk_2"])
        self.assertIn("spk_1 → 김철수", clause)
        self.assertIn("spk_2", clause)
        self.assertIn("이영희", clause)
        self.assertEqual(speaker_mapping_clause({}, []), "")

    def test_format_round_trip(self):
        text = format_speaker_mapping({"spk_2": "이영희", "spk_1": "김철수"})
        self.assertEqual(text, "spk_1=김철수\nspk_2=이영희")
        self.assertEqual(parse_speaker_mapping(text),
                         {"spk_1": "김철수", "spk_2": "이영희"})


class TestSessionWiring(unittest.TestCase):
    def test_load_reads_stored_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _make_session(tmp)
            self.assertEqual(load_speaker_mapping(session), {})
            store_optional_inputs(session, None, None, None, "", "spk_1=김철수")
            self.assertEqual(load_speaker_mapping(session), {"spk_1": "김철수"})
            self.assertEqual(load_speaker_mapping(Path(tmp) / "s"),
                             {"spk_1": "김철수"})

    def test_bundle_carries_resolved_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _make_session(tmp)
            store_optional_inputs(
                session, speaker_mapping="spk_1=김철수", participants_text="새벼리: 김철수, 이영희")
            session.bundle_path.write_text("# 번들\n", encoding="utf-8")
            (session.session_dir / "transcription_bundle.json").write_text(
                json.dumps({"segments": [
                    {"speaker": "spk_1", "text": "a"},
                    {"speaker": "spk_2", "text": "b"},
                ]}), encoding="utf-8")
            self.assertTrue(refresh_session_inputs_bundle(session))
            bundle = session.bundle_path.read_text(encoding="utf-8")
            self.assertIn("### 화자 이름 대응 (`spk_N` → 실명)", bundle)
            self.assertIn("spk_1 → 김철수", bundle)
            self.assertIn("spk_2", bundle)
            # Refreshing again does not duplicate the section.
            self.assertTrue(refresh_session_inputs_bundle(session))
            reread = session.bundle_path.read_text(encoding="utf-8")
            self.assertEqual(reread.count("### 화자 이름 대응"), 1)

    def test_bundle_without_mapping_has_no_clause(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = _make_session(tmp)
            store_optional_inputs(session, "메모", None, None, "")
            session.bundle_path.write_text("# 번들\n", encoding="utf-8")
            (session.session_dir / "transcription_bundle.json").write_text(
                json.dumps({"segments": [{"text": "Synthetic transcript"}]}), encoding="utf-8")
            self.assertTrue(refresh_session_inputs_bundle(session))
            bundle = session.bundle_path.read_text(encoding="utf-8")
            self.assertNotIn("화자 이름 대응", bundle)

    def test_formatters_show_real_names(self):
        segments = [{"speaker": "spk_1", "start_sec": 5.0, "end_sec": 8.0,
                     "text": "합의합니다"}]
        mapping = {"spk_1": "김철수"}
        self.assertIn("김철수: 합의합니다",
                      format_transcript_text(segments, speaker_names=mapping))
        self.assertIn("김철수: 합의합니다",
                      format_transcript_srt(segments, speaker_names=mapping))
        # Default behaviour is unchanged without a mapping.
        self.assertIn("spk_1: 합의합니다", format_transcript_text(segments))
        self.assertIn("spk_1: 합의합니다", format_transcript_srt(segments))


if __name__ == "__main__":
    unittest.main()
