from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import deque
from typing import Any, Callable, Deque, Dict, Optional, Tuple

from realminute import meeting_info
from .fileio import read_session_bytes

log = logging.getLogger(__name__)

TEXT_UNITS = ("title", "venue", "agenda", "meeting_purpose", "author_model", "speech_language")
PROJECT_KEYS = ("project", "project_source", "project_id")
PARTICIPANTS_KEYS = ("text", "status")
UNITS = TEXT_UNITS + ("participants", "project")
WRITES_KEPT = 32
WRITE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
BASE_MAX = 64


def _participants_text(session: Any) -> str:
    """read_text would turn a stored CRLF into LF and the token would then describe bytes that are not on disk."""
    try:
        return read_session_bytes(session.participants_raw_path).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def unit_value(session: Any, unit: str) -> Any:
    if unit == "participants":
        return {"text": _participants_text(session), "status": getattr(session, "participants_status", "") or ""}
    if unit == "project":
        return {key: getattr(session, key, "") or "" for key in PROJECT_KEYS}
    return getattr(session, unit, "") or ""


def token(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def unit_values(session: Any) -> Dict[str, Any]:
    return {unit: unit_value(session, unit) for unit in UNITS}


def read_info(session: Any) -> Dict[str, Dict[str, Any]]:
    with session._lock:
        values = unit_values(session)
    return {unit: {"value": value, "token": token(value)} for unit, value in values.items()}


def parse(raw: Any) -> Optional[Dict[str, Dict[str, Any]]]:
    if not isinstance(raw, dict) or not raw:
        return None
    request = {}
    for unit, entry in raw.items():
        if unit not in UNITS or not isinstance(entry, dict) or not {"value", "base", "write"} <= entry.keys():
            return None
        base, write = entry["base"], entry["write"]
        if not isinstance(base, str) or len(base) > BASE_MAX or not isinstance(write, str) \
                or not WRITE_ID.fullmatch(write):
            return None
        request[unit] = {"value": entry["value"], "base": base, "write": write}
    return request


def _clean(unit: str, value: Any, clean_info: Callable[[dict], tuple]) -> Optional[Dict[str, Any]]:
    if unit in TEXT_UNITS:
        info, bad = clean_info({unit: value})
        return None if bad else info
    if unit == "project":
        if not isinstance(value, dict) or set(value) != set(PROJECT_KEYS):
            return None
        info, bad = clean_info(value)
        return None if bad else info
    from realminute.recording import clean_participants_text
    if not isinstance(value, dict) or set(value) != set(PARTICIPANTS_KEYS):
        return None
    text, ok = clean_participants_text(value["text"])
    status = meeting_info.clean_participants_status(value["status"])
    if not ok or status is None:
        return None
    return {"participants_text": text or "", "participants_status": status}


def _cleaned_value(unit: str, fields: Dict[str, Any]) -> Any:
    if unit == "participants":
        return {"text": fields["participants_text"], "status": fields["participants_status"]}
    if unit == "project":
        return {key: fields[key] for key in PROJECT_KEYS}
    return fields[unit]


def _store(session: Any, unit: str, fields: Dict[str, Any], apply_info: Callable[[Any, dict], None]) -> None:
    if unit != "participants":
        apply_info(session, fields)
        return
    from realminute.recording import store_optional_inputs
    text = fields["participants_text"]
    if text:
        store_optional_inputs(session, participants_text=text)
    else:
        session.clear_optional_input("participants_text")
    session.participants_status = fields["participants_status"]
    session.clear_input_warnings(["participants_text"])


def _remembered(session: Any, unit: str) -> Deque[Tuple[str, str]]:
    writes = getattr(session, "_info_cas_writes", None)
    if writes is None:
        writes = {}
        session._info_cas_writes = writes
    return writes.setdefault(unit, deque(maxlen=WRITES_KEPT))


def apply(
    session: Any,
    request: Dict[str, Dict[str, Any]],
    clean_info: Callable[[dict], tuple],
    apply_info: Callable[[Any, dict], None],
) -> Tuple[Dict[str, Dict[str, Any]], bool]:
    with session._lock:
        return _apply_locked(session, request, clean_info, apply_info)


def _apply_locked(
    session: Any,
    request: Dict[str, Dict[str, Any]],
    clean_info: Callable[[dict], tuple],
    apply_info: Callable[[Any, dict], None],
) -> Tuple[Dict[str, Dict[str, Any]], bool]:
    results: Dict[str, Dict[str, Any]] = {}
    stored = False
    for unit in UNITS:
        if unit not in request:
            continue
        entry = request[unit]
        writes = _remembered(session, unit)
        fields = _clean(unit, entry["value"], clean_info)
        current = unit_value(session, unit)
        current_token = token(current)
        recorded = next((after for write, after in writes if write == entry["write"]), None)
        if fields is None:
            status = "invalid"
        elif recorded is not None:
            status = "ok" if recorded == current_token else "landed"
        elif _cleaned_value(unit, fields) == current:
            if unit == "participants" and not fields["participants_text"] \
                    and not session.has_saved_optional_input("participants_text"):
                session.clear_optional_input("participants_text")
            status = "ok"
            writes.append((entry["write"], current_token))
        elif entry["base"] != current_token:
            status = "conflict"
        else:
            _store(session, unit, fields, apply_info)
            stored = True
            current = unit_value(session, unit)
            current_token = token(current)
            status = "ok"
            writes.append((entry["write"], current_token))
        results[unit] = {"status": status, "value": current, "token": current_token}
    return results, stored
