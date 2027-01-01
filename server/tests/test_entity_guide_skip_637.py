"""Guide-file skip in entity context is case-insensitive (issue #637)."""
import tempfile
import unittest
from pathlib import Path

from realminute.transcribe import fetch_entity_context


class TestEntityGuideSkip637(unittest.TestCase):
    def test_lowercase_guide_files_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            ent = Path(td) / "entities"
            ent.mkdir()
            (ent / "README.md").write_text(
                "# AlphaProject guide\n\nAlphaProject overview\n", encoding="utf-8"
            )
            (ent / "readme.md").write_text(
                "# AlphaProject notes\n\nAlphaProject details\n", encoding="utf-8"
            )
            (ent / "Home.md").write_text(
                "# AlphaProject home\n\nAlphaProject home body\n", encoding="utf-8"
            )
            (ent / "home.md").write_text(
                "# AlphaProject lower home\n\nAlphaProject lower body\n",
                encoding="utf-8",
            )
            (ent / "Alpha.md").write_text(
                "---\ntitle: AlphaProject card\n---\n"
                "# AlphaProject card\n\nAlphaProject body\n",
                encoding="utf-8",
            )
            got = fetch_entity_context(
                query="AlphaProject", wiki_root=Path(td), top_k=10
            )
            paths = sorted(c["path"] for c in got)
            self.assertNotIn("entities/readme.md", paths)
            self.assertNotIn("entities/home.md", paths)
            self.assertIn("entities/Alpha.md", paths)


if __name__ == "__main__":
    unittest.main()
