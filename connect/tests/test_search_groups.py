import pytest

from realminute_connect.adapter import InvalidInput
from realminute_connect.adapters.markdown_folder import MarkdownFolderAdapter


def test_per_group_keeps_the_best_hits_of_each_top_folder(tmp_path):
    for folder in ("meetings", "meetings/old", "projects/alpha", "projects/beta", "."):
        (tmp_path / "wiki" / folder).mkdir(parents=True, exist_ok=True)
        for n in range(3):
            (tmp_path / "wiki" / folder / f"note{n}.md").write_text("sensor", encoding="utf-8")
    wiki = MarkdownFolderAdapter(tmp_path / "wiki", read_only=True, glossary_dir=tmp_path / "glossary")
    groups = [hit.get("group", "") for hit in wiki.search("sensor", limit=50, per_group=2)["hits"]]
    assert sorted(groups) == sorted(["", "meetings", "projects/alpha", "projects/beta"] * 2)
    assert len(wiki.search("sensor", limit=3, per_group=2)["hits"]) == 3
    assert len(wiki.search("sensor", limit=50)["hits"]) == 15
    for bad in (0, -1, True, "2"):
        with pytest.raises(InvalidInput):
            wiki.search("sensor", per_group=bad)
