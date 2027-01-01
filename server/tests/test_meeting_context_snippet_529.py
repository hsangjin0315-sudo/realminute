from types import SimpleNamespace

import realminute.transcribe as T


def _cards_for(body, query, monkeypatch, tmp_path):
    (tmp_path / "note.md").write_text(body, encoding="utf-8")
    prov = SimpleNamespace(
        search=lambda q, k=4: [SimpleNamespace(path="note.md", title="note", score=9.0)]
    )
    monkeypatch.setattr(T, "WIKI_ROOT", tmp_path)
    return T.fetch_meeting_context(query, top_k=4, provider=prov)


def test_snippet_contains_match_at_document_end(tmp_path, monkeypatch):
    body = ("# 3월 회의록\n\n" + ("일반 경과 설명 문장입니다. " * 60)
            + "\n\n최종 결정: 지점을 10곳으로 줄인다 (핵심결정 ZQ9).\n")
    cards = _cards_for(body, "ZQ9", monkeypatch, tmp_path)
    assert len(cards) == 1
    assert "ZQ9" in cards[0]["snippet"]
    assert len(cards[0]["snippet"]) <= 400


def test_snippet_prefers_match_over_summary_section(tmp_path, monkeypatch):
    body = ("# 3월 회의록\n\n## 요약\n\n이 문서는 일반적인 경과를 정리한 요약입니다.\n\n"
            + ("일반 경과 설명 문장입니다. " * 40)
            + "\n\n최종 결정: 지점을 10곳으로 줄인다 (핵심결정 ZQ9).\n")
    cards = _cards_for(body, "ZQ9", monkeypatch, tmp_path)
    assert len(cards) == 1
    assert "ZQ9" in cards[0]["snippet"]
    assert len(cards[0]["snippet"]) <= 400


def test_snippet_falls_back_to_head_without_match(tmp_path, monkeypatch):
    body = "# 3월 회의록\n\n이 문서는 일반적인 경과 정리입니다. " * 10
    cards = _cards_for(body, "존재하지않는질의어QZ8", monkeypatch, tmp_path)
    assert len(cards) == 1
    assert cards[0]["snippet"]
    assert len(cards[0]["snippet"]) <= 400
