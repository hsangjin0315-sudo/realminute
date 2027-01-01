"""#309 rework: wording edits are not name corrections; promotion is per pair.

Blocking review concerns: (1) a short wording edit such as 진행한다→수행한다
must not be learned as a mishearing, even when repeated in another session;
(2) 홍길동→홍길순 (session A) and 홍길수→홍길순 (session B) must not jointly
confirm an entry — only a repeated identical pair promotes, and only that
pair becomes a confirmed hint.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import context
from realminute.context import GlossaryVocabularyProvider
from realminute.job import harvest_user_edit_glossary


def _glossary_env(store_dir: Path):
    return mock.patch.dict(os.environ, {
        "MINUTES_VOCAB_PROVIDER": "glossary",
        "MINUTES_GLOSSARY_DIR": str(store_dir),
    })


def _harvest(before: str, after: str, session: str):
    return harvest_user_edit_glossary(before, after, session)


class NameLikeFilterTest(unittest.TestCase):
    def test_predicate_pairs_are_not_name_corrections(self):
        self.assertFalse(context.is_name_like_correction("진행한다", "수행한다"))
        self.assertFalse(context.is_name_like_correction("합의함", "합의했음"))
        self.assertFalse(context.is_name_like_correction("본다", "먹다"))

    def test_names_and_terms_stay_learnable(self):
        self.assertTrue(context.is_name_like_correction("홍길동", "홍길순"))
        self.assertTrue(context.is_name_like_correction("박지성", "곽지성"))
        self.assertTrue(context.is_name_like_correction("아르곤", "아르곤국"))
        self.assertTrue(context.is_name_like_correction("가나다", "가나다(주)"))

    def test_close_prose_without_a_name_marker_is_not_learnable(self):
        for variant, canonical in (
            ("먼저", "우선"), ("그리고", "그러나"),
            ("조속히", "조용히"), ("명확히", "명료히"),
            ("before", "beforehand"), ("review", "reviewed"), ("Review", "Reviewed"),
        ):
            with self.subTest(variant=variant, canonical=canonical):
                self.assertFalse(context.is_name_like_correction(variant, canonical))

    def test_confirmed_glossary_term_supplies_positive_term_evidence(self):
        term = context.GlossaryEntry(canonical="argon", kind="용어")
        self.assertFalse(context.is_name_like_correction("argno", "argon"))
        self.assertTrue(context.is_name_like_correction("argno", "argon", known=[term]))
        term.status = "tentative"
        self.assertFalse(context.is_name_like_correction("argno", "argon", known=[term]))
        self.assertTrue(context.is_name_like_correction("NIDP", "NIDF"))

    def test_filter_rejects_empty_numeric_and_oversized_pairs(self):
        for variant, canonical in (
            ("", "홍길순"), ("홍길동", ""), ("-1", "1"), ("1234", "1235"),
            ("A" * 24 + "B", "A" * 24 + "C"),
            ("A" * 100_000, "A" * 99_999 + "B"),
        ):
            with self.subTest(lengths=(len(variant), len(canonical))):
                self.assertFalse(context.is_name_like_correction(variant, canonical))
        self.assertTrue(context.is_name_like_correction("A" * 23 + "B", "A" * 23 + "C"))

    def test_automatic_learning_keeps_explicit_term_markers_without_roles(self):
        for variant, canonical in (
            ("NIDP", "NIDF"), ("아르곤", "아르곤국"),
            ("가나다", "가나다(주)"), ("A" * 23 + "B", "A" * 23 + "C"),
        ):
            with self.subTest(variant=variant, canonical=canonical):
                self.assertEqual(context.extract_term_substitutions(
                    f"- {variant}\n", f"- {canonical}\n", require_name_context=True,
                ), [{"variant": variant, "canonical": canonical, "count": 1}])

    def test_automatic_learning_requires_an_unchanged_adjacent_role(self):
        for before, after in (
            ("- 홍길동 본부장 참석", "- 홍길순 본부장 참석"),
            ("- 팀장 홍길동 참석", "- 팀장 홍길순 참석"),
            ("| 홍길동 | 본부장 |", "| 홍길순 | 본부장 |"),
            ("- 홍길동 본부장.", "- 홍길순 본부장."),
        ):
            with self.subTest(before=before, after=after):
                self.assertEqual(context.extract_term_substitutions(
                    before, after, require_name_context=True,
                ), [{"variant": "홍길동", "canonical": "홍길순", "count": 1}])
        for before, after in (
            ("- 홍길동 본부장 참석", "- 홍길순 팀장 참석"),
            ("- 홍길동 참석", "- 홍길순 팀장 참석"),
            ("- 홍길동 본부장 참석", "- 홍길순 참석"),
            ("- 홍길동 참석 본부장 보고", "- 홍길순 참석 본부장 보고"),
        ):
            with self.subTest(before=before, after=after):
                self.assertEqual(context.extract_term_substitutions(
                    before, after, require_name_context=True,
                ), [])

    def test_automatic_learning_keeps_length_and_numeric_limits(self):
        for variant, canonical in (
            ("", "홍길순"), ("홍길동", ""), ("-1", "1"),
            ("A" * 24 + "B", "A" * 24 + "C"),
            ("A" * 100_000, "A" * 99_999 + "B"),
        ):
            with self.subTest(lengths=(len(variant), len(canonical))):
                self.assertEqual(context.extract_term_substitutions(
                    f"- {variant} 본부장\n", f"- {canonical} 본부장\n",
                    require_name_context=True,
                ), [])


class WordingEditLearnsNothingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _store(self):
        return context.GlossaryStore(self.base / "glossary")

    def _assert_no_learning_in_two_sessions(self, before, after):
        with _glossary_env(self.base / "glossary"):
            for session in ("sess-a", "sess-b"):
                report = _harvest(before, after, session)
                self.assertEqual(report.get("learned"), 0, report)
                self.assertEqual(self._store().load(include_retired=True), [])
                provider = GlossaryVocabularyProvider(self._store())
                self.assertEqual(provider.lookup_hints(), [])
                self.assertEqual(provider.lookup_terms(), [])

    def test_surname_shaped_adjective_never_learns_from_prose(self):
        for prefix, suffix in (
            ("", ""),
            ("## 참석자\n- 홍길동 본부장\n\n", ""),
            ("## 참석자\n- 공평한 팀장\n\n", ""),
            ("", "\n## 참석자\n- 공정한 본부장\n- 공평한 팀장\n"),
            ("- 홍길동 본부장 참석 후 ", ""),
        ):
            with self.subTest(prefix=prefix, suffix=suffix):
                before = prefix + "- 공정한 평가를 진행한다\n" + suffix
                after = prefix + "- 공평한 평가를 진행한다\n" + suffix
                self.assertEqual(context.extract_term_substitutions(before, after), [
                    {"variant": "공정한", "canonical": "공평한", "count": 1},
                ])
                self._assert_no_learning_in_two_sessions(before, after)

    def test_matching_participant_names_do_not_authorize_another_occurrence(self):
        participants = "## 참석자\n- 홍길동 본부장\n- 홍길순 팀장\n\n"
        before = participants + "- 홍길동 안건 검토\n"
        after = participants + "- 홍길순 안건 검토\n"
        self.assertEqual(context.extract_term_substitutions(before, after), [
            {"variant": "홍길동", "canonical": "홍길순", "count": 1},
        ])
        self._assert_no_learning_in_two_sessions(before, after)

    def test_confirmed_source_spelling_is_not_learned_even_with_a_role(self):
        self._store().upsert([
            context.GlossaryEntry(canonical="홍길동", kind="인물", aliases=["홍길수"]),
        ], "seed")
        original = self._store().load()[0].to_dict()
        with _glossary_env(self.base / "glossary"):
            for variant in ("홍길동", "홍길수"):
                for session in ("sess-a", "sess-b"):
                    self.assertEqual(_harvest(
                        f"- {variant} 본부장\n", "- 홍길순 본부장\n", session,
                    ).get("learned"), 0)
                    self.assertEqual(self._store().load()[0].to_dict(), original)

    def test_short_wording_edit_learns_nothing_even_when_repeated(self):
        """'검토를 진행한다'→'검토를 수행한다'는 짧은 토큰 치환이지만 문장
        다듬기라 배우지 않는다. 다른 세션에서 되풀이해도 확정되지 않는다."""
        before = "# 회의\n\n- 검토를 진행한다\n"
        after = "# 회의\n\n- 검토를 수행한다\n"
        self.assertEqual(
            context.extract_term_substitutions(before, after),
            [{"variant": "진행한다", "canonical": "수행한다", "count": 1}],
        )
        with _glossary_env(self.base / "glossary"):
            self.assertEqual(_harvest(before, after, "sess-a").get("learned"), 0)
            self.assertEqual(_harvest(before, after, "sess-b").get("learned"), 0)
            self.assertEqual(self._store().load(include_retired=True), [])

    def test_non_predicate_wording_edits_never_enter_the_store(self):
        for variant, canonical in (
            ("먼저", "우선"), ("그리고", "그러나"), ("또한", "그리고"),
            ("조속히", "조용히"), ("명확히", "명료히"),
            ("before", "beforehand"), ("review", "reviewed"), ("Review", "Reviewed"),
        ):
            with self.subTest(variant=variant, canonical=canonical):
                before = f"- 안건을 {variant} 검토한다\n"
                after = f"- 안건을 {canonical} 검토한다\n"
                self.assertEqual(context.extract_term_substitutions(before, after), [
                    {"variant": variant, "canonical": canonical, "count": 1},
                ])
                with _glossary_env(self.base / "glossary"):
                    self.assertEqual(_harvest(before, after, "sess-a"), {"learned": 0})
                    self.assertEqual(_harvest(before, after, "sess-b"), {"learned": 0})
                self.assertEqual(self._store().load(include_retired=True), [])

    def test_known_term_correction_reaches_pending_then_confirmed_hints(self):
        self._store().upsert([
            context.GlossaryEntry(canonical="argon", kind="용어"),
        ], "seed")
        with _glossary_env(self.base / "glossary"):
            self.assertEqual(_harvest("- argno\n", "- argon\n", "sess-a").get("learned"), 1)
            (entry,) = self._store().load()
            self.assertEqual(entry.status, "confirmed")
            self.assertEqual(entry.misheard, [])
            self.assertEqual(entry.evidence["pending_variants"]["argno"]["user_edit_sessions"], ["sess-a"])
            self.assertEqual(_harvest("- argno\n", "- argon\n", "sess-b").get("learned"), 1)
        (entry,) = self._store().load()
        self.assertEqual(entry.misheard, ["argno"])
        self.assertEqual(
            [(h["variant"], h["status"]) for h in GlossaryVocabularyProvider(self._store()).lookup_hints()],
            [("argno", "confirmed")],
        )


class PerPairPromotionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _store(self):
        return context.GlossaryStore(self.base / "glossary")

    def test_only_role_adjacent_replacements_contribute_to_the_pair(self):
        before = "- 홍길동 본부장 참석\n- 홍길동 안건 검토\n"
        after = "- 홍길순 본부장 참석\n- 홍길순 안건 검토\n"
        self.assertEqual(context.extract_term_substitutions(before, after), [
            {"variant": "홍길동", "canonical": "홍길순", "count": 2},
        ])
        self.assertEqual(context.extract_term_substitutions(
            before, after, require_name_context=True,
        ), [{"variant": "홍길동", "canonical": "홍길순", "count": 1}])
        with _glossary_env(self.base / "glossary"):
            self.assertEqual(_harvest(before, after, "sess-a").get("learned"), 1)
        (entry,) = self._store().load()
        self.assertEqual(entry.status, "tentative")
        self.assertEqual(entry.weight, 1)
        self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["sess-a"]})

    def test_different_pairs_do_not_jointly_promote(self):
        """같은 표준어를 둔 서로 다른 쌍은 합쳐져도 미확정으로 남는다.
        같은 쌍이 되풀이될 때만 확정되고, 그때 확정 힌트가 되는 것은
        되풀이된 쌍뿐이다."""
        a_before = "## 참석\n- 홍길동 본부장 참석\n"
        a_after = "## 참석\n- 홍길순 본부장 참석\n"
        b_before = "## 참석\n- 홍길수 본부장 참석\n"
        b_after = "## 참석\n- 홍길순 본부장 참석\n"
        with _glossary_env(self.base / "glossary"):
            self.assertEqual(_harvest(a_before, a_after, "sess-a").get("learned"), 1)
            (entry,) = self._store().load(include_retired=True)
            self.assertEqual(entry.status, "tentative")

            self.assertEqual(_harvest(b_before, b_after, "sess-b").get("learned"), 1)
            (entry,) = self._store().load(include_retired=True)
            self.assertEqual(entry.status, "tentative")
            self.assertEqual(
                GlossaryVocabularyProvider(self._store()).lookup_hints(), [])

            # 같은 쌍(홍길동→홍길순)이 다른 세션에서 되풀이되면 확정된다.
            self.assertEqual(_harvest(a_before, a_after, "sess-c").get("learned"), 1)
            (entry,) = self._store().load(include_retired=True)
            self.assertEqual(entry.status, "confirmed")
            self.assertEqual(entry.misheard, ["홍길동"])
            hints = GlossaryVocabularyProvider(self._store()).lookup_hints()
            self.assertEqual(
                [(h["variant"], h["canonical"], h["status"]) for h in hints],
                [("홍길동", "홍길순", "confirmed")])

    def test_singleton_pair_promotes_on_its_own_repeat(self):
        """한 번만 본 쌍은 보류되었다가, 그 쌍이 되풀이되면 그때 확정 힌트에 오른다."""
        a_before = "## 참석\n- 홍길동 본부장 참석\n"
        a_after = "## 참석\n- 홍길순 본부장 참석\n"
        b_before = "## 참석\n- 홍길수 본부장 참석\n"
        b_after = "## 참석\n- 홍길순 본부장 참석\n"
        with _glossary_env(self.base / "glossary"):
            _harvest(a_before, a_after, "sess-a")
            _harvest(b_before, b_after, "sess-b")
            _harvest(a_before, a_after, "sess-c")
            _harvest(b_before, b_after, "sess-d")
            (entry,) = self._store().load(include_retired=True)
            self.assertEqual(entry.status, "confirmed")
            self.assertEqual(sorted(entry.misheard), ["홍길동", "홍길수"])

    def _review(self, variant, session):
        self._store().upsert([
            context.GlossaryEntry(
                canonical="홍길순", kind="용어", misheard=[variant], status="tentative",
                evidence={"origin": "review", "session": session},
            ),
        ], "learned")

    def _human_edit(self, variant, session):
        report = _harvest(f"- {variant} 본부장 참석\n", "- 홍길순 본부장 참석\n", session)
        self.assertEqual(report.get("learned"), 1, report)

    def _write_stored_entry(self, variants, evidence):
        # Write the old serialized shape directly; upsert would initialize new evidence.
        entry = context.GlossaryEntry(
            canonical="홍길순", kind="용어", misheard=variants,
            source="learned", status="tentative", evidence=evidence,
        )
        store = self._store()
        store.dir.mkdir(parents=True, exist_ok=True)
        (store.dir / context.GLOSSARY_FILE).write_text(
            json.dumps(entry.to_dict(), ensure_ascii=False) + "\n", encoding="utf-8",
        )

    def test_model_observations_do_not_count_as_human_repetition(self):
        with _glossary_env(self.base / "glossary"):
            self._review("홍길동", "model-a")
            (entry,) = self._store().load()
            self.assertEqual(entry.evidence.get("variant_sessions", {}), {})
            self._human_edit("홍길동", "human-b")
            (entry,) = self._store().load()
            self.assertEqual(entry.status, "tentative")
            self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["human-b"]})
            self.assertEqual(GlossaryVocabularyProvider(self._store()).lookup_hints(), [])
            self._review("홍길동", "model-c")
            self._human_edit("홍길동", "human-b")
            (entry,) = self._store().load()
            self.assertEqual(entry.status, "tentative")
            self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["human-b"]})
            self._human_edit("홍길동", "human-d")
        (entry,) = self._store().load()
        self.assertEqual(entry.status, "confirmed")
        self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["human-b", "human-d"]})

    def test_model_only_variant_stays_pending_after_another_pair_promotes(self):
        with _glossary_env(self.base / "glossary"):
            self._human_edit("홍길동", "human-a")
            self._review("홍길수", "model-b")
            self._human_edit("홍길동", "human-c")
            (entry,) = self._store().load()
            self.assertEqual(entry.status, "confirmed")
            self.assertEqual(entry.misheard, ["홍길동"])
            self.assertEqual(entry.evidence["pending_variants"]["홍길수"]["user_edit_sessions"], [])
            self._human_edit("홍길수", "human-d")
            (entry,) = self._store().load()
            self.assertEqual(entry.misheard, ["홍길동"])
            self.assertEqual(entry.evidence["pending_variants"]["홍길수"]["user_edit_sessions"], ["human-d"])
            self._human_edit("홍길수", "human-e")
        (entry,) = self._store().load()
        self.assertEqual(sorted(entry.misheard), ["홍길동", "홍길수"])

    def test_legacy_single_pair_does_not_lend_history_to_a_new_pair(self):
        self._write_stored_entry(["홍길동"], {
            "origin": "user_edit", "session": "sess-a",
            "sessions": ["sess-a"], "user_edit_sessions": ["sess-a"],
        })
        with _glossary_env(self.base / "glossary"):
            self._human_edit("홍길수", "sess-b")
            (entry,) = self._store().load()
            self.assertEqual(entry.status, "tentative")
            self.assertEqual(entry.evidence["variant_sessions"], {
                "홍길동": ["sess-a"], "홍길수": ["sess-b"],
            })
            self.assertEqual(GlossaryVocabularyProvider(self._store()).lookup_hints(), [])
            self._human_edit("홍길수", "sess-b")
            self.assertEqual(self._store().load()[0].status, "tentative")
            self._human_edit("홍길동", "sess-c")
            (entry,) = self._store().load()
            self.assertEqual(entry.status, "confirmed")
            self.assertEqual(entry.misheard, ["홍길동"])
            self.assertEqual(entry.evidence["pending_variants"]["홍길수"]["user_edit_sessions"], ["sess-b"])
            self._human_edit("홍길수", "sess-d")
        (entry,) = self._store().load()
        self.assertEqual(sorted(entry.misheard), ["홍길동", "홍길수"])

    def test_legacy_single_pair_keeps_attributable_human_history(self):
        self._write_stored_entry(["홍길동"], {
            "origin": "user_edit", "session": "sess-a", "user_edit_sessions": ["sess-a"],
        })
        with _glossary_env(self.base / "glossary"):
            self._human_edit("홍길동", "sess-b")
        (entry,) = self._store().load()
        self.assertEqual(entry.status, "confirmed")
        self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["sess-a", "sess-b"]})

    def test_legacy_aggregate_history_is_not_assigned_to_multiple_pairs(self):
        self._write_stored_entry(["홍길동", "홍길수"], {
            "origin": "user_edit", "session": "sess-b",
            "user_edit_sessions": ["sess-a", "sess-b"],
        })
        with _glossary_env(self.base / "glossary"):
            self._human_edit("홍길동", "sess-c")
            (entry,) = self._store().load()
            self.assertEqual(entry.status, "tentative")
            self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["sess-c"]})
            self._review("홍길수", "model-d")
            self._human_edit("홍길수", "sess-e")
            (entry,) = self._store().load()
            self.assertEqual(entry.status, "tentative")
            self.assertEqual(entry.evidence["variant_sessions"], {
                "홍길동": ["sess-c"], "홍길수": ["sess-e"],
            })
            self._human_edit("홍길동", "sess-f")
        (entry,) = self._store().load()
        self.assertEqual(entry.status, "confirmed")
        self.assertEqual(entry.misheard, ["홍길동"])
        self.assertEqual(entry.evidence["pending_variants"]["홍길수"]["user_edit_sessions"], ["sess-e"])

    def test_empty_migrated_map_does_not_reassign_legacy_history_after_reload(self):
        self._write_stored_entry(["홍길동", "홍길수"], {
            "origin": "user_edit", "session": "sess-b",
            "user_edit_sessions": ["sess-a", "sess-b"],
        })
        with _glossary_env(self.base / "glossary"):
            self._review("홍길수", "model-c")
            (entry,) = self._store().load()
            self.assertEqual(entry.evidence["variant_sessions"], {})
            self._human_edit("홍길동", "sess-d")
        (entry,) = self._store().load()
        self.assertEqual(entry.status, "tentative")
        self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["sess-d"]})

    def test_saved_model_pair_evidence_is_removed_before_human_promotion(self):
        self._write_stored_entry(["홍길동"], {
            "origin": "review", "session": "model-a", "sessions": ["model-a"],
            "variant_sessions": {"홍길동": ["model-a"]},
        })
        with _glossary_env(self.base / "glossary"):
            self._human_edit("홍길동", "human-b")
            (entry,) = self._store().load()
            self.assertEqual(entry.status, "tentative")
            self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["human-b"]})
            self._human_edit("홍길동", "human-c")
        (entry,) = self._store().load()
        self.assertEqual(entry.status, "confirmed")
        self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["human-b", "human-c"]})

    def test_saved_mixed_evidence_keeps_only_distinct_human_sessions(self):
        self._write_stored_entry(["홍길동"], {
            "origin": "review", "session": "model-a",
            "user_edit_sessions": ["human-b", "human-b"],
            "variant_sessions": {"홍길동": ["model-a", "human-b", "human-b"]},
        })
        with _glossary_env(self.base / "glossary"):
            self._human_edit("홍길동", "human-b")
            (entry,) = self._store().load()
            self.assertEqual(entry.status, "tentative")
            self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["human-b"]})
            self._human_edit("홍길동", "human-c")
        (entry,) = self._store().load()
        self.assertEqual(entry.status, "confirmed")
        self.assertEqual(entry.evidence["variant_sessions"], {"홍길동": ["human-b", "human-c"]})

    def test_rename_match_does_not_count_a_different_target_as_the_same_pair(self):
        self._store().upsert([
            context.GlossaryEntry(
                canonical="홍길순", kind="용어", aliases=["홍길수"], misheard=["홍길동"],
                status="tentative", evidence={"origin": "user_edit", "session": "sess-a"},
            ),
        ], "learned")
        self._store().upsert([
            context.GlossaryEntry(
                canonical="홍길수", kind="용어", aliases=["홍길순"], misheard=["홍길동"],
                status="tentative", evidence={"origin": "user_edit", "session": "sess-b"},
            ),
        ], "learned")
        (entry,) = self._store().load()
        self.assertEqual(entry.canonical, "홍길순")
        self.assertEqual(entry.status, "tentative")
        self.assertEqual(entry.evidence["variant_sessions"], {
            "홍길수": ["sess-a"], "홍길동": ["sess-a"],
        })


if __name__ == "__main__":
    unittest.main()
