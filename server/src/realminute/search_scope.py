from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Collection, Iterable, NamedTuple

from . import access, publish
from .fileio import atomic_write_text, read_session_text

log = logging.getLogger(__name__)

SCOPE_FILE = "search-scope.json"
OPTION = "--scope"
ENV_NAME = "MINUTES_SEARCH_SCOPE"
_PROJECTS_DIR = "projects"
_NO_DOCUMENTS = frozenset((".git", ".venv", "node_modules"))
_ATTEMPTS_DIR = ".mcp-attempts"
_PURGED = ("_access", "_purged")
_JUDGED = ("project_source", "project_id", "project_history", "metadata_damaged", "metadata_error")
_WORD_BREAKS = re.compile(r"[\s_\-()\[\]·/,.]+")


def _digest(parts: Iterable[str]) -> str:
    return hashlib.sha256("/".join(parts).encode()).hexdigest()


def _parts(document: object) -> tuple:
    text = unicodedata.normalize("NFC", str(document)).replace("\\", "/")
    return tuple(part for part in PurePosixPath(text).parts if part not in ("/", "."))


class Scope(NamedTuple):
    projects: frozenset = frozenset()
    document_digests: frozenset = frozenset()
    nothing: bool = False
    meeting_digests: frozenset = frozenset()
    project_names: frozenset = frozenset()

    def shows_word(self, project_tags: Iterable[str], source: str, sessions: Iterable[str]) -> bool:
        if self.nothing:
            return False
        tags = [_name(tag) for tag in project_tags if _name(tag)]
        if tags:
            return any(tag in self.project_names for tag in tags)
        if source != "learned":
            return True
        sessions = list(sessions)
        return bool(sessions) and all(_digest((sid,)) in self.meeting_digests for sid in sessions)

    def shows_project_name(self, tag: object) -> bool:
        return _name(tag) in self.project_names

    def shows_project(self, project_id: object) -> bool:
        return not self.nothing and unicodedata.normalize("NFC", str(project_id)) in self.projects

    def shows(self, document: object, project_id: object = "", *, under: object = "") -> bool:
        parts = _parts(document)
        if self.nothing or ".." in parts or (project_id and not self.shows_project(project_id)):
            return False
        below = parts[max(len(_parts(under)) - 1, 0):]
        owners = [below[i + 1] for i, part in enumerate(below[:-1]) if part.lower() == _PROJECTS_DIR]
        if any(owner not in self.projects and PurePosixPath(owner).stem not in self.projects for owner in owners):
            return False
        return self.shows_file(document)

    def shows_file(self, path: object) -> bool:
        if self.nothing or not self.document_digests:
            return not self.nothing
        parts = _parts(path)
        return not any(_digest(parts[i:]) in self.document_digests for i in range(len(parts)))

    def hidden_under(self, folder: Path, keep: Collection[Path] = ()) -> list:
        if self.nothing and not any(kept.is_relative_to(Path(folder).resolve()) for kept in keep):
            return [Path(folder)]
        hidden, pending = [], [Path(folder)]
        while pending:
            current = pending.pop()
            try:
                found = sorted(current.iterdir())
            except OSError:
                hidden.append(current)
                continue
            for path in found:
                real = path.resolve()
                if real in keep:
                    continue
                if any(kept.is_relative_to(real) for kept in keep):
                    pending.append(path)
                elif not self.shows(path, under=folder):
                    hidden.append(path)
                elif path.is_dir() and not path.is_symlink() and path.name not in _NO_DOCUMENTS:
                    pending.append(path)
        return hidden


NOTHING = Scope(nothing=True)


def _name(text: object) -> str:
    return unicodedata.normalize("NFC", str(text or "")).strip().casefold()


def _runs(name: str) -> set:
    words = [word for word in _WORD_BREAKS.split(name) if word]
    return {" ".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, len(words) + 1)}


def _project_names(projects: dict, mine: frozenset) -> frozenset:
    listed = {}
    try:
        from . import context

        listed = {ref.id: ref.label for ref in context.resolve_project_registry().list()}
    except Exception:
        log.warning("project names could not be listed", exc_info=True)
    full, runs = {True: set(), False: set()}, {True: set(), False: set()}
    known = projects.get("projects", {})
    for pid in {*known, *listed}:
        entry = known.get(pid, {})
        visible = unicodedata.normalize("NFC", pid) in mine
        for name in filter(None, map(_name, (pid, entry.get("label"), listed.get(pid)))):
            full[visible].add(name)
            runs[visible] |= _runs(name)
    return frozenset((full[True] - full[False]) | (runs[True] - runs[False] - full[False]))


