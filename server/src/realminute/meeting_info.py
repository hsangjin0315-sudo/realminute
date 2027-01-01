"""Meeting info as the single source of truth for the minutes header.

Pure cleaners, the session-level apply/read helpers, the default `meeting_time`
from the recording evidence, and the harvest of the model's `info_update.json`.

Field names (the same in the edit API, `info_update.json` and `info_changes`):
`title`, `project`, `meeting_date` (YYYY-MM-DD), `meeting_time` (HH:MM~HH:MM or HH:MM~),
`venue`, `participants_text` (one organisation per line: `기관: 이름 직급, 이름 직급`), `agenda`.

Sources of a change (`source` argument): "user" (a person typed it; a title becomes
explicit as before), "ai" (the model corrected it; never flips `title_source`),
"undo" (undo/redo of an AI change).
"""
from __future__ import annotations

import datetime
import json
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from realminute import access
from realminute.meeting_purpose import clean_agenda
from realminute.minutes_header import apply_info_header

INFO_FIELDS = ("title", "project", "meeting_date", "meeting_time", "venue",
               "participants_text", "agenda")
#: Fields that the minutes header shows (agenda lives in the body, not the header).
HEADER_FIELDS = ("title", "project", "meeting_date", "meeting_time", "venue", "participants_text")
ALIASES = {"participants": "participants_text", "date": "meeting_date",
           "time": "meeting_time", "location": "venue"}
#: Versions created from an info change carry one of these origins.
INFO_UNDO_ORIGIN = "info_undo"
INFO_SYNC_ORIGIN = "info_sync"

INFO_UPDATE_FILE = "info_update.json"
INFO_UPDATE_MAX_BYTES = 64 * 1024
INFO_CHANGES_MAX = 200
PARTICIPANTS_TEXT_MAX = 8000

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d~(([01]\d|2[0-3]):[0-5]\d)?$")
_PLACEHOLDER_TITLES = ("", "회의")


# ---------------------------------------------------------------------------
# Cleaners: each returns the cleaned string ("" clears the field) or None when invalid.
# ---------------------------------------------------------------------------
def clean_text(value: Any, limit: int = 200) -> Optional[str]:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        return None
    return value.strip()


def clean_date(value: Any) -> Optional[str]:
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        return None
    try:
        datetime.date.fromisoformat(value.strip())
    except ValueError:
        return None
    return value.strip()


def clean_time(value: Any) -> Optional[str]:
    """`HH:MM~HH:MM`, or `HH:MM~` when the end is unknown. Spaces around `~` are tolerated."""
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        return None
    text = re.sub(r"\s*~\s*", "~", value.strip())
    return text if _TIME_RE.match(text) else None


def clean_participants(value: Any) -> Optional[str]:
    """A string, or a list of line strings. Lines are trimmed; blank lines dropped."""
    if value is None:
        return ""
    if isinstance(value, list):
        if not all(isinstance(v, str) for v in value):
            return None
        value = "\n".join(value)
    if not isinstance(value, str) or len(value) > PARTICIPANTS_TEXT_MAX or "\x00" in value:
        return None
    return "\n".join(line.strip() for line in value.splitlines() if line.strip())


PARTICIPANTS_PLANNED = "planned"


def clean_participants_status(value: Any) -> Optional[str]:
    return value if value in ("", PARTICIPANTS_PLANNED) else None


_CLEANERS = {
    "title": lambda v: clean_text(v, 200),
    "project": lambda v: clean_text(v, 200),
    "meeting_date": clean_date,
    "meeting_time": clean_time,
    "venue": lambda v: clean_text(v, 200),
    "participants_text": clean_participants,
    "agenda": clean_agenda,
}


def clean_info_values(raw: Any) -> Tuple[Dict[str, str], List[str]]:
    """Validate the info fields present in `raw`. Returns (cleaned, invalid_field_names)."""
    info: Dict[str, str] = {}
    bad: List[str] = []
    if not isinstance(raw, dict):
        return info, bad
    for key, value in raw.items():
        field = ALIASES.get(key, key)
        if field not in _CLEANERS:
            continue
        cleaned = _CLEANERS[field](value)
        if cleaned is None:
            bad.append(field)
        else:
            info[field] = cleaned
    return info, bad


