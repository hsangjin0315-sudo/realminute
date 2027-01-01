"""What the review pass changed, in words a person reads.

The reviewer writes `review_changes.json` next to the reviewed version. The host keeps a
bounded, masked copy in the version's `trace.review.changes`. Versions reviewed before
that file existed fall back to a paragraph diff against the source version.
"""
from __future__ import annotations

import difflib
import json
import re
from typing import Any, Dict, List, Optional, Tuple

REVIEW_CHANGES_FILE = "review_changes.json"
REVIEW_CHANGES_MAX_BYTES = 64 * 1024
MAX_CHANGES = 40
TYPES = ("사실 정정", "표기 정정", "누락 보충", "중복 정리", "표현 다듬기", "확인 필요 처리")
_LIMITS = {"section": 60, "before": 120, "after": 120, "reason": 120}
DIFF_TEXT_MAX = 160

# Absolute host paths only: minutes text uses "/" in dates and lists ("10/14", "청사/복지").
_PATH = re.compile(r"(?:[A-Za-z]:\\|~/|/(?:home|tmp|mnt|var|Users|opt|root|etc|srv|run)/)[^\s'\"),;]*")
_SECRET = re.compile(
    r"(?i)(?:sk-|key-|ghp_|xox[a-z]-|bearer\s+)[A-Za-z0-9._\-]{8,}"
    r"|(?:api[_-]?key|token|secret|password)\s*[=:]\s*\S+")
_HEADING = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clean_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    text = _SECRET.sub("[가림]", text)
    text = _PATH.sub("[경로]", text)
    return _clip(text, limit)


def clean_changes(data: Any) -> Optional[List[Dict[str, str]]]:
    """Validate the reviewer's list. None when it is not a list; bad items are dropped."""
    if not isinstance(data, list):
        return None
    out: List[Dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        entry = {key: _clean_text(item.get(key), limit) for key, limit in _LIMITS.items()}
        if entry["before"] == entry["after"]:
            continue
        kind = item.get("type")
        entry["type"] = kind if kind in TYPES else ""
        out.append(entry)
        if len(out) >= MAX_CHANGES:
            break
    return out


def read_changes(artifacts: Any, parts: Tuple[str, ...]) -> Optional[List[Dict[str, str]]]:
    """Read and clean the reviewer's file through a MinutesArtifacts transaction."""
    raw = artifacts.read(parts, REVIEW_CHANGES_FILE, optional=True, limit=REVIEW_CHANGES_MAX_BYTES + 1)
    if raw is None or len(raw) > REVIEW_CHANGES_MAX_BYTES:
        return None
    try:
        return clean_changes(json.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeError):
        return None


def _sections(text: str) -> List[Tuple[str, List[str]]]:
    """Split minutes into (heading, non-empty lines) blocks; the H1 title is its own block."""
    blocks: List[Tuple[str, List[str]]] = [("", [])]
    for line in (text or "").splitlines():
        match = _HEADING.match(line)
        if match:
            blocks.append((match.group(2).strip(), []))
        elif line.strip():
            blocks[-1][1].append(_BULLET.sub("", line.strip()).replace("**", ""))
    return blocks


def diff_changes(old_text: str, new_text: str) -> List[Dict[str, str]]:
    """Changed paragraphs between two versions, grouped by the nearest heading."""
    old_lines: List[Tuple[str, str]] = [(h, ln) for h, lines in _sections(old_text) for ln in [f"# {h}"] + lines]
    new_lines: List[Tuple[str, str]] = [(h, ln) for h, lines in _sections(new_text) for ln in [f"# {h}"] + lines]
    matcher = difflib.SequenceMatcher(None, [ln for _, ln in old_lines], [ln for _, ln in new_lines], autojunk=False)
    out: List[Dict[str, str]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        before = [ln for _, ln in old_lines[i1:i2] if not ln.startswith("# ")]
        after = [ln for _, ln in new_lines[j1:j2] if not ln.startswith("# ")]
        if not before and not after:
            continue
        section = (new_lines[j1] if j1 < len(new_lines) else old_lines[min(i1, len(old_lines) - 1)])[0]
        out.append({
            "type": "",
            "section": _clean_text(section, _LIMITS["section"]),
            "before": _clean_text(" ".join(before), DIFF_TEXT_MAX),
            "after": _clean_text(" ".join(after), DIFF_TEXT_MAX),
            "reason": "",
        })
        if len(out) >= MAX_CHANGES:
            break
    return out
