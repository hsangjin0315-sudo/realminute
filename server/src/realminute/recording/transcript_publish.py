from __future__ import annotations

import json
import os
import re
from pathlib import Path

from ..failure_cause import safe_to_show
from ..fileio import atomic_write_bytes, atomic_write_text, read_session_bytes, read_session_text
from ..job import JobStore, SessionLock
from .config import log


_JOURNAL = ".transcript-publication"
_MARKER = "pending"
_TRANSCRIPT_FILES = ("meeting_input_bundle.md", "transcription_bundle.json")
_METADATA = "metadata.json"
_FILES = (*_TRANSCRIPT_FILES, _METADATA)
_OWNED_METADATA = ("last_transcript_receipt", "transcribe_status", "transcript_check", "transcript_ack",
                   "recording_issues")


def publication_pending(session_dir: Path) -> bool:
    return (session_dir / _JOURNAL / _MARKER).exists()


def begin_publication(session_dir: Path, job_id: str, *, local_authoring: bool = False) -> Path:
    journal = session_dir / _JOURNAL
    journal.mkdir(mode=0o700)
    try:
        files = []
        for name in _FILES:
            original = session_dir / name
            if original.is_symlink():
                raise safe_to_show(ValueError("녹취록 저장 위치를 확인할 수 없습니다."))
            if original.exists():
                os.link(original, journal / name)
                files.append(name)
        marker = {"job_id": job_id, "files": files}
        if local_authoring:
            marker["local_authoring"] = True
        atomic_write_text(journal / _MARKER, json.dumps(marker), fsync_dir=True)
    except (OSError, ValueError):
        discard_publication(journal)
        raise
    return journal


def _read_marker(journal: Path) -> dict | None:
    path = journal / _MARKER
    if path.is_symlink():
        raise ValueError("Invalid transcription publication marker")
    try:
        if path.stat().st_size > 1024:
            raise ValueError("Invalid transcription publication marker")
        record = json.loads(read_session_text(path, encoding="utf-8"))
    except FileNotFoundError:
        return None
    job_id = record.get("job_id") if isinstance(record, dict) else None
    files = record.get("files") if isinstance(record, dict) else None
    if (not isinstance(job_id, str) or not re.fullmatch(r"[\w-]{1,128}", job_id)
            or not isinstance(files, list) or any(name not in _FILES for name in files)):
        raise ValueError("Invalid transcription publication marker")
    return record


def restore_publication(journal: Path, marker: dict | None = None) -> None:
    marker = marker or _read_marker(journal)
    if marker is None:
        raise ValueError("Missing transcription publication marker")
    files = marker["files"]
    for name in _FILES:
        backup = journal / name
        original = journal.parent / name
        if backup.is_symlink() or original.is_symlink() or (name in files and not backup.is_file()):
            raise ValueError("Cannot restore transcription publication")
    metadata = journal.parent / _METADATA
    current = json.loads(read_session_text(metadata, encoding="utf-8"))
    previous = json.loads(read_session_text(journal / _METADATA, encoding="utf-8"))
    if not isinstance(current, dict) or not isinstance(previous, dict):
        raise ValueError("Cannot restore transcript metadata")
    for key in _OWNED_METADATA:
        if key in previous:
            current[key] = previous[key]
        else:
            current.pop(key, None)
    for name in _TRANSCRIPT_FILES:
        original = journal.parent / name
        if name in files:
            atomic_write_bytes(original, read_session_bytes(journal / name), fsync_dir=True, refuse_symlink=True)
        else:
            original.unlink(missing_ok=True)
    atomic_write_text(metadata, json.dumps(current, ensure_ascii=False, indent=2),
                      fsync_dir=True, refuse_symlink=True)


def discard_publication(journal: Path) -> None:
    (journal / _MARKER).unlink(missing_ok=True)
    for path in journal.iterdir():
        path.unlink()
    journal.rmdir()


def recover_publications(recordings_dir: Path, jobs: JobStore) -> None:
    for journal in recordings_dir.glob(f"*/{_JOURNAL}"):
        lock_path = journal.parent / "job.lock"
        if journal.is_symlink() or journal.parent.is_symlink() or lock_path.is_symlink() or not journal.is_dir():
            continue
        lock = SessionLock(lock_path)
        acquired = False
        try:
            acquired = lock.acquire()
            if not acquired:
                continue
            marker = _read_marker(journal)
            if marker is not None:
                job_id = marker["job_id"]
                job = jobs.load(job_id) or {}
                request = job.get("request")
                if job.get("session_id") != journal.parent.name or not isinstance(request, dict):
                    raise ValueError("Transcription publication does not match its job")
                if marker.get("local_authoring") is True:
                    if job.get("phase") != "minutes" or request.get("operation"):
                        raise ValueError("Invalid local authoring job")
                    committed = any(isinstance(step, dict) and step.get("stage") == "authoring"
                                    for step in job.get("stages") or [])
                elif request.get("operation") == "transcript_only":
                    committed = job.get("stage") == "transcript_completed"
                else:
                    raise ValueError("Transcription publication does not match its job")
                if not committed:
                    restore_publication(journal, marker)
            discard_publication(journal)
            if marker is not None:
                for suffix in ("md", "json"):
                    (journal.parent / f".{marker['job_id']}.transcript.{suffix}").unlink(missing_ok=True)
        except (OSError, ValueError):
            log.exception("Cannot recover transcript publication for %s", journal.parent.name)
        finally:
            if acquired:
                lock.release()
