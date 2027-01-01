from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Optional

from . import access
from .ai import catalog
from .fileio import atomic_write_text
from .source_tools import stats_path, validate_command

log = logging.getLogger(__name__)

WRITERS_ENV = "MINUTES_MCP_WRITERS"
SEARCH_COMMAND_ENV = "MINUTES_MCP_SEARCH_COMMAND"
PGSERVICEFILE_ENV = "MINUTES_MCP_PGSERVICEFILE"
_SOURCE_ENV_NAMES = ("HOME", "PATH", "USER", "LOGNAME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT",
                     "TEMP", "TMP")
CONSENT_FILENAME = "reference_consent.json"
TICKETS_DIRNAME = "_mcp_tickets"
DEFAULT_TICKET_TTL_SECONDS = 900
LOCAL_ACCOUNT_ID = "_local"
TOOL_CAPABLE_CHOICES = frozenset(c.id for c in catalog.CHOICES.values() if c.company_tools)
PC_TOOL_CHOICES = frozenset(e.id for e in catalog.ENGINES.values() if e.connect == "login")

PressKind = Literal["editor", "guest_stop", "none"]
AiKind = Literal["tools", "no_tools", "none"]
AnswerKind = Literal["once", "always", "refuse", "other_place", "unanswered"]
StartAction = Literal["with", "without", "hold", "no"]
PreferenceMode = Literal["ask", "always"]

NOT_CONFIRMED = (
    "사내 자료를 AI에 보낼지 확인되지 않아 AI를 실행하지 않았습니다. 녹취와 메모는 그대로 있습니다. "
    "다시 눌러 확인해 주세요."
)
WITHDRAWN = "사내 자료 확인이 철회되어 AI 검토에 보내지 않았습니다."

_STORE_LOCK = threading.Lock()
_FOLDER_COMMAND: Optional[Callable[[], str]] = None


@dataclass(frozen=True)
class ConsentProof:
    account_id: str
    places: frozenset[str]
    source: Literal["always", "once"]
    granted_at: str
    editor: Optional[access.ReferenceEditor] = None


def mcp_writers() -> frozenset[str]:
    raw = os.environ.get(WRITERS_ENV, "")
    tokens = [part.strip().lower() for part in raw.replace(",", " ").split() if part.strip()]
    return frozenset(t for t in tokens if t in TOOL_CAPABLE_CHOICES)


def use_folder_search(command: Optional[Callable[[], str]]) -> None:
    global _FOLDER_COMMAND
    _FOLDER_COMMAND = command


def mcp_search_command() -> str:
    """The configured connector command, else the one for the folder connected in the app."""
    configured = os.environ.get(SEARCH_COMMAND_ENV, "").strip()
    return configured or (_FOLDER_COMMAND() if _FOLDER_COMMAND else "")


def _searches_from_this_pc(choice_id: str) -> bool:
    return choice_id in PC_TOOL_CHOICES and bool(mcp_search_command())


def uses_mcp_tools(choice_id: str) -> bool:
    return bool(choice_id) and (choice_id.lower() in mcp_writers() or _searches_from_this_pc(choice_id))


def active_mcp_writers() -> list[str]:
    return sorted(mcp_writers())


def supports_reference_consent(choice_id: str) -> bool:
    return choice_id in TOOL_CAPABLE_CHOICES or _searches_from_this_pc(choice_id)


def decide_start(
    *,
    press: PressKind,
    ai: AiKind,
    admin_excerpts: bool,
    tools_locked: bool,
    answer: AnswerKind,
) -> tuple[str, StartAction]:
    if press == "none":
        return "S1", "no"
    if ai == "none":
        return "S2", "no"
    if ai == "no_tools" or not admin_excerpts:
        return "S3", "without"
    if not tools_locked:
        return "S4", "no"
    if answer == "always":
        return "S5", "with"
    if press == "editor":
        if answer == "once":
            return "S6", "with"
        if answer == "refuse":
            return "S7", "without"
    return "S8", "hold"


def consent_path(root: Path) -> Path:
    return Path(root) / CONSENT_FILENAME


def tickets_dir(root: Path) -> Path:
    return Path(root) / TICKETS_DIRNAME


def _read_store(root: Path) -> dict | None:
    path = consent_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError):
        log.warning("reference_consent.json is unreadable; failing closed", exc_info=True)
        return None
    return raw if isinstance(raw, dict) else None


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _preferences(store: dict, account_id: str) -> dict[str, PreferenceMode]:
    entries = _mapping(_mapping(store.get("accounts")).get(account_id))
    return {place: mode for place, mode in entries.items() if place and mode in ("ask", "always")}


def account_preferences(root: Path, account_id: str) -> dict[str, PreferenceMode]:
    if not account_id:
        return {}
    with _STORE_LOCK:
        return _preferences(_read_store(root) or {}, account_id)


