"""Rewrite the header of a minutes document from the meeting info (single source of truth).

`apply_info_header(md, info)` is a pure function. It touches only the header:

    # <title>                         <- info["title"]
    -<project>                        <- info["project"]
    YYYY-MM-DD. <issuer>;             <- date from info["meeting_date"]

    ## 회의 개요
    - 목적: ...                       (never touched)
    - 일시: YYYY-MM-DD HH:MM~HH:MM    <- info["meeting_date"] + info["meeting_time"]
    - 장소: ...                       <- info["venue"]
    - 참석자:                         <- info["participants_text"] ("기관: 이름 직급, 이름 직급" per line)
      - 기관: 이름 직급, ...

Rules: an empty or missing info value leaves its line untouched; a document without a
`## 회의 개요` section (or whose first non-blank line is not an H1) is returned unchanged;
applying the same info twice gives the same text. The external-submission variant
(`v<N>-e.md`) has the same header shape, so the same function serves both files.
"""
from __future__ import annotations

import re
from itertools import islice
from typing import Any, Callable, Dict, List, Optional, Set

OVERVIEW_HEADING = "## 회의 개요"

_DATE_TOKEN = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATE_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2})(\.\s*.*)$")
_ISSUER_LINE = re.compile(r"\d{4}-\d{2}-\d{2}\.\s+(.+?)\s*;")
_FIELD = re.compile(r"^(-\s*)(일시|장소|참석자)(\s*:)\s*(.*)$")
_SUBTITLE = re.compile(r"^(-\s*)(\S.*)$")
ROSTER_ITEM = re.compile(r"^(?: {2,}|\t)[ \t]*-[ \t]+(\S.*)$")
_ORGANIZATION = re.compile(r"(?:팀|부|본부|실|과|국|기관|회사|기업|그룹|센터|연구소|협회|학교|부서|위원회|사|처|단|원|청|group|team)(?:\([^)]*\))?$", re.I)
_LATIN_ORGANIZATION = re.compile(
    r"(?:[A-Z][a-zA-Z'-]*[ \t]+)+(?:Labs|Inc\.?|Corp\.?|Ltd\.?|LLC|Company|Partners|Systems|Technologies)"
)
_CODED_ORGANIZATION = re.compile(r"[A-Z][a-z]+[ \t]+[A-Z]")
_LATIN_NAME = re.compile(r"[A-Z][a-zA-Z'-]*(?: [A-Z][a-zA-Z'-]*){0,3}")


def _text(info: Dict[str, Any], key: str) -> str:
    value = info.get(key)
    return value.strip() if isinstance(value, str) else ""


def minutes_issuer(md: str) -> str:
    lines = iter(line.strip() for line in md.lstrip("\ufeff").splitlines())
    title = next((line for line in lines if line), "")
    if title == "---":
        if not any(line == "---" for line in lines):
            return ""
        title = next((line for line in lines if line), "")
    if not title.startswith("# "):
        return ""
    for line in lines:
        if line.startswith("#"):
            break
        match = _ISSUER_LINE.fullmatch(line)
        if match:
            return match.group(1).strip()
    return ""


def participant_lines(participants_text: str) -> List[str]:
    """`기관: 이름 직급, …` lines as the schema's second-level bullets (without indentation)."""
    from realminute.recording import parse_participant_line  # lazy: recording imports this module

    out: List[str] = []
    for raw in str(participants_text or "").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        parsed = parse_participant_line(raw)
        if parsed["names"]:
            out.append(f"- {parsed['org']}: {', '.join(parsed['names'])}")
        else:
            out.append(f"- {parsed['raw']}")
    return out


_ROLE = re.compile(r"(?<!\w)(참석자|참석 명단|불참자?|결석자?|미참석자?|담당자?|담당 업무|배석자|참고|기한)[ \t]*[:：]")


def is_non_attendee_field(raw: str) -> bool:
    role = _ROLE.match(raw)
    if role:
        return role.group(1) not in ("참석자", "참석 명단")
    return bool(re.match(r"^[^:：]*업무[ \t]*[:：]", raw))


