import tempfile
import unittest
from pathlib import Path

from realminute.transcribe import fetch_entity_context


def _write_entity(root: Path) -> None:
    ent = root / "entities"
    ent.mkdir(parents=True)
    (ent / "kim.md").write_text(
        "---\ntitle: 김철수\n---\n\n# 김철수\n\n알파 사업 담당자다.\n",
        encoding="utf-8",
    )


class TestEntityParticleQuery(unittest.TestCase):
    def test_particle_attached_name_matches_bare_name(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_entity(root)
            bare = fetch_entity_context(query="김철수 보고", wiki_root=root)
            self.assertEqual([c["path"] for c in bare], ["entities/kim.md"])
            attached = fetch_entity_context(
                query="김철수가 보고한 건", wiki_root=root
            )
            self.assertEqual(
                [c["path"] for c in attached],
                [c["path"] for c in bare],
            )

    def test_common_particles_all_match(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_entity(root)
            for query in (
                "김철수를 만나",
                "김철수는 보고",
                "김철수에게 보고",
                "김철수님 보고",
                "김철수께서 보고",
                "김철수에 대해",
            ):
                with self.subTest(query=query):
                    cards = fetch_entity_context(query=query, wiki_root=root)
                    self.assertEqual(
                        [c["path"] for c in cards], ["entities/kim.md"]
                    )

    def test_unrelated_query_still_matches_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_entity(root)
            self.assertEqual(
                fetch_entity_context(query="존재하지않는조직", wiki_root=root), []
            )


if __name__ == "__main__":
    unittest.main()
