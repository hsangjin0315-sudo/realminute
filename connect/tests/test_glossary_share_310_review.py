"""#310 review regressions: one store at the engine's location, merged writes.

Covers the five blocking concerns Codex sent back: the default connector
resolves through MINUTES_GLOSSARY_DIR, learning merges identities (so a later
engine update retires the whole identity), read-only adapters still see legacy
vocabulary, migration is bound to its destination, and migration retries are
idempotent.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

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


def _glossary_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def test_default_adapter_uses_configured_glossary_dir(kb, tmp_path, monkeypatch):
    """Normal invocation (no --glossary-dir) shares the engine's configured store."""
    ctx = pytest.importorskip("realminute.context")
    shared = tmp_path / "engine-glossary"
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(shared))
    ad = MarkdownFolderAdapter(kb)
    assert ad._vocab_file == shared / "glossary.jsonl"
    ad.vocabulary_learn([{"canonical": "연결용어", "kind": "term"}])
    # The engine side of the same configured directory sees the entry.
    assert "연결용어" in ctx.GlossaryVocabularyProvider(
        ctx.GlossaryStore(shared), None).lookup_terms()
    # And the other direction: an engine-seeded term is visible to the default adapter.
    ctx.GlossaryStore(shared).upsert(
        [ctx.GlossaryEntry(canonical="엔진약속", kind="용어")], "seed")
    assert "엔진약속" in {e["canonical"] for e in MarkdownFolderAdapter(kb).vocabulary()["entries"]}
    assert not (kb / ".realminute" / "glossary.jsonl").exists()


def test_connector_learn_merges_identity_for_later_engine_retire(kb, tmp_path):
    """Learning an engine term keeps one line, so retiring that identity hides it everywhere."""
    ctx = pytest.importorskip("realminute.context")
    shared = tmp_path / "shared-glossary"
    shared.mkdir()
    store = ctx.GlossaryStore(shared)
    store.upsert([ctx.GlossaryEntry(canonical="하늘결제", kind="용어",
                                    aliases=["HK"], projects=["alpha"])], "seed")
    ad = MarkdownFolderAdapter(kb, glossary_dir=shared)
    ad.vocabulary_learn([{"canonical": "하늘결제", "kind": "term",
                           "misheard": ["하늘결재"], "project_ids": ["alpha"]}])
    lines = _glossary_lines(shared / "glossary.jsonl")
    assert [rec["canonical"] for rec in lines].count("하늘결제") == 1
    (rec,) = [r for r in lines if r["canonical"] == "하늘결제"]
    assert rec["status"] == "confirmed"  # learning does not demote the seed
    assert sorted(rec["misheard"]) == ["하늘결재"] and rec["aliases"] == ["HK"]
    # A later engine update retires the whole identity, on both sides.
    store.upsert([ctx.GlossaryEntry(canonical="하늘결제", kind="용어",
                                    status="retired")], "user")
    assert "하늘결제" not in ctx.GlossaryVocabularyProvider(store, None).lookup_terms()
    assert "하늘결제" not in {e["canonical"]
                             for e in MarkdownFolderAdapter(kb, glossary_dir=shared).vocabulary()["entries"]}


def test_read_only_adapter_shows_legacy_vocabulary_without_writing(kb):
    """A legacy-only knowledge base opened read-only still reports its terms."""
    _write(kb, ".realminute/vocabulary.jsonl",
           json.dumps({"canonical": "옛결제", "kind": "term",
                       "aliases": ["OY"], "misheard": []}) + "\n")
    ad = MarkdownFolderAdapter(kb, read_only=True)
    merged = {e["canonical"]: e for e in ad.vocabulary(include_misheard=True)["entries"]}
    assert merged["옛결제"]["kind"] == "term"
    assert merged["옛결제"]["aliases"] == ["OY"]
    assert not (kb / ".realminute" / "glossary.jsonl").exists()
    assert not (kb / ".realminute" / "vocabulary.migrated.json").exists()
    assert not (kb / ".realminute" / "glossary.lock").exists()


def test_read_only_hides_legacy_shadowed_by_retired(kb, tmp_path):
    """A legacy term retired on the shared store stays retired for readers."""
    _write(kb, ".realminute/vocabulary.jsonl",
           json.dumps({"canonical": "묽결제", "kind": "term"}) + "\n")
    shared = tmp_path / "shared-glossary"
    shared.mkdir()
    (shared / "glossary.jsonl").write_text(
        json.dumps({"canonical": "묽결제", "kind": "용어", "source": "seed",
                    "status": "retired"}) + "\n", encoding="utf-8")
    ad = MarkdownFolderAdapter(kb, read_only=True, glossary_dir=shared)
    assert "묽결제" not in {e["canonical"] for e in ad.vocabulary()["entries"]}


def test_migration_follows_changed_destination(kb, tmp_path):
    """Switching from the default destination to an explicit shared one migrates there too."""
    _write(kb, ".realminute/vocabulary.jsonl",
           json.dumps({"canonical": "이사 antecedent", "kind": "term"}) + "\n")
    MarkdownFolderAdapter(kb).vocabulary()  # migrates into <kb>/.realminute
    assert (kb / ".realminute" / "glossary.jsonl").exists()
    shared = tmp_path / "engine-glossary"
    MarkdownFolderAdapter(kb, glossary_dir=shared).vocabulary()
    lines = _glossary_lines(shared / "glossary.jsonl")
    assert [rec["canonical"] for rec in lines].count("이사 antecedent") == 1
    # The shared store now holds the migrated term for both sides.
    ctx = pytest.importorskip("realminute.context")
    assert "이사 antecedent" in {e.canonical for e in ctx.GlossaryStore(shared).load()}
    assert "이사 antecedent" in {e["canonical"] for e in
                                 MarkdownFolderAdapter(kb, glossary_dir=shared).vocabulary()["entries"]}


def test_migration_retry_after_marker_loss_is_idempotent(kb):
    """Losing the marker (crash after the merge) retries without duplicating."""
    _write(kb, ".realminute/vocabulary.jsonl",
           json.dumps({"canonical": "반복용어", "kind": "term",
                       "misheard": ["반복오타"]}) + "\n")
    MarkdownFolderAdapter(kb).vocabulary()
    (kb / ".realminute" / "vocabulary.migrated.json").unlink()
    MarkdownFolderAdapter(kb).vocabulary()
    lines = _glossary_lines(kb / ".realminute" / "glossary.jsonl")
    assert [rec["canonical"] for rec in lines].count("반복용어") == 1


def test_concurrent_migration_writes_once(kb):
    """Adapters racing the same legacy file migrate it exactly once."""
    _write(kb, ".realminute/vocabulary.jsonl",
           json.dumps({"canonical": "경합용어", "kind": "term"}) + "\n")
    errors: list = []

    def migrate():
        try:
            MarkdownFolderAdapter(kb).vocabulary()
        except Exception as exc:  # noqa: BLE001 - collected and re-raised below
            errors.append(exc)

    threads = [threading.Thread(target=migrate) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    lines = _glossary_lines(kb / ".realminute" / "glossary.jsonl")
    assert [rec["canonical"] for rec in lines].count("경합용어") == 1
