"""Which glossary layers one meeting may read and write."""
from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import NamedTuple

from realminute import access, access_migration, context
from realminute.context import Scope
from realminute.fileio import atomic_write_text

LAYERS_ENV = "MINUTES_GLOSSARY_LAYERS"
_SIGN_IN_OFF = Scope()
_CANNOT_JUDGE = Scope(write=None)
_LOG = logging.getLogger(__name__)

_enabled = False
_admins: frozenset = frozenset()
_inactive = None
_people = None
_root: Path | None = None


class _Meeting(NamedTuple):
    lead: str
    lead_is_account: bool
    in_project: bool
    viewers: frozenset
    viewers_complete: bool


def configure(*, enabled: bool, admin_groups=(), inactive=None, people=None) -> None:
    global _enabled, _admins, _inactive, _people
    _enabled, _admins, _inactive, _people = bool(enabled), frozenset(admin_groups), inactive, people
    _sync_sign_in_mark()


def _judge(folder: Path) -> _Meeting:
    meta = access.read_meeting(folder / "metadata.json")
    grants = access.read_grants(folder.parent, str(meta.get("session_id") or folder.name))
    projects = access.read_projects(folder.parent)
    if grants is None or projects is None:
        raise ValueError("unreadable access files")
    facts = access.judged_facts(meta, grants, projects, frozenset(_inactive()) if _inactive else frozenset())
    groups = None if _people is None else {p["id"]: frozenset(p.get("groups") or ()) for p in _people()}
    lead = access.lead_of(meta, facts["orphan_owner"])
    members = facts["project"].members if facts["project"] else frozenset()
    prepared_by = meta.get("prepared_by")
    candidates = {lead, meta.get("owner"), prepared_by.get("id") if isinstance(prepared_by, dict) else None,
                  *members, *(g.get("user") for g in grants if isinstance(g, dict))}
    shared = {g["group"] for g in grants if isinstance(g, dict) and g.get("role") in access.ROLES
              and isinstance(g.get("group"), str)}
    if facts["handed_to"] and not lead:
        shared |= _admins
    if groups is not None:
        candidates |= {uid for uid, mine in groups.items() if mine & shared}

    def sees(uid) -> bool:
        mine = (groups or {}).get(uid, frozenset())
        return access.level({"id": uid, "groups": mine}, meta.get("owner"), prepared_by, grants,
                            admin=bool(mine & _admins), **facts) >= access.VIEW

    viewers = frozenset(uid for uid in candidates
                        if isinstance(uid, str) and uid not in access.LEGACY_OWNERS and sees(uid))
    presumed_account = lead not in access.LEGACY_OWNERS and (
        groups is None or (lead in groups and access.GUEST_GROUP not in groups[lead]))
    return _Meeting(lead, presumed_account, bool(members), viewers, groups is not None or not shared)


def scope_for(session_dir) -> Scope:
    if not _enabled:
        return _SIGN_IN_OFF
    try:
        folder = Path(session_dir).resolve()
        if folder.parent != _root:
            return _CANNOT_JUDGE
        meeting = _judge(folder)
    except Exception:
        _LOG.warning("glossary layers unknown; company words only, nothing learned", exc_info=True)
        return _CANNOT_JUDGE
    read = ("company",)
    if meeting.viewers_complete and len(meeting.viewers) == 1:
        read += tuple(f"user:{uid}" for uid in meeting.viewers)
    if meeting.in_project:
        write = "company" if meeting.lead_is_account else None
    else:
        write = f"user:{meeting.lead}" if meeting.lead_is_account and meeting.lead in meeting.viewers else None
    return Scope(read, write)


def provider_for(scope: Scope, env=None):
    """The vocabulary provider limited to `scope`. A provider without layers comes back as it is."""
    provider = context.resolve_vocabulary_provider(env)
    if not isinstance(provider, context.GlossaryVocabularyProvider):
        return provider
    scoped = copy.copy(provider)
    scoped.store = context.GlossaryStore(provider.store.dir, scope)
    return scoped


def learner_for(scope: Scope, env=None):
    """The provider to learn through, None when nothing may be learned. Raises ValueError like the resolver."""
    if scope.write is None:
        return None
    provider = provider_for(scope, env)
    if scope.write != "company" and not isinstance(provider, context.GlossaryVocabularyProvider):
        return None
    return provider


def _layer_of(session_id: str) -> str | None:
    projects = access.read_projects(_root)
    if projects is None:
        return None
    first_admin = projects.get("orphan_owner")
    fallback = f"user:{first_admin}" if isinstance(first_admin, str) and first_admin else None
    folder = _root / session_id
    if not session_id or Path(session_id).name != session_id or not (folder / "metadata.json").is_file():
        return fallback
    try:
        meeting = _judge(folder)
    except Exception:
        _LOG.warning("learned words of %s stay unread", session_id, exc_info=True)
        return None
    if meeting.in_project:
        return "company"
    return f"user:{meeting.lead}" if meeting.lead_is_account and meeting.lead in meeting.viewers else fallback


def start(recordings_root) -> None:
    """Call when a server makes its recordings folder."""
    global _root
    _root = Path(recordings_root).resolve()
    _sync_sign_in_mark()


def _project_move_settled() -> bool:
    return access_migration.state(_root) in ("", "완료")


def _sync_sign_in_mark() -> None:
    if _root is None:
        return
    try:
        provider = context.resolve_vocabulary_provider(os.environ)
    except ValueError:
        return
    if not isinstance(provider, context.GlossaryVocabularyProvider):
        return
    store = provider.store
    mark = store.dir / context.GLOSSARY_SCOPED_MARK
    try:
        if not _enabled:
            mark.unlink(missing_ok=True)
            return
        store.dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(mark, "")
    except OSError:
        if _enabled and (store.dir / context.GLOSSARY_LEARNED_FILE).exists():
            raise
        _LOG.warning("glossary folder not writable", exc_info=True)
        return
    try:
        if _project_move_settled():
            store.rescope(_layer_of)
    except Exception:
        _LOG.warning("learned words were not judged again; they stay unread", exc_info=True)


def layers_env(scope: Scope) -> str:
    return json.dumps(scope.read, ensure_ascii=False)


def scope_from_env(env=None) -> Scope:
    try:
        layers = json.loads((os.environ if env is None else env).get(LAYERS_ENV) or "[]")
        read = tuple(layer for layer in layers if isinstance(layer, str))
    except (ValueError, TypeError):
        read = ()
    return Scope(read or ("company",), None)
