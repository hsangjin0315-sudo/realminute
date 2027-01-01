from __future__ import annotations

import itertools
import re
from pathlib import Path
from unittest import mock

import pytest

from realminute import desktop_cli, job, press, reference_consent
from realminute.ai import catalog

ROOT = Path(__file__).resolve().parents[2]
ENGINE_FILES = ROOT / "server/src/realminute/ai/engines"


def test_every_engine_and_place_is_registered_in_full():
    assert not [p.name for p in ENGINE_FILES.glob("*") if p.is_dir() and p.name != "__pycache__"]
    assert {p.stem for p in ENGINE_FILES.glob("*.py") if p.stem != "__init__"} == set(catalog.ENGINES)
    assert len(catalog.PROVIDERS) == len(catalog.ENGINES)
    for key, engine in catalog.ENGINES.items():
        assert engine.id == key and engine.name
        assert engine.place or engine.connect == "address", "only an engine on this PC has no destination"
        if engine.place:
            assert engine.place.id == key and engine.place.vendor.strip() and engine.place.terms.strip()
    assert {choice.engine for choice in catalog.CHOICES.values()} - {""} <= set(catalog.ENGINES)
    assert set(desktop_cli.CONNECTORS) == {e.id for e in catalog.ENGINES.values() if e.connect == "login"}


def test_terms_match_what_the_first_run_screen_shows():
    screen = (ROOT / "apps/web/src/features/onboarding/first-run.ts").read_text(encoding="utf-8")
    for tool in desktop_cli.CONNECTORS:
        block = re.search(rf"^  {tool}: \{{.*?terms: (.*?),\n  \}},", screen, re.S | re.M)[1]
        assert catalog.ENGINES[tool].place.terms == "".join(re.findall(r'"([^"]*)"', block))


SPARK = {
    (False, "codex"): ({"opencode", "codex"}, {"codex"}),
    (False, "opus"): ({"opencode", "claude"}, {"claude"}),
    (False, ""): ({"opencode"}, {"opencode"}),
    (True, "codex"): ({"claude", "codex"}, {"codex"}),
    (True, "opus"): ({"claude"}, {"claude"}),
    (True, ""): ({"claude", "opencode"}, {"opencode"}),
}
FIXED = {"opus": {"claude"}, "gemini": {"gemini"}}
CONSENT_TARGETS = {"spark", "opus"}
IDS = ("spark", "opus", "gemini", "local", "none", "claude", "codex", "opencode", "unknown", "")


@pytest.mark.parametrize("runner,review", itertools.product(
    ("subprocess", "claude", "CLAUDE", "server", ""), ("codex", "CODEX", "opus", "", "other")))
def test_where_each_choice_sends_and_which_ask_for_consent(runner, review):
    row = SPARK[(runner.lower() == "claude", review.lower() if review.lower() in ("codex", "opus") else "")]
    with mock.patch.object(job, "MINUTES_RUNNER", runner), mock.patch.object(job, "MINUTES_REVIEW_RUNNER", review):
        for choice in IDS:
            want = row if choice == "spark" else (FIXED.get(choice, set()),) * 2
            assert (press.writer_places(choice), press.review_places(choice)) == want, choice
            assert reference_consent.supports_reference_consent(choice) == (choice in CONSENT_TARGETS), choice
