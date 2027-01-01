from __future__ import annotations

import hashlib
import json
import logging
import re
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from . import access, publish
from .fileio import read_session_text, write_session_text
from .model_guard import ModelInputsRefused

log = logging.getLogger(__name__)

INPUT_NAME = "prior_minutes.md"
MAX_MEETINGS = 3
MAX_CHARS = 30_000
AUDIENCE_CHANGED = "볼 사람이 늘어 다시 작성해야 합니다."
_READ_ERRORS = (OSError, ValueError, TypeError, AttributeError, RecursionError)


class Pick(NamedTuple):
    meeting_id: str
    day: str
    text: str
    sources: dict[str, Path]


def input_file(session_dir: Path) -> Path:
    return Path(session_dir) / "inputs" / INPUT_NAME


def _same_place(earlier: dict, meeting: dict) -> bool:
    places = [access.fixed_project(m.get("project_source"), m.get("project_id")) for m in (earlier, meeting)]
    if access.COMMON_PROJECT_ID in places:
        return False
    if any(places):
        return places[0] == places[1]
    lead = access.lead_of(meeting)
    return lead not in access.LEGACY_OWNERS and access.lead_of(earlier) == lead \
        and (earlier.get("project") or "") == (meeting.get("project") or "")


def _held_at(meta: dict) -> tuple:
    created = str(meta.get("created_at") or "")
    return str(meta.get("meeting_date") or created[:10]), created


def usable(earlier: access.Audience, meeting: access.Audience) -> bool:
    if None in (earlier.grants, earlier.projects, meeting.grants, meeting.projects):
        return False
    for meta in (earlier.meta, meeting.meta):
        if meta.get("metadata_damaged") or meta.get("metadata_error") or meta.get("backup_of") \
                or (meta.get("handed_to") and not meta["handed_to"].get("id")):
            return False
    return _same_place(earlier.meta, meeting.meta) and access.covers(earlier, meeting)


def _minutes(folder: Path) -> tuple[str, dict]:
    index = json.loads(read_session_text(folder / "minutes" / "index.json", encoding="utf-8"))
    version = int(index.get("current_version") or 0)
    text = read_session_text(folder / "minutes" / f"v{version}" / "minutes.md", encoding="utf-8").strip()
    record = publish.find_version_record(index, version) or {}
    return text, record.get("trace") or {}


def _audience(folder: Path, projects, inactive) -> access.Audience:
    meta = access.read_meeting(folder / "metadata.json")
    sid = str(meta.get("session_id") or folder.name)
    meta["handed_to"] = access.read_handover(folder.name, meta)
    return access.Audience(meta, access.read_grants(folder.parent, sid), projects, inactive)


class SourceAudiences:
    def __init__(self, session):
        self.root = Path(session.session_dir).parent
        self.projects = access.read_projects(self.root)
        self.inactive = access.inactive_accounts()
        self.on_pc = access.kept_on_pc()
        self.target = _audience(session.session_dir, self.projects, self.inactive)
        self.audiences = {}

    def permitted(self, folder: Path) -> bool:
        if self.on_pc is None or folder.parent != self.root or folder.name in self.on_pc:
            return False
        if folder not in self.audiences:
            self.audiences[folder] = _audience(folder, self.projects, self.inactive)
        earlier = self.audiences[folder]
        return earlier.meta.get("session_id") not in self.on_pc and usable(earlier, self.target)

    def lineage(self, source: str, trace: dict, folders: dict) -> dict[str, Path]:
        pending = [source]
        used = {}
        exact = trace.get("prior_minutes_sources")
        if exact is not None:
            pending.extend(_source_ids(exact))
        while pending:
            ref = pending.pop()
            if ref in used:
                continue
            entry = folders.get(ref)
            if entry is None or not self.permitted(entry[0]):
                return {}
            folder = entry[0]
            used[ref] = folder
            if exact is None:
                pending.extend(_source_ids(self.audiences[folder].meta.get("referenced_meetings", [])))
        return used


