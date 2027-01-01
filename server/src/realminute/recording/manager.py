"""SessionManager: the registry of sessions on disk, plus damaged-session handling."""
from __future__ import annotations

import datetime
import json
import math
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple

from .. import live
from .. import press as presses
from ..access import audience_lock, read_handover, unassigned_state
from ..failure_cause import public_error
from ..fileio import (
    atomic_write_bytes, atomic_write_text, open_session_write, read_session_bytes, read_session_text)
from ..job import append_chat_message
from ..job import atomic_write_json
from ..job import normalize_doc_profile
from ..speech_languages import normalize_meeting_language
from .config import CHUNK_SEQ_HARD_MAX, log
from .inputs import LEGACY_DELIVERY_KEYS, RESTORE_RETENTION_FILE, TRASH_RETENTION_DAYS, _trash_candidates_for, _trash_order_key, _under_trash_lock, normalize_project_key, sweep_merge_workdirs, sweep_orphan_upload_temps, sweep_stale_memo_archives, sweep_superseded_archives
from .session import PREPARING_IDLE_SEC, RECOVERED_AUDIO_NAME, RecordingSession, _clean_iso, _clean_pause_intervals, _metadata_less_audio_bytes, _preparing_is_empty, _retaken_by, audio_ext
from .audio import _clean_audio_segments, clean_recording_issues, clean_seq_list
from .transcribing import normalize_time_zone
from .meeting_paths import sanitize_filename

_BACKFILL_LOCK = threading.Lock()
_backfill_started = False

# Directory names are limited to 255 bytes on POSIX filesystems, not characters.
_SESSION_ID_BYTES_MAX = 200


def _fit_session_id(text: str, max_bytes: int = _SESSION_ID_BYTES_MAX) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    fitted = raw[:max_bytes].decode("utf-8", "ignore").rstrip("-_.")
    return fitted or "meeting"


def _trash_minutes_title(entry_dir: Path) -> str:
    try:
        idx_path = entry_dir / "minutes" / "index.json"
        if not idx_path.is_file():
            return ""
        index = json.loads(read_session_text(idx_path, encoding="utf-8"))
        vnum = index.get("current_version") if isinstance(index, dict) else None
        if not vnum:
            return ""
        md_path = entry_dir / "minutes" / f"v{int(vnum)}" / "minutes.md"
        if not md_path.is_file():
            return ""
        text = read_session_text(md_path, encoding="utf-8")
    except (OSError, ValueError, TypeError):
        return ""
    match = re.search(r"^#\s+(.+?)\s*$", text, re.MULTILINE)
    title = match.group(1).strip() if match else ""
    if title == "회의":
        subtitle = re.search(r"^#\s+회의\s*\n\s*-\s*(.+?)\s*$", text, re.MULTILINE)
        title = subtitle.group(1).strip() if subtitle else ""
    return title if title and title != "회의" else ""


def _trash_display_title(entry_dir: Path, data: Dict[str, Any]) -> str:
    raw = str(data.get("title") or "")
    source = data.get("title_source") or ("explicit" if raw.strip() != "회의" else "default")
    if source == "explicit":
        return raw
    return _trash_minutes_title(entry_dir) or raw