def missing_places(root: Path, account_id: str, places: Iterable[str]) -> list[str]:
    required = sorted({p for p in places if isinstance(p, str) and p})
    if not required:
        return []
    prefs = account_preferences(root, account_id)
    return [place for place in required if prefs.get(place) != "always"]


def set_preferences(
    root: Path,
    account_id: str,
    places: Iterable[str],
    mode: PreferenceMode,
) -> dict[str, PreferenceMode]:
    if not account_id or mode not in ("ask", "always"):
        raise ValueError("invalid account or consent mode")
    cleaned_places = sorted({p.strip() for p in places if isinstance(p, str) and p.strip()})
    if not cleaned_places:
        raise ValueError("places must be non-empty")
    with _STORE_LOCK:
        store = _read_store(root) or {}
        accounts = _mapping(store.get("accounts"))
        prefs = _preferences(store, account_id)
        for place in cleaned_places:
            if mode == "always":
                prefs[place] = "always"
            else:
                prefs.pop(place, None)
        if prefs:
            accounts[account_id] = prefs
        else:
            accounts.pop(account_id, None)
        store["accounts"] = accounts
        if mode == "ask":
            revoked = _mapping(store.get("revoked_at"))
            dates = _mapping(revoked.get(account_id))
            dates.update(dict.fromkeys(cleaned_places, datetime.now(timezone.utc).isoformat()))
            revoked[account_id] = dates
            store["revoked_at"] = revoked
        atomic_write_text(
            consent_path(root),
            json.dumps(store, ensure_ascii=False, indent=1),
            refuse_symlink=True,
        )
    if mode == "ask":
        revoke_account_tickets(root, account_id, cleaned_places)
    return prefs


def parse_request_answer(
    root: Path,
    account_id: str,
    required_places: Iterable[str],
    raw_consent: Any,
    *,
    is_guest: bool,
) -> tuple[AnswerKind, Optional[Literal["once", "always", "without"]]]:
    required = frozenset(p for p in required_places if isinstance(p, str) and p)
    if not required:
        return "unanswered", None
    submitted = raw_consent if not is_guest and isinstance(raw_consent, dict) else {}
    decision, listed = submitted.get("decision"), submitted.get("places")
    listed_places = set(listed) if isinstance(listed, list) and all(isinstance(p, str) and p for p in listed) else None
    if decision == "without" and listed_places is not None and required <= listed_places:
        return "refuse", "without"
    if not missing_places(root, account_id, required):
        return "always", None
    if decision not in ("once", "always", "without") or listed_places is None:
        return "unanswered", None
    if not required <= listed_places:
        return "other_place", None
    if decision == "always":
        return "always", "always"
    return "once", "once"


def make_proof(account_id: str, places: Iterable[str], source: Literal["always", "once"],
               *, editor: Optional[access.ReferenceEditor] = None) -> ConsentProof:
    return ConsentProof(
        account_id=account_id,
        places=frozenset(p for p in places if isinstance(p, str) and p),
        source=source,
        granted_at=datetime.now(timezone.utc).isoformat(),
        editor=editor,
    )


def proof_covers(proof: Optional[ConsentProof], places: Iterable[str]) -> bool:
    if proof is None or not proof.account_id:
        return False
    required = {p for p in places if isinstance(p, str) and p}
    return bool(required) and required.issubset(proof.places)


def still_granted(root: Path, proof: Optional[ConsentProof], places: Iterable[str],
                  *, session_id: str | None = None) -> bool:
    places = list(places)
    if proof is None or not proof_covers(proof, places) or access.account_ended(proof.account_id):
        return False
    if proof.editor is not None:
        if session_id is not None and session_id != proof.editor.session_id:
            return False
        if not access.may_send_reference(root, proof.account_id, proof.editor):
            return False
    with _STORE_LOCK:
        store = _read_store(root)
    if store is None:
        return False
    if proof.source == "always":
        prefs = _preferences(store, proof.account_id)
        if any(prefs.get(place) != "always" for place in places):
            return False
    dates = _mapping(_mapping(store.get("revoked_at")).get(proof.account_id))
    return all(place not in dates or (isinstance(dates[place], str) and proof.granted_at > dates[place])
               for place in places)


def ticket_is_authorized(root: Path, data: dict) -> bool:
    account, place = data.get("account_id"), data.get("place")
    source, granted_at = data.get("consent_source"), data.get("granted_at")
    if (not isinstance(account, str) or not isinstance(place, str)
            or source not in ("always", "once") or not isinstance(granted_at, str)):
        return False
    editor = None
    if "editor" in data:
        raw = data["editor"]
        if not isinstance(raw, dict):
            return False
        sid, groups = raw.get("session_id"), raw.get("groups")
        admin, lead_only = raw.get("admin"), raw.get("lead_only")
        if (not isinstance(sid, str) or not isinstance(groups, list)
                or not all(isinstance(group, str) for group in groups)
                or not isinstance(admin, bool) or not isinstance(lead_only, bool)):
            return False
        editor = access.ReferenceEditor(sid, tuple(groups), admin, lead_only)
    return still_granted(root, ConsentProof(account, frozenset({place}), source, granted_at, editor), [place])


