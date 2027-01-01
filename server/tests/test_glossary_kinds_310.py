"""#310: the engine accepts the connector's English kinds on input.

The stored kind names stay Korean (the host reads glossary.jsonl as-is);
English kinds are mapped to Korean at the input boundaries.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest import mock


def _store(tmp_path, name="gloss"):
    from realminute.context import GlossaryStore

    store_dir = Path(tmp_path) / name
    store_dir.mkdir(parents=True, exist_ok=True)
    return GlossaryStore(store_dir)


def test_normalize_glossary_kind_maps_english_to_korean():
    from realminute.context import normalize_glossary_kind

    assert normalize_glossary_kind("person") == "인물"
    assert normalize_glossary_kind("organization") == "기관"
    assert normalize_glossary_kind("place") == "국가·지역"
    assert normalize_glossary_kind("project") == "사업"
    assert normalize_glossary_kind("term") == "용어"
    assert normalize_glossary_kind("인물") == "인물"
    assert normalize_glossary_kind("spaceship") == "spaceship"


def test_from_dict_normalizes_english_kind():
    from realminute.context import GlossaryEntry

    entry = GlossaryEntry.from_dict({"canonical": "김하늘", "kind": "person"})
    assert entry.kind == "인물"
    assert entry.to_dict()["kind"] == "인물"


def test_upsert_stores_english_input_as_korean(tmp_path):
    store = _store(tmp_path)
    report = store.upsert(
        [{"canonical": "ConnectorTerm", "kind": "term", "aliases": ["CT"],
          "misheard": [], "projects": ["alpha"], "project_ids": ["alpha"],
          "source": "learned", "status": "confirmed"}],
        "learned")
    assert report["added"] == 1
    (entry,) = store.load()
    assert (entry.canonical, entry.kind) == ("ConnectorTerm", "용어")
    assert entry.projects == ["alpha"]
    raw = (store.dir / "glossary.jsonl").read_text(encoding="utf-8")
    assert '"term"' not in raw


def test_user_glossary_english_kind_maps_instead_of_fallback(tmp_path):
    from realminute.context import parse_user_glossary

    (entry,) = parse_user_glossary("canonical,kind\nAlpha Org,organization\n",
                                   path_label="u.csv")
    assert entry.kind == "기관"
    (fallback,) = parse_user_glossary("canonical,kind\nX,spaceship\n",
                                      path_label="u.csv")
    assert fallback.kind == "용어"


def test_harvest_maps_english_kind(tmp_path):
    from realminute import job as mmj

    vdir = Path(tmp_path) / "minutes" / "v3"
    vdir.mkdir(parents=True)
    (vdir / "glossary_learned.json").write_text(
        json.dumps([{"canonical": "니드프", "kind": "organization",
                     "misheard": [], "question_id": "q1"}]), encoding="utf-8")
    captured = {}

    class FakeProv:
        name = "glossary"

        def learn(self, entries, source="learned"):
            captured["entries"] = list(entries)
            return {"added": len(entries), "merged": 0, "kept": 0, "lint": {}}

    with mock.patch("realminute.context.resolve_vocabulary_provider",
                      return_value=FakeProv()):
        mmj.harvest_glossary_learned(Path(tmp_path), 3, "sess1",
                                     answers=["담당은 니드프를 중심으로 합니다"])
    (entry,) = captured["entries"]
    assert entry["kind"] == "기관"

    captured.clear()
    (vdir / "glossary_learned.json").write_text(
        json.dumps([{"canonical": "X", "kind": "spaceship", "question_id": "q1"}]),
        encoding="utf-8")
    with mock.patch("realminute.context.resolve_vocabulary_provider",
                      return_value=FakeProv()):
        mmj.harvest_glossary_learned(Path(tmp_path), 3, "sess1",
                                     answers=["X 확정"])
    assert captured["entries"][0]["kind"] == "용어"


def test_connector_learned_line_loads_as_confirmed(tmp_path):
    store = _store(tmp_path)
    (store.dir / "glossary.jsonl").write_text(
        json.dumps({"canonical": "ConnectorTerm", "kind": "용어", "source": "learned",
                    "status": "confirmed", "aliases": ["CT"], "misheard": [],
                    "project_ids": ["alpha"], "projects": ["alpha"]}) + "\n",
        encoding="utf-8")
    (entry,) = store.load()
    assert entry.status == "confirmed" and entry.projects == ["alpha"]
    import realminute.context as ctx

    assert "ConnectorTerm" in ctx.GlossaryVocabularyProvider(store, None).terms()


def test_engine_rewrite_keeps_connector_lines(tmp_path):
    from realminute.context import GlossaryEntry

    store = _store(tmp_path)
    (store.dir / "glossary.jsonl").write_text(
        json.dumps({"canonical": "ConnectorTerm", "kind": "용어", "source": "learned",
                    "status": "confirmed", "aliases": ["CT"], "misheard": ["씨티"],
                    "project_ids": ["alpha"], "projects": ["alpha"]}) + "\n",
        encoding="utf-8")
    store.upsert([GlossaryEntry(canonical="엔진용어", kind="용어")], "seed")
    by_name = {e.canonical: e for e in store.load()}
    assert by_name["ConnectorTerm"].aliases == ["CT"]
    assert by_name["ConnectorTerm"].misheard == ["씨티"]
    assert by_name["ConnectorTerm"].projects == ["alpha"]
