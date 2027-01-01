from types import SimpleNamespace

import realminute.transcribe as T


def _cards_for(body, query, monkeypatch, tmp_path, name="note.md"):
    (tmp_path / name).write_text(body, encoding="utf-8")
    prov = SimpleNamespace(
        search=lambda q, k=4: [SimpleNamespace(path=name, title="note", score=9.0)]
    )
    monkeypatch.setattr(T, "WIKI_ROOT", tmp_path)
    return T.fetch_meeting_context(query, top_k=4, provider=prov)


def test_snippet_preserves_body_opening_thematic_break(tmp_path, monkeypatch):
    body = "---\ntitle: note\n---\n---\nApproved ZQ9.\n\n---\nDeferred ZQ9.\n"
    cards = _cards_for(body, "ZQ9", monkeypatch, tmp_path)
    assert len(cards) == 1
    assert cards[0]["snippet"] == "Approved ZQ9."


def test_pick_query_snippet_preserves_body_opening_thematic_break():
    text = "---\ntitle: note\n---\n---\nApproved ZQ9.\n\n---\nDeferred ZQ9.\n"
    assert T._pick_query_snippet(text, "ZQ9") == "Approved ZQ9."
