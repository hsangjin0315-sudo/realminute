"""Transcript speaker labels (spk_1, spk_2, ...) mapped to real attendee names.

Transcription keeps speakers anonymous (``spk_N``), while attendee names only
live in the free-text participants input. This module parses the optional
per-speaker mapping the user stores on the session
(``inputs/speaker_mapping_raw.txt``, one ``spk_1=Name`` per line), resolves a
speaker label to its real name, and applies the mapping to transcript segments
and the minutes-writer input bundle — so ``spk_2`` is shown as e.g. ``김철수``
everywhere and minutes can quote people by name.

Mapping candidates are pre-filled from the participants input
(``inputs/participants_raw.txt``, ``기관: 이름 직급, …`` per line).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .fileio import read_session_text
from .transcribe import normalize_speaker_label

# Session file holding the raw mapping text (owned by RecordingSession).
SPEAKER_MAPPING_FILENAME = "speaker_mapping_raw.txt"
# Bound the parsed table so a pasted dump cannot bloat bundles and prompts.
MAX_SPEAKERS = 64
MAX_NAME_LEN = 50

_LABEL_RE = re.compile(r"^spk_\d+$", re.IGNORECASE)


def _valid_label(label: str) -> bool:
    """A usable speaker label: ``spk_N`` with N >= 1 (diarization is 1-based)."""
    if not _LABEL_RE.fullmatch(label or ""):
        return False
    try:
        return int(label.split("_", 1)[1]) >= 1
    except (ValueError, IndexError):
        return False


def _norm_label(raw: Any) -> str:
    """Canonical lookup key: normalized (``spk:0`` → ``spk_1``), lowercased."""
    if not isinstance(raw, str):
        return ""
    return normalize_speaker_label(raw.strip()).lower()


def _clean_name(raw: Any) -> str:
    """User-facing display name: single line, bounded, never another label."""
    if not isinstance(raw, str):
        return ""
    name = re.sub(r"\s+", " ", raw).strip()
    if not name or len(name) > MAX_NAME_LEN:
        return ""
    # Refuse chains like ``spk_1=spk_2`` and colon-style raw labels (spk:0).
    if _valid_label(name) or _norm_label(name) != name.strip().lower():
        return ""
    return name


def parse_speaker_mapping(text: Any) -> Dict[str, str]:
    """Parse ``spk_1=Name`` lines into ``{normalized spk_N: name}``.

    Accepts ``=`` or ``:`` as the separator, ignores blank lines and
    ``#`` comments, and keeps the first entry per label. Anything that is
    not a ``spk_N`` label or not a usable name is skipped — never raises.
    """
    mapping: Dict[str, str] = {}
    if not isinstance(text, str):
        return mapping
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for sep in ("=", ":"):
            if sep in stripped:
                raw_label, _, raw_name = stripped.partition(sep)
                break
        else:
            continue
        label = _norm_label(raw_label)
        if not _valid_label(label):
            continue
        name = _clean_name(raw_name)
        if not name or label in mapping:
            continue
        mapping[label] = name
        if len(mapping) >= MAX_SPEAKERS:
            break
    return mapping


def format_speaker_mapping(mapping: Mapping[str, str]) -> str:
    """Canonical storage form: ``spk_1=Name`` lines sorted by label number."""

    def _key(label: str) -> tuple:
        try:
            return (0, int(label.split("_", 1)[1]))
        except (ValueError, IndexError):
            return (1, label)

    lines = []
    for label in sorted(mapping, key=_key):
        name = _clean_name(mapping[label])
        if _valid_label(label) and name:
            lines.append(f"{label.lower()}={name}")
    return "\n".join(lines)


def load_speaker_mapping(session_or_dir: Any) -> Dict[str, str]:
    """Read and parse the stored mapping. Missing/unreadable means empty."""
    try:
        base = getattr(session_or_dir, "session_dir", session_or_dir)
        path = Path(base) / "inputs" / SPEAKER_MAPPING_FILENAME
        if not path.is_file() or path.stat().st_size > 64 * 1024:
            return {}
        return parse_speaker_mapping(read_session_text(path, encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


def resolve_speaker_name(speaker: Any, mapping: Mapping[str, str]) -> str:
    """Real name for a speaker label, or the label itself when unmapped."""
    if not isinstance(speaker, str) or not speaker.strip():
        return speaker if isinstance(speaker, str) else ""
    label = _norm_label(speaker)
    if _valid_label(label):
        name = mapping.get(label)
        if name:
            return name
        return label
    return speaker.strip()


def apply_speaker_names_to_segments(
    segments: Any, mapping: Mapping[str, str]
) -> List[Dict[str, Any]]:
    """Copy segments with mapped speakers replaced by real names.

    Unmapped segments are returned unchanged (same dict). Mapped ones are
    copied with ``speaker`` set to the real name and the original normalized
    label kept in ``speaker_label``. Empty mapping returns the input as-is.
    """
    if not mapping or not isinstance(segments, list):
        return segments if isinstance(segments, list) else []
    out: List[Dict[str, Any]] = []
    for seg in segments:
        if not isinstance(seg, dict):
            out.append(seg)
            continue
        speaker = seg.get("speaker")
        name = mapping.get(_norm_label(speaker)) if isinstance(speaker, str) else None
        if not name:
            out.append(seg)
            continue
        copied = dict(seg)
        copied["speaker_label"] = _norm_label(speaker)
        copied["speaker"] = name
        out.append(copied)
    return out


def speaker_candidates_from_participants(text: Any) -> List[str]:
    """Attendee names in participants-input order, deduplicated.

    Pre-fill for the mapping step: the writer input already collects
    ``기관: 이름 직급, …`` lines, so the user picks from these instead of
    typing every name. Never raises; unusable input means no candidates.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    try:
        from .recording.inputs import parse_participants_from_text
    except Exception:
        return []
    try:
        entries = parse_participants_from_text(text)
    except Exception:
        return []
    candidates: List[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for name in entry.get("names") or []:
            cleaned = _clean_name(name)
            if cleaned and cleaned not in candidates:
                candidates.append(cleaned)
            if len(candidates) >= MAX_SPEAKERS:
                return candidates
    return candidates


def speaker_mapping_clause(
    mapping: Mapping[str, str],
    candidates: Optional[List[str]] = None,
    unmapped: Optional[List[str]] = None,
) -> str:
    """Writer-bundle clause binding ``spk_N`` labels to real names.

    Empty mapping and no candidates means an empty clause (nothing to add).
    """
    lines: List[str] = []
    if mapping:
        lines.append(
            "화자 이름 대응 (`spk_N` → 실명; 아래 본문에 발언자를 적을 때는 "
            "라벨 대신 이 실명을 쓰고, `spk_N` 표기는 쓰지 않는다):"
        )
        for label in sorted(
            mapping, key=lambda l: (int(l.split("_")[1]) if l.split("_")[1].isdigit() else 0, l)
        ):
            lines.append(f"- {label} → {mapping[label]}")
    pending = [l for l in (unmapped or []) if l not in mapping]
    if pending:
        lines.append(
            "아직 이름이 정해지지 않은 화자 "
            f"({', '.join(pending)}): 참석자·문맥으로 가릴 수 있을 때만 실명을 쓰고, "
            "가릴 수 없으면 발언 귀속을 비워 두거나 「발언자 미상」으로 적는다."
        )
    sug = [c for c in (candidates or []) if c not in mapping.values()]
    if sug:
        lines.append(f"참석자 후보(화자 이름을 고를 때 참고): {', '.join(sug[:32])}")
    return "\n".join(lines)
