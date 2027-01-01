"""Synthetic regressions for the remaining single-store review blockers (#310)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from realminute_connect.adapter import InvalidInput
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


@pytest.fixture()
def kb(tmp_path):
    root = tmp_path / "wiki"
    root.mkdir()
    return root


def _legacy(root: Path, records: list[dict]) -> Path:
    path = root / ".realminute" / "vocabulary.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8")
    return path


@pytest.mark.parametrize("location", ["xdg", "home", "host"])
def test_unconfigured_resolvers_share_engine_defaults(kb, tmp_path, monkeypatch, location):
    ctx = pytest.importorskip("realminute.context")
    monkeypatch.delenv("MINUTES_GLOSSARY_DIR", raising=False)
    monkeypatch.setattr(ctx, "_glossary_dir_default", None)
    home = tmp_path / "synthetic-home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("XDG_DATA_HOME", f"  {tmp_path / 'xdg'}  ")
    expected = tmp_path / "xdg" / "realminute" / "glossary"
    if location == "home":
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        expected = home / ".local" / "share" / "realminute" / "glossary"
    elif location == "host":
        expected = tmp_path / "host-glossary"
        monkeypatch.setattr(ctx, "_glossary_dir_default", lambda env: expected)

    adapter = MarkdownFolderAdapter(kb)
    assert adapter._glossary_dir == ctx.resolve_glossary_dir() == expected
    assert not expected.exists()  # resolution and construction do not write
    assert adapter.vocabulary_learn([
        {"canonical": "ConnectorDefaultTerm", "kind": "term"},
    ]) == {"accepted": 1, "rejected": []}
    store = ctx.GlossaryStore(ctx.resolve_glossary_dir())
    provider = ctx.GlossaryVocabularyProvider(store, None)
    assert "ConnectorDefaultTerm" in provider.lookup_terms()
    store.upsert([ctx.GlossaryEntry(canonical="EngineDefaultTerm", kind="용어")], "seed")
    assert {"ConnectorDefaultTerm", "EngineDefaultTerm"} <= {
        entry["canonical"] for entry in MarkdownFolderAdapter(kb).vocabulary()["entries"]
    }
    assert not (kb / ".realminute" / "glossary.jsonl").exists()


@pytest.mark.parametrize("location", ["env", "xdg", "home"])
def test_standalone_connector_uses_engine_default_formula(kb, tmp_path, monkeypatch, location):
    # The connector is also installable without the optional engine package.
    monkeypatch.setitem(sys.modules, "realminute.context", None)
    monkeypatch.delenv("MINUTES_GLOSSARY_DIR", raising=False)
    home = tmp_path / "synthetic-home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("XDG_DATA_HOME", f"  {tmp_path / 'xdg'}  ")
    expected = tmp_path / "xdg" / "realminute" / "glossary"
    if location == "env":
        expected = tmp_path / "configured"
        monkeypatch.setenv("MINUTES_GLOSSARY_DIR", f"  {expected}  ")
    elif location == "home":
        monkeypatch.setenv("XDG_DATA_HOME", "   ")
        expected = home / ".local" / "share" / "realminute" / "glossary"

    adapter = MarkdownFolderAdapter(kb)
    assert adapter._vocab_file == expected / "glossary.jsonl"
    adapter.vocabulary_learn([{"canonical": "StandaloneTerm", "kind": "term"}])
    assert "StandaloneTerm" in {
        entry["canonical"] for entry in MarkdownFolderAdapter(kb).vocabulary()["entries"]
    }
    explicit = MarkdownFolderAdapter(kb, glossary_dir=tmp_path / "explicit")
    assert explicit._glossary_dir == tmp_path / "explicit"
    assert not (kb / ".realminute" / "glossary.jsonl").exists()


@pytest.mark.parametrize("confirmed_source", ["seed", "user"])
def test_migrated_variants_wait_for_engine_confirmation(kb, tmp_path, confirmed_source):
    ctx = pytest.importorskip("realminute.context")
    shared = tmp_path / "shared"
    store = ctx.GlossaryStore(shared)
    original_evidence = {"note": "Synthetic confirmed evidence", "pending_variants": {
        "EarlierCandidate": {"sessions": ["earlier"], "user_edit_sessions": [], "origin": "review"},
    }}
    store.upsert([ctx.GlossaryEntry(
        canonical="ConfirmedSyntheticTerm", kind="용어", projects=["confirmed-project"],
        weight=7.0, evidence=original_evidence,
    )], confirmed_source)
    before = store.load()[0].to_dict()
    legacy = _legacy(kb, [{
        "canonical": "ConfirmedSyntheticTerm", "kind": "term", "source": "user",
        "aliases": ["LegacyAlias", "ConfirmedSyntheticTerm"],
        "misheard": ["LegacyMisheard"], "project_ids": ["unverified-project"],
    }])
    backup = legacy.read_bytes()
    backup_mtime = legacy.stat().st_mtime_ns
    adapter = MarkdownFolderAdapter(kb, glossary_dir=shared)
    adapter.vocabulary(include_misheard=True)
    after = store.load()[0].to_dict()
    # Only pending evidence changes: even project tags, rank, weight and all
    # original metadata must survive migration and a lost-marker retry.
    assert {key: value for key, value in after.items() if key != "evidence"} == {
        key: value for key, value in before.items() if key != "evidence"
    }
    assert after["evidence"] == {**original_evidence, "pending_variants": {
        **original_evidence["pending_variants"],
        "LegacyAlias": {"sessions": [], "user_edit_sessions": [], "origin": ""},
        "LegacyMisheard": {"sessions": [], "user_edit_sessions": [], "origin": ""},
    }}
    provider = ctx.GlossaryVocabularyProvider(store, None)
    assert provider.lookup_terms() == ["ConfirmedSyntheticTerm"]
    assert provider.lookup_hints() == []
    migrated_bytes = (shared / "glossary.jsonl").read_bytes()
    (kb / ".realminute" / "vocabulary.migrated.json").unlink()
    for read_only in (False, True):
        reloaded = MarkdownFolderAdapter(kb, glossary_dir=shared, read_only=read_only)
        (entry,) = reloaded.vocabulary(include_misheard=True)["entries"]
        assert entry["aliases"] == [] and entry["misheard"] == []
        assert entry["project_ids"] == ["confirmed-project"]
        assert store.load()[0].to_dict() == after
        assert (shared / "glossary.jsonl").read_bytes() == migrated_bytes
    assert legacy.read_bytes() == backup and legacy.stat().st_mtime_ns == backup_mtime

    # Migration supplies no confirmation sessions; the engine must still be
    # able to confirm these pending candidates through two distinct edits.
    for index, session in enumerate(("edit-one", "edit-two")):
        store.upsert([ctx.GlossaryEntry(
            canonical="ConfirmedSyntheticTerm", kind="용어", status="tentative",
            aliases=["LegacyAlias"], misheard=["LegacyMisheard"],
            evidence={"session": session, "origin": "user_edit"},
        )], "learned")
        hints = provider.lookup_hints()
        if index == 0:
            assert hints == []
        else:
            assert {hint["variant"] for hint in hints} == {"LegacyAlias", "LegacyMisheard"}
            assert all(hint["status"] == "confirmed" for hint in hints)
    assert store.load()[0].aliases == []  # pending candidates become hints only


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("lose_marker", [False, True])
def test_migrate_rename_retire_never_revives_backup(kb, tmp_path, read_only, lose_marker):
    ctx = pytest.importorskip("realminute.context")
    shared = tmp_path / "shared"
    legacy = _legacy(kb, [{
        "canonical": "AlphaTerm", "kind": "term", "aliases": ["OriginalAlias"],
        "misheard": ["AlphaError"],
    }])
    backup = legacy.read_bytes()
    backup_mtime = legacy.stat().st_mtime_ns
    MarkdownFolderAdapter(kb, glossary_dir=shared).vocabulary()
    store = ctx.GlossaryStore(shared)
    assert store.load()[0].status == "tentative"
    store.upsert([ctx.GlossaryEntry(
        canonical="BetaTerm", kind="용어", aliases=["AlphaTerm"],
    )], "user")
    adapter = MarkdownFolderAdapter(kb, glossary_dir=shared, read_only=read_only)
    assert [entry["canonical"] for entry in adapter.vocabulary()["entries"]] == ["BetaTerm"]
    assert [entry.canonical for entry in store.load()] == ["BetaTerm"]
    store.upsert([ctx.GlossaryEntry(
        canonical="BetaTerm", kind="용어", status="retired",
    )], "user")
    if lose_marker:
        (kb / ".realminute" / "vocabulary.migrated.json").unlink()
    assert adapter.vocabulary(include_misheard=True)["entries"] == []
    assert MarkdownFolderAdapter(
        kb, glossary_dir=shared, read_only=read_only,
    ).vocabulary()["entries"] == []
    (retired,) = store.load(include_retired=True)
    assert (retired.canonical, retired.status) == ("BetaTerm", "retired")
    assert "AlphaTerm" in retired.aliases
    provider = ctx.GlossaryVocabularyProvider(store, None)
    assert provider.lookup_terms() == [] and provider.lookup_hints() == []
    assert legacy.read_bytes() == backup and legacy.stat().st_mtime_ns == backup_mtime


@pytest.mark.parametrize("status", ["confirmed", "retired"])
@pytest.mark.parametrize("relation", ["shared_alias", "legacy_alias", "alias_overlap", "other_kind"])
def test_read_only_fallback_uses_write_identity_rules(kb, tmp_path, status, relation):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared_aliases = ["AlphaTerm"] if relation in {"shared_alias", "other_kind"} else []
    legacy_aliases = ["BetaTerm"] if relation == "legacy_alias" else []
    if relation == "alias_overlap":
        shared_aliases = legacy_aliases = ["CommonAlias"]
    legacy = _legacy(kb, [{
        "canonical": "AlphaTerm", "kind": "term", "aliases": legacy_aliases,
    }])
    glossary = shared / "glossary.jsonl"
    glossary.write_text(json.dumps({
        "canonical": "BetaTerm", "kind": "사업" if relation == "other_kind" else "용어",
        "aliases": shared_aliases, "status": status,
    }) + "\n", encoding="utf-8")
    before_legacy, before_glossary = legacy.read_bytes(), glossary.read_bytes()
    adapter = MarkdownFolderAdapter(kb, read_only=True, glossary_dir=shared)
    names = {entry["canonical"] for entry in adapter.vocabulary()["entries"]}
    assert ("AlphaTerm" in names) == (relation in {"alias_overlap", "other_kind"})
    assert ("BetaTerm" in names) == (status == "confirmed")
    assert legacy.read_bytes() == before_legacy and glossary.read_bytes() == before_glossary
    assert not (kb / ".realminute" / "vocabulary.migrated.json").exists()
    assert not (shared / "glossary.lock").exists()


def test_vocabulary_limits_and_invalid_response_leave_shared_bytes_intact(kb, tmp_path):
    shared = tmp_path / "shared"
    adapter = MarkdownFolderAdapter(kb, glossary_dir=shared)
    adapter.vocabulary_learn([{"canonical": "BoundaryTerm", "kind": "term"}])
    before = (shared / "glossary.jsonl").read_bytes()
    with pytest.raises(InvalidInput, match="limit must be an integer"):
        adapter.vocabulary(limit=-1)
    assert adapter.vocabulary(limit=0)["entries"] == []
    assert [entry["canonical"] for entry in adapter.vocabulary(limit=10 ** 100)["entries"]] == ["BoundaryTerm"]
    with pytest.raises(InvalidInput, match="limit must be an integer"):
        adapter.vocabulary(limit="invalid")
    with pytest.raises(InvalidInput, match="unknown source"):
        adapter.vocabulary_learn([{"canonical": "RejectedTerm", "kind": "term"}], source="invalid")
    assert (shared / "glossary.jsonl").read_bytes() == before
