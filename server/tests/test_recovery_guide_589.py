"""#589: cloud recovery guide must not promise automatic 30-day deletion.

The Worker keeps sealed, unpulled items indefinitely unless a positive
INTAKE_RETAIN_DAYS is configured. The guide in apps/web/README.md
previously promised expiry after 30 days with no setting named.
"""
from __future__ import annotations

from pathlib import Path

GUIDE = Path(__file__).resolve().parents[2] / "apps" / "web" / "README.md"


def _text() -> str:
    return GUIDE.read_text(encoding="utf-8")


def test_guide_states_no_automatic_expiry_by_default():
    text = _text()
    assert "A sealed, unpulled item expires after 30 days" not in text
    assert "no automatic expiry by default" in text
    assert "INTAKE_RETAIN_DAYS" in text


def test_guide_names_opt_in_deletion_and_key_lifetime_distinction():
    text = _text()
    lowered = text.lower()
    assert "positive intake_retain_days" in lowered
    assert "authenticated" in lowered
    assert "deletes its payload" in lowered
    assert "intake-key lifetime" in lowered
