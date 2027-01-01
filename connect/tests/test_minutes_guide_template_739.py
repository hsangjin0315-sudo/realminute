from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _issue_tree(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "knowledge/template.md",
          "# 회의록 양식\n\n[알파](projects/alpha/Home.md)\n\n## 참석자\n")
    write(tmp_path, "knowledge/guide.md",
          "---\ndate: 2026-10-14\n---\n# 회의록 작성 가이드\n\n[알파](projects/alpha/Home.md)\n")
    write(tmp_path, "meetings/2026-10-14_real.md",
          "---\ntype: minutes\nproject: alpha\n---\n# 실제 회의\n\n본문\n")


def test_guide_and_template_are_references_not_past_minutes(tmp_path):
    _issue_tree(tmp_path)
    ad = MarkdownFolderAdapter(tmp_path)
    project = ad.get_project("alpha")
    assert project["past_minutes"] == ["meetings/2026-10-14_real.md"]
    assert "knowledge/template.md" in project["reference_documents"]
    assert "knowledge/guide.md" in project["reference_documents"]


def test_week_minutes_context_excludes_guide(tmp_path):
    _issue_tree(tmp_path)
    ad = MarkdownFolderAdapter(tmp_path)
    docs = ad.find_context_by_date("2026-10-14", kind="minutes")["documents"]
    assert [d["id"] for d in docs] == ["meetings/2026-10-14_real.md"]


def test_search_does_not_label_template_as_minutes(tmp_path):
    _issue_tree(tmp_path)
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_document("knowledge/template.md")["source"] != "minutes"
    assert ad.get_document("knowledge/guide.md")["source"] != "minutes"


def test_meetings_folder_heuristic_still_counts_as_minutes(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "meetings/2026-03-09_회의록_수질.md",
          "---\ntitle: 3월 회의록\ndate: 2026-03-09\n---\n"
          "[Alpha](<../projects/alpha/Home.md>) 결정.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_document("meetings/2026-03-09_회의록_수질.md")["source"] == "minutes"
    assert "meetings/2026-03-09_회의록_수질.md" in ad.get_project("alpha")["past_minutes"]


def test_explicit_type_minutes_still_counts_outside_meetings(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "# Alpha\n")
    write(tmp_path, "knowledge/explicit.md",
          "---\ntype: minutes\nproject: alpha\n---\n# 실제 회의\n\n본문\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad.get_document("knowledge/explicit.md")["source"] == "minutes"
    assert "knowledge/explicit.md" in ad.get_project("alpha")["past_minutes"]
