"""Issue #562: project-tagged glossary entries must match full session labels.

A session label is the full folder/label string (e.g. a long folder id) while
a user glossary row tags the short name a person types. Matching must work in
both directions so project spellings survive the minutes-prompt limit.
"""
from __future__ import annotations

from realminute import context
from realminute.context import GlossaryEntry


def _seeded_provider(tmp_path):
    store = context.GlossaryStore(tmp_path / "gloss562")
    entries = [
        GlossaryEntry(
            canonical="Somchai",
            kind="인물",
            aliases=["Somchai Keomany"],
            misheard=["Som Chai"],
            projects=["Mekong"],
            source="user",
            status="confirmed",
            weight=0.0,
        )
    ]
    for i in range(45):
        entries.append(
            GlossaryEntry(
                canonical=f"Common{i:02d}",
                kind="용어",
                misheard=[f"Misheard{i:02d}"],
                projects=[],
                source="user",
                status="confirmed",
                weight=0.0,
            )
        )
    store.upsert(entries, "user")
    return context.GlossaryVocabularyProvider(store, seeder=None)


def test_hints_full_session_label_keeps_project_spellings(tmp_path):
    prov = _seeded_provider(tmp_path)
    full_label = "2026_NIDF_Mekong Water Capacity Project"
    got = [h["variant"] for h in prov.hints(full_label, 40, strict=True)]
    assert "Som Chai" in got or "Somchai Keomany" in got


def test_hints_short_project_name_still_keeps_project_spellings(tmp_path):
    prov = _seeded_provider(tmp_path)
    got = [h["variant"] for h in prov.hints("Mekong", 40, strict=True)]
    assert "Som Chai" in got or "Somchai Keomany" in got


def test_terms_full_session_label_ranks_project_entry_first(tmp_path):
    prov = _seeded_provider(tmp_path)
    got = prov.terms("2026_NIDF_Mekong Water Capacity Project", 1000, strict=True)
    assert got[0] == "Somchai"
