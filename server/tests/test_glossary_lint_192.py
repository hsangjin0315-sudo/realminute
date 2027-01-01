"""#192: `lint`는 미확정 항목의 별칭 때문에 확정 씨앗·사용자 항목을 내리지 않는다.

충돌 보고는 그대로 남기되, 미확정이 낀 충돌에서는 확정된 씨앗·사용자
항목의 `status`를 건드리지 않는다. 확정끼리의 충돌(씨앗 대 씨앗)은
예전대로 양쪽을 내린다.
"""
from __future__ import annotations


def _store(tmp_path, name="gloss"):
    from realminute.context import GlossaryStore

    store_dir = tmp_path / name
    store_dir.mkdir(parents=True, exist_ok=True)
    return GlossaryStore(store_dir)


def test_lint_keeps_confirmed_seed_against_tentative_alias(tmp_path):
    from realminute.context import GlossaryEntry, GlossaryVocabularyProvider

    store = _store(tmp_path)
    store.upsert(
        [GlossaryEntry(canonical="SeedTerm", kind="용어",
                       aliases=["shared-alias"])], "seed")
    store.upsert(
        [GlossaryEntry(canonical="LearnedOther", kind="용어",
                       aliases=["shared-alias"], status="tentative",
                       evidence={"session": "s", "origin": "review"})],
        "learned")
    report = store.lint()
    assert len(report["conflicts"]) == 1
    by_canon = {e.canonical: e.status
                for e in store.load(include_retired=True)}
    assert by_canon["SeedTerm"] == "confirmed"
    assert "SeedTerm" in GlossaryVocabularyProvider(store).lookup_terms()


def test_lint_keeps_confirmed_user_against_tentative_alias(tmp_path):
    from realminute.context import GlossaryEntry

    store = _store(tmp_path)
    store.upsert(
        [GlossaryEntry(canonical="UserTerm", kind="용어",
                       aliases=["shared-alias"])], "user")
    store.upsert(
        [GlossaryEntry(canonical="LearnedOther", kind="용어",
                       aliases=["shared-alias"], status="tentative",
                       evidence={"session": "s", "origin": "review"})],
        "learned")
    report = store.lint()
    assert len(report["conflicts"]) == 1
    by_canon = {e.canonical: e.status
                for e in store.load(include_retired=True)}
    assert by_canon["UserTerm"] == "confirmed"


def test_lint_still_demotes_confirmed_seed_conflict(tmp_path):
    from realminute.context import GlossaryEntry

    store = _store(tmp_path)
    store.upsert(
        [GlossaryEntry(canonical="SeedA", kind="기관",
                       aliases=["니드프"])], "seed")
    store.upsert(
        [GlossaryEntry(canonical="SeedB", kind="기관",
                       aliases=["니드프"])], "seed")
    report = store.lint()
    assert len(report["conflicts"]) == 1
    assert {e.status for e in store.load()} == {"tentative"}
