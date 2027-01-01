from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def _adapter(tmp_path, monkeypatch):
    (tmp_path / "a.md").write_text("# t\n\nhello\n", encoding="utf-8")
    glossary_dir = tmp_path / "shared-glossary"
    monkeypatch.setenv("MINUTES_GLOSSARY_DIR", str(glossary_dir))
    return MarkdownFolderAdapter(tmp_path, glossary_dir=glossary_dir)


def test_learn_strips_blank_aliases_and_misheard(tmp_path, monkeypatch):
    ad = _adapter(tmp_path, monkeypatch)
    res = ad.vocabulary_learn([
        {"canonical": "Kim", "kind": "person",
         "aliases": ["", "  ", "K"], "misheard": ["", "Kim2"]},
    ])
    assert res["accepted"] == 1 and res["rejected"] == []
    entries = ad.vocabulary(include_misheard=True)["entries"]
    mine = [e for e in entries if e["canonical"] == "Kim"]
    assert mine and mine[0]["aliases"] == ["K"] and mine[0]["misheard"] == ["Kim2"]
    raw = ad._vocab_file.read_text(encoding="utf-8")
    assert '""' not in raw and '"  "' not in raw


def test_learn_drops_canonical_echoes_case_insensitively(tmp_path, monkeypatch):
    ad = _adapter(tmp_path, monkeypatch)
    ad.vocabulary_learn([
        {"canonical": "River", "kind": "term",
         "aliases": ["River", "river", "  RIVER  ", "RV"],
         "misheard": ["River", "rIvEr", " Riv "]},
    ])
    mine = [e for e in ad.vocabulary(limit=100, include_misheard=True)["entries"]
            if e["canonical"] == "River"]
    assert mine
    assert mine[0]["aliases"] == ["RV"]
    assert mine[0]["misheard"] == ["Riv"]
    ad.vocabulary_learn([
        {"canonical": "River", "kind": "term",
         "aliases": ["river", "RV2"], "misheard": [" RIVER "]},
    ])
    fresh = MarkdownFolderAdapter(
        tmp_path, glossary_dir=ad._glossary_dir)
    mine2 = [e for e in fresh.vocabulary(limit=100, include_misheard=True)["entries"]
             if e["canonical"] == "River"]
    assert mine2
    assert mine2[0]["aliases"] == ["RV", "RV2"]
    assert mine2[0]["misheard"] == ["Riv"]