def recordings_root(session_dir: Path) -> Path:
    parent = Path(session_dir).resolve().parent
    return parent.parent if parent.name == _ATTEMPTS_DIR else parent


def _judged(root: Path, folder: Path, meta: dict | None, sid: str) -> tuple:
    return {**(meta or {"metadata_error": True}), "handed_to": access.read_handover(sid, meta)}, \
        access.read_grants(root, sid)


def keep_purged(folder: Path, root: Path) -> None:
    if not access.enabled():
        return
    documents = sorted(_digest(_parts(document)) for document in publish.leftover_documents(folder)) \
        if publish.wiki_may_have(folder) else []
    try:
        meta = json.loads(read_session_text(folder / "metadata.json", encoding="utf-8"))
    except (OSError, ValueError):
        meta = None
    meta = meta if isinstance(meta, dict) else None
    sid = str((meta or {}).get("session_id") or folder.name)
    judged, grants = _judged(root, folder, meta, sid)
    kept = {key: judged[key] for key in _JUDGED if key in judged}
    kept["owner"] = judged.get("owner")
    for key in ("prepared_by", "handed_to"):
        if isinstance(judged.get(key), dict):
            kept[key] = {field: judged[key][field] for field in ("id", "intake") if field in judged[key]}
    text = json.dumps({"documents": documents, "digest": _digest((sid,)), "meeting": kept, "grants": grants},
                      ensure_ascii=False, sort_keys=True)
    home = Path(root).joinpath(*_PURGED)
    home.mkdir(parents=True, exist_ok=True)
    atomic_write_text(home / f"{_digest((text,))}.json", text, refuse_symlink=True)


def _purged(root: Path) -> list:
    home = Path(root).joinpath(*_PURGED)
    if not home.exists():
        return []
    records = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(home.iterdir())
               if path.suffix == ".json" and not path.name.startswith(".")]
    return [(record["meeting"], record["grants"], record["documents"], record["digest"]) for record in records]


def for_person(who: dict, root: Path) -> Scope:
    projects = access.read_projects(root)
    if projects is None:
        return NOTHING
    inactive = access.inactive_accounts()
    now = datetime.now(timezone.utc).isoformat()
    mine = frozenset(unicodedata.normalize("NFC", pid) for pid in projects.get("projects", {})
                     if who.get("id") not in inactive and not access.kept_out_of_project(who, projects, pid, now))
    hidden, viewed = set(), set()
    for folder, meta in access.meetings(root):
        sid = str((meta or {}).get("session_id") or folder.name)
        judged, grants = _judged(root, folder, meta, sid)
        meeting = access.Audience(judged, grants, projects, inactive)
        if meeting.views(who, admin=False):
            viewed.add(_digest((sid,)))
        elif publish.wiki_may_have(folder):
            hidden.update(_digest(_parts(document)) for document in publish.leftover_documents(folder))
    for meta, grants, documents, meeting_digest in _purged(root):
        if access.Audience(meta, grants, projects, inactive).views(who, admin=False):
            viewed.add(meeting_digest)
        else:
            hidden.update(documents)
    return Scope(mine, frozenset(hidden), False, frozenset(viewed), _project_names(projects, mine))


def prepare(session_dir: Path, who: dict | None, *, root: Path | None = None) -> Scope | None:
    path = Path(session_dir) / SCOPE_FILE
    if not access.enabled():
        path.unlink(missing_ok=True)
        return None
    scope = _judge(session_dir, who, root or recordings_root(session_dir))
    atomic_write_text(path, json.dumps({
        "projects": sorted(scope.projects), "documents": sorted(scope.document_digests), "nothing": scope.nothing,
        "meetings": sorted(scope.meeting_digests), "project_names": sorted(scope.project_names),
    }, ensure_ascii=False), refuse_symlink=True)
    return scope


def _judge(session_dir: Path, who: dict | None, root: Path) -> Scope:
    try:
        if who is None:
            who = {"id": access.lead_of(access.read_meeting(Path(session_dir) / "metadata.json"))}
        return for_person(who, root)
    except Exception:
        log.warning("the search scope could not be judged, so the run sees no document", exc_info=True)
        return NOTHING


def read(path: Path) -> Scope:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data["nothing"] is not False:
            return NOTHING
        return Scope(frozenset(map(str, data["projects"])), frozenset(map(str, data["documents"])), False,
                     frozenset(map(str, data.get("meetings", ()))), frozenset(map(str, data.get("project_names", ()))))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return NOTHING


def of(session_dir: Path) -> Scope | None:
    if not access.enabled():
        return None
    path = Path(session_dir) / SCOPE_FILE
    return read(path) if path.exists() else _judge(session_dir, None, recordings_root(session_dir))