# ---------------------------------------------------------------------------
# Reading and writing the values on a session
# ---------------------------------------------------------------------------
def effective_participants_text(session: Any) -> str:
    """What the participants field shows: the raw input, else the roster in the current minutes."""
    from realminute.recording import parse_participants_from_minutes

    raw = session._read_participants_raw()
    if raw and raw.strip():
        return clean_participants(raw) or ""
    minutes = session._read_current_minutes_text() or ""
    lines = []
    for item in parse_participants_from_minutes(minutes, session=session):
        lines.append(f"{item['org']}: {', '.join(item['names'])}" if item["names"] else item["raw"])
    return "\n".join(lines)


def current_value(session: Any, field: str) -> str:
    if field == "title":
        title = session.display_title()
        return "" if title in _PLACEHOLDER_TITLES else title
    if field == "participants_text":
        return effective_participants_text(session)
    if field == "meeting_time" and getattr(session, "meeting_time_source", "") == "recording":
        return _recording_time(session, estimate=True)
    value = getattr(session, field, "") or ""
    return value.strip() if isinstance(value, str) else ""


def _set_participants(session: Any, text: str) -> None:
    with session._lock:
        if text:
            session.save_participants_text(text)
        else:
            session.clear_optional_input("participants_text")


def _ai_may_change_project(session: Any) -> bool:
    return getattr(session, "project_source", "") != "fixed"


def apply_info(session: Any, info: Dict[str, str], *, source: str = "user") -> List[Tuple[str, str, str]]:
    """Put cleaned info values on the session. The caller saves metadata.

    Returns [(field, before, after)] for the fields whose shown value really changed.
    A title from a person becomes explicit (as before); AI and undo changes leave
    `title_source` alone. A meeting_time set by a person or the model is never
    replaced by the recording-evidence default.
    """
    changed: List[Tuple[str, str, str]] = []
    with session._lock:
        for field in INFO_FIELDS:
            if field not in info:
                continue
            value = info[field]
            before = current_value(session, field)
            if field == "title":
                if source == "user":
                    session.title = value
                    session.title_input = value
                    session.title_ui_snapshot = value
                    session.title_source = "explicit" if value not in _PLACEHOLDER_TITLES else (
                        "default" if value == "회의" else "blank")
                    session.sync_inferred_title()
                elif value:
                    session.title = value
            elif field == "participants_text":
                _set_participants(session, value)
            elif field == "meeting_date":
                session.meeting_date = value or None
            elif field == "meeting_time":
                session.meeting_time = value
                session.meeting_time_source = {"ai": "ai"}.get(source, "user") if value else "user"
            elif field == "project":
                if source == "ai" and not _ai_may_change_project(session):
                    continue
                if source != "user":
                    access.note_left_project(session, access.fixed_project(session.project_source, session.project_id),
                                             session.session_dir.parent)
                session.project = value
                if source != "user":
                    session.project_source = "etc" if value else ""
                    session.project_id = ""
            else:
                setattr(session, field, value)
            after = current_value(session, field)
            if field == "participants_text" and (after != before or source == "ai"):
                session.participants_status = ""
            if after != before:
                changed.append((field, before, after))
    return changed


def header_info(values: Dict[str, str]) -> Dict[str, str]:
    """The part of `values` that the minutes header can show."""
    return {k: v for k, v in values.items() if k in HEADER_FIELDS and isinstance(v, str) and v.strip()}


def previous_participants(session: Any, changes: Dict[str, str]) -> str:
    if "participants_text" not in changes or getattr(session, "participants_status", "") == PARTICIPANTS_PLANNED:
        return ""
    return effective_participants_text(session)


def session_header_info(session: Any) -> Dict[str, str]:
    """The header values the session's info dictates for a document rendered from it.

    The title counts only when a person set it (an inferred title already is the H1), and the
    project only when it is a confirmed dropdown value (a free-text project is polished by the model).
    """
    values = {f: current_value(session, f) for f in ("meeting_date", "meeting_time", "venue", "participants_text")}
    if getattr(session, "meeting_time_source", "") == "recording":
        values["meeting_time"] = recording_time_estimate(session)
    if getattr(session, "participants_status", "") == PARTICIPANTS_PLANNED:
        del values["participants_text"]
    if getattr(session, "title_source", "") == "explicit":
        values["title"] = current_value(session, "title")
    if getattr(session, "project_source", "") == "fixed":
        values["project"] = current_value(session, "project")
    return header_info(values)


