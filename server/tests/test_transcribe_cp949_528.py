"""transcribe context cards: Windows-saved (CP949) wiki files are decoded (#528)."""
from types import SimpleNamespace

import realminute.transcribe as T


def _write_cp949_wiki(root):
    (root / "note.md").write_bytes(
        "# 프로젝트 회의록\n\n오늘 회의에서는 예산 5억원을 확정했다. 핵심결정 CP9.\n".encode("cp949")
    )
    ent = root / "entities"
    ent.mkdir()
    (ent / "kim.md").write_bytes(
        (
            "---\ntitle: 김예산\ndescription: 예산 담당자\n---\n# 김예산\n\n"
            "소속 임직원\n김예산은 예산 5억원을 관리한다.\n"
        ).encode("cp949")
    )


def test_meeting_context_decodes_cp949(tmp_path, monkeypatch):
    _write_cp949_wiki(tmp_path)
    prov = SimpleNamespace(
        search=lambda q, k=4: [SimpleNamespace(path="note.md", title="note", score=1.0)]
    )
    monkeypatch.setattr(T, "WIKI_ROOT", tmp_path)
    cards = T.fetch_meeting_context("예산", top_k=4, provider=prov)
    assert len(cards) == 1
    assert "예산 5억원" in cards[0]["snippet"]
    assert "\ufffd" not in cards[0]["snippet"]


def test_entity_context_decodes_cp949(tmp_path):
    _write_cp949_wiki(tmp_path)
    cards = T.fetch_entity_context(query="예산", project_hint="", top_k=3, wiki_root=tmp_path)
    assert len(cards) == 1
    assert cards[0]["title"] == "김예산"
    assert "예산 5억원" in cards[0]["snippet"]
    assert "\ufffd" not in cards[0]["snippet"]
