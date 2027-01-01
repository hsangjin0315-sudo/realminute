import tempfile
import unittest
from pathlib import Path

from realminute.transcribe import fetch_entity_context


class TestEntitySubdir1481(unittest.TestCase):
    def test_nested_entity_card_found(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ent = root / "entities" / "sub"
            ent.mkdir(parents=True)
            (ent / "vfs.md").write_text(
                "---\ntitle: Field Service\ntags: [interpretation]\n---\n\n"
                "# Field Service\n\nInterpreting vendor.\n",
                encoding="utf-8",
            )
            cards = fetch_entity_context(
                query="Field Service", project_hint="", top_k=3, wiki_root=root
            )
            self.assertTrue(
                any(c["path"] == "entities/sub/vfs.md" for c in cards),
                f"nested entity should produce a card, got {cards}",
            )
            match = next(
                c for c in cards if c["path"] == "entities/sub/vfs.md"
            )
            self.assertEqual(match["title"], "Field Service")

    def test_nested_guide_files_still_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ent = root / "entities" / "sub"
            ent.mkdir(parents=True)
            (ent / "readme.md").write_text(
                "# UniqueNestedTerm guide\n\nGuide body mentions UniqueNestedTerm\n",
                encoding="utf-8",
            )
            (ent / "real.md").write_text(
                "---\ntitle: UniqueNestedTerm card\n---\n"
                "# UniqueNestedTerm card\n\nUniqueNestedTerm body\n",
                encoding="utf-8",
            )
            cards = fetch_entity_context(
                query="UniqueNestedTerm", wiki_root=root, top_k=10
            )
            paths = sorted(c["path"] for c in cards)
            self.assertNotIn("entities/sub/readme.md", paths)
            self.assertIn("entities/sub/real.md", paths)


if __name__ == "__main__":
    unittest.main()
