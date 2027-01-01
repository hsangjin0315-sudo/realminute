"""Required approval of one minutes version before it is confirmed or published.

`<recordings root>/_approval/<session id>.json` keeps who wrote the meeting's content and every decision:

    {"authors": ["<id>"], "decisions": [{"version": 1, "sha256": "...", "approver": "<id>",
                                         "decision": "approved", "at": "...", "reason": ""}]}

A decision binds the version's bytes, so a changed file needs a new one.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from realminute.fileio import atomic_write_text

DECISIONS = ("approved", "rejected")
_LOCK = threading.Lock()


def _path(recordings_root, session_id: str) -> Path:
    return Path(recordings_root) / "_approval" / f"{session_id}.json"


def load(recordings_root, session_id: str) -> dict:
    """Raises when the file exists but cannot be read, so nothing is approved or overwritten."""
    try:
        text = _path(recordings_root, session_id).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"authors": [], "decisions": []}
    data = json.loads(text)
    if not (isinstance(data, dict) and isinstance(data.get("authors"), list)
            and isinstance(data.get("decisions"), list)):
        raise ValueError("unreadable approval file")
    return data


def _save(recordings_root, session_id: str, data: dict) -> None:
    atomic_write_text(_path(recordings_root, session_id), json.dumps(data, ensure_ascii=False),
                      refuse_symlink=True)


def add_author(recordings_root, session_id: str, uid: str) -> None:
    with _LOCK:
        data = load(recordings_root, session_id)
        if uid not in data["authors"]:
            data["authors"].append(uid)
            _save(recordings_root, session_id, data)


def decide(recordings_root, session_id: str, version: int, sha256: str, approver: str,
           decision: str, reason: str, name: str = "") -> None:
    with _LOCK:
        data = load(recordings_root, session_id)
        data["decisions"].append({
            "version": version, "sha256": sha256, "approver": approver, "name": name, "decision": decision,
            "reason": reason, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        _save(recordings_root, session_id, data)


def state(recordings_root, session_id: str, version: int, sha256: str) -> str:
    """"approved", "rejected" or "pending": the latest decision on exactly these bytes."""
    try:
        decisions = load(recordings_root, session_id)["decisions"]
    except (OSError, ValueError, RecursionError):
        return "pending"
    for item in reversed(decisions):
        if isinstance(item, dict) and item.get("version") == version and item.get("sha256") == sha256:
            return item["decision"] if item.get("decision") in DECISIONS else "pending"
    return "pending"
