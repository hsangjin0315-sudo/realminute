import tempfile
import unittest
from pathlib import Path

from realminute.transcribe import fetch_entity_context


class TestEntityWikiRootBoundary1544(unittest.TestCase):
    def test_symlink_file_outside_root_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "wiki"
            ent = root / "entities"
            ent.mkdir(parents=True)
            outside = Path(td) / "outside"
            outside.mkdir()
            secret = outside / "secret.md"
            secret.write_text(
                "---\ntitle: LeakCard\n---\n# LeakCard\n\nSECRET_OUTSIDE_CONTENT\n",
                encoding="utf-8",
            )
            (ent / "leak.md").symlink_to(secret)
            cards = fetch_entity_context(query="LeakCard", wiki_root=root, top_k=3)
            self.assertEqual(
                [c for c in cards if "SECRET_OUTSIDE_CONTENT" in c.get("snippet", "")],
                [],
                f"symlinked outside content must not leak, got {cards}",
            )
            self.assertNotIn("entities/leak.md", [c["path"] for c in cards])

    def test_symlink_dir_outside_root_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "wiki"
            ent = root / "entities"
            ent.mkdir(parents=True)
            outside = Path(td) / "outside_dir"
            outside.mkdir()
            (outside / "evil.md").write_text(
                "---\ntitle: EvilCard\n---\n# EvilCard\n\nEVIL_OUTSIDE_CONTENT\n",
                encoding="utf-8",
            )
            (ent / "sub").symlink_to(outside, target_is_directory=True)
            cards = fetch_entity_context(query="EvilCard", wiki_root=root, top_k=3)
            self.assertEqual(
                [c for c in cards if "EVIL_OUTSIDE_CONTENT" in c.get("snippet", "")],
                [],
                f"symlinked dir content must not leak, got {cards}",
            )

    def test_legitimate_entity_still_found(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "wiki"
            ent = root / "entities"
            ent.mkdir(parents=True)
            (ent / "real.md").write_text(
                "---\ntitle: RealCard\n---\n# RealCard\n\nReal body text\n",
                encoding="utf-8",
            )
            cards = fetch_entity_context(query="RealCard", wiki_root=root, top_k=3)
            self.assertTrue(
                any(c["path"] == "entities/real.md" for c in cards),
                f"legitimate entity should produce a card, got {cards}",
            )


if __name__ == "__main__":
    unittest.main()
