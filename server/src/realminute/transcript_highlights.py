from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import fields, fileio


def revision(segments: list) -> str:
    lines = [(s["start_sec"], s["end_sec"], s.get("speaker_label", s["speaker"]), s["text"]) for s in segments]
    return hashlib.sha256(json.dumps(lines, separators=(",", ":")).encode()).hexdigest()


def path_for(session_dir, identity: str, transcript_revision: str) -> Path:
    account = hashlib.sha256(identity.encode()).hexdigest()[:32]
    return Path(session_dir) / "highlights" / f"{account}-{transcript_revision}.json"


def load(path: Path, total: int) -> list[int] | None:
    try:
        data = json.loads(fileio.read_session_text(path))
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RecursionError):
        return None
    indices = data.get("highlights") if isinstance(data, dict) else None
    if not isinstance(indices, list) or not all(fields.is_whole_number(i, 0, total - 1) for i in indices):
        return None
    return sorted(set(indices))


def save(path: Path, indices: list[int]) -> None:
    fileio.write_session_text(path, json.dumps({"highlights": indices}, separators=(",", ":")))
