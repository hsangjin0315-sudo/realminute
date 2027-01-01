from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_front_matter_display_label_attributes_project(tmp_path):
    write(tmp_path, "projects/river-survey/Home.md",
          "---\ntitle: 하천 수질조사\n---\n# 하천 수질조사\n\n개요.\n")
    write(tmp_path, "meetings/label-tagged.md",
          "---\ntitle: 라벨 표기\nproject: 하천 수질조사\n---\n\n수질 측정 결과 qzxw-label-1.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert "meetings/label-tagged.md" in ad.get_project("river-survey")["reference_documents"]
    scoped = [h["id"] for h in
              ad.search("qzxw-label-1", limit=10, project_id="river-survey")["hits"]]
    assert scoped == ["meetings/label-tagged.md"]


def test_front_matter_display_label_list_form_attributes_project(tmp_path):
    write(tmp_path, "projects/river-survey/Home.md",
          "---\ntitle: 하천 수질조사\n---\n# 하천 수질조사\n\n개요.\n")
    write(tmp_path, "meetings/label-list.md",
          "---\ntitle: 라벨 목록\nproject: [하천 수질조사]\n---\n\n수질 측정 결과 qzxw-label-2.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert "meetings/label-list.md" in ad.get_project("river-survey")["reference_documents"]
    scoped = [h["id"] for h in
              ad.search("qzxw-label-2", limit=10, project_id="river-survey")["hits"]]
    assert scoped == ["meetings/label-list.md"]


def test_front_matter_label_survives_home_title_refresh(tmp_path):
    write(tmp_path, "projects/river-survey/Home.md", "# River Survey\n\n개요.\n")
    write(tmp_path, "meetings/label-tagged.md",
          "---\ntitle: 라벨 표기\nproject: 하천 수질조사\n---\n\n수질 측정 결과 qzxw-label-3.\n")
    ad = MarkdownFolderAdapter(tmp_path)
    assert "meetings/label-tagged.md" not in ad.get_project("river-survey")["reference_documents"]
    (tmp_path / "projects" / "river-survey" / "Home.md").write_text(
        "---\ntitle: 하천 수질조사\n---\n# 하천 수질조사\n\n개요.\n", encoding="utf-8")
    assert "meetings/label-tagged.md" in ad.get_project("river-survey")["reference_documents"]
