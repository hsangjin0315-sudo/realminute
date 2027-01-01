"""Who may view, edit or manage one meeting, the grants behind that, and the audit log.

The host signs the user in (for example through OpenID Connect) and reports `{"id", "name", "groups"}`.
The person who created a meeting manages it: whoever prepared it, else whoever recorded it. Someone who
records into another person's prepared meeting can edit it, until their own account is revoked there
(kept as the role "none", which overrides group grants and recorder edit rights). Everyone else needs
a grant for their id or one of their groups, unless revoked with role "none". Grants live in
`<recordings root>/_access/<session id>.json`, outside the meeting folder that the authoring agent
can write to:

    {"grants": [{"group": "team-a", "role": "viewer"}, {"user": "<id>", "role": "editor"}]}

A grant may carry `"listen": true`; without it a viewer reads the meeting but does not hear the recording.
"viewer" and "editor" grants count only for administrators: everyone else reads and edits through the project.
A person outside the project reads one pinned version until a set time (`outside_share`):

    {"user": "<id>", "role": "outside", "version": 3, "sha256": "<hash of that minutes.md>",
     "title": "<title when shared>", "until": "<ISO time with zone>"}
Members of the meeting's project edit it, and whoever was removed from that project gets nothing from
it, whatever else they hold. A meeting that moved on keeps them out: while they stay removed from a
project it left after their removal, they have only what its present project gives a member. While the
person managing a project meeting is removed or inactive, its members manage it. Accounts in the group
"guest" read nothing and only feed or cancel their own recording (`guest_may_write`). An unreadable grants
file opens nothing; an unreadable projects file opens no project meeting and no damaged one. A meeting
whose own information is damaged gives nothing to whoever holds the role "none" there, nor to whoever is
removed from any project unless they are a member of the project it still names. A meeting in no project is
private: it cannot be published to the wiki. Nor can one whose project nobody but its lead can read,
except, for an undamaged meeting, in a project made in the app. A meeting a guest recorded carries `handed_to`: the account the
guest chose manages it, and administrators do while no account is chosen. A temporary recording that an
administrator took in carries `handed_to` with an `intake` state and no id: nobody has it, and nobody can be
granted it, until an administrator assigns an account. Projects live in
`<recordings root>/_access/projects.json`:

    {"creators": ["<id>"], "ownerless": ["<id>"], "ownerless_meetings": ["<digest>"],
     "projects": {"<project id>": {"label": "", "created_by": "<id>", "members": ["<id>"],
                                   "removed": {"<id>": "<ISO time with zone>"}}}}

A project made in the app carries `label` and `created_by`; an entry without them belongs to a project the
host lists.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Collection, Literal, NamedTuple

from realminute.fileio import _is_link, append_line, atomic_write_bytes, atomic_write_text, read_session_text, remove_folder

NONE, VIEW, EDIT, MANAGE = 0, 1, 2, 3
ROLES = {"viewer": VIEW, "editor": EDIT}
ADMIN_LEVEL = NONE
SIGNED_IN_LEVEL = NONE
GRANTS_CAP = 200
UPLOAD_KEYS_CAP = 5000
AUDIT_READ_CAP = 1000
GUEST_GROUP = "guest"
GUEST_RECORDING_ROUTES = frozenset({"start", "chunk", "stop", "pause"})
GUEST_OPEN_ROUTES = frozenset({"upload", "memo", "discard"})
LEGACY_OWNERS = frozenset({"", "owner", "익명"})
MEETING_ID_RE = re.compile(r"^[\w][\w\-.]{0,127}$")
UNASSIGNED_ID = re.compile(r"\d{8}_\d{6}_unassigned(?:-\d+)?")
COMMON_PROJECT_ID, COMMON_PROJECT_LABEL = "rm-common", "공용"
_keeps_history: Callable[[], bool] = lambda: False
_inactive: Callable[[], Collection[str]] = tuple
_restore_accounts: Callable[[], list[tuple[dict, bool]] | None] = lambda: None
_kept_on_pc: Callable[[], Collection[str] | None] = tuple
audience_lock = threading.RLock()
_LOG = logging.getLogger(__name__)


class Project(NamedTuple):
    """Who is in one meeting's project. `readable` False: the file cannot tell who was removed."""
    members: frozenset = frozenset()
    removed: frozenset = frozenset()
    readable: bool = True


def _grants_path(recordings_root, session_id: str) -> Path:
    return Path(recordings_root) / "_access" / f"{session_id}.json"


