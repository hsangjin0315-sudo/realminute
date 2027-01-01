from types import SimpleNamespace

import realminute.transcribe as T


def _cards_for(body, query, monkeypatch, tmp_path, name="plan.md"):
    (tmp_path / name).write_text(body, encoding="utf-8")
    prov = SimpleNamespace(
        search=lambda q, k=4: [SimpleNamespace(path=name, title="note", score=9.0)]
    )
    monkeypatch.setattr(T, "WIKI_ROOT", tmp_path)
    return T.fetch_meeting_context(query, top_k=4, provider=prov)


def test_snippet_skips_yaml_front_matter(tmp_path, monkeypatch):
    body = "---\ntitle: 주간계획\n---\n\n# 주간계획\n\n이번 주간계획에 따라 서버 이전을 진행한다.\n"
    cards = _cards_for(body, "주간계획", monkeypatch, tmp_path)
    assert len(cards) == 1
    assert cards[0]["snippet"] == "이번 주간계획에 따라 서버 이전을 진행한다."


def test_pick_query_snippet_skips_yaml_front_matter():
    text = "---\ntitle: 주간계획\n---\n\n# 주간계획\n\n이번 주간계획에 따라 서버 이전을 진행한다.\n"
    assert T._pick_query_snippet(text, "주간계획") == "이번 주간계획에 따라 서버 이전을 진행한다."


def test_snippet_fallback_skips_yaml_front_matter(tmp_path, monkeypatch):
    body = "---\ntitle: 앞부분설정\n---\n\n# 본문제목\n\n본문 내용이다.\n"
    cards = _cards_for(body, "존재하지않는질의어QZ8", monkeypatch, tmp_path)
    assert len(cards) == 1
    assert cards[0]["snippet"]
    assert "앞부분설정" not in cards[0]["snippet"]
    assert "title:" not in cards[0]["snippet"]


def test_snippet_without_front_matter_unchanged(tmp_path, monkeypatch):
    body = "# 주간계획\n\n이번 주간계획에 따라 서버 이전을 진행한다.\n"
    cards = _cards_for(body, "주간계획", monkeypatch, tmp_path)
    assert len(cards) == 1
    assert cards[0]["snippet"] == "이번 주간계획에 따라 서버 이전을 진행한다."
