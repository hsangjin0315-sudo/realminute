"""#310: the connector and the engine share one glossary.jsonl.

The connector's vocabulary/vocabulary_learn read and write the engine's store
(glossary.jsonl, Korean kinds, "projects") instead of .realminute/vocabulary.jsonl.
The connector still speaks English kinds, accepts both on input, validates source,
migrates the legacy file once as tentative, and writes under the shared file lock.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from realminute_connect.adapter import InvalidInput
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def kb(tmp_path):
    _write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    _write(tmp_path, "knowledge/shared.md", "# SharedTermXYZ\n\nbody\n")
    return tmp_path


def _glossary_lines(kb: Path) -> list[dict]:
    path = kb / ".realminute" / "glossary.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_learn_writes_engine_line_format(kb):
    ad = MarkdownFolderAdapter(kb)
    res = ad.vocabulary_learn([{"canonical": "김하늘", "kind": "person",
                                "aliases": ["KH"], "misheard": ["김하눌"],
                                "project_ids": ["alpha"]}])
    assert res == {"accepted": 1, "rejected": []}
    (rec,) = _glossary_lines(kb)
    assert rec["canonical"] == "김하늘"
    assert rec["kind"] == "인물"
    assert rec["aliases"] == ["KH"] and rec["misheard"] == ["김하눌"]
    assert rec["project_ids"] == ["alpha"] and rec["projects"] == ["alpha"]
    assert rec["source"] == "learned" and rec["status"] == "confirmed"
    assert not (kb / ".realminute" / "vocabulary.jsonl").exists()


def test_engine_lines_are_reported_with_english_kinds(kb):
    _write(kb, ".realminute/glossary.jsonl",
           json.dumps({"canonical": "엔진용어", "kind": "용어", "aliases": ["EY"],
                       "misheard": [], "projects": ["alpha"], "source": "seed",
                       "status": "confirmed", "evidence": {}, "weight": 0.0}) + "\n")
    ad = MarkdownFolderAdapter(kb)
    merged = {e["canonical"]: e for e in ad.vocabulary(include_misheard=True)["entries"]}
    assert merged["엔진용어"]["kind"] == "term"
    assert merged["엔진용어"]["project_ids"] == ["alpha"]
    by_project = {e["canonical"] for e in ad.vocabulary(project_id="alpha")["entries"]}
    assert "엔진용어" in by_project


def test_retired_engine_lines_stay_hidden(kb):
    _write(kb, ".realminute/glossary.jsonl",
           json.dumps({"canonical": "낡은용어", "kind": "용어", "aliases": [],
                       "misheard": [], "projects": [], "source": "learned",
                       "status": "retired"}) + "\n")
    assert "낡은용어" not in {e["canonical"]
                             for e in MarkdownFolderAdapter(kb).vocabulary()["entries"]}


def test_learn_accepts_korean_kinds_and_rejects_unknown(kb):
    ad = MarkdownFolderAdapter(kb)
    res = ad.vocabulary_learn([{"canonical": "기관명", "kind": "기관"},
                               {"canonical": "X", "kind": "spaceship"}])
    assert res["accepted"] == 1 and len(res["rejected"]) == 1
    (rec,) = _glossary_lines(kb)
    assert (rec["canonical"], rec["kind"]) == ("기관명", "기관")
    assert {"canonical": "기관명", "kind": "organization", "aliases": [],
            "misheard": []} in ad.vocabulary(include_misheard=True)["entries"]


@pytest.mark.parametrize("source", ["seed", "learned", "user", "manual"])
def test_learn_accepts_known_sources(kb, source):
    ad = MarkdownFolderAdapter(kb)
    res = ad.vocabulary_learn([{"canonical": f"Term-{source}", "kind": "term"}], source=source)
    assert res["accepted"] == 1
    assert _glossary_lines(kb)[0]["source"] == source


def test_learn_rejects_unknown_source_without_partial_write(kb):
    ad = MarkdownFolderAdapter(kb)
    before = _glossary_lines(kb)
    with pytest.raises(InvalidInput):
        ad.vocabulary_learn([{"canonical": "Good", "kind": "term"}], source="bogus")
    with pytest.raises(InvalidInput):
        ad.vocabulary_learn([{"canonical": "Good", "kind": "term"}], source="")
    assert _glossary_lines(kb) == before


def test_legacy_file_migrates_once_as_tentative_and_stays(kb):
    legacy = kb / ".realminute" / "vocabulary.jsonl"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps({"canonical": "옛용어", "kind": "term", "source": "learned",
                    "aliases": ["OY"], "misheard": ["옛용어오타"],
                    "project_ids": ["alpha"]}) + "\n", encoding="utf-8")
    ad = MarkdownFolderAdapter(kb)
    merged = {e["canonical"]: e for e in ad.vocabulary(include_misheard=True)["entries"]}
    assert merged["옛용어"]["kind"] == "term"
    assert merged["옛용어"]["project_ids"] == ["alpha"]
    (rec,) = _glossary_lines(kb)
    assert rec["kind"] == "용어" and rec["status"] == "tentative"
    assert rec["aliases"] == ["OY"] and rec["misheard"] == ["옛용어오타"]
    assert legacy.exists()  # backup is kept, not deleted
    MarkdownFolderAdapter(kb).vocabulary()
    assert len(_glossary_lines(kb)) == 1  # second read migrates nothing more


def test_migration_does_not_overwrite_confirmed(kb):
    _write(kb, ".realminute/glossary.jsonl",
           json.dumps({"canonical": "김하늘", "kind": "인물", "aliases": ["KH"],
                       "misheard": [], "projects": [], "source": "seed",
                       "status": "confirmed"}) + "\n")
    legacy = kb / ".realminute" / "vocabulary.jsonl"
    legacy.write_text(
        json.dumps({"canonical": "김하늘", "kind": "person", "source": "learned",
                    "aliases": [], "misheard": ["김하눌"]}) + "\n", encoding="utf-8")
    ad = MarkdownFolderAdapter(kb)
    migrated = {e["canonical"]: e for e in ad.vocabulary(include_misheard=True)["entries"]}
    assert migrated["김하늘"]["misheard"] == []
    # Only an explicit confirmed write may activate the migrated candidate.
    ad.vocabulary_learn([{"canonical": "김하늘", "kind": "person", "misheard": ["김하눌"]}])
    merged = {e["canonical"]: e for e in ad.vocabulary(include_misheard=True)["entries"]}
    assert merged["김하늘"]["misheard"] == ["김하눌"]
    confirmed = [rec for rec in _glossary_lines(kb) if rec["status"] == "confirmed"]
    assert len(confirmed) == 1 and confirmed[0]["aliases"] == ["KH"]


def test_writes_take_the_shared_file_lock(kb):
    ad = MarkdownFolderAdapter(kb)
    assert not (kb / ".realminute" / "glossary.lock").exists()
    ad.vocabulary_learn([{"canonical": "Locked", "kind": "term"}])
    assert (kb / ".realminute" / "glossary.lock").exists()


def test_explicit_glossary_dir_is_shared(kb, tmp_path):
    shared = tmp_path / "shared-glossary"
    ad = MarkdownFolderAdapter(kb, glossary_dir=shared)
    assert ad._vocab_file == shared / "glossary.jsonl"
    ad.vocabulary_learn([{"canonical": "SharedTerm", "kind": "term"}])
    assert (shared / "glossary.jsonl").exists()
    assert not (kb / ".realminute" / "glossary.jsonl").exists()
    # The engine side of the same directory sees the entry.
    lines = (shared / "glossary.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0])["kind"] == "용어"


def test_vocabulary_limit_edges(kb):
    ad = MarkdownFolderAdapter(kb)
    ad.vocabulary_learn([{"canonical": "EdgeTerm", "kind": "term"}])
    with pytest.raises(InvalidInput):
        ad.vocabulary(limit=-5)
    assert len(ad.vocabulary(limit=10 ** 9)["entries"]) >= 1


def test_engine_and_connector_share_one_store(kb):
    ctx = pytest.importorskip("realminute.context")
    shared = kb / ".realminute"
    store = ctx.GlossaryStore(shared)
    store.upsert([ctx.GlossaryEntry(canonical="엔진용어", kind="용어",
                                    projects=["alpha"])], "seed")
    ad = MarkdownFolderAdapter(kb)
    assert "엔진용어" in {e["canonical"] for e in ad.vocabulary()["entries"]}
    ad.vocabulary_learn([{"canonical": "커넥터용어", "kind": "term"}])
    assert "커넥터용어" in {e.canonical for e in store.load()}
    provider = ctx.GlossaryVocabularyProvider(store, None)
    assert "커넥터용어" in provider.lookup_terms()
    assert not (kb / ".realminute" / "vocabulary.jsonl").exists()
