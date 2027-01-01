from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter

from test_markdown_folder import write


def test_dated_writing_guide_is_not_the_weeks_plan(tmp_path):
    write(tmp_path, "meetings/2026-10-14_plan.md",
          "---\ntitle: 10월 3주 주간계획\ndate: 2026-10-14\n---\n실제 주간계획 본문이다.\n")
    write(tmp_path, "knowledge/주간계획_작성가이드.md",
          "---\ntitle: 주간계획 작성 가이드\ndate: 2026-10-14\n---\n이 문서는 주간계획을 쓰는 방법을 안내한다.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["knowledge/주간계획_작성가이드.md"].kind == "document"
    docs = ad.find_context_by_date("2026-10-14", kind="weekly-plan")["documents"]
    assert [d["id"] for d in docs] == ["meetings/2026-10-14_plan.md"]


def test_template_tagged_weekly_plan_is_a_document(tmp_path):
    write(tmp_path, "meetings/template.md",
          "---\ntitle: 주간계획 양식\ntags: [주간계획, 양식]\ndate: 2026-10-14\n---\n제목, 목표, 할 일을 적는다.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert ad._docs["meetings/template.md"].kind == "document"
    assert ad.find_context_by_date("2026-10-14", kind="weekly-plan")["documents"] == []
