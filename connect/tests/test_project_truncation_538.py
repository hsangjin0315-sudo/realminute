"""#538: get_project keeps its caps but reports totals and truncation.

reference_documents stays capped at home + 20 and past_minutes at 10 (the
minutes model input does not grow), but the response carries the full
counts and a truncated flag so a writer can tell material was cut short.
"""
from __future__ import annotations

from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_get_project_reports_truncation_totals(tmp_path):
    write(tmp_path, "projects/alpha/Home.md", "---\ntitle: Alpha\n---\n# Alpha\n\nhome\n")
    for i in range(25):
        write(tmp_path, f"projects/alpha/ref{i:02d}.md",
              f"# Ref {i}\n\nAlpha reference body keywordZXQ {i}.\n")
    for i in range(12):
        write(tmp_path, f"meetings/2026-01-{(i + 1):02d}_minutes.md",
              "---\ntitle: Minutes %d\ndate: 2026-01-%02d\ntype: minutes\nproject: alpha\n---\n\nBody %d.\n"
              % (i, i + 1, i))
    p = MarkdownFolderAdapter(tmp_path).get_project("alpha")
    # Caps stay: home + 20 refs, 10 minutes — the model input does not grow.
    assert len(p["reference_documents"]) == 21
    assert len(p["past_minutes"]) == 10
    # ... but the totals and the truncation signal are no longer silent.
    assert p["reference_documents_total"] == 26
    assert p["past_minutes_total"] == 12
    assert p["truncated"] is True


def test_get_project_not_truncated_for_small_project(tmp_path):
    write(tmp_path, "projects/beta/Home.md", "---\ntitle: Beta\n---\n# Beta\n\nhome\n")
    write(tmp_path, "projects/beta/note.md", "# Note\n\nBeta note body.\n")
    write(tmp_path, "meetings/2026-02-01_minutes.md",
          "---\ntitle: Minutes\ndate: 2026-02-01\ntype: minutes\nproject: beta\n---\n\nBody.\n")
    p = MarkdownFolderAdapter(tmp_path).get_project("beta")
    assert p["reference_documents_total"] == len(p["reference_documents"]) == 2
    assert p["past_minutes_total"] == len(p["past_minutes"]) == 1
    assert p["truncated"] is False