def blocked_run(choice: Any) -> str:
    if (choice is None or not supports_reference_consent(choice.id) or choice.tools is not None
            or choice.legacy_reference_confirmed):
        return ""
    return NOT_CONFIRMED


def _source_command(raw: str) -> Optional[tuple[str, ...]]:
    try:
        return validate_command(json.loads(raw))
    except ValueError:
        return None


def _source_environment() -> Optional[dict[str, str]]:
    env = {key: os.environ[key] for key in _SOURCE_ENV_NAMES if key in os.environ}
    service_file = os.environ.get(PGSERVICEFILE_ENV)
    if service_file:
        if not Path(service_file).is_absolute():
            return None
        env["PGSERVICEFILE"] = service_file
    return env


def issue_ticket(
    root: Path,
    proof: Optional[ConsentProof],
    *,
    place: str,
    command: str,
    ttl_seconds: int = DEFAULT_TICKET_TTL_SECONDS,
    job_id: str = "",
) -> Optional[Path]:
    cmd = _source_command(command)
    env = _source_environment()
    if not place or cmd is None or env is None or not still_granted(root, proof, [place]):
        return None
    assert proof is not None
    tdir = tickets_dir(root)
    tdir.mkdir(parents=True, exist_ok=True)
    os.chmod(tdir, 0o700)
    ticket_path = tdir / f"{uuid.uuid4().hex}.json"
    payload = {
        "version": 1,
        "place": place,
        "expires_at": int(time.time()) + max(1, int(ttl_seconds)),
        "command": list(cmd),
        "env": env,
        "account_id": proof.account_id,
        "job_id": job_id,
        "consent_source": proof.source,
        "granted_at": proof.granted_at,
    }
    if proof.editor is not None:
        payload["editor"] = proof.editor._asdict()
    atomic_write_text(
        ticket_path,
        json.dumps(payload, ensure_ascii=False),
        refuse_symlink=True,
    )
    os.chmod(ticket_path, 0o600)
    return ticket_path


def revoke_ticket(ticket_path: Optional[Path]) -> None:
    if ticket_path is None:
        return
    try:
        ticket_path.unlink(missing_ok=True)
        stats_path(ticket_path).unlink(missing_ok=True)
    except OSError:
        log.warning("Failed to revoke MCP ticket %s", ticket_path, exc_info=True)


def revoke_account_tickets(
    root: Path,
    account_id: str,
    places: Optional[Iterable[str]] = None,
) -> int:
    tdir = tickets_dir(root)
    if not tdir.is_dir():
        return 0
    place_set = None if places is None else set(places)
    removed = 0
    for entry in list(tdir.glob("*.json")):
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("account_id") != account_id:
            continue
        if place_set is not None and data.get("place") not in place_set:
            continue
        revoke_ticket(entry)
        removed += 1
    return removed


def revoke_places_tickets(root: Path, places: Iterable[str]) -> int:
    tdir = tickets_dir(root)
    if not tdir.is_dir():
        return 0
    place_set = set(places)
    if not place_set:
        return 0
    removed = 0
    for entry in list(tdir.glob("*.json")):
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("place") in place_set:
            revoke_ticket(entry)
            removed += 1
    return removed


def revoke_job_tickets(root: Path, job_id: str) -> None:
    if not job_id:
        return
    for entry in tickets_dir(root).glob("*.json"):
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("job_id") == job_id:
            revoke_ticket(entry)


def revoke_invalid_meeting_tickets(root: Path, session_id: str | None = None) -> None:
    for entry in tickets_dir(root).glob("*.json"):
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        editor = data.get("editor") if isinstance(data, dict) else None
        if (isinstance(editor, dict) and session_id in (None, editor.get("session_id"))
                and not ticket_is_authorized(root, data)):
            revoke_ticket(entry)


def revoke_all_tickets(root: Path) -> int:
    tdir = tickets_dir(root)
    if not tdir.is_dir():
        return 0
    removed = 0
    for entry in list(tdir.glob("*.json")):
        revoke_ticket(entry)
        removed += 1
    for leftover in list(tdir.glob("*.stats")):
        leftover.unlink(missing_ok=True)
    return removed


def read_stats(ticket_path: Path) -> dict[str, Any]:
    try:
        data = json.loads(stats_path(ticket_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