class SessionManager:
    """녹음 세션 레지스트리."""

    session_class = RecordingSession
    backups: Optional[SessionManager] = None

    id_label = ""
    """When set, new session ids carry this word in place of the project and title."""

    def __init__(self, base_dir: Path):
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.sessions: Dict[str, RecordingSession] = {}
        self._lock = threading.Lock()
        self.device_start_lock = threading.Lock()
        self._load_existing_sessions()
        try:
            self.orphan_temps_swept = sweep_orphan_upload_temps(self.base_dir)
        except Exception:
            self.orphan_temps_swept = 0
        try:
            self.merge_workdirs_swept = sweep_merge_workdirs(self.base_dir, max_age_sec=0)
        except Exception:
            self.merge_workdirs_swept = 0
        try:
            self.memo_archives_swept = sweep_stale_memo_archives(self.base_dir)
        except Exception:
            self.memo_archives_swept = 0
        try:
            self.superseded_swept = sweep_superseded_archives(self.base_dir)
        except Exception:
            self.superseded_swept = 0

    def _load_session_dir(self, s_dir: Path, *, readonly: bool = False) -> Optional[RecordingSession]:
        """단일 세션 디렉터리에서 RecordingSession을 복원한다. 실패하면 None.

        서버 시작 시 전체 스캔(`_load_existing_sessions`)과 휴지통 복원
        (`restore_session`)이 같은 경로를 공유한다. `readonly`가 True이면
        디스크에 아무것도 쓰지 않고 읽어 검증만 한다 — 조각 복원·조립과
        `transcribing` 정규화 저장을 건너뛴다. 휴지통 복원 전 검사에 쓰기
        로더를 쓰면 이동 전에 백업 metadata가 덧써져 원래 보관 기한이
        지워진다(#94).
        """
        meta_file = s_dir / "metadata.json"
        if not meta_file.exists():
            return None
        try:
            meta = json.loads(read_session_text(meta_file, encoding="utf-8"))
            if isinstance(meta, dict) and ("deleted_at" in meta or "purge_after" in meta):
                try:
                    is_live = s_dir.parent == self.base_dir
                except Exception:
                    is_live = False
                if is_live:
                    meta.pop("deleted_at", None)
                    meta.pop("purge_after", None)
                    if not readonly:
                        try:
                            atomic_write_json(meta_file, meta)
                        except OSError:
                            pass
            sid = meta.get("session_id", s_dir.name)
            session = self.session_class(
                session_id=sid,
                session_dir=s_dir,
                title=meta.get("title", sid),
                title_source=meta.get("title_source", ""),
                title_input=meta.get("title_input", ""),
                title_ui_snapshot=meta.get("title_ui_snapshot", ""),
                initialize_files=False,
                project=meta.get("project", ""),
                mime_type=meta.get("mime_type", "audio/webm"),
                meeting_date=meta.get("meeting_date"),
                meeting_date_source=meta.get("meeting_date_source")
                if "meeting_date_source" in meta
                else ("user" if str(meta.get("meeting_date") or "").strip() else ""),
                profile=meta.get("doc_profile"),
                owner=meta.get("owner"),
                owner_name=meta.get("owner_name"),
                project_source=meta.get("project_source", ""),
                project_id=meta.get("project_id", ""),
                venue=meta.get("venue", ""),
                agenda=meta.get("agenda", ""),
                meeting_purpose=meta.get("meeting_purpose", "auto"),
                participants_status=meta.get("participants_status", ""),
                author_model=meta.get("author_model", ""),
                speech_language=meta.get("speech_language", ""),
                recording_source=meta.get("recording_source", ""),
                time_zone=meta.get("time_zone"),
                recording_started_at=meta.get("recording_started_at"),
                source_file_modified_at=meta.get("source_file_modified_at"),
                audio_creation_time=meta.get("audio_creation_time"),
                audience=meta.get("audience", ""),
            )
            session.registry = self
            session.note_revision = str(meta.get("note_revision") or "")
            try:
                session.created_at = datetime.datetime.fromisoformat(meta["created_at"])
            except (KeyError, ValueError):
                pass
            session.status = meta.get("status", "completed")
            if meta.get("stopped_at"):
                try:
                    session.stopped_at = datetime.datetime.fromisoformat(meta["stopped_at"])
                except (TypeError, ValueError):
                    pass
            session.transcribe_status = meta.get("transcribe_status", "idle")
            interrupted_transcription = session.transcribe_status == "transcribing"
            # 서버 재시작 후 유실·덮어쓰기 방지: 전사 중(`transcribing`)이던
            # 세션은 유료 호출 완료 여부가 불명확하므로 자동 재호출하지 않고
            # `unclear_retry_needed`로 보존한다.
            if interrupted_transcription:
                session.transcribe_status = "unclear_retry_needed"
            session.duration_seconds = meta.get("duration_seconds", 0.0)
            session.bytes_written = meta.get("bytes_written", 0)
            session.chunks_received = meta.get("chunks_received", 0)
            chunk_index = meta.get("chunk_index", {}) or {}
            session.chunk_index = {
                str(k): v for k, v in chunk_index.items()
                if isinstance(v, dict)
            } if isinstance(chunk_index, dict) else {}
            try:
                session.assembled_seq = int(meta.get("assembled_seq", 0) or 0)
            except (TypeError, ValueError):
                session.assembled_seq = 0
            # 구 메타(조립 도입 전, assembled_seq 키 자체가 없음)에 조각 기록만
            # 있으면 이어붙인 끝으로 둔다. 키가 있는 0은 "0번을 아직 못 받음"이라
            # 올리면 대기 중인 조각을 잃는다(#33).
            if session.chunk_index and "assembled_seq" not in meta:
                try:
                    session.assembled_seq = max(
                        int(k) for k in session.chunk_index.keys()) + 1
                except (TypeError, ValueError):
                    session.assembled_seq = 0
            mode = str(meta.get("chunk_mode") or "")
            session.chunk_mode = mode if mode in ("chunked", "single") else (
                "chunked" if session.chunk_index else "none")
            try:
                exp = meta.get("expected_chunks", None)
                session.expected_chunks = int(exp) if exp is not None else None
            except (TypeError, ValueError):
                session.expected_chunks = None
            esrc = meta.get("expected_source", "") or ""
            session.expected_source = str(esrc) if esrc in ("client", "auto") else ""
            # Old auto/client records may be provisional. Require confirmation
            # again rather than infer success from their count claim.
            session.client_finalized = meta.get("client_finalized") is True
            finish = meta.get("recording_finish_requested")
            if isinstance(finish, dict) and isinstance(finish.get("at"), str) and finish["at"]:
                session.recording_finish_requested = {"at": finish["at"], "by": str(finish.get("by") or "")}
            session.recording_finish_unverified = meta.get("recording_finish_unverified") is True
            session.recording_finish_acknowledged = meta.get("recording_finish_acknowledged") is True
            recovery = meta.get("device_recovery")
            if isinstance(recovery, dict) and recovery.get("candidate_id"):
                session.device_recovery = recovery
                session.audio_path = s_dir / RECOVERED_AUDIO_NAME
            pending = meta.get("pending_expected_chunks")
            if isinstance(pending, int) and not isinstance(pending, bool) \
                    and 0 <= pending <= CHUNK_SEQ_HARD_MAX:
                session.pending_expected_chunks = pending
            warnings = meta.get("input_warnings", []) or []
            session.input_warnings = [
                w for w in warnings if isinstance(w, dict)] \
                if isinstance(warnings, list) else []
            gap_ack = meta.get("audio_gap_ack", {}) or {}
            session.audio_gap_ack = dict(gap_ack) if isinstance(gap_ack, dict) else {}
            session.chunk_rejected = clean_seq_list(meta.get("chunk_rejected", []))
            session.recording_issues = clean_recording_issues(meta.get("recording_issues", []))
            damaged = meta.get("audio_damaged", "") or ""
            session.audio_damaged = str(damaged)[:500] if isinstance(damaged, str) else ""
            if session.device_recovery and (session.audio_path.is_symlink()
                    or not session.audio_path.is_file() or session._audio_file_size() != session.bytes_written):
                session.audio_damaged = "복구 음성 파일을 확인할 수 없습니다."
            uk = meta.get("upload_key", "") or ""
            session.upload_key = str(uk)[:200] if isinstance(uk, str) else ""
            exc_list = meta.get("audio_excluded", []) or []
            session.audio_excluded = [
                int(n) for n in exc_list
                if isinstance(n, int) or (isinstance(n, str) and n.isdigit())
            ][:500] if isinstance(exc_list, list) else []
            journal = None if session.device_recovery else session._read_assembly_journal()
            if journal is not None:
                session.assembled_seq, session.assembled_bytes = journal
            else:
                session.assembled_bytes = int(session.bytes_written or 0)
            session.pipeline_bundle_path = meta.get("bundle_file", "")
            session.canonical_raw_path = meta.get("canonical_raw_path", "")
            session.canonical_wiki_path = meta.get("canonical_wiki_path", "")
            session.canonical_written = meta.get("canonical_written", False)
            session.review_stage = meta.get("review_stage", "idle")
            session.minutes_current_version = meta.get("minutes_current_version")
            from realminute.meeting_info import clean_time
            session.meeting_time = clean_time(meta.get("meeting_time")) or ""
            session.meeting_time_source = (
                meta.get("meeting_time_source") if meta.get("meeting_time_source") in ("recording", "user", "ai")
                else "")
            session.info_changes = [c for c in (meta.get("info_changes") or []) if isinstance(c, dict)][-200:]
            rebuilt = meta.get("memo_only_rebuilt_version")
            try:
                session.memo_only_rebuilt_version = int(rebuilt) if rebuilt is not None else None
            except (TypeError, ValueError):
                session.memo_only_rebuilt_version = None
            session.pending_questions = meta.get("pending_questions", []) or []
            questions_version = meta.get("pending_questions_version")
            if type(questions_version) is int and questions_version > 0:
                session.pending_questions_version = questions_version
            session.last_report_text = meta.get("last_report_text", "") or ""
            session.last_transcript_receipt = meta.get("last_transcript_receipt", {}) or {}
            baseline = meta.get("rebuild_edit_baseline")
            if isinstance(baseline, dict):
                session.rebuild_edit_baseline = baseline
            session.adopt_transcript_retry_language()
            session.transcript_check = meta.get("transcript_check", {}) or {}
            session.audio_check = meta.get("audio_check", {}) or {}
            session.early_silence = bool(meta.get("early_silence", False))
            session.mic_info = meta.get("mic_info", {}) or {}
            session.mic_events = meta.get("mic_events", []) or []
            session.audio_segments = _clean_audio_segments(meta.get("audio_segments"))
            session.transcript_ack = meta.get("transcript_ack", {}) or {}
            session.stop_reason = meta.get("stop_reason", "manual") or "manual"
            stopped_by = meta.get("stopped_by")
            session.stopped_by = dict(stopped_by) if isinstance(stopped_by, dict) else {}
            finalized_by = meta.get("finalized_by")
            session.finalized_by = dict(finalized_by) if isinstance(finalized_by, dict) else {}
            session.device_recording_key = str(meta.get("device_recording_key") or "")
            session.record_press = presses.shown_places({"sends_to": meta.get("record_press")}) or []
            prepared_by = meta.get("prepared_by")
            session.prepared_by = dict(prepared_by) if isinstance(prepared_by, dict) else {}
            session.project_history = meta.get("project_history", [])
            referenced = meta.get("referenced_meetings")
            session.referenced_meetings = list(referenced) if isinstance(referenced, list) else []
            session.handed_to = read_handover(s_dir.name, meta)
            last_audio = meta.get("last_audio_at")
            session.last_audio_at = last_audio if isinstance(last_audio, str) and last_audio else None
            last_chunk = meta.get("last_chunk_at")
            session.last_chunk_at = last_chunk if isinstance(last_chunk, str) and last_chunk else None
            session.recording_relay = "cloud" if meta.get("recording_relay") == "cloud" else ""
            relay_item = meta.get("relay_item")
            session.relay_item = relay_item if isinstance(relay_item, str) else ""
            session.backup_of = str(meta.get("backup_of") or "")
            sources = meta.get("backup_sources")
            session.backup_sources = [dict(e) for e in sources if isinstance(e, dict)] if isinstance(sources, list) else []
            merge_info = meta.get("merge_info")
            session.merge_info = dict(merge_info) if isinstance(merge_info, dict) else {}
            session.paused_since = _clean_iso(meta.get("paused_since"))
            session.pause_ended_at = _clean_iso(meta.get("pause_ended_at"))
            try:
                total = float(meta.get("paused_total_sec") or 0.0)
            except (TypeError, ValueError):
                total = 0.0
            session.paused_total_sec = total if math.isfinite(total) and total > 0 else 0.0
            session.pause_intervals = _clean_pause_intervals(meta.get("pause_intervals"))
            trim_meta = meta.get("trim_info", {}) or {}
            session.trim_info = dict(trim_meta) if isinstance(trim_meta, dict) else {}
            session.legacy_delivery = {
                k: meta[k] for k in LEGACY_DELIVERY_KEYS if k in meta}
            # Restore the sequence cache; recovered receipts are force-flushed
            # below, after all session fields have been restored.
            try:
                session._max_chunk_seq = max(
                    int(k) for k in session.chunk_index.keys())
            except (TypeError, ValueError):
                session._max_chunk_seq = -1
            if not session.chunk_index:
                session._max_chunk_seq = -1
            session._receipts_unsaved = False
            # 재시작 전 대기 조각이 있으면 수신 기록을 되살리고 연속 앞부분부터
            # 복원 조립한다. 기록 확정이 metadata 전체 저장이라 모든 필드를
            # 복원한 뒤에 한다(#33).
            if not readonly:
                try:
                    session._recover_receipts_from_parts()
                    session._assemble_chunk_prefix()
                    if session.audio_gap_ack and session.transcribe_status == "idle" \
                            and not session.audio_gap_ack.get("frozen"):
                        with session._lock:
                            session._refresh_gap_audio()
                    if session._receipts_unsaved:
                        session._persist_receipts(force=True)
                except Exception:
                    pass
                if interrupted_transcription:
                    session._save_metadata()
            return session
        except Exception as exc:
            return self._damaged_session(s_dir, exc)

    def _damaged_session(self, s_dir: Path, exc: Exception) -> Optional[RecordingSession]:
        """metadata.json을 읽지 못한 세션을 목록에서 감추지 않고 "정보 손상"으로
        남긴다(#35). 폴더의 파일은 하나도 바꾸지 않는다."""
        try:
            session = self.session_class(
                session_id=s_dir.name, session_dir=s_dir, title=s_dir.name,
                project="", initialize_files=False)
            session.registry = self
            session.metadata_damaged = f"{type(exc).__name__}: {public_error(exc)}"[:300]
            session.status = "damaged"
            session.handed_to = read_handover(s_dir.name, None)
            try:
                session.created_at = datetime.datetime.fromtimestamp(
                    (s_dir / "metadata.json").stat().st_mtime)
            except OSError:
                try:
                    session.created_at = datetime.datetime.fromtimestamp(
                        s_dir.stat().st_mtime)
                except OSError:
                    pass
            try:
                session.bytes_written = session.audio_path.stat().st_size
            except OSError:
                session.bytes_written = 0
            if not session.bytes_written:
                # Default audio name misses other extensions (e.g. audio.mp3):
                # point at the largest audio* file so size/download paths are real.
                try:
                    best: Optional[Path] = None
                    best_size = 0
                    for child in s_dir.iterdir():
                        if not child.is_file() or not child.name.startswith("audio"):
                            continue
                        try:
                            size = child.stat().st_size
                        except OSError:
                            continue
                        if size > best_size:
                            best, best_size = child, size
                    if best is not None and best_size > 0:
                        session.audio_path = best
                        session.bytes_written = best_size
                except OSError:
                    pass
            log.warning("session %s: metadata.json unreadable, listed as damaged: %s",
                        s_dir.name, session.metadata_damaged)
            return session
        except Exception:
            return None

    def _load_existing_sessions(self) -> None:
        """기존 저장된 세션 디렉토리 탐색 및 로드. `_trash`는 별도 열거한다
        (`list_trash`)이며 여기서는 건너뛴다."""
        for s_dir in sorted(self.base_dir.iterdir(), reverse=True):
            if not s_dir.is_dir() or s_dir.name.startswith(("_", ".")):
                continue
            session = self._load_session_dir(s_dir)
            if session is not None:
                self.sessions[session.session_id] = session
                continue
            # Crash between mkdir/audio and the first metadata write leaves a
            # metadata-less dir with audio that no sweeper reaps (#222): surface
            # it as damaged so the recording is never silently lost. Empty dirs
            # stay invisible, and trash entries keep their own rules (restore
            # still refuses a backup without metadata, #94).
            if (s_dir / "metadata.json").exists():
                continue
            if _metadata_less_audio_bytes(s_dir) <= 0:
                continue
            orphan = self._damaged_session(s_dir, FileNotFoundError("metadata.json missing"))
            if orphan is not None:
                self.sessions[orphan.session_id] = orphan

    def device_binding_path(self, scoped_key: str) -> Path:
        return self.base_dir / "_device_recording_keys" / scoped_key

    def bind_device_key(self, session: RecordingSession) -> None:
        if session.device_recording_key:
            path = self.device_binding_path(session.device_recording_key)
            atomic_write_text(path, session.session_id, fsync_dir=True, refuse_symlink=True)

    def create_session(
        self,
        title: Optional[str] = None,
        project: Optional[str] = None,
        mime_type: str = "audio/webm",
        meeting_date: Optional[str] = None,
        meeting_date_source: str = "",
        profile: Optional[Dict[str, Any]] = None,
        owner: Optional[str] = None,
        owner_name: Optional[str] = None,
        project_source: Optional[str] = None,
        project_id: Optional[str] = None,
        venue: Optional[str] = None,
        author_model: Optional[str] = None,
        speech_language: Optional[str] = None,
        recording_source: Optional[str] = None,
        recording_started_at: Optional[str] = None,
        source_file_modified_at: Optional[str] = None,
        audio_creation_time: Optional[str] = None,
        time_zone: Optional[str] = None,
        audience: Optional[str] = None,
        title_source: str = "",
        title_input: str = "",
        title_ui_snapshot: str = "",
        status: str = "recording",
        agenda: str = "",
        meeting_purpose: str = "auto",
        participants_status: str = "",
        device_recording_key: str = "",
        relay_item: str = "",
        handed_to: Optional[Dict[str, str]] = None,
        reuse_session_of_device_keys: Tuple[str, ...] = (),
        upload_key: str = "",
        register_input: Optional[Callable[[str], None]] = None,
    ) -> RecordingSession:
        with self._lock:
            for existing in self.sessions.values():
                if existing.device_recording_key and existing.device_recording_key in reuse_session_of_device_keys:
                    return existing
            if relay_item:
                for existing in self.sessions.values():
                    if existing.metadata_damaged or existing.status not in ("recording", "preparing"):
                        continue
                    if getattr(existing, "relay_item", "") == relay_item \
                            or existing.prepared_by.get("relay_item") == relay_item:
                        existing._relay_reused = True
                        return existing
            now = datetime.datetime.now()
            ts_prefix = now.strftime("%Y%m%d_%H%M%S")
            stored_title = (title or "").strip()
            slug_title = stored_title or "회의"
            proj_name = (project or "").strip()
            slug = "unassigned" if unassigned_state(handed_to) else self.id_label or sanitize_filename(f"{proj_name}_{slug_title}" if proj_name else slug_title)
            # (5차-R1) 같은 초·같은 제목은 접미사로 분리한다. 같은 ID를
            # 재사용하면 기존 메타가 덮어쓰기돼 별개 회의가 합쳐진다.
            raw_base = f"{ts_prefix}_{slug}"
            if register_input:
                raw_base = f"{ts_prefix}_meeting-{secrets.token_hex(16)}"
            if len(raw_base) > 120:
                raw_base = raw_base[:120]
            session_id = _fit_session_id(raw_base)
            suffix = 0
            while (self.base_dir / session_id).exists() \
                    or session_id in self.sessions:
                suffix += 1
                tail = f"-{suffix}"
                head = _fit_session_id(raw_base[:112], _SESSION_ID_BYTES_MAX - len(tail))
                session_id = f"{head}{tail}"

            session_dir = self.base_dir / session_id
            session = self.session_class(
                session_id=session_id,
                session_dir=session_dir,
                initialize_files=False,
                title=stored_title,
                title_source=title_source or ("default" if stored_title in ("", "회의") else "explicit"),
                title_input=title_input,
                title_ui_snapshot=title_ui_snapshot,
                project=proj_name,
                mime_type=mime_type,
                meeting_date=meeting_date,
                meeting_date_source=meeting_date_source,
                profile=profile,
                owner=owner,
                owner_name=owner_name,
                project_source=project_source or "",
                project_id=project_id or "",
                venue=venue or "",
                agenda=agenda,
                meeting_purpose=meeting_purpose,
                participants_status=participants_status,
                author_model=author_model or "",
                speech_language=speech_language or "",
                recording_source=recording_source or "",
                recording_started_at=recording_started_at,
                source_file_modified_at=source_file_modified_at,
                audio_creation_time=audio_creation_time,
                time_zone=time_zone,
                audience=audience or "",
                status=status,
            )
            session.registry = self
            session.device_recording_key = device_recording_key
            session.upload_key = upload_key
            session.handed_to = dict(handed_to or {})
            if relay_item:
                session.relay_item = relay_item
            if register_input:
                register_input(session_id)
            try:
                session._init_files()
            except OSError:
                if register_input and session.meta_path.exists():
                    saved = self._load_session_dir(session_dir, readonly=True)
                    if saved is not None:
                        self.sessions[session_id] = saved
                raise
            self.sessions[session_id] = session
            return session

    def get_session(self, session_id: str) -> Optional[RecordingSession]:
        """읽기 전용 조회. 손상 세션(#35)도 돌려준다(목록·상세·내려받기·복구).

        세션 파일·잡·대화를 바꿀 수 있는 호출은 `get_session_for_write`를 쓴다.
        """
        return self.sessions.get(session_id)

    def get_session_for_write(self, session_id: str) -> Optional[RecordingSession]:
        """변경 경로의 단일 관문(#35). 손상 세션이면 `SessionDamagedError`를 낸다.

        metadata.json을 읽지 못한 세션은 그 원본과 폴더가 복구의 유일한 근거다.
        녹음·메모·첨부·작업 접수·답변 재개·삭제 등 세션을 바꿀 수 있는 모든
        경로는 이 조회를 거치고, HTTP 진입점은 이 예외를 409로 바꾼다.
        `tests`의 소스 검사가 다른 조회 경로가 생기지 않았는지 확인한다.
        """
        session = self.sessions.get(session_id)
        if session is not None and session.metadata_damaged:
            raise SessionDamagedError(session)
        return session

    def adopt_prepared(
        self,
        session_id: str,
        recording_source: str,
        mime_type: str = "audio/webm",
        meeting_date: Optional[str] = None,
        time_zone: Optional[str] = None,
        recording_started_at: Optional[str] = None,
        source_file_modified_at: Optional[str] = None,
        speech_language: Optional[str] = None,
        audience: Optional[str] = None,
        profile: Optional[Dict[str, Any]] = None,
        owner: Optional[str] = None,
        owner_name: Optional[str] = None,
        relay_item: str = "",
        device_recording_key: str = "",
    ) -> Tuple[Optional[RecordingSession], str]:
        """준비 중 회의를 녹음·올리기로 넘긴다(#228 C). (세션, "") 또는 (None, 사유).

        사유: gone(없음·손상), already-started(이미 녹음·올리기로 넘어갔거나 음성이 있다).
        제목·사업·장소·작성 모델·참석자·메모는 건드리지 않는다. 준비하는 동안 메모 방과 바로 저장으로
        서버에 있고, 여기서 기기 값으로 덮으면 동료가 녹음 전에 쓴 것이 지워진다.
        한 번에 한 기기만 넘겨받는다: 관리자 잠금 안에서 상태를 보고 바꾼다.
        """
        with self._lock:
            try:
                session = self.get_session_for_write(session_id)
            except SessionDamagedError:
                return None, "gone"
            if session is None:
                return None, "gone"
            with session._lock:
                now = datetime.datetime.now()
                taken_item = session.prepared_by.get("relay_item")
                if session.status == "recording" and relay_item and taken_item == relay_item:
                    session._relay_reused = True
                    return session, ""
                if session.recording_finish_request_active():
                    return None, "finish-cutoff"
                if session.status == "recording" and not device_recording_key and not (relay_item and taken_item) \
                        and _retaken_by(session, owner, now):
                    return session, ""  # 넘겨받은 응답을 잃고 다시 보냈다: 같은 회의를 돌려준다
                if session.status != "preparing" or session.bytes_written or session.chunk_mode != "none":
                    return None, "already-started"
                session.prepared_by = {"id": session.owner or "", "name": session.owner_name or "",
                                       "at": now.isoformat(timespec="seconds"),
                                       **({"relay_item": relay_item} if relay_item else {})}
                if owner:
                    session.owner = owner
                    session.owner_name = (owner_name or "").strip() or None
                if time_zone:
                    session.time_zone = normalize_time_zone(time_zone) or session.time_zone
                if meeting_date:
                    session.meeting_date = meeting_date
                if speech_language:
                    session.speech_language = normalize_meeting_language(speech_language)
                if audience:
                    session.audience = audience
                if profile is not None:
                    session.doc_profile, _ = normalize_doc_profile(profile)
                session.recording_source = recording_source
                if source_file_modified_at:
                    session.source_file_modified_at = source_file_modified_at
                started = (recording_started_at or "").strip() or None
                if recording_source == "portal_recording" and not started:
                    from zoneinfo import ZoneInfo
                    zone = ZoneInfo(session.time_zone) if session.time_zone else None
                    started = (now.astimezone(zone) if zone else now).isoformat(timespec="seconds")
                session.recording_started_at = started
                # 음성 파일 이름은 형식에 따른다. 준비 중에는 빈 파일만 있다.
                path = session.session_dir / f"audio{audio_ext(mime_type)}"
                if path != session.audio_path:
                    try:
                        session.audio_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    open_session_write(path, "wb").close()
                    session.audio_path = path
                session.mime_type = mime_type
                session.status = "recording"
                session.device_recording_key = device_recording_key
            session._save_metadata()
            return session, ""

    def start_playback_backfill(self) -> bool:
        """Once per process, build playback copies for existing completed sessions.

        One daemon thread, sequential and low priority (builds are also serialized
        globally). Triggered lazily by the first audio request for an old session.
        """
        global _backfill_started
        with _BACKFILL_LOCK:
            if _backfill_started:
                return False
            _backfill_started = True

        def run() -> None:
            for sess in sorted(list(self.sessions.values()), key=lambda x: x.created_at, reverse=True):
                try:
                    if sess.status in ("recording", "preparing") or sess.playback_ready():
                        continue
                    if sess.audio_segments or sess.audio_gap_ack:
                        continue  # needs a joined copy first; built on the first request instead
                    src = sess.effective_audio_path(build=False)
                    if src.is_file() and sess.playback_wanted(src):
                        sess._build_playback_copy(src)  # nice -n 10 inside
                except Exception:
                    log.warning("playback backfill failed for %s", sess.session_id, exc_info=True)

        threading.Thread(target=run, name="playback-backfill", daemon=True).start()
        return True

    def list_sessions(self, *, include_chunk_index: bool = True, only_unassigned: bool = False,
                      ids_only: bool = False) -> List[Any]:
        listed = [s for s in list(self.sessions.values()) if bool(unassigned_state(s.handed_to)) == only_unassigned]
        if ids_only:
            return [s.session_id for s in listed]
        return [{**s.to_dict(include_chunk_index=include_chunk_index),
                 **({"unassigned": unassigned_state(s.handed_to)} if only_unassigned else {})}
                for s in sorted(listed, key=lambda s: s.created_at, reverse=True)]

    @staticmethod
    def _basis_date_key(s: RecordingSession) -> str:
        return (s.meeting_date or "")[:10] or s.created_at.strftime("%Y-%m-%d")

    def search_sessions(
        self,
        query: Optional[str] = None,
        status: Optional[str] = None,
        since: Optional[str] = None,
        limit: int = 30,
        offset: int = 0,
        kind: Optional[str] = None,
        project: Optional[str] = None,
        participant: Optional[str] = None,
        sort: str = "date_desc",
        include_chunk_index: bool = True,
        active_session_ids: Optional[set] = None,
        visible: Optional[Callable[[RecordingSession], bool]] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """지난 회의 탐색(2차 개편 §9): 전체 범위 검색·필터·정렬·페이지 조회.

        query는 회의명·사업명·참석 기관·이름에 부분 일치(대소문자 무시). 녹취
        전체 검색은 하지 않는다. status는 active|awaiting|done|failed 외에
        deleted(휴지통만 조회)를 받는다. kind는 all|project|ops, project는
        정규화 키 정확 일치, participant는 기관·이름 부분일치. sort는
        date_desc(기본)|date_asc|created_desc. (items, total)을 돌려준다.
        """
        limit = max(1, min(int(limit or 30), 200))
        offset = max(0, int(offset or 0))

        if status == "deleted":
            items = self.list_trash()
            dq = (query or "").strip().lower()
            dkind = kind if kind in ("project", "ops") else None
            dproject_key = normalize_project_key(project) if project else None
            dparticipant_q = (participant or "").strip().lower()
            dfiltered = []
            for data in items:
                if not isinstance(data, dict):
                    continue
                idx = data.get("index") if isinstance(data.get("index"), dict) else {}
                if dkind:
                    meeting_kind = idx.get("meeting_kind")
                    if meeting_kind not in ("project", "ops"):
                        meeting_kind = ("project"
                                        if str(data.get("project") or "").strip() else "ops")
                    if meeting_kind != dkind:
                        continue
                if dproject_key:
                    key = idx.get("project_key")
                    if not isinstance(key, str) or not key:
                        key = normalize_project_key(
                            data.get("project_id") or data.get("project"))
                    if key != dproject_key:
                        continue
                dhay = None
                if dparticipant_q or dq:
                    parts: List[str] = []
                    participants = idx.get("participants")
                    if isinstance(participants, list):
                        for p in participants:
                            if not isinstance(p, dict):
                                continue
                            parts.append(str(p.get("org") or ""))
                            names = p.get("names")
                            if isinstance(names, list):
                                parts.extend(str(n) for n in names)
                            parts.append(str(p.get("raw") or ""))
                    dhay = " ".join(parts).lower()
                if dparticipant_q and dparticipant_q not in (dhay or ""):
                    continue
                if dq:
                    base_hay = f"{data.get('title') or ''} {data.get('project') or ''}".lower()
                    if dq not in base_hay and (dhay is None or dq not in dhay):
                        continue
                if since:
                    basis = str(data.get("meeting_date") or "")[:10] \
                        or str(data.get("created_at") or "")[:10]
                    if basis < since:
                        continue
                dfiltered.append(data)
            if sort == "created_desc":
                dfiltered.sort(key=lambda d: str(d.get("created_at") or ""), reverse=True)
            elif sort == "date_asc":
                dfiltered.sort(key=lambda d: (
                    str(d.get("meeting_date") or "")[:10]
                    or str(d.get("created_at") or "")[:10],
                    str(d.get("created_at") or "")))
            else:
                dfiltered.sort(key=lambda d: (
                    str(d.get("meeting_date") or "")[:10]
                    or str(d.get("created_at") or "")[:10],
                    str(d.get("created_at") or "")), reverse=True)
            total = len(dfiltered)
            return dfiltered[offset:offset + limit], total

        q = (query or "").strip().lower()
        kind = kind if kind in ("project", "ops") else None
        project_key = normalize_project_key(project) if project else None
        participant_q = (participant or "").strip().lower()

        listed = [s for s in list(self.sessions.values()) if not unassigned_state(s.handed_to)]
        if sort == "created_desc":
            sessions = sorted(listed, key=lambda s: s.created_at, reverse=True)
        elif sort == "date_asc":
            sessions = sorted(
                listed, key=lambda s: (self._basis_date_key(s), s.created_at))
        else:
            sessions = sorted(
                listed,
                key=lambda s: (self._basis_date_key(s), s.created_at),
                reverse=True,
            )

        filtered = []
        for s in sessions:
            idx = s.compute_index()
            if kind and idx["meeting_kind"] != kind:
                continue
            if project_key and idx["project_key"] != project_key:
                continue
            participant_hay = None
            if participant_q or q:
                parts: List[str] = []
                for p in idx["participants"]:
                    parts.append(str(p.get("org") or ""))
                    parts.extend(p.get("names") or [])
                    parts.append(str(p.get("raw") or ""))
                participant_hay = " ".join(parts).lower()
            if participant_q and participant_q not in participant_hay:
                continue
            if q:
                base_hay = f"{s.display_title()} {s.project}".lower()
                if q not in base_hay and (participant_hay is None or q not in participant_hay):
                    continue
            if status and status != "deleted":
                if active_session_ids is not None:
                    if effective_status_bucket(s, s.session_id in active_session_ids) != status:
                        continue
                elif session_status_bucket(s) != status:
                    continue
            if since:
                if self._basis_date_key(s) < since:
                    continue
            if visible is not None and not visible(s):
                continue
            filtered.append(s)
        total = len(filtered)
        items: List[Dict[str, Any]] = []
        for s in filtered[offset:offset + limit]:
            data = s.to_dict(include_chunk_index=include_chunk_index)
            if active_session_ids is not None and s.session_id in active_session_ids:
                effective = effective_status_bucket(s, True)
                if effective != data.get("status_bucket"):
                    data["status_bucket"] = effective
            items.append(data)
        return items, total

    def list_trash(self) -> List[Dict[str, Any]]:
        """휴지통(`_trash`) 항목을 읽기 전용으로 열거한다(삭제시각 최신순).

        일반 목록·`get_session`에서는 제외되므로 여기서 metadata.json을
        직접 읽는다(휴지통 항목은 self.sessions에 없다). metadata.json이
        깨졌거나 없어도 항목을 숨기지 않는다 — 보이지 않는 백업은 복원도
        쓸기도 어려워 디스크에 남는다(#94). 읽을 수 없는 항목은
        `metadata_error` 표시와 함께 최소 정보(폴더명에서 뽑은 세션 ID)로
        돌려준다.
        """
        trash_dir = self.base_dir / "_trash"
        items: List[Dict[str, Any]] = []
        if not trash_dir.is_dir():
            return items
        for d in sorted(trash_dir.iterdir(), key=lambda d: _trash_order_key(d.name),
                         reverse=True):
            if not d.is_dir():
                continue
            meta_path = d / "metadata.json"
            try:
                data = json.loads(read_session_text(meta_path, encoding="utf-8")) \
                    if meta_path.is_file() else None
            except (OSError, ValueError):
                data = None
            sid = d.name.rsplit("__", 1)[0] if "__" in d.name else d.name
            if not isinstance(data, dict):
                items.append({
                    "session_id": sid,
                    "title": sid,
                    "status": "deleted",
                    "trash_dir": d.name,
                    "metadata_error": True,
                })
                continue
            data.setdefault("status", "deleted")
            if not data.get("session_id"):
                data["session_id"] = sid
            data["title"] = _trash_display_title(d, data)
            items.append(data)
        return items

    def discard_untouched_preparing(self, session_id: str) -> Dict[str, Any]:
        """Fence automatic cleanup against adoption, memo writes and metadata edits."""
        with self._lock:
            session = self.get_session_for_write(session_id)
            if session is None:
                return {"ok": False, "block": "gone", "error": "회의를 찾을 수 없습니다."}
            with session._lock:
                if session.status != "preparing" or not _preparing_is_empty(session, time.time(), 0) \
                        or live.HUB.showing(session_id):
                    return {"ok": False, "block": "not-empty", "error": "다른 기기에서 사용 중이거나 작성한 회의는 자동으로 정리하지 않습니다."}
                return self.delete_session(session_id)

    def delete_session_unless_recording(
        self, session_id: str, retention_days: int = TRASH_RETENTION_DAYS
    ) -> Dict[str, Any]:
        """Ordinary delete path (#473): refuse while the session is still recording.

        A recorder reports recording status before its first chunk reaches
        the server, so any `recording` session may still receive audio —
        only the recorder's own cancel (`delete_session` directly, via
        /discard) and internal callers (rollbacks, sweeps) may trash one.

        The final recording-state check and the trash move hold the manager
        lock, the same lock `adopt_prepared` takes in the same order
        (manager, then session). A recording start therefore cannot slip in
        between: either this sees `recording` and refuses, or the adoption
        waits and then finds the session gone.
        """
        with self._lock:
            try:
                session = self.get_session_for_write(session_id)
            except SessionDamagedError as exc:
                return exc.reply
            if session is None:
                return {"ok": False, "error": "세션을 찾을 수 없습니다."}
            with session._lock:
                if session.recording_finish_pending():
                    return {"ok": False, "block": "finish-pending",
                            "error": "전체 녹음의 보관을 확인한 뒤 회의를 삭제할 수 있습니다."}
                if session.status == "recording":
                    return {"ok": False, "block": "recording-in-progress",
                            "error": "녹음이 진행 중인 회의는 삭제할 수 없습니다. "
                                     "녹음 기기에서 녹음을 끝내거나 취소한 뒤 지울 수 있습니다."}
            return self.delete_session(session_id, retention_days=retention_days)

    @_under_trash_lock
    def delete_session(
        self, session_id: str, retention_days: int = TRASH_RETENTION_DAYS
    ) -> Dict[str, Any]:
        """세션 폴더 전체와 관련 잡 기록을 휴지통으로 이동한다 (§8).

        진행 중 잡 여부는 호출부(서버)가 먼저 확인한다. 이동 실패는 세션을
        그대로 둔다(부분 이동으로 인한 유실을 만들지 않는다).
        """
        try:
            session = self.get_session_for_write(session_id)
        except SessionDamagedError as exc:
            # 휴지통 기록은 metadata를 새로 써서 손상 원본을 덮는다(#35). 복구가 먼저다.
            return exc.reply
        if session is None:
            return {"ok": False, "error": "세션을 찾을 수 없습니다."}
        running = getattr(self, "_session_running", None)
        if running and running(session_id):
            return {"ok": False, "block": "job-winding-down",
                    "error": "취소 처리를 마치는 중입니다. 잠시 후 다시 삭제하세요."}
        backups = getattr(self, "backups", None)
        if backups is not None:
            with backups._lock:
                active = [b.session_id for b in backups.sessions.values()
                          if b.backup_of == session_id and b.status in ("recording", "preparing")]
            if active:
                return {"ok": False, "block": "backup-recording-in-progress",
                        "error": "예비 녹음이 진행 중인 회의는 삭제할 수 없습니다. "
                                 "예비 녹음을 끝내거나 취소한 뒤 지울 수 있습니다."}
        note_revision = session.note_revision
        src_dir = session.session_dir
        trash_root = self.base_dir / "_trash"
        trash_root.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
        dest_dir = trash_root / f"{session_id}__{ts}"
        suffix = 0
        while dest_dir.exists():
            suffix += 1
            dest_dir = trash_root / f"{session_id}__{ts}-{suffix}"
        with audience_lock, session._save_lock:
            session._retired = True
            try:
                shutil.move(str(src_dir), str(dest_dir))
            except OSError as e:
                session._retired = False
                return {"ok": False, "error": f"이동 실패: {public_error(e)}"}

        # 같은 세션의 잡 기록을 함께 옮긴다 (_jobs/는 recordings_dir 최상위 공용
        # 디렉터리이며 세션별 하위 폴더가 아니다).
        jobs_src = self.base_dir / "_jobs"
        if jobs_src.is_dir():
            dest_jobs = dest_dir / "_jobs"
            for p in list(jobs_src.glob("*.json")):
                try:
                    rec = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if rec.get("session_id") != session_id:
                    continue
                dest_jobs.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.move(str(p), str(dest_jobs / p.name))
                except OSError:
                    continue

        now = datetime.datetime.now()
        purge_after = now + datetime.timedelta(days=retention_days)
        meta_path = dest_dir / "metadata.json"
        try:
            meta = json.loads(read_session_text(meta_path, encoding="utf-8")) if meta_path.is_file() else {}
        except (OSError, ValueError):
            meta = {}
        meta["deleted_at"] = now.isoformat()
        meta["purge_after"] = purge_after.isoformat()
        try:
            (dest_dir / RESTORE_RETENTION_FILE).unlink()
        except OSError:
            pass
        try:
            atomic_write_json(meta_path, meta)
        except OSError:
            pass
        append_chat_message(dest_dir, role="system", kind="stage", text="삭제됨")
        del self.sessions[session_id]
        try:
            live.HUB.session_removed(session_id, revision=note_revision)
        except Exception:
            pass  # 알림은 덤이다. 다른 화면은 다음 목록 읽기에서 빠진 것을 본다.
        return {
            "ok": True,
            "trash_dir": str(dest_dir),
            "deleted_at": meta["deleted_at"],
            "purge_after": meta["purge_after"],
        }

    def sweep_empty_preparing(self, idle_sec: int = PREPARING_IDLE_SEC) -> List[str]:
        """아무것도 적지 않고 둔 준비 중 회의를 휴지통으로 옮긴다(#228 C). 옮긴 세션 id 목록.

        비었다 = 음성·메모(저장본과 메모 방 기록)·참석자·첨부·회의명·장소·화자 매핑이 없고,
        작성 모델·대화 언어·공유 대상·문서 프로필이 기본값 그대로이며, 메모 방에 아무도 없고,
        idle_sec 동안 어떤 파일도 바뀌지 않았다. 적은 것이 하나라도 있으면 두고, 지울 때도 휴지통(30일)이다.
        """
        now = time.time()
        moved: List[str] = []
        for sid in list(self.sessions):
            try:
                session = self.get_session_for_write(sid)
            except SessionDamagedError:
                continue
            if session is None or session.status != "preparing":
                continue
            with self._lock:
                with session._lock:
                    if session.status != "preparing" or not _preparing_is_empty(session, now, idle_sec):
                        continue
                    if live.HUB.showing(session.session_id):
                        continue
                result = self.delete_session(session.session_id)
            if result.get("ok"):
                moved.append(session.session_id)
        return moved

    @_under_trash_lock
    def restore_session(self, session_id: str) -> Dict[str, Any]:
        """휴지통 항목을 원래 위치로 되돌린다 (§8). 동명 세션이 이미 있으면 거절.

        로드할 수 없는 백업(metadata.json 없음 등)은 옮기지 않는다 — 옮긴 뒤
        로드에 실패하면 바이트가 복원 위치에 고아로 남고 휴지통은 비어 재시도할
        수 없다(#94). 이동 전 검사는 읽기 전용이다. 내용이 깨진 metadata.json은
        거절하지 않고 "정보 손상" 세션으로 등록한다(#35, #147). 다만 검사 때는
        멀쩡하던 백업이 이동 뒤 쓰기 실패(디스크 가득 등)로 손상 세션이 되면
        원래 휴지통 이름으로 되돌린다.
        """
        trash_root = self.base_dir / "_trash"
        candidates = _trash_candidates_for(trash_root, session_id) \
            if trash_root.is_dir() else []
        if not candidates:
            return {"ok": False, "error": "휴지통에서 세션을 찾을 수 없습니다."}
        src_dir = candidates[-1]
        dest_dir = self.base_dir / session_id
        if dest_dir.exists():
            if session_id in self.sessions or (dest_dir / "metadata.json").exists():
                return {"ok": False, "error": "같은 이름의 세션이 이미 존재해 복원할 수 없습니다."}
            try:
                shutil.rmtree(dest_dir)
            except OSError as e:
                return {"ok": False, "error": f"복원 실패: {public_error(e)}"}
        preflight = self._load_session_dir(src_dir, readonly=True)
        if preflight is None:
            return {"ok": False, "error": "휴지통 백업을 읽을 수 없어 복원하지 않았습니다."}
        try:
            # Keep the original metadata, including retention fields, in case
            # the writable loader rewrites it and then fails.
            original_metadata = read_session_bytes(src_dir / "metadata.json")
            # The loader may rewrite metadata.json without the retention
            # fields and the rollback rewrite may fail too. Keep the original
            # deadline in a sidecar the sweep honours, written before any move.
            try:
                orig = json.loads(original_metadata.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                orig = {}
            if not isinstance(orig, dict):
                orig = {}
            if orig.get("purge_started"):
                return {"ok": False, "error": "보관 기간이 지나 삭제 중인 회의라 복원할 수 없습니다."}
            # A retry after an interrupted restore finds metadata already
            # stripped of its deadline: the sidecar from the first attempt is
            # then the only copy and must not be overwritten.
            if orig.get("purge_after") or not (src_dir / RESTORE_RETENTION_FILE).is_file():
                atomic_write_json(src_dir / RESTORE_RETENTION_FILE, {
                    k: orig[k] for k in ("deleted_at", "purge_after") if k in orig})
            shutil.move(str(src_dir), str(dest_dir))
        except OSError as e:
            return {"ok": False, "error": f"복원 실패: {public_error(e)}"}

        # Nothing else touches the backup until the session loads at its final
        # location: retention fields, job records and the chat log stay as they
        # were, so a rollback only has to move the directory back (#94).
        session = self._load_session_dir(dest_dir)
        if session is None or (session.metadata_damaged and not preflight.metadata_damaged):
            self._rollback_restore(dest_dir, src_dir, original_metadata)
            return {"ok": False, "error": "세션 복원 후 로드에 실패했습니다."}

        # Publish the new incarnation before exposing the restored session.
        # Failed writes leave the original backup retryable; damaged metadata
        # remains untouched and its write guard still refuses all note edits.
        if not session.metadata_damaged:
            try:
                metadata = json.loads(read_session_text(dest_dir / "metadata.json", encoding="utf-8"))
                session.note_revision = os.urandom(16).hex()
                metadata["note_revision"] = session.note_revision
                atomic_write_json(dest_dir / "metadata.json", metadata)
            except (OSError, ValueError) as exc:
                self._rollback_restore(dest_dir, src_dir, original_metadata)
                return {"ok": False, "error": f"노트 복원 정보 저장 실패: {public_error(exc)}"}

        # 함께 옮겼던 잡 기록을 공용 _jobs/로 되돌린다.
        dest_jobs_dir = dest_dir / "_jobs"
        if dest_jobs_dir.is_dir():
            jobs_root = self.base_dir / "_jobs"
            jobs_root.mkdir(parents=True, exist_ok=True)
            for p in list(dest_jobs_dir.glob("*.json")):
                target = jobs_root / p.name
                if target.exists():
                    continue
                try:
                    shutil.move(str(p), str(target))
                except OSError:
                    continue
            try:
                if not any(dest_jobs_dir.iterdir()):
                    dest_jobs_dir.rmdir()
            except OSError:
                pass

        meta_path = dest_dir / "metadata.json"
        try:
            meta = json.loads(read_session_text(meta_path, encoding="utf-8")) if meta_path.is_file() else {}
            if isinstance(meta, dict):
                meta.pop("deleted_at", None)
                meta.pop("purge_after", None)
                atomic_write_json(meta_path, meta)
        except (OSError, ValueError):
            pass
        try:
            (dest_dir / RESTORE_RETENTION_FILE).unlink()
        except OSError:
            pass
        append_chat_message(dest_dir, role="system", kind="stage", text="복원됨")
        self.sessions[session_id] = session
        session._announce()
        return {"ok": True, "session_id": session_id, "session": session.to_dict()}

    @staticmethod
    def _rollback_restore(dest_dir: Path, src_dir: Path, original_metadata: bytes) -> None:
        """Return a restore that failed to load to its trash entry (#94).

        Moving the directory back is what keeps the backup listed, sweepable
        on its own deadline and retryable, so it never depends on the metadata
        rewrite succeeding. The rewrite only matters when the writable loader
        already replaced metadata.json; a failed atomic write leaves the old
        file in place.
        """
        meta_path = dest_dir / "metadata.json"
        try:
            if read_session_bytes(meta_path) != original_metadata:
                atomic_write_bytes(meta_path, original_metadata)
        except Exception:
            log.warning("restore rollback: metadata not rewritten for %s", dest_dir.name, exc_info=True)
        try:
            shutil.move(str(dest_dir), str(src_dir))
        except Exception:
            log.error("restore rollback: %s left at %s", src_dir.name, dest_dir, exc_info=True)

    def facets(self) -> Dict[str, Any]:
        """조회 필터 드롭다운용 집계 (§9.2). 휴지통은 제외한다."""
        projects: Dict[str, Dict[str, Any]] = {}
        participants: Dict[str, Dict[str, Any]] = {}
        kinds = {"project": 0, "ops": 0}
        for s in list(self.sessions.values()):
            if unassigned_state(s.handed_to):
                continue
            idx = s.compute_index()
            kinds[idx["meeting_kind"]] = kinds.get(idx["meeting_kind"], 0) + 1
            if idx["meeting_kind"] == "project" and idx["project_key"]:
                key = idx["project_key"]
                label = (s.project or "").strip() or key
                entry = projects.setdefault(key, {"key": key, "label": label, "count": 0})
                entry["count"] += 1
            seen_orgs = set()
            for p in idx["participants"]:
                org = str(p.get("org") or "").strip()
                if not org or org in seen_orgs:
                    continue
                seen_orgs.add(org)
                entry = participants.setdefault(org, {"org": org, "count": 0, "names": set()})
                entry["count"] += 1
                for n in p.get("names") or []:
                    if n:
                        entry["names"].add(n)
        return {
            "projects": sorted(projects.values(), key=lambda x: (-x["count"], x["label"])),
            "participants": [
                {"org": v["org"], "count": v["count"], "names": sorted(v["names"])}
                for v in sorted(participants.values(), key=lambda x: (-x["count"], x["org"]))
            ],
            "kinds": kinds,
        }


DAMAGED_SESSION_ERROR = "회의 정보 파일이 손상돼 작업할 수 없습니다. 먼저 복구하세요."


def damaged_session_reply(session: "RecordingSession") -> Dict[str, Any]:
    """손상 세션(#35)에 쓰기 요청이 왔을 때의 거절 응답."""
    return {"ok": False, "block": "metadata-damaged", "error": DAMAGED_SESSION_ERROR,
            "session_id": session.session_id}


class _ReadOnlyLoader(SessionManager):
    def __init__(self, base_dir: Path):
        self.base_dir = base_dir

    def _damaged_session(self, s_dir: Path, exc: Exception) -> None:
        return None


def loads_undamaged(s_dir: Path) -> bool:
    return _ReadOnlyLoader(s_dir.parent)._load_session_dir(s_dir, readonly=True) is not None


class SessionDamagedError(LookupError):
    """`SessionManager.get_session_for_write`가 손상 세션(#35)에 내는 거절.

    HTTP 진입점(`do_POST`, 회의록 POST·DELETE 라우터)은 이 예외를 409와
    `reply`(block=metadata-damaged)로 바꾼다. 잡 실행기는 잡을 실패로 닫는다.
    """

    def __init__(self, session: "RecordingSession") -> None:
        super().__init__(DAMAGED_SESSION_ERROR)
        self.session = session
        self.reply = damaged_session_reply(session)


def session_status_bucket(session: RecordingSession) -> str:
    """목록 상태 필터 버킷: active|awaiting|done|failed. 색상만으로 구별하지
    않으므로 텍스트 상태와 함께 쓴다."""
    if getattr(session, "metadata_damaged", ""):
        return "failed"
    stage = getattr(session, "review_stage", "idle") or "idle"
    if stage in ("awaiting_answer", "transcript_low"):
        return "awaiting"
    if stage in ("failed", "unclear_retry_needed"):
        return "failed"
    if getattr(session, "transcribe_status", "idle") == "unclear_retry_needed":
        # 재시작으로 끊긴 전사(#508): 판본이 있어도 끝난 것이 아니라 확인이
        # 필요하므로 done으로 올리지 않는다.
        return "failed"
    if stage == "author_skipped":
        return "failed"
    if getattr(session, "minutes_current_version", None):
        return "done"
    if stage == "cancelled":
        # 취소는 판본이 있으면 done(위에서 반환), 없으면 failed — active로 내리지 않는다.
        return "failed"
    if getattr(session, "transcribe_status", "idle") == "failed":
        return "failed"
    return "active"


def effective_status_bucket(session: RecordingSession, has_active_minutes: bool = False) -> str:
    bucket = session_status_bucket(session)
    if has_active_minutes and bucket == "failed":
        if getattr(session, "review_stage", "") == "unclear_retry_needed" \
                or getattr(session, "transcribe_status", "") == "unclear_retry_needed":
            return "active"
    return bucket