def _load_grants(path: Path) -> list:
    """Raises when the file exists but cannot be read, so a change never overwrites it."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("grants"), list):
        raise ValueError("unreadable grants file")
    return data["grants"]


def read_grants(recordings_root, session_id: str) -> list | None:
    """Grants of one meeting: [] when there is no file, None when it cannot be read."""
    try:
        return _load_grants(_grants_path(recordings_root, session_id))
    except (OSError, ValueError, RecursionError):
        return None


def set_grant(recordings_root, session_id: str, kind: str, subject: str, role: str | None,
              listen: bool = False) -> list:
    """Give `subject` (`kind` is "user" or "group") the role, or revoke it with None."""
    from .reference_consent import revoke_invalid_meeting_tickets

    path = _grants_path(recordings_root, session_id)
    with audience_lock:
        grants = [g for g in _load_grants(path) if not (isinstance(g, dict) and g.get(kind) == subject)]
        if role is not None:
            if role != "none" and len(grants) >= GRANTS_CAP:
                raise ValueError("too many grants")
            grant = {kind: subject, "role": role}
            if listen and role == "viewer":
                grant["listen"] = True
            grants.append(grant)
        _save_grants(path, grants)
        revoke_invalid_meeting_tickets(Path(recordings_root), session_id)
    return grants


class ShareRefused(Exception):
    safe_to_show = True


def set_share(recordings_root, session_id: str, user: str, share: dict | None) -> list:
    path = _grants_path(recordings_root, session_id)
    with audience_lock:
        grants = _load_grants(path)
        mine = [g for g in grants if isinstance(g, dict) and g.get("user") == user]
        others = [g.get("role") for g in mine if g.get("role") != "outside"]
        if share is not None and others:
            raise ShareRefused("none" if "none" in others else others[0])
        kept = [g for g in grants if not (g in mine and g.get("role") == "outside")]
        if share is not None:
            if len(kept) >= GRANTS_CAP:
                raise ValueError("too many grants")
            kept.append({"user": user, "role": "outside", **share})
        if kept != grants:
            _save_grants(path, kept)
    return kept


def with_grant(grants: list, kind: str, subject: str, role: str) -> list:
    return [*(g for g in grants if not (isinstance(g, dict) and g.get(kind) == subject)), {kind: subject, "role": role}]


def _save_grants(path: Path, grants: list) -> None:
    atomic_write_text(path, json.dumps({"grants": grants}, ensure_ascii=False), refuse_symlink=True)


def audit(recordings_root, actor: str, action: str, session_id: str, result: str, **detail) -> None:
    """Append one event. Callers pass ids and roles only, never a title or meeting text."""
    now = datetime.now(timezone.utc)
    record = {"at": now.isoformat(timespec="seconds"), "actor": actor, "action": action,
              "session_id": session_id, "result": result, **detail}
    with audience_lock:
        append_line(Path(recordings_root) / "_audit" / f"{now:%Y-%m}.jsonl",
                    json.dumps(record))


def read_audit(recordings_root, month: str) -> tuple[list, bool]:
    """(the month's latest events, whether older ones were left out)."""
    try:
        lines = (Path(recordings_root) / "_audit" / f"{month}.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return [], False
    events = []
    for line in lines[-AUDIT_READ_CAP:]:
        try:
            events.append(json.loads(line))
        except ValueError:
            events.append({"unreadable": True})
    return events, len(lines) > AUDIT_READ_CAP


def digest(session_id: str) -> str:
    return "deleted_" + hashlib.sha256(session_id.encode()).hexdigest()[:12]


def _forget_recoveries(root: Path, ids: set) -> None:
    from realminute.recording.device_recovery import recovery_root

    candidates = recovery_root(root)
    if not candidates.is_dir():
        return
    unread = None
    for folder in list(candidates.iterdir()):
        if folder.is_symlink() or not (folder / "candidate.json").is_file():
            continue
        try:
            report = json.loads((folder / "candidate.json").read_text(encoding="utf-8"))
        except ValueError as exc:
            unread = exc
            continue
        if isinstance(report, dict) and {report.get("meeting_id"), report.get("track_id")} & ids:
            remove_folder(folder, "candidate.json")
    if unread:
        raise unread


def _forget_uploads(root: Path, ids: set) -> None:
    from realminute.recording import SessionLock

    path = root / "upload_keys.json"
    if not path.is_file():
        return
    lock = SessionLock(root / "upload_keys.lock")
    deadline = time.monotonic() + 5
    while not lock.acquire():
        if time.monotonic() >= deadline:
            raise OSError("the upload ledger is busy")
        time.sleep(0.05)
    try:
        ledger = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(ledger, dict):
            raise ValueError("unreadable upload ledger")
        kept = {}
        for key, entry in ledger.items():
            if isinstance(entry, dict) and entry.get("session_id") in ids:
                key, entry = digest(key), {"session_id": digest(entry["session_id"])}
            kept[key] = entry
        if kept != ledger:
            atomic_write_text(path, json.dumps(kept, ensure_ascii=False))
    finally:
        lock.release()


def forget(recordings_root, ids, *, removing: Path | None = None) -> None:
    """Drop the recovery copies of permanently deleted meetings, and what names them: their ids carry their titles.

    Audit lines and upload entries stay, under a digest of the id. An id that a meeting or a trash entry
    other than `removing` still has is skipped.
    """
    root = Path(recordings_root)
    homes = (root, root / "_backups")
    trashed = {entry.name.rsplit("__", 1)[0] for home in homes if (home / "_trash").is_dir()
               for entry in (home / "_trash").iterdir() if entry != removing}
    ids = {i for i in ids if i not in trashed and not any((home / i).exists() for home in homes)}
    if not ids:
        return
    try:
        _forget_recoveries(root, ids)
    finally:
        for i in ids:
            for folder in ("_access", "_approval"):
                (root / folder / f"{i}.json").unlink(missing_ok=True)
        with audience_lock:
            for path in (root / "_audit").glob("*.jsonl"):
                text = before = path.read_bytes()
                for i in ids:
                    text = text.replace(json.dumps(i).encode(), json.dumps(digest(i)).encode())
                if text != before:
                    atomic_write_bytes(path, text, refuse_symlink=True)
        _forget_uploads(root, ids)


def _projects_path(recordings_root) -> Path:
    return Path(recordings_root) / "_access" / "projects.json"


def _time(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("time without a zone")
    return at


def _check_projects(data) -> dict:
    def ids(value) -> bool:
        return isinstance(value, list) and all(isinstance(item, str) for item in value)

    def times(value) -> bool:
        return isinstance(value, dict) and all(isinstance(at, str) and _time(at) for at in value.values())

    if not (isinstance(data, dict) and ids(data.get("creators", [])) and ids(data.get("ownerless", []))
            and ids(data.get("ownerless_meetings", [])) and isinstance(data.get("projects", {}), dict)
            and all(isinstance(entry, dict) and ids(entry.get("members", [])) and times(entry.get("removed", {}))
                    and isinstance(entry.get("label", ""), str) and isinstance(entry.get("created_by", ""), str)
                    for entry in data.get("projects", {}).values())):
        raise ValueError("unreadable projects file")
    return data


def _load_projects(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    return _check_projects(json.loads(text))


def read_projects(recordings_root) -> dict | None:
    """The projects file, {} when there is none, None when it cannot be read."""
    try:
        return _load_projects(_projects_path(recordings_root))
    except (OSError, ValueError, RecursionError):
        return None


def change_projects(recordings_root, change: Callable[[dict], None]) -> dict:
    """Apply `change` to the projects file. A damaged file or result raises and nothing is written."""
    from .reference_consent import revoke_invalid_meeting_tickets

    path = _projects_path(recordings_root)
    with audience_lock:
        data = _load_projects(path)
        data.setdefault("creators", [])
        data.setdefault("projects", {})
        change(data)
        atomic_write_text(path, json.dumps(_check_projects(data), ensure_ascii=False), refuse_symlink=True)
        revoke_invalid_meeting_tickets(Path(recordings_root))
    return data


def can_manage_project(who: dict, entry: dict, creators: Collection[str], *, admin: bool,
                       inactive: Collection[str] = ()) -> bool:
    uid = who.get("id")
    if not uid or uid in inactive or GUEST_GROUP in (who.get("groups") or ()):
        return False
    if admin:
        return True
    return uid not in entry.get("removed", {}) and entry.get("created_by") == uid and uid in creators


def project_entry(data: dict, project_id: str) -> dict:
    entry = data["projects"].setdefault(project_id, {})
    entry.setdefault("members", [])
    entry.setdefault("removed", {})
    return entry


def meetings(recordings_root) -> list:
    """(folder, metadata or None when unreadable) of every meeting, the trash included."""
    root = Path(recordings_root)
    live = [p for p in root.glob("*/metadata.json") if not p.parent.name.startswith(("_", "."))]
    found = []
    for path in live + list(root.glob("_trash/*/metadata.json")):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            meta = None
        found.append((path.parent, meta if isinstance(meta, dict) else None))
    return found


def lead_of(meta: dict, orphan_owner: str = "") -> str:
    return _lead(meta.get("owner"), meta.get("prepared_by"), orphan_owner, meta.get("handed_to"))


def ownerless_key(session_id: str, created_at, lead: str) -> str:
    if isinstance(created_at, datetime):
        created_at = created_at.isoformat()
    return hashlib.sha256(json.dumps([session_id, created_at, lead]).encode()).hexdigest()


def add_member(entry: dict, uid: str) -> None:
    entry["removed"].pop(uid, None)
    if uid not in entry["members"]:
        entry["members"].append(uid)


def remove_member(recordings_root, project_id: str, entry: dict, uid: str) -> None:
    """Take a member out and withdraw what they were granted on the project's meetings. Call inside
    `change_projects`."""
    if uid not in entry["members"]:
        return
    for folder, meta in meetings(recordings_root):
        if meta is None or fixed_project(meta.get("project_source"), meta.get("project_id")) != project_id:
            continue
        sid = str(meta.get("session_id") or folder.name)
        grants = read_grants(recordings_root, sid)
        if grants is None:
            continue  # an unreadable grants file opens nothing
        kept = [g for g in grants
                if not (isinstance(g, dict) and g.get("user") == uid and g.get("role") != "none")]
        if kept != grants:
            try:
                _save_grants(_grants_path(recordings_root, sid), kept)
            except (OSError, ValueError):
                _LOG.warning("grant not withdrawn for %s", sid, exc_info=True)
    entry["members"] = [member for member in entry["members"] if member != uid]
    entry["removed"][uid] = datetime.now(timezone.utc).isoformat()


def project_of(projects: dict | None, source, project_id) -> Project | None:
    """The project that decides about a meeting; None when no project entry applies."""
    if source != "fixed" or not project_id:
        return None
    if projects is None:
        return Project(readable=False)
    entry = projects.get("projects", {}).get(project_id)
    if entry is None:
        return None
    return Project(frozenset(entry.get("members", [])), frozenset(entry.get("removed", {})))


def fixed_project(source, project_id) -> str:
    return project_id if source == "fixed" and project_id else ""


def removed_before(projects: dict | None, project_id, uid: str, started_at) -> bool:
    entry = (projects or {}).get("projects", {}).get(project_id) or {}
    removed = entry.get("removed", {}).get(uid)
    if removed is None:
        return False
    try:
        return _time(str(started_at).replace("Z", "+00:00")) > _time(removed)
    except ValueError:
        return False


def kept_out_of_project(who: dict, projects: dict | None, project_id: str,
                        started_at) -> Literal["", "guest", "removed", "outsider", "unreadable"]:
    if GUEST_GROUP in (who.get("groups") or ()):
        return "guest"
    project = project_of(projects, "fixed", project_id)
    if project is None:
        return "outsider"
    if not project.readable:
        return "unreadable"
    uid = who.get("id")
    if uid in project.removed:
        return "removed" if removed_before(projects, project_id, uid, started_at) else ""
    return "" if uid in project.members else "outsider"


def in_project(source, project_id) -> bool:
    return bool(fixed_project(source, project_id))


def plain_project(project, source, project_id) -> tuple[str, str, str]:
    if project_id != COMMON_PROJECT_ID:
        return project, source, project_id
    text = "" if project == COMMON_PROJECT_LABEL else project
    return text, "etc" if text else "", ""


def private_meeting(session_dir, meta: dict | None = None) -> bool:
    """`meta` judges the meeting as it would be with that metadata."""
    return _keeps_history() and _nobody_else_reads(Path(session_dir), meta)


def _nobody_else_reads(folder: Path, meta: dict | None = None, root: Path | None = None) -> bool:
    try:
        if meta is None:
            meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        root = root or folder.parent
        grants = read_grants(root, meta.get("session_id", folder.name))
        projects = read_projects(root)
        facts = judged_facts(meta, grants, projects, _inactive())
        by = (meta.get("owner"), meta.get("prepared_by"))
        counted = (facts["project"] or Project()).members
        named = counted and projects["projects"][meta["project_id"]].get("label")
        if not named or meta.get("metadata_damaged") or meta.get("metadata_error"):
            counted -= {_lead(*by, facts["orphan_owner"], facts["handed_to"])}
        return not any(level({"id": uid}, *by, grants, **facts) >= VIEW for uid in counted)
    except Exception:
        return True


_JUDGED_FIELDS = ("session_id", "created_at", "owner", "prepared_by", "project_source", "project_id", "project_history",
                  "metadata_damaged", "handed_to")


def judged_fields(session) -> dict:
    return {key: getattr(session, key, None) for key in _JUDGED_FIELDS}


def _restore_row(sid: str, meta) -> dict:
    if not MEETING_ID_RE.fullmatch(sid):
        raise ValueError("invalid meeting id")
    if not isinstance(meta, dict):
        return {"session_id": sid, "metadata_error": True}
    if meta.get("session_id") not in (None, "", sid):
        raise ValueError("conflicting meeting id")
    return {**meta, "session_id": sid}


def _backup_main(root: Path, sid: str, manager) -> dict | None:
    from .recording.inputs import _TRASH_DIR_TS_RE, _trash_order_key
    from .recording.manager import SessionDamagedError

    if not MEETING_ID_RE.fullmatch(sid):
        raise ValueError("invalid main meeting id")
    if manager is not None:
        try:
            live = manager.get_session_for_write(sid)
        except SessionDamagedError:
            return _restore_row(sid, None)
        if live is not None:
            return _restore_row(sid, judged_fields(live))
    folder = root / sid
    try:
        info = folder.lstat()
    except FileNotFoundError:
        try:
            matches = [d for d in (root / "_trash").iterdir() if d.name.rsplit("__", 1)[0] == sid]
        except FileNotFoundError:
            return None
        if not matches:
            return None
        if any(_TRASH_DIR_TS_RE.sub("", d.name) != sid or d.name == sid for d in matches):
            raise ValueError("ambiguous trash entry")
        by_order = {_trash_order_key(d.name): d for d in matches}
        if len(by_order) != len(matches):
            raise ValueError("ambiguous trash order")
        folder = by_order[max(by_order)]
        info = folder.lstat()
    else:
        if manager is not None:
            raise ValueError("unregistered main meeting")
    if _is_link(info):
        raise ValueError("linked meeting")
    try:
        meta = json.loads(read_session_text(folder / "metadata.json"))
    except (ValueError, RecursionError):
        meta = None
    return _restore_row(sid, meta)


def nobody_can_restore(recordings_root, session_id: str, meta: dict | None, *, manager=None) -> bool:
    if not _keeps_history():
        return False
    try:
        root = Path(recordings_root)
        meta = _restore_row(session_id, meta)
        backup_owner = ""
        main = meta.get("backup_of")
        if main:
            if main == session_id:
                return True
            meeting = _backup_main(root, main, manager)
            if meeting is not None:
                if meeting.get("backup_of"):
                    return True
                backup_owner = meta.get("owner") or ""
                meta, session_id = meeting, main
        grants = read_grants(root, session_id)
        projects = read_projects(root)
        if grants is None or projects is None:
            return True
        facts = judged_facts(meta, grants, projects, _inactive())
        by = (meta.get("owner"), meta.get("prepared_by"))
        lead = lead_of(meta, facts["orphan_owner"])
        accounts = _restore_accounts()
        if accounts is None:
            absent = facts["ownerless"].union(projects.get("ownerless", []), {""})
            candidates = {lead, backup_owner, *(facts["project"] or Project()).members} - absent
            accounts = [({"id": uid}, False) for uid in candidates]
        for who, admin in accounts:
            uid = who.get("id")
            if not isinstance(uid, str) or uid != uid.strip()[:200]:
                continue
            required = EDIT if backup_owner and uid == backup_owner else MANAGE
            unclaimed = (bool(facts["handed_to"]) and not lead
                         and not unassigned_state(facts["handed_to"])
                         and by[0] in (None, "", *LEGACY_OWNERS))
            if unclaimed and admin and uid not in _inactive():
                return False
            if level(who, *by, grants, admin=admin, **facts) >= required:
                return False
        return True
    except Exception:
        return True


def follow_host(enabled: Callable[[], bool], inactive: Callable[[], Collection[str]],
                restore_accounts: Callable[[], list[tuple[dict, bool]] | None]) -> None:
    global _keeps_history, _inactive, _restore_accounts
    _keeps_history, _inactive, _restore_accounts = enabled, inactive, restore_accounts


def follow_pc_only(kept: Callable[[], Collection[str] | None]) -> None:
    global _kept_on_pc
    _kept_on_pc = kept


def kept_on_pc() -> Collection[str] | None:
    return _kept_on_pc()


def enabled() -> bool:
    return _keeps_history()


def inactive_accounts() -> Collection[str]:
    return _inactive()


def note_left_project(session, before: str, recordings_root) -> None:
    if not before or not _keeps_history():
        return
    projects = read_projects(recordings_root)
    if projects is None:
        raise OSError("unreadable projects file")
    entry = projects.get("projects", {}).get(before)
    if entry is None:
        return
    history = session.project_history if isinstance(session.project_history, list) else []
    times = [datetime.now(timezone.utc), *map(_time, entry.get("removed", {}).values())]
    times += [_time(past["left_at"]) for past in history]
    session.project_history = [*history, {"id": before, "left_at": max(times).isoformat()}]


def out_of_past(projects: dict | None, history) -> frozenset | None:
    """Who was removed from a project before the meeting left it and still is, given its `project_history`.
    None when that cannot be checked."""
    if history is None or history == []:
        return frozenset()
    if projects is None or not isinstance(history, list):
        return None
    out = set()
    try:
        for past in history:
            left_at = _time(past["left_at"])
            removed = projects.get("projects", {})[past["id"]].get("removed", {})
            out.update(uid for uid, at in removed.items() if _time(at) <= left_at)
    except (KeyError, TypeError, ValueError):
        return None
    return frozenset(out)


def removed_anywhere_or_revoked(projects: dict | None, grants: list | None) -> frozenset | None:
    if projects is None or grants is None:
        return None
    removed = {uid for entry in projects.get("projects", {}).values() for uid in entry.get("removed", {})}
    return frozenset(removed | {g["user"] for g in grants if isinstance(g, dict) and g.get("role") == "none"
                                and isinstance(g.get("user"), str)})


def _shares(who: dict, grants: list) -> list:
    groups = set(who.get("groups") or ())
    return [g for g in grants if isinstance(g, dict) and isinstance(g.get("role"), str)
            and (g.get("user") == who["id"] or (isinstance(g.get("group"), str) and g["group"] in groups))]


def unassigned_state(handed_to) -> Literal["", "receiving", "received", "damaged"]:
    if not isinstance(handed_to, dict) or handed_to.get("id"):
        return ""
    return handed_to.get("intake") or ""


def guest_unassigned(handed_to) -> bool:
    return isinstance(handed_to, dict) and handed_to.get("id") == "" and "intake" not in handed_to


def read_handover(folder_name: str, meta: dict | None) -> dict:
    stored = (meta or {}).get("handed_to")
    handed_to = dict(stored) if isinstance(stored, dict) else {}
    named_as_taken_in = bool(UNASSIGNED_ID.fullmatch(folder_name))
    ordinary_meeting_with_that_title = meta is not None and "handed_to" not in meta
    owner = (meta or {}).get("owner")
    guest_recording = guest_unassigned(handed_to) and isinstance(owner, str) and owner not in LEGACY_OWNERS
    state_survived = handed_to.get("id") or handed_to.get("intake") in ("receiving", "received") or guest_recording
    if named_as_taken_in and not ordinary_meeting_with_that_title and not state_survived:
        return {"id": "", "intake": "damaged"}
    return handed_to


def _lead(owner, prepared_by, orphan_owner: str, handed_to=None) -> str:
    if handed_to and isinstance(handed_to, dict):
        return handed_to.get("id") or ""
    lead = (prepared_by.get("id") if isinstance(prepared_by, dict) else None) or owner or ""
    return orphan_owner if lead in LEGACY_OWNERS else lead


def lead_gone(owner, prepared_by, *, project: Project | None = None, past_out: Collection[str] | None = (),
              inactive: Collection[str] = (), orphan_owner: str = "", handed_to=None,
              ownerless: Collection[str] = ()) -> bool:
    lead = _lead(owner, prepared_by, orphan_owner, handed_to)
    return project is not None and (lead in project.removed or lead in (past_out or ()) or lead in inactive
                                    or lead in ownerless)


def judged_facts(meeting: dict, grants: list | None, projects: dict | None, inactive: Collection[str]) -> dict:
    orphan = (projects or {}).get("orphan_owner")
    damaged = meeting.get("metadata_damaged") or meeting.get("metadata_error")
    ownerless = frozenset()
    if projects and projects.get("ownerless_meetings") and not meeting.get("handed_to"):
        lead = lead_of(meeting)
        key = ownerless_key(meeting.get("session_id"), meeting.get("created_at"), lead)
        if key in projects["ownerless_meetings"]:
            ownerless = frozenset({lead})
    return {
        "project": project_of(projects, meeting.get("project_source"), meeting.get("project_id")),
        "past_out": removed_anywhere_or_revoked(projects, grants) if damaged
        else out_of_past(projects, meeting.get("project_history")),
        "inactive": inactive,
        "orphan_owner": orphan if isinstance(orphan, str) else "",
        "handed_to": meeting.get("handed_to"),
        "ownerless": ownerless,
    }


def _shut_out(who: dict, grants: list | None, project: Project | None, past_out: Collection[str] | None,
              inactive: Collection[str]) -> bool:
    uid = who.get("id")
    if not uid or uid in inactive or GUEST_GROUP in (who.get("groups") or ()):
        return True
    if grants is None or past_out is None:
        return True
    return project is not None and (not project.readable or uid in project.removed)


def _personally_blocked(uid: str, grants: list) -> bool:
    return any(isinstance(g, dict) and g.get("user") == uid and g.get("role") == "none" for g in grants)


def outside_share(who: dict, grants: list | None, *, project: Project | None = None,
                  past_out: Collection[str] | None = (), inactive: Collection[str] = (),
                  handed_to=None, now: datetime) -> dict | None:
    if _shut_out(who, grants, project, past_out, inactive) or unassigned_state(handed_to):
        return None
    uid = who["id"]
    mine = [g for g in grants if isinstance(g, dict) and g.get("user") == uid]
    if project is None or uid in past_out or len(mine) != 1 or mine[0].get("role") != "outside":
        return None
    share = mine[0]
    version, digest_, until = share.get("version"), share.get("sha256"), share.get("until")
    if type(version) is not int or version < 1 or not isinstance(digest_, str) or not isinstance(until, str):
        return None
    try:
        return share if now < _time(until) else None
    except ValueError:
        return None


def level(who: dict, owner, prepared_by, grants: list | None, *, project: Project | None = None,
          past_out: Collection[str] | None = (), inactive: Collection[str] = (), orphan_owner: str = "",
          admin: bool = False, handed_to=None, ownerless: Collection[str] = ()) -> int:
    """`grants` from `read_grants` and `past_out` from `out_of_past`, or for a damaged meeting from
    `removed_anywhere_or_revoked`; None in either opens nothing.
    `orphan_owner` manages meetings whose lead is in LEGACY_OWNERS. `inactive` holds the suspended and
    deleted accounts, never guests."""
    if _shut_out(who, grants, project, past_out, inactive) or unassigned_state(handed_to):
        return NONE
    uid = who["id"]
    lead = _lead(owner, prepared_by, orphan_owner, handed_to)
    past = uid in past_out
    if uid == lead and not past:
        return MANAGE
    if _personally_blocked(uid, grants):
        return NONE
    member = project is not None and uid in project.members
    if member and lead_gone(owner, prepared_by, project=project, past_out=past_out, inactive=inactive,
                            orphan_owner=orphan_owner, handed_to=handed_to, ownerless=ownerless):
        return MANAGE
    shared = NONE if past or not admin else max((ROLES.get(g["role"], NONE) for g in _shares(who, grants)), default=NONE)
    recorder = not past and uid == owner and owner not in LEGACY_OWNERS
    return max(shared, SIGNED_IN_LEVEL, ADMIN_LEVEL if admin else NONE, EDIT if member or recorder else NONE)


class Audience(NamedTuple):
    meta: dict
    grants: list | None
    projects: dict | None
    inactive: Collection[str] = ()

    def views(self, who: dict, *, admin: bool) -> bool:
        return level(who, self.meta.get("owner"), self.meta.get("prepared_by"), self.grants, admin=admin,
                     **judged_facts(self.meta, self.grants, self.projects, self.inactive)) >= VIEW

    def allows_guest_assignment(self, who: dict) -> bool:
        if self.grants is None or self.projects is None:
            return False
        facts = judged_facts(self.meta, self.grants, self.projects, self.inactive)
        past = facts["past_out"]
        return (past is not None and not _shut_out(who, self.grants, facts["project"], past, self.inactive)
                and who["id"] not in past and not _personally_blocked(who["id"], self.grants))

    def named(self) -> set:
        meta = self.meta
        found = {meta.get("owner"), (self.projects or {}).get("orphan_owner"), *self.inactive}
        found.update(who.get("id") for who in (meta.get("prepared_by"), meta.get("handed_to")) if isinstance(who, dict))
        found.update(g.get("user") for g in self.grants or () if isinstance(g, dict))
        for entry in (self.projects or {}).get("projects", {}).values():
            found.update(entry.get("members", []), entry.get("removed", {}))
        return {uid for uid in found if isinstance(uid, str) and uid}

    def groups(self) -> set:
        return {g["group"] for g in self.grants or () if isinstance(g, dict) and isinstance(g.get("group"), str)}


_ANYONE_ELSE = "\0anyone else"


def covers(wide: Audience, narrow: Audience) -> bool:
    accounts = wide.named() | narrow.named() | {_ANYONE_ELSE}
    memberships = [[], *([group] for group in narrow.groups())]
    return all(wide.views(who, admin=admin)
               for uid in accounts for groups in memberships for admin in (False, True)
               for who in [{"id": uid, "groups": groups}] if narrow.views(who, admin=admin))


def guest_may_write(who: dict, owner, method: str, route: str, audio_pending: bool, prepared_by=None) -> bool:
    """Whether a guest may send to `route` for a meeting `owner` records."""
    uid = who.get("id")
    if method != "POST" or not uid or uid != owner or GUEST_GROUP not in (who.get("groups") or ()):
        return False
    preparer = prepared_by.get("id") if isinstance(prepared_by, dict) else None
    if route == "discard" and preparer not in (None, "", uid):
        return False
    return route in GUEST_RECORDING_ROUTES or (audio_pending and route in GUEST_OPEN_ROUTES)


def may_listen(who: dict, owner, prepared_by, grants: list | None, *, project: Project | None = None,
               past_out: Collection[str] | None = (), inactive: Collection[str] = (), orphan_owner: str = "",
               admin: bool = False, handed_to=None, ownerless: Collection[str] = ()) -> bool:
    """Whether `who` may hear the recording: editors do, viewers only when every view grant says so."""
    got = level(who, owner, prepared_by, grants, project=project, past_out=past_out, inactive=inactive,
                orphan_owner=orphan_owner, admin=admin, handed_to=handed_to, ownerless=ownerless)
    if got != VIEW:
        return got > VIEW
    views = [g for g in _shares(who, grants) if ROLES.get(g["role"]) == VIEW]
    return bool(views) and all(g.get("listen") is True for g in views)


def meeting_files(recordings_root: Path) -> list[Path]:
    from realminute.recording.session import _metadata_less_audio_bytes

    live = [folder / "metadata.json" for folder in recordings_root.glob("*/")
            if folder.is_dir() and not folder.name.startswith(("_", "."))
            and ((folder / "metadata.json").exists() or _metadata_less_audio_bytes(folder) > 0)]
    trashed = [folder / "metadata.json" for folder in recordings_root.glob("_trash/*/") if folder.is_dir()]
    return live + trashed


def read_meeting(path: Path, *, reject_damaged: bool = True) -> dict:
    from realminute.recording.manager import loads_undamaged

    meta = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("unreadable meeting")
    if reject_damaged and path.parent.parent.name != "_trash" and not loads_undamaged(path.parent):
        raise ValueError("damaged meeting")
    return meta


def account_ended(account_id: str) -> bool:
    return account_id in _inactive()


class ReferenceEditor(NamedTuple):
    session_id: str
    groups: tuple[str, ...] = ()
    admin: bool = False
    lead_only: bool = False


def may_send_reference(recordings_root: Path, account_id: str, editor: ReferenceEditor) -> bool:
    sid = editor.session_id
    if not sid or sid.startswith((".", "_")) or Path(sid).name != sid:
        return False
    try:
        meeting = read_meeting(recordings_root / sid / "metadata.json")
        grants = read_grants(recordings_root, sid)
        facts = judged_facts(meeting, grants, read_projects(recordings_root), _inactive())
    except (OSError, ValueError, RecursionError):
        return False
    owner, prepared = meeting.get("owner"), meeting.get("prepared_by")
    if editor.lead_only and account_id != _lead(owner, prepared, facts["orphan_owner"], facts["handed_to"]):
        return False
    return level({"id": account_id, "groups": editor.groups}, owner, prepared, grants,
                 admin=editor.admin, **facts) >= EDIT


def shown_name(folder: str) -> str:
    stamp = re.match(r"\d{8}_\d{6}(?=_)", folder)
    return stamp.group(0) if stamp else folder


def _report(recordings_root: Path) -> str:
    projects = read_projects(recordings_root)
    if projects is None:
        raise ValueError("unreadable projects file")
    owners: Counter = Counter()
    found: Counter = Counter()
    unreadable = []
    metas = meeting_files(recordings_root)
    for path in metas:
        try:
            meta = read_meeting(path)
            lead = _lead(meta.get("owner"), meta.get("prepared_by"), "", meta.get("handed_to"))
            project = project_of(projects, meta.get("project_source"), meta.get("project_id"))
            owners["주인 비었음·owner·익명" if lead in LEGACY_OWNERS else f"주인 {lead}"] += 1
            found["프로젝트 못 찾음" if project is None else "프로젝트 찾음"] += 1
        except (OSError, ValueError, RecursionError, AttributeError, TypeError):
            unreadable.append(shown_name(path.parent.name))
    from realminute.publish import wiki_may_have
    on_wiki = sorted(shown_name(path.parent.name) for path in metas
                     if wiki_may_have(path.parent) and _nobody_else_reads(path.parent, root=recordings_root))
    return "\n".join([f"회의 {len(metas)}건 (휴지통 포함)",
                      *(f"{name}: {found[name]}" for name in ("프로젝트 찾음", "프로젝트 못 찾음")),
                      *(f"{name}: {n}" for name, n in sorted(owners.items())),
                      f"읽지 못함: {len(unreadable)}", *(f"  {name}" for name in sorted(unreadable)),
                      *([f"비공개인데 위키에 남았을 수 있는 문서: {len(on_wiki)}"] if on_wiki else []),
                      *(f"  {name}" for name in on_wiki)])


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m realminute.access")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("report", help="회의 수를 주인·프로젝트별로 셉니다").add_argument("recordings_root", type=Path)
    migrate = commands.add_parser(
        "migrate", fromfile_prefix_chars="@",
        help="접근 기능을 켜기 전에 옛 회의를 「공용」으로 옮기고 계정을 구성원으로 넣습니다(서버를 끄고 실행)")
    migrate.add_argument("recordings_root", type=Path)
    migrate.add_argument("--account", action="append", default=[], help="편집 구성원이 될 계정 id (여러 번)")
    migrate.add_argument("--confirm-unreadable", type=int, metavar="N",
                         help="읽지 못하는 회의 N건을 확인했고 그대로 두고 이전합니다")
    migrate.add_argument("--project", action="append", default=[], help="이 서버의 프로젝트 id (여러 번)")
    migrate.add_argument("--orphan-owner", default="", help="주인 없는 옛 회의를 관리할 계정 id")
    migrate.add_argument("--redo", action="store_true", help="되돌린 이전을 다시 합니다")
    commands.add_parser("undo", help="migrate가 바꾼 것을 되돌립니다(서버를 끄고 실행)").add_argument(
        "recordings_root", type=Path)
    args = parser.parse_args(argv)
    if not args.recordings_root.is_dir():
        parser.error("녹음 폴더가 없습니다")
    from realminute import access_migration
    try:
        if args.command == "migrate":
            print(access_migration.migrate(args.recordings_root, args.account, args.project,
                                           orphan_owner=args.orphan_owner, redo=args.redo,
                                           confirmed=args.confirm_unreadable))
        elif args.command == "undo":
            print(access_migration.undo(args.recordings_root))
        else:
            print(_report(args.recordings_root))
            state = access_migration.state(args.recordings_root)
            if state:
                print(f"이전 상태: {state}")
    except access_migration.Refused as exc:
        parser.error(str(exc))
    except ValueError:
        parser.error("projects.json을 읽지 못했습니다")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
