from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter
from realminute_connect.textsearch import tokenize


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _kb(tmp_path):
    write(tmp_path, "knowledge/team3.md", "# 3팀 업무분장\n\n3팀 담당 업무와 3팀 회의 일정 정리\n")
    write(tmp_path, "knowledge/rule3.md", "# 제3조 규정\n\n제3조에 따른 보고 절차와 제3조 관련 서식\n")
    write(tmp_path, "knowledge/other.md", "# 타당성조사\n\n타당성조사 정의와 타당성조사 절차\n")
    return tmp_path


def test_digit_query_keeps_single_syllable_korean_term():
    assert tokenize("3팀") == ["3", "1:팀"]
    assert tokenize("2차") == ["2", "1:차"]
    assert tokenize("B팀") == ["b", "1:팀"]
    assert tokenize("3") == ["3"]
    assert tokenize("3 회의록") == tokenize("회의록")


def test_digit_query_ranks_team_doc_above_rule_doc(tmp_path):
    ad = MarkdownFolderAdapter(_kb(tmp_path))
    team_hits = ad.search("3팀", limit=8)["hits"]
    assert [h["id"] for h in team_hits][:2] == ["knowledge/team3.md", "knowledge/rule3.md"]
    rule_hits = ad.search("제3조", limit=8)["hits"]
    assert [h["id"] for h in team_hits] != [h["id"] for h in rule_hits]
