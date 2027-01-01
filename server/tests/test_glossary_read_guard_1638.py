"""Unreadable glossary storage is never replaced by a later write."""
from __future__ import annotations

import os

import pytest


def _store(tmp_path, name="gloss"):
    from realminute.context import GlossaryStore

    store_dir = tmp_path / name
    store_dir.mkdir(parents=True, exist_ok=True)
    return GlossaryStore(store_dir)


def _needs_unreadable_file():
    if os.geteuid() == 0:
        pytest.skip("permission bits do not block reads for root")


def test_unreadable_store_blocks_upsert_without_replacing(tmp_path):
    from realminute.context import GlossaryEntry

    _needs_unreadable_file()
    store = _store(tmp_path)
    store.upsert([GlossaryEntry(canonical="KeepMe", kind="용어")], "seed")
    target = store._path("glossary.jsonl")
    before = target.read_bytes()
    target.chmod(0o000)
    try:
        assert store.load() == []
        with pytest.raises(OSError):
            store.upsert([GlossaryEntry(canonical="NewTerm", kind="용어")], "learned")
    finally:
        target.chmod(0o644)
    assert target.read_bytes() == before
    assert [e.canonical for e in store.load(include_retired=True)] == ["KeepMe"]


def test_unreadable_store_blocks_lint_without_replacing(tmp_path):
    from realminute.context import GlossaryEntry

    _needs_unreadable_file()
    store = _store(tmp_path)
    store.upsert([GlossaryEntry(canonical="KeepMe", kind="용어")], "seed")
    target = store._path("glossary.jsonl")
    before = target.read_bytes()
    target.chmod(0o000)
    try:
        with pytest.raises(OSError):
            store.lint()
    finally:
        target.chmod(0o644)
    assert target.read_bytes() == before


def test_unreadable_store_blocks_learn_without_replacing(tmp_path):
    from realminute.context import GlossaryEntry, GlossaryVocabularyProvider

    _needs_unreadable_file()
    store = _store(tmp_path)
    store.upsert([GlossaryEntry(canonical="KeepMe", kind="용어")], "seed")
    target = store._path("glossary.jsonl")
    before = target.read_bytes()
    target.chmod(0o000)
    try:
        with pytest.raises(OSError):
            GlossaryVocabularyProvider(store).learn(
                [GlossaryEntry(canonical="NewTerm", kind="용어")], "learned"
            )
    finally:
        target.chmod(0o644)
    assert target.read_bytes() == before


def test_unreadable_store_blocks_touch_used_without_replacing(tmp_path):
    from realminute.context import GlossaryEntry

    _needs_unreadable_file()
    store = _store(tmp_path)
    store.upsert([GlossaryEntry(canonical="KeepMe", kind="용어")], "seed")
    target = store._path("glossary.jsonl")
    before = target.read_bytes()
    target.chmod(0o000)
    try:
        with pytest.raises(OSError):
            store.touch_used(["deadbeefcafe"])
    finally:
        target.chmod(0o644)
    assert target.read_bytes() == before


def test_malformed_line_survives_upsert_and_lint(tmp_path):
    from realminute.context import GlossaryEntry

    store = _store(tmp_path)
    store.upsert([GlossaryEntry(canonical="KeepMe", kind="용어")], "seed")
    target = store._path("glossary.jsonl")
    with open(target, "ab") as handle:
        handle.write(b"NOT-A-RECORD-TORN\n")
    store.upsert([GlossaryEntry(canonical="NewTerm", kind="용어")], "learned")
    raw = target.read_bytes()
    assert b"NOT-A-RECORD-TORN" in raw
    assert {e.canonical for e in store.load(include_retired=True)} == {
        "KeepMe",
        "NewTerm",
    }
    store.lint()
    assert b"NOT-A-RECORD-TORN" in target.read_bytes()


def test_display_lookup_stays_tolerant_but_source_status_reports_error(tmp_path, monkeypatch):
    from realminute.context import (
        GlossaryEntry,
        GlossaryVocabularyProvider,
        context_source_status,
    )

    _needs_unreadable_file()
    store = _store(tmp_path)
    store.upsert([GlossaryEntry(canonical="KeepMe", kind="용어")], "seed")
    target = store._path("glossary.jsonl")
    target.chmod(0o000)
    try:
        provider = GlossaryVocabularyProvider(store)
        assert provider.lookup_terms() == []
        assert provider.lookup_hints("demo") == []
        monkeypatch.setenv("MINUTES_VOCAB_PROVIDER", "glossary")
        monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(store.dir))
        sources = context_source_status(project="demo")
    finally:
        target.chmod(0o644)
    assert sources["vocabulary"]["status"] == "error"