# ---------------------------------------------------------------------------
# Default meeting_time from the recording evidence
# ---------------------------------------------------------------------------
def _parse_iso(value: Any, time_zone: str) -> Optional[datetime.datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if time_zone and dt.tzinfo is not None:
        try:
            from zoneinfo import ZoneInfo
            dt = dt.astimezone(ZoneInfo(time_zone))
        except Exception:
            pass
    return dt


def _round30(minutes: float) -> int:
    return int(minutes / 30 + 0.5) * 30


def _speech_end_seconds(session_dir: Any) -> Optional[float]:
    try:
        from realminute.job import _trailing_silence_speech_end
        text = _trailing_silence_speech_end(Path(session_dir))
    except Exception:
        return None
    if not text:
        return None
    try:
        h, m, s = (int(p) for p in text.split(":"))
    except ValueError:
        return None
    return float(h * 3600 + m * 60 + s)


def default_meeting_time(session: Any) -> str:
    """Half-hour scheduling default in HH:MM~HH:MM or HH:MM~ format, or empty."""
    return _recording_time(session, estimate=False)


def recording_time_estimate(session: Any) -> str:
    """Minute range with an estimate label for authored minutes, or empty."""
    clock = _recording_time(session, estimate=True)
    return f"{clock} (녹음 기준 추정)" if clock else ""


def _recording_time(session: Any, *, estimate: bool) -> str:
    tz = getattr(session, "time_zone", "") or ""
    try:
        duration = float(getattr(session, "duration_seconds", 0) or 0)
    except (TypeError, ValueError):
        duration = 0.0
    speech_end = _speech_end_seconds(getattr(session, "session_dir", None))
    length = speech_end if speech_end else (duration if duration > 0 else 0.0)
    start = _parse_iso(getattr(session, "recording_started_at", None), tz) \
        or _parse_iso(getattr(session, "audio_creation_time", None), tz)
    if start is None:
        modified = _parse_iso(getattr(session, "source_file_modified_at", None), tz)
        if modified is None or duration <= 0:
            return ""
        start = modified - datetime.timedelta(seconds=duration)
    start_min = start.hour * 60 + start.minute + start.second / 60
    if estimate:
        first = int(start_min)
        last = max(first + 1, int(start_min + length / 60 + 0.5))
        end = f"{last % 1440 // 60:02d}:{last % 60:02d}" if length > 0 else ""
        return f"{start:%H:%M}~{end}"
    s_abs = _round30(start_min)
    text = f"{(s_abs % 1440) // 60:02d}:{s_abs % 60:02d}~"
    if length <= 0:
        return text
    e_abs = _round30(start_min + length / 60)
    if e_abs <= s_abs:
        e_abs = s_abs + 30
    return f"{text}{(e_abs % 1440) // 60:02d}:{e_abs % 60:02d}"


def ensure_default_meeting_time(session: Any) -> bool:
    """Fill (or refresh) the evidence-based default unless a person or the model set it. True if changed."""
    if getattr(session, "meeting_time_source", "") in ("user", "ai"):
        return False
    computed = default_meeting_time(session)
    if not computed or computed == getattr(session, "meeting_time", ""):
        return False
    session.meeting_time = computed
    session.meeting_time_source = "recording"
    return True


# ---------------------------------------------------------------------------
# info_changes bookkeeping
# ---------------------------------------------------------------------------
def record_changes(
    session: Any, changes: List[Tuple[str, str, str]], *, by: str, version: Optional[int],
    evidence: str = "",
) -> List[Dict[str, Any]]:
    now = datetime.datetime.now().isoformat(timespec="seconds")
    entries = []
    for field, before, after in changes:
        entry: Dict[str, Any] = {
            "id": uuid.uuid4().hex[:12], "field": field, "before": before, "after": after,
            "by": by, "version": version, "state": "applied", "at": now,
        }
        if evidence:
            entry["evidence"] = evidence
        entries.append(entry)
    with session._lock:
        session.info_changes = (list(session.info_changes) + entries)[-INFO_CHANGES_MAX:]
    return entries


def find_change(session: Any, change_id: Any) -> Optional[Dict[str, Any]]:
    for entry in session.info_changes:
        if isinstance(entry, dict) and entry.get("id") == change_id:
            return entry
    return None


# ---------------------------------------------------------------------------
# Harvest of info_update.json (before the version's hash is recorded)
# ---------------------------------------------------------------------------
def _read_update(artifacts: Any, parts: Tuple[str, ...]) -> Tuple[Optional[Dict[str, Any]], str]:
    raw = artifacts.read(parts, INFO_UPDATE_FILE, optional=True, limit=INFO_UPDATE_MAX_BYTES + 1)
    if raw is None or len(raw) > INFO_UPDATE_MAX_BYTES:
        return None, ""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None, ""
    if not isinstance(data, dict):
        return None, ""
    evidence = data.get("evidence")
    return data, (evidence.strip()[:500] if isinstance(evidence, str) else "")


def apply_ai_info_updates(
    session: Any,
    output_files: List[Dict[str, Any]],
    *,
    validate: bool = False,
    auto_title: bool = True,
    blocked_fields: Optional[Set[str]] = None,
    on_rendered: Optional[Callable[[int, Set[str]], None]] = None,
) -> List[Dict[str, Any]]:
    """Harvest `info_update.json` next to each new version, update the session and the version files.

    Runs BEFORE `register_skill_outputs`: the version's `minutes.md` (and `-e.md`) header is
    rewritten in place and the `sha256` entries of `output_files` are refreshed, so the hash
    recorded at registration already covers the final header and no extra version is made.
    With `validate=True` (the review pass) an update whose rewritten header would fail the
    structure check is skipped, so a review that would otherwise be kept is not demoted.
    Never raises. Returns the recorded `info_changes` entries.
    """
    from realminute.job import artifact_text, sha256_text, validate_minutes_text
    from realminute.minutes_artifacts import MinutesArtifacts

    recorded: List[Dict[str, Any]] = []
    was_planned = getattr(session, "participants_status", "") == PARTICIPANTS_PLANNED
    try:
        versions = sorted({int(f["version"]) for f in output_files})
    except (KeyError, TypeError, ValueError):
        return recorded
    for version in versions:
        files = [f for f in output_files if int(f.get("version", 0)) == version
                 and str(f.get("name", "")).endswith(".md")]
        parts = ("minutes", f"v{version}")
        try:
            with MinutesArtifacts(session.session_dir) as artifacts:
                data, evidence = _read_update(artifacts, parts)
                if data is None:
                    continue
                values, _bad = clean_info_values(
                    {k: v for k, v in data.items() if k != "evidence"})
                planned = getattr(session, "participants_status", "") == PARTICIPANTS_PLANNED
                values = {k: v for k, v in values.items()
                          if (not blocked_fields or k not in blocked_fields)
                          and (k != "project" or _ai_may_change_project(session))
                          and (v != current_value(session, k) or (k == "participants_text" and planned))
                          and not (k == "title" and v in _PLACEHOLDER_TITLES)}
                if not values:
                    continue
                hdr = header_info(values)
                previous = previous_participants(session, values)
                rewritten: Dict[str, str] = {}
                rendered: Set[str] = set()
                for item in files:
                    name = item["name"]
                    text = artifact_text(artifacts.read(parts, name))
                    rewritten[name] = apply_info_header(
                        text, hdr, previous_participants=previous,
                        rendered_fields=rendered if name == "minutes.md" else None,
                    )
                main = rewritten.get("minutes.md")
                if validate and main is not None:
                    expected = values.get("title") or current_value(session, "title")
                    ok, _errors = validate_minutes_text(main, expected, auto_title and "title" not in values)
                    if not ok:
                        continue
                for item in files:
                    name = item["name"]
                    old = artifact_text(artifacts.read(parts, name))
                    if rewritten[name] != old:
                        artifacts.write(parts, name, rewritten[name].encode("utf-8"))
                    item["sha256"] = sha256_text(rewritten[name])
                artifacts.commit()
        except Exception:
            continue
        changes = apply_info(session, values, source="ai")
        if on_rendered is not None and rendered:
            on_rendered(version, rendered)
        if changes:
            recorded.extend(record_changes(session, changes, by="ai", version=version, evidence=evidence))
    if recorded:
        try:
            from realminute.job import append_chat_message
            names = {"title": "회의명", "project": "사업", "meeting_date": "회의일", "meeting_time": "시간",
                     "venue": "장소", "participants_text": "참석자", "agenda": "안건"}
            shown = ", ".join(dict.fromkeys(names.get(c["field"], c["field"]) for c in recorded))
            append_chat_message(
                session.session_dir, role="system", kind="info_update",
                text=f"회의 정보를 바로잡았습니다: {shown}",
                change_ids=[c["id"] for c in recorded], version=max(c["version"] for c in recorded))
        except Exception:
            pass
    if recorded or (was_planned and getattr(session, "participants_status", "") != PARTICIPANTS_PLANNED):
        try:
            session._save_metadata()
        except Exception:
            pass
    return recorded
