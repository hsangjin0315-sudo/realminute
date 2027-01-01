"""#310: confirmation is independent of source rank; retirement is not."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from realminute.context import GlossaryEntry, GlossaryStore, GlossaryVocabularyProvider
from realminute_connect.adapter import InvalidInput
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter, _merge_record


@pytest.fixture()
def kb(tmp_path):
    root = tmp_path / "wiki"
    root.mkdir()
    return root


def _records(shared: Path) -> list[dict]:
    return [json.loads(line) for line in (shared / "glossary.jsonl").read_text(
        encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.parametrize("legacy_source", ["user", "manual"])
def test_default_relearn_confirms_migrated_higher_rank_term(kb, tmp_path, legacy_source):
    shared = tmp_path / "shared-glossary"
    legacy = kb / ".realminute" / "vocabulary.jsonl"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({
        "canonical": "SyntheticTerm", "kind": "term", "source": legacy_source,
        "aliases": ["SyntheticAlias"], "misheard": ["SyntheticMisheard"],
        "project_ids": ["synthetic-project"],
    }) + "\n", encoding="utf-8")
    backup = legacy.read_bytes()
    backup_mtime = legacy.stat().st_mtime_ns
    adapter = MarkdownFolderAdapter(kb, glossary_dir=shared)
    provider = GlossaryVocabularyProvider(GlossaryStore(shared), None)
    expected_entry = {
        "canonical": "SyntheticTerm", "kind": "term", "aliases": ["SyntheticAlias"],
        "misheard": ["SyntheticMisheard"], "project_ids": ["synthetic-project"],
    }

    assert adapter.vocabulary(include_misheard=True)["entries"] == [expected_entry]
    (tentative,) = _records(shared)
    assert (tentative["canonical"], tentative["kind"], tentative["source"],
            tentative["status"]) == ("SyntheticTerm", "용어", legacy_source, "tentative")
    assert tentative["aliases"] == ["SyntheticAlias"]
    assert provider.lookup_terms() == []

    assert adapter.vocabulary_learn([
        {"canonical": "SyntheticTerm", "kind": "term"},
    ]) == {"accepted": 1, "rejected": []}
    (confirmed,) = _records(shared)
    assert confirmed == {**tentative, "status": "confirmed"}
    assert adapter.vocabulary(include_misheard=True)["entries"] == [expected_entry]
    assert provider.lookup_terms() == ["SyntheticTerm", "SyntheticAlias"]
    confirmed_bytes = (shared / "glossary.jsonl").read_bytes()

    # Reopening, lost-marker migration and repeated learns must preserve the
    # single confirmed identity, its metadata and the untouched legacy backup.
    for lose_marker in (False, True):
        if lose_marker:
            (kb / ".realminute" / "vocabulary.migrated.json").unlink()
        reloaded = MarkdownFolderAdapter(kb, glossary_dir=shared)
        assert reloaded.vocabulary(include_misheard=True)["entries"] == [expected_entry]
        assert reloaded.vocabulary_learn([
            {"canonical": "SyntheticTerm", "kind": "term"},
        ]) == {"accepted": 1, "rejected": []}
        assert _records(shared) == [confirmed]
        assert (shared / "glossary.jsonl").read_bytes() == confirmed_bytes
        fresh_provider = GlossaryVocabularyProvider(GlossaryStore(shared), None)
        assert fresh_provider.lookup_terms() == ["SyntheticTerm", "SyntheticAlias"]
        assert legacy.read_bytes() == backup
        assert legacy.stat().st_mtime_ns == backup_mtime

    with pytest.raises(InvalidInput, match="limit must be an integer"):
        adapter.vocabulary(limit=-1)
    assert adapter.vocabulary(limit=0)["entries"] == []
    assert adapter.vocabulary(limit=10 ** 100, include_misheard=True)["entries"] == [expected_entry]
    with pytest.raises(InvalidInput, match="limit must be an integer"):
        adapter.vocabulary(limit="invalid")
    with pytest.raises(InvalidInput, match="unknown source"):
        adapter.vocabulary_learn([
            {"canonical": "RejectedSyntheticTerm", "kind": "term"},
        ], source="invalid")
    assert (shared / "glossary.jsonl").read_bytes() == confirmed_bytes
    assert legacy.read_bytes() == backup
    assert legacy.stat().st_mtime_ns == backup_mtime


@pytest.mark.parametrize("stored_source", ["user", "manual"])
def test_default_relearn_revives_higher_rank_retired_term(kb, tmp_path, stored_source):
    shared = tmp_path / "shared-glossary"
    store = GlossaryStore(shared)
    store.upsert([GlossaryEntry(
        canonical="SyntheticTerm", kind="용어", aliases=["SyntheticAlias"],
        misheard=["StoredMisheard"], projects=["stored-project"], status="retired",
        evidence={"note": "Synthetic retained evidence"}, weight=7.0,
    )], stored_source)
    (retired,) = _records(shared)
    provider = GlossaryVocabularyProvider(store, None)
    adapter = MarkdownFolderAdapter(kb, glossary_dir=shared)
    assert adapter.vocabulary()["entries"] == []
    assert provider.lookup_terms() == []

    # Learning via the stored alias exercises rename matching too: a lower
    # source may confirm the entry but must keep the existing canonical.
    assert adapter.vocabulary_learn([{
        "canonical": "SyntheticAlias", "kind": "term", "aliases": ["NewSyntheticAlias"],
        "misheard": ["NewMisheard"], "project_ids": ["new-project"],
    }]) == {"accepted": 1, "rejected": []}
    (confirmed,) = _records(shared)
    assert confirmed == {
        **retired, "status": "confirmed", "aliases": ["SyntheticAlias", "NewSyntheticAlias"],
        "misheard": ["StoredMisheard", "NewMisheard"],
        "projects": ["stored-project", "new-project"],
        "project_ids": ["stored-project", "new-project"],
    }
    assert provider.lookup_terms() == ["SyntheticTerm", "SyntheticAlias", "NewSyntheticAlias"]
    reloaded = MarkdownFolderAdapter(kb, glossary_dir=shared)
    assert [entry["canonical"] for entry in reloaded.vocabulary()["entries"]] == ["SyntheticTerm"]
    assert _records(shared) == [confirmed]


@pytest.mark.parametrize("old_source,incoming_source,expected_status", [
    ("user", "learned", "confirmed"),
    ("manual", "learned", "confirmed"),
    ("user", "user", "retired"),
    ("manual", "manual", "retired"),
    ("manual", "user", "retired"),
])
def test_retirement_still_requires_equal_or_higher_source_rank(
    old_source, incoming_source, expected_status,
):
    slot = {
        "canonical": "SyntheticTerm", "kind": "용어", "source": old_source,
        "status": "confirmed", "aliases": ["StoredAlias"], "misheard": ["StoredMisheard"],
        "projects": ["stored-project"], "evidence": {"stored": True}, "weight": 2.0,
    }
    # Retirement is an internal merge policy: vocabulary_learn always supplies
    # confirmed, so exercise the same helper directly for incoming retirement.
    _merge_record(slot, {
        "canonical": "SyntheticTerm", "kind": "용어", "source": incoming_source,
        "status": "retired", "aliases": ["IncomingAlias"], "misheard": ["IncomingMisheard"],
        "project_ids": ["incoming-project"], "evidence": {"incoming": True}, "weight": 5.0,
    })
    assert slot["status"] == expected_status
    assert slot["source"] == (incoming_source if expected_status == "retired" else old_source)
    assert (slot["canonical"], slot["kind"]) == ("SyntheticTerm", "용어")
    assert slot["aliases"] == ["StoredAlias", "IncomingAlias"]
    assert slot["misheard"] == ["StoredMisheard", "IncomingMisheard"]
    assert slot["projects"] == slot["project_ids"] == ["stored-project", "incoming-project"]
    assert slot["evidence"] == {"stored": True, "incoming": True}
    assert slot["weight"] == 5.0