def roster_evidence(evidence: str, *, attending_only: bool = False) -> frozenset[str]:
    entries = set()
    for line in evidence.splitlines():
        roles = _ROLE.split(line)
        for label, value in zip(roles[1::2], roles[2::2]):
            if attending_only and label not in ("참석자", "참석 명단"):
                continue
            if label in ("참고", "담당 업무", "기한"):
                continue
            for item in re.split(r"[,，、/／;；|·]", value):
                entry = " ".join(re.split(r"[:：]", item)[-1].split()).rstrip(".")
                if entry:
                    entries.add(entry)
    return frozenset(entries)


def _person_entry(text: str) -> bool:
    from .context import _USER_EDIT_PERSON_ROLES, _USER_EDIT_SURNAMES

    parts = text.split()
    if not parts:
        return False
    if _LATIN_NAME.fullmatch(text):
        return True
    if not re.fullmatch(r"[가-힣]{2,4}", parts[0]) or parts[0][0] not in _USER_EDIT_SURNAMES:
        return False
    return len(parts) == 1 or (len(parts) == 2 and parts[1] in _USER_EDIT_PERSON_ROLES | {"담당", "님", "씨"})


def _titled_person(name: str) -> bool:
    from .context import _USER_EDIT_PERSON_ROLES

    parts = name.split()
    return len(parts) == 2 and parts[1] in _USER_EDIT_PERSON_ROLES and _person_entry(name)


def roster_items(lines: List[str], start: int, end: int, known=(), role_entries=frozenset(),
                 lookup: Optional[Callable[[], frozenset[str]]] = None, *, legacy_index: bool = False):
    from realminute.recording import parse_participant_line

    for i in range(start, end):
        if not lines[i].strip():
            continue
        item = ROSTER_ITEM.match(lines[i])
        if not item:
            break
        raw = item.group(1).strip()
        parsed = parse_participant_line(raw)
        if "- " + raw not in known:
            if is_non_attendee_field(raw):
                break
            org = parsed["org"]
            if parsed["names"] and not (_ORGANIZATION.search(org) or _LATIN_ORGANIZATION.fullmatch(org)):
                if not (legacy_index and _CODED_ORGANIZATION.fullmatch(org)
                        and all(map(_titled_person, parsed["names"]))):
                    break
            names = parsed["names"] or re.split(r"[,、，]", raw)
            unresolved = {" ".join(name.split()) for name in names if not _person_entry(name.strip())}
            if lookup and not unresolved.issubset(role_entries):
                role_entries = role_entries | lookup()
                lookup = None
            if not unresolved.issubset(role_entries):
                break
        yield i, parsed


def _supported_people(lines: List[str], supported: Callable[[str], bool]) -> List[str]:
    from realminute.recording import parse_participant_line

    people = []
    for line in lines:
        item = parse_participant_line(line.strip().removeprefix("-").strip())
        candidates = item["names"] or re.split(r"[,、，]", item["raw"])
        names = [name.strip() for name in candidates if supported(name.strip())]
        if names:
            prefix = f"{item['org']}: " if item["names"] else ""
            people.append(f"- {prefix}{', '.join(names)}")
    return people


def _datetime_value(existing: str, date: str, time: str) -> Optional[str]:
    """The new `- 일시:` value, or None when nothing can be said (leave the line alone)."""
    match = _DATE_TOKEN.match(existing)
    clock_only = re.fullmatch(r"\d\d:\d\d~(?:\d\d:\d\d)?(?: \(녹음 기준 추정\))?", existing)
    if date and clock_only and not time:
        return f"{date} {existing}"
    if date and time:
        return f"{date} {time}"
    if date:
        if match:
            return date + existing[match.end():]
        return date
    if time and (clock_only or not existing):
        return time
    if time and match:
        return f"{match.group(0)} {time}"
    return None


