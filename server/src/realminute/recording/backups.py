"""Backup recordings (#314): a second device records the same meeting as a separate source.

A backup is an ordinary recording session, so chunk receipts, gap recovery, pause and stop work as
they do for the main recording. It lives in its own manager under `<recordings>/_backups`: the
meeting list, search, the sweeps and the live list read only the main manager and never see it, and
the main loader skips `_` folders. Only the recording routes in ROUTES look it up.

The meeting keeps one record per backup in `backup_sources` (label, file relative to the meeting
folder, recording_started_at, upload_complete, added_at: the shape #319 merges from). A backup never
announces itself to screens; it refreshes that record on the meeting, and the meeting announces.
"""
from __future__ import annotations

import datetime
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .config import log
from .manager import SessionDamagedError, SessionManager
from .session import RecordingSession

BACKUP_DIR = "_backups"
# One backup per meeting for now. A cloud start is never refused:
# by the time the cloud relay opens it, the device has already recorded into the cloud.
MAX_ACTIVE = 1
# The recording routes a backup answers. Everything else (memo, info, attachments, minutes) is the meeting's.
ROUTES = frozenset({
    "/api/meetings/start", "/api/meetings/chunk", "/api/meetings/stop", "/api/meetings/stop-stalled",
    "/api/meetings/finalize-received", "/api/meetings/relay-seen", "/api/meetings/pause",
    "/api/meetings/transcribe", "/api/meetings/discard",
})


class BackupSession(RecordingSession):
    main: Optional[SessionManager] = None  # set by BackupManager once the session exists

    def finish_meeting(self) -> RecordingSession:
        if self.main is not None and self.backup_of:
            return self.main.get_session_for_write(self.backup_of) or self
        return self

    def _announce(self) -> None:
        if self.main is not None and self.backup_of:
            refresh_meeting(self, self.main)


class BackupManager(SessionManager):
    session_class = BackupSession

    def __init__(self, base_dir: Path, main: SessionManager):
        self.main = main
        main.backups = self
        super().__init__(base_dir)
        for backup in self.sessions.values():
            if backup.device_recovery:
                try:
                    refresh_meeting(backup, main)
                except OSError:
                    log.warning("Could not refresh recovered backup %s", backup.session_id)

    def _load_session_dir(self, s_dir: Path, *, readonly: bool = False) -> Optional[RecordingSession]:
        session = super()._load_session_dir(s_dir, readonly=readonly)
        if isinstance(session, BackupSession):
            session.main = self.main
        return session

    def create_session(self, **kwargs: Any) -> RecordingSession:
        session = super().create_session(**kwargs)
        if isinstance(session, BackupSession):
            session.main = self.main
        return session


def open_manager(recordings_dir: Path, main: SessionManager) -> BackupManager:
    return BackupManager(Path(recordings_dir) / BACKUP_DIR, main)


def _entry(backup: RecordingSession, meeting: RecordingSession, added_at: str) -> Dict[str, Any]:
    marker = meeting.recording_finish_requested
    active = meeting.recording_finish_request_active()
    done = backup.status == "completed" and not backup.late_chunk_recovery_open()
    saved = backup.recording_upload_complete() if marker else done and backup.bytes_written > 0
    return {
        "label": backup.session_id,
        "session_id": backup.session_id,
        "file": os.path.relpath(backup.audio_path, meeting.session_dir),
        "recording_started_at": backup.recording_started_at or "",
        "upload_complete": saved,
        "finish_pending": bool(marker and active and not saved),
        "recording_finish_unverified": backup.recording_finish_unverified,
        "recording_finish_acknowledged": backup.recording_finish_acknowledged,
        "paused": backup.paused_now(),
        "recording_stalled": backup.recording_stalled(),
        "relay_sealed": (backup.relay_progress or {}).get("sealed"),
        "added_at": added_at,
        "status": backup.status,
        "owner_name": backup.owner_name or "",
        **({"received_chunks": len(backup.chunk_index)}
           if done and backup.chunk_index and not backup.device_recovery else {}),
        **({"device_recovery": backup.device_recovery} if backup.device_recovery else {}),
    }


def refresh_meeting(backup: RecordingSession, main: SessionManager) -> None:
    """Bring the meeting's record of this backup up to date. Saves (and so announces) only on a change."""
    try:
        meeting = main.get_session_for_write(backup.backup_of)
    except SessionDamagedError:
        return
    if meeting is None:
        return
    with backup._lock, meeting._lock:
        entries = list(meeting.backup_sources)
        previous = meeting.backup_sources, meeting.merge_info
        at = next((i for i, e in enumerate(entries) if e.get("session_id") == backup.session_id), None)
        if backup.status == "deleted":
            if at is None:
                return
            del entries[at]
        else:
            added = entries[at].get("added_at", "") if at is not None else datetime.datetime.now().isoformat()
            fresh = _entry(backup, meeting, added)
            if at is not None and entries[at] == fresh:
                return
            if at is None:
                entries.append(fresh)
            else:
                if backup.device_recovery and entries[at].get("file") != fresh["file"]:
                    meeting.merge_info = {}
                entries[at] = fresh
        meeting.backup_sources = entries
        try:
            meeting._save_metadata()
        except OSError:
            if backup.device_recovery:
                meeting.backup_sources, meeting.merge_info = previous
            raise


def start(main: SessionManager, backups: BackupManager, meeting_sid: str, *, cloud: bool,
          **create: Any) -> Tuple[Optional[RecordingSession], str]:
    """Open a backup of a recorded meeting. (None, reason) when it cannot be one:
    "no-meeting", "not-portal", "ended", "sealed", or, for direct starts only, "backup-taken"."""
    try:
        meeting = main.get_session_for_write(meeting_sid)
    except SessionDamagedError:
        meeting = None
    if meeting is None:
        return None, "no-meeting"
    with meeting._lock:
        if meeting.recording_source != "portal_recording":
            return None, "not-portal"
        if meeting.status != "recording":
            return None, "ended"
        if meeting.recording_finish_request_active() or (
            meeting.recording_relay == "cloud" and (meeting.relay_progress or {}).get("sealed")
        ):
            return None, "sealed"
        active = [e for e in meeting.backup_sources if e.get("status") == "recording"]
        if len(active) >= MAX_ACTIVE and not cloud:
            return None, "backup-taken"
        # The title keeps the backup's number apart from the meeting's (both are time + title).
        backup = backups.create_session(**{**create, "title": f"{meeting.title or '회의'} 예비 녹음",
                                           "recording_source": "portal_recording"})
        backup.backup_of = meeting.session_id
        if cloud:
            backup.recording_relay = "cloud"
        backup._save_metadata()
    return backup, ""


def find(backend: Any, sid: str) -> Optional[RecordingSession]:
    manager = getattr(backend, "backup_manager", None)
    return manager.get_session_for_write(sid) if manager is not None else None


def discard(backend: Any, backup: RecordingSession) -> Dict[str, Any]:
    """Cancel a backup: move it to the backups' trash and drop it from the meeting."""
    result = backend.backup_manager.delete_session(backup.session_id)
    if result.get("ok"):
        backup.status = "deleted"
        refresh_meeting(backup, backend.session_manager)
    return result