def _source_ids(value) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(ref, str) or not re.fullmatch(r"[0-9a-f]{24}", ref)
                                         for ref in value):
        raise ValueError("invalid prior minutes sources")
    return value


def _pick(session) -> list[Pick]:
    audiences = SourceAudiences(session)
    held = _held_at(audiences.target.meta)
    folders = {_reference_id(folder.name): (folder, meta) for folder, meta in access.meetings(audiences.root)
               if meta is not None and folder.parent == audiences.root and folder.name != session.session_id}
    earlier = sorted(folders.items(), key=lambda item: _held_at(item[1][1]), reverse=True)
    picked = []
    for source, (folder, found) in earlier:
        when = _held_at(found)
        if when >= held:
            continue
        try:
            if not audiences.permitted(folder) or publish.wiki_may_have(folder):
                continue
            text, trace = _minutes(folder)
            sources = audiences.lineage(source, trace, folders)
        except _READ_ERRORS:
            continue
        if text and sources:
            picked.append(Pick(folder.name, when[0], text, sources))
        if len(picked) == MAX_MEETINGS:
            break
    return picked


def _reference_id(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()[:24]


def _document(picked: list[Pick]) -> str:
    parts = ["# 이전 회의록 (앱에만 있고 위키에는 없음)\n\n맥락을 푸는 참고 자료다. 이 회의의 발언이나 결정으로 옮기지 않는다."]
    for _, day, text, _ in picked:
        cut = "\n\n(뒷부분 생략)" if len(text) > MAX_CHARS else ""
        parts.append(f"# 회의일 {day}\n\n{text[:MAX_CHARS]}{cut}")
    return "\n\n---\n\n".join(parts) + "\n"


class Selection:
    def __init__(self, session, into: Path):
        self.session = session
        self.path = input_file(into)
        self.sources: dict[str, Path] = {}
        self.refused = False

    @contextmanager
    def locked(self):
        with self.session._lock, access.audience_lock:
            yield

    def select(self) -> Path | None:
        self.path.unlink(missing_ok=True)
        try:
            picked = _pick(self.session)
        except _READ_ERRORS:
            log.warning("earlier minutes left out of the writing run", exc_info=True)
            return None
        if not picked:
            return None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_session_text(self.path, _document(picked), encoding="utf-8")
        self.sources = {ref: folder for pick in picked for ref, folder in pick.sources.items()}
        return self.path

    def check(self) -> str | None:
        if self.sources and not self.refused:
            try:
                audiences = SourceAudiences(self.session)
                self.refused = not access.enabled() or not all(
                    audiences.permitted(folder) for folder in self.sources.values())
            except _READ_ERRORS:
                self.refused = True
        return AUDIENCE_CHANGED if self.refused else None

    def before_call(self) -> str | None:
        with self.locked():
            return self.check()

    @contextmanager
    def checked_copy(self):
        with self.locked():
            if reason := self.check():
                raise ModelInputsRefused(reason)
            yield


def prepare(session, *, excerpts: bool, into: Path | None = None) -> Path | None:
    out = input_file(into or session.session_dir)
    out.unlink(missing_ok=True)
    if not excerpts or not access.enabled():
        return None
    try:
        with session._lock, access.audience_lock:
            session._save_metadata()
            picked = _pick(session)
            if not picked:
                return None
            session.referenced_meetings = list(dict.fromkeys(
                [*session.referenced_meetings, *(_reference_id(pick.meeting_id) for pick in picked)]))
            session._save_metadata()
        out.parent.mkdir(parents=True, exist_ok=True)
        write_session_text(out, _document(picked), encoding="utf-8")
        return out
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        log.warning("earlier minutes left out of the writing run", exc_info=True)
        out.unlink(missing_ok=True)
        return None


def replace_input(paths, prepared: Path | None) -> tuple:
    kept = tuple(path for path in paths if Path(path).name != INPUT_NAME or Path(path).parent.name != "inputs")
    return (*kept, prepared) if prepared else kept