def apply_info_header(
    md: str, info: Dict[str, Any], *, rendered_fields: Optional[Set[str]] = None,
    supported: Optional[Callable[[str], bool]] = None, clear_time: bool = False,
    previous_participants: str = "", role_entries: frozenset[str] = frozenset(),
    authoring: bool = False, verified_rows: Optional[List[str]] = None,
) -> str:
    """Return `md` with its header lines rewritten from `info`. See the module docstring."""
    if not isinstance(md, str) or not md or not isinstance(info, dict):
        return md
    eol = "\r\n" if "\r\n" in md else "\n"
    lines = md.replace("\r\n", "\n").split("\n")

    start = 0
    if lines and lines[0].strip() == "---":  # front matter of an ingest-ready file
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                start = i + 1
                break
    h1 = next((i for i in range(start, len(lines)) if lines[i].strip()), None)
    if h1 is None or not re.match(r"^#\s+\S", lines[h1]):
        return md
    overview = next((i for i in range(h1 + 1, len(lines)) if lines[i].strip() == OVERVIEW_HEADING), None)
    if overview is None:
        return md
    if any(lines[i].startswith("# ") for i in range(h1 + 1, overview)):
        return md  # a second H1 before the overview: not the known shape
    end = next((i for i in range(overview + 1, len(lines)) if lines[i].startswith("## ")), len(lines))

    title = _text(info, "title")
    project = _text(info, "project")
    date = _text(info, "meeting_date")
    time = _text(info, "meeting_time")
    venue = _text(info, "venue")
    people = participant_lines(_text(info, "participants_text"))

    fields = set() if rendered_fields is None else rendered_fields
    out = list(lines)
    if title:
        out[h1] = f"# {title}"
        fields.add("title")

    # Header block between the H1 and the overview: subtitle and the date line.
    subtitle_at = date_at = None
    for i in range(h1 + 1, overview):
        stripped = out[i].strip()
        if subtitle_at is None and stripped.startswith("-") and not stripped.startswith("--"):
            subtitle_at = i
        elif date_at is None and _DATE_LINE.match(stripped):
            date_at = i
    if project:
        fields.add("project")
        if subtitle_at is not None:
            m = _SUBTITLE.match(out[subtitle_at].strip())
            out[subtitle_at] = f"{m.group(1) if m else '-'}{project}"
        else:
            out.insert(h1 + 1, f"-{project}")
            overview += 1
            end += 1
            if date_at is not None:
                date_at += 1
    if date and date_at is not None:
        m = _DATE_LINE.match(out[date_at].strip())
        out[date_at] = f"{date}{m.group(2)}"
        fields.add("meeting_date")

    if authoring and time and not any(re.match(r"^-\s*일시\s*:", line) for line in out[overview + 1:end]):
        position = next((i + 1 for i in range(overview + 1, end) if re.match(r"^-\s*목적\s*:", out[i])), overview + 1)
        out.insert(position, "- 일시:")
        end += 1

    # 회의 개요 fields.
    i = overview + 1
    while i < end:
        m = _FIELD.match(out[i])
        if not m:
            i += 1
            continue
        prefix, label, colon, value = m.groups()
        if label == "일시":
            if clear_time:
                existing = _DATE_TOKEN.match(value.strip())
                new = date or (existing.group() if existing else "")
            else:
                new = _datetime_value(value.strip(), date, time)
                if new is None and authoring and time:
                    new = time
            if new is not None:
                out[i] = f"{prefix}{label}{colon} {new}"
                if date:
                    fields.add("meeting_date")
                if time:
                    fields.add("meeting_time")
        elif label == "장소":
            if venue:
                out[i] = f"{prefix}{label}{colon} {venue}"
                fields.add("venue")
        elif people or previous_participants or supported is not None:
            fields.add("participants_text")
            known = set(people).union(participant_lines(previous_participants))
            if verified_rows is not None:
                known.update("- " + row for row in verified_rows)
            limit = len(verified_rows) if verified_rows is not None else None
            items = list(islice(roster_items(out, i + 1, end, known, role_entries), limit))
            j = items[-1][0] + 1 if items else i + 1
            roster = people
            if not roster and supported is not None:
                roster = _supported_people([value, *(row["raw"] for _, row in items)], supported)
            out[i:j] = [f"{prefix}{label}{colon}"] + [f"  {p}" for p in roster]
            shift = len(roster) + 1 - (j - i)
            end += shift
            i += len(roster)
        i += 1
    result = eol.join(out)
    return result
