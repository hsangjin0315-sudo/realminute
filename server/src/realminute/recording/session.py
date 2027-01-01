"""One recording session (RecordingSession) and its event broadcaster."""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
from realminute import media_process
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import TYPE_CHECKING
from typing import Tuple

from .. import live
from ..fields import is_finite_number
from ..failure_cause import safe_to_show, external_failure_sentence, public_error
from ..fileio import (
    SessionFileRefused, atomic_write_bytes, open_session_file, open_session_write, read_session_bytes,
    read_session_text, require_session_folders, session_output, write_session_bytes, write_session_text)
from ..job import AUTHOR_MODEL_SPARK
from ..job import DEFAULT_AUDIENCE
from ..job import DEFAULT_PROFILE
from ..job import RECORDING_MIN_AUDIO_SEC
from ..job import atomic_write_json
from ..job import normalize_author_model
from ..job import normalize_doc_profile
from ..job import profile_for_audience
from ..meeting_purpose import clean_agenda
from ..meeting_purpose import clean_purpose
from ..speech_languages import clean_meeting_language, normalize_meeting_language
from ..transcribe import format_seconds_to_time
from .inputs import ATTACHMENT_FILENAME_BYTES_MAX, ATTACHMENT_STAGING_DIR_NAME, ATTACHMENT_STREAM_CHUNK, normalize_project_key, parse_participants_from_minutes, parse_participants_from_text
from . import config as _host_config
from .config import AUDIO_DAMAGED_ERROR, CHUNK_SEQ_HARD_MAX, CHUNK_SEQ_MAX_GAP, PLAYBACK_FORMAT, PLAYBACK_SMALL_AAC_BYTES, PLAYBACK_SMALL_MP3_BYTES, RECEIPT_FULL_SAVE_LIMIT, RECORDING_AUTO_STOP_SEC, RECORDING_FINISH_REQUEST_STALL_SEC, RECORDING_PAUSE_MAX_SEC, RECORDING_STALL_SEC, RELAY_FRESH_SEC, TRIM_SILENCE_MIN_DUR_SEC, TRIM_SILENCE_NOISE_DB, TRIM_TAIL_SILENCE_SUGGEST_SEC, _PLAYBACK_BUILD_LOCK, _SessionLock, _transcriber, log, recording_limits, transcribe_engine_args
from .audio import CHUNK_SECONDS, DAMAGED_PART_CAUSE, EBML_MAGIC, GapAudioUnusable, GapSpan, MAX_AUDIO_SEGMENTS, RECORDING_ISSUES_MAX, audio_gap_cause, audio_gap_span, chunk_seq_ranges, clean_recording_issues, clean_seq_list, gap_audio_usable, join_audio_segments, missing_time_ranges, webm_opus_header
from .meeting_paths import format_bytes, sanitize_filename
from .transcribing import normalize_time_zone

if TYPE_CHECKING:
    from .manager import SessionManager

UNUSABLE_AUDIO_ERROR = "녹음 파일을 안전하게 읽을 수 없습니다. 운영자에게 문의해 주세요."

# ==============================================================================
# Event Broadcaster
# ==============================================================================
class EventBroadcaster:
    """구독 큐로 세션 이벤트를 전달한다."""

    def __init__(self) -> None:
        self._subscribers: List[queue.Queue] = []
        self._lock = threading.Lock()

    # Intermediate progress may be shed under load, but status changes
    # (especially the final completed) must reach stalled viewers (#517).
    _SHEDDABLE_EVENTS = frozenset({"chunk_progress"})

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def broadcast(self, event: str, data: Dict[str, Any]) -> None:
        """모든 활성 구독 큐로 이벤트 전파."""
        payload = dict(data)
        payload.setdefault("timestamp", datetime.datetime.now().isoformat())
        with self._lock:
            subs = list(self._subscribers)

        for q in subs:
            self._offer(q, event, payload)

    @classmethod
    def _offer(cls, q: queue.Queue, event: str, payload: Dict[str, Any]) -> bool:
        """Enqueue, evicting one sheddable event if full. Eviction and insert
        happen under one queue lock so a concurrent producer cannot steal the
        freed slot and drop e.g. the final completed status (#517)."""
        item = (event, payload)
        sheddable = event in cls._SHEDDABLE_EVENTS
        with q.mutex:
            if q.maxsize > 0 and len(q.queue) >= q.maxsize:
                for i, (ev, _payload) in enumerate(q.queue):
                    if ev in cls._SHEDDABLE_EVENTS:
                        break
                else:
                    # 진척도 자리 없음: 진척도는 새 것을 버리고(상태 보존),
                    # 상태는 가장 오래된 상태를 밀어낸다(최신 상태 배달).
                    if sheddable:
                        return False
                    i = 0
                del q.queue[i]
            q.queue.append(item)
            q.unfinished_tasks += 1
            q.not_empty.notify()
            return True


# ==============================================================================
# Recording Session & Session Manager
# ==============================================================================
def audio_ext(mime_type: str) -> str:
    """음성 형식에 맞는 파일 확장자. 없거나 모르는 형식은 .webm."""
    mime_type = mime_type or ""
    for keys, ext in ((("ogg",), ".ogg"), (("wav",), ".wav"), (("mp4", "m4a"), ".m4a"),
                      (("mpeg", "mp3"), ".mp3"), (("flac",), ".flac"), (("aac",), ".aac")):
        if any(k in mime_type for k in keys):
            return ext
    return ".webm"


# 준비 중 회의를 비었다고 보고 정리하기까지 기다리는 시간(마지막 변경 뒤).
PREPARING_IDLE_SEC = 3600
# 넘겨받은 지 이만큼 안에, 같은 사람이, 음성이 오기 전에 다시 넘겨받으면 같은 요청의 재시도로 본다.
ADOPT_RETRY_SEC = 600
OPS_RECOVERY_LEDGER = "ops-recovery.jsonl"
RECOVERED_AUDIO_NAME = "audio.recovered.webm"
_ops_recovery_lock = threading.Lock()
_pending_live_updates: ContextVar[set[RecordingSession] | None] = ContextVar("pending_live_updates", default=None)


@contextmanager
def defer_live_updates():
    pending = set()
    token = _pending_live_updates.set(pending)
    try:
        yield
    finally:
        _pending_live_updates.reset(token)
        for session in pending:
            session._announce()


def playback_audio_path(session: RecordingSession) -> Path:
    source = session.effective_audio_path() if session.audio_gap_ack or session.audio_segments else session.audio_path
    if source.name == RECOVERED_AUDIO_NAME:
        with session._lock:
            return session.audio_path
    return source


def _front_header() -> bytes:
    try:
        return webm_opus_header()
    except (OSError, ValueError, subprocess.SubprocessError):
        log.warning("webm header for a recording without its first chunk could not be made", exc_info=True)
        return b""


def _retaken_by(session: "RecordingSession", owner: Optional[str], now: datetime.datetime) -> bool:
    """방금 넘겨받은 회의를 같은 사람이 다시 넘겨받으려 한다(응답 유실 뒤 재시도). session._lock 안에서 부른다."""
    if not session.prepared_by or session.bytes_written or session.chunk_mode != "none":
        return False
    if owner and owner != session.owner:
        return False  # 다른 사람이다(사람을 모르는 설치에서는 따지지 않는다)
    try:
        at = datetime.datetime.fromisoformat(str(session.prepared_by.get("at") or ""))
    except ValueError:
        return False
    return 0 <= (now - at).total_seconds() <= ADOPT_RETRY_SEC


def _preparing_is_empty(session: "RecordingSession", now: float, idle_sec: int) -> bool:
    """준비 중 회의에 사람이 적은 것이 없고 idle_sec 동안 바뀌지 않았는지(sweep_empty_preparing)."""
    if session.bytes_written or session.venue.strip() or session.project.strip() \
            or session.title_source == "explicit" or session.agenda.strip() \
            or session.meeting_purpose != "auto":
        return False
    # 새 회의 폼의 명시적 선택도 적은 것이다: 기본값과 다르면 비었다고 보지 않는다.
    if normalize_author_model(getattr(session, "author_model", "")) != AUTHOR_MODEL_SPARK:
        return False
    if normalize_meeting_language(getattr(session, "speech_language", "")) != "ko":
        return False
    # 새 회의 폼은 손대지 않아도 공유 대상 기본값(internal)을 항상 보내고 서버는
    # 그 파생 프로필을 저장한다. 그래서 공유 대상·프로필은 함께 본다: internal
    # (또는 없음)과 그에 딸린 프로필이면 그대로 둔 것이고, 다른 공유 대상이나
    # 딸린 프로필과 다른 프로필이면 사람이 고른 것이다.
    audience = str(getattr(session, "audience", "") or "").strip()
    if audience not in ("", DEFAULT_AUDIENCE):
        return False
    if audience:
        try:
            expected = profile_for_audience(audience)
        except ValueError:
            return False  # 규격 밖 공유 대상은 비었다고 보지 않는다
    else:
        expected = dict(DEFAULT_PROFILE)
    profile = getattr(session, "doc_profile", None)
    if isinstance(profile, dict) and dict(profile) != expected:
        return False
    if str(getattr(session, "meeting_date", None) or "").strip() \
            and getattr(session, "meeting_date_source", "") in ("user", "ai"):
        return False
    if getattr(session, "meeting_time_source", "") in ("user", "ai"):
        return False
    try:
        mapping = read_session_text(session.speaker_mapping_path, encoding="utf-8")
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError):
        return False  # 읽지 못하는 화자 매핑은 비었다고 보지 않는다
    else:
        if mapping.strip():
            return False
    # 사진·대화 등 호스트나 다른 경로가 남긴 것이 있으면 적은 것으로 본다. 아는 빈 파일만 있어야 비었다.
    known = {"metadata.json", "notes.txt", session.audio_path.name, "inputs", "collab"}
    try:
        if any(p.name not in known for p in session.session_dir.iterdir()):
            return False
    except OSError:
        return False
    if session.participants_raw_path.exists():
        return False
    if session.extra_paths_path.exists():
        return False
    try:
        memo_raw = read_session_text(session.memo_raw_path, encoding="utf-8")
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError):
        return False
    else:
        if memo_raw.strip():
            return False
    if getattr(session, "notes", None):
        return False
    try:
        notes_text = read_session_text(session.notes_path, encoding="utf-8")
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError):
        return False
    else:
        if any(line.strip() and not line.lstrip().startswith("#") for line in notes_text.splitlines()):
            return False
    from realminute.memo_lines import LINES_FILE, _parse_lines_file, DamagedMemoLines
    try:
        canonical_raw = read_session_text(session.inputs_dir / LINES_FILE, encoding="utf-8")
    except FileNotFoundError:
        canonical_raw = None
    except (OSError, ValueError):
        return False
    if canonical_raw is None:
        try:
            blocks = json.loads(read_session_text(session.memo_blocks_path, encoding="utf-8"))
        except FileNotFoundError:
            blocks = []
        except (OSError, ValueError):
            return False
        if any(isinstance(b, dict) and str(b.get("text") or "").strip() for b in blocks or []):
            return False
    else:
        try:
            canonical = _parse_lines_file(canonical_raw)
        except DamagedMemoLines:
            return False
        if any(str(line.get("text") or "").strip() for line in canonical["lines"]):
            return False
    room_log = session.session_dir / "collab" / "memo.jsonl"
    try:
        if any('"u"' in line for line in read_session_text(room_log, encoding="utf-8").splitlines()):
            return False  # 메모 방에 아직 되쓰지 않은 변경이 있을 수 있다
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError):
        return False
    if session.attachments_dir.is_dir() and any(session.attachments_dir.iterdir()):
        return False
    try:
        if session.attachment_staging_dir.is_dir() and any(session.attachment_staging_dir.iterdir()):
            return False
    except OSError:
        return False
    latest = 0.0
    for path in [session.meta_path, *session.inputs_dir.glob("**/*"), *(session.session_dir / "collab").glob("*")]:
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return now - latest >= idle_sec


class StopMetadataSaveError(OSError):
    """The final stop metadata write failed, after audio checks completed."""

    safe_to_show = True


#: Stop warning when none of the stopping client's chunks were accepted (#475).
#: Kept as success: the session audio holds another device's recording.
OWN_AUDIO_UNUSED_MESSAGE = "이 기기 녹음은 쓰이지 않았습니다(다른 기기의 녹음이 쓰였습니다)."


def _parse_naive(value: Any) -> Optional[datetime.datetime]:
    """저장된 ISO 시각을 서버 현지 시각(naive)으로 읽는다. 없거나 깨졌으면 None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone().replace(tzinfo=None) if parsed.tzinfo else parsed


def _clean_iso(value: Any) -> Optional[str]:
    return value if _parse_naive(value) is not None else None


def _clean_pause_intervals(value: Any) -> List[Tuple[datetime.datetime, datetime.datetime]]:
    """Read completed, ordered pause intervals; old metadata has only a total."""
    intervals: List[Tuple[datetime.datetime, datetime.datetime]] = []
    if not isinstance(value, list):
        return intervals
    for pair in value:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        start, end = (_parse_naive(item) for item in pair)
        if start is None or end is None or end <= start:
            continue
        if intervals and start < intervals[-1][1]:
            continue
        intervals.append((start, end))
    return intervals


class AttachmentLimitError(Exception):
    """첨부 개수 상한을 넘어 저장하지 않았다."""

    safe_to_show = True


class AttachmentNameTooLongError(ValueError):
    """The sanitized attachment filename exceeds the UTF-8 byte limit."""

    safe_to_show = True


class SessionRetiredError(FileNotFoundError):
    """A write arrived for a session that has been moved to trash."""

    safe_to_show = True


class RecordingSession:
    """단일 녹음 세션의 상태 및 파일 관리."""

    registry: Optional[SessionManager] = None

    def __init__(
        self,
        session_id: str,
        session_dir: Path,
        title: str,
        project: str,
        mime_type: str = "audio/webm",
        meeting_date: Optional[str] = None,
        meeting_date_source: str = "",
        profile: Optional[Dict[str, Any]] = None,
        owner: Optional[str] = None,
        owner_name: Optional[str] = None,
        project_source: str = "",
        project_id: str = "",
        venue: str = "",
        author_model: str = "",
        speech_language: str = "",
        recording_source: str = "",
        recording_started_at: Optional[str] = None,
        source_file_modified_at: Optional[str] = None,
        audio_creation_time: Optional[str] = None,
        time_zone: Optional[str] = None,
        audience: str = "",
        title_source: str = "",
        title_input: str = "",
        title_ui_snapshot: str = "",
        initialize_files: bool = True,
        status: str = "recording",
        agenda: str = "",
        meeting_purpose: str = "auto",
        participants_status: str = "",
    ):
        self.session_id = session_id
        self.session_dir = session_dir
        self._retired = False  # Old handles stay retired even after a restore.
        # Empty for legacy/never-restored sessions; rotated durably on restore.
        self.note_revision = ""
        self.title = title
        self.title_source = title_source or ("explicit" if title.strip() != "회의" else "default")
        self.title_input = title_input
        self.title_ui_snapshot = title_ui_snapshot
        self.project = project
        # 프로젝트 힌트 출처: ""(미지정·레거시) | "fixed"(드롭다운 확정값) |
        # "etc"(기타 직접 입력). project_id는 드롭다운 확정값의 정본 폴더명이다.
        source = (project_source or "").strip()
        self.project_source = source if source in ("fixed", "etc") else ""
        self.project_id = (project_id or "").strip()
        self.venue = (venue or "").strip()
        self.agenda = clean_agenda(agenda) or ""
        self.meeting_purpose = clean_purpose(meeting_purpose) or "auto"
        self.participants_status = participants_status
        self.author_model = normalize_author_model(author_model)
        self.speech_language = normalize_meeting_language(speech_language)
        self.mime_type = mime_type
        # 생성일(created_at)과 실제 회의일(meeting_date)은 분리 보관한다.
        # owner는 실행 시 전달받으며 공용 코드에 개인명을 고정하지 않는다.
        self._meeting_date = (meeting_date or "").strip() or None
        self.meeting_date_source = meeting_date_source if meeting_date_source in ("user", "ai") else ""
        # 회의 시간 "HH:MM~HH:MM"("HH:MM~"은 종료 미상). 출처: ""(없음) | "recording"(녹음 근거 기본값) |
        # "user"(사람이 고침) | "ai"(작성 모델이 바로잡음). 사람·모델이 정한 값은 기본값이 덮지 않는다.
        self.meeting_time = ""
        self.meeting_time_source = ""
        # 작성 모델이 바로잡은 회의 정보 기록: [{id, field, before, after, by, version, state, at}].
        self.info_changes: List[Dict[str, Any]] = []
        self.owner = (owner or "").strip() or None
        # 녹음·올린 사람의 표시 이름. 호스트가 알려 줄 때만 있다.
        self.owner_name = (owner_name or "").strip() or None
        self.doc_profile, _ = normalize_doc_profile(profile)
        # 공유 대상(2026-09-21): 문서 3축 판정의 입력값. 정본 매핑은
        # realminute.job.profile_for_audience가 담당하며 이 필드는
        # 전달·저장만 한다. 기존 세션(필드 없음)은 빈 문자열로 복원된다.
        self.audience = (audience or "").strip()

        self.audio_path = session_dir / f"audio{audio_ext(mime_type)}"
        self.notes_path = session_dir / "notes.txt"
        self.bundle_path = session_dir / "meeting_input_bundle.md"
        self.meta_path = session_dir / "metadata.json"
        # 선택 자료 원본 보존 디렉터리 (결함 1·2 최소 수정): 접수 원본을
        # 바이트 그대로 저장하고 스킬 실행 argv에 실제 경로로 전달한다.
        # 파일 종류별 의미 판단은 연결부가 하지 않는다.
        self.inputs_dir = session_dir / "inputs"
        self.memo_raw_path = self.inputs_dir / "memo_raw.txt"
        self.memo_blocks_path = self.inputs_dir / "memo_blocks.json"
        self.speaker_mapping_path = self.inputs_dir / "speaker_mapping_raw.txt"
        self.attachments_dir = self.inputs_dir / "attachments"
        self.attachment_staging_dir = self.inputs_dir / ATTACHMENT_STAGING_DIR_NAME
        self.extra_paths_path = self.inputs_dir / "extra_paths.json"
        # 참석자 입력(선택, 2차 개편 §9.1): 색인 파생 원천 중 하나.
        self.participants_raw_path = self.inputs_dir / "participants_raw.txt"

        self.created_at = datetime.datetime.now()
        self.stopped_at: Optional[datetime.datetime] = None
        self._metadata_unsaved = False
        # preparing(「+ 새 회의」로 만들어 녹음·올리기 전, 2026-10-13 #228 C), recording, completed.
        # 상태는 생성 때 정한다. 첫 저장·첫 실시간 알림부터 그 상태여야 한다.
        self.status = status if status in ("preparing", "recording") else "recording"
        # 준비 중 회의를 만든 사람. 녹음·올리기로 넘어가면 owner는 녹음한 사람이 되고 여기에 남는다.
        self.prepared_by: Dict[str, Any] = {}
        self.project_history: Any = []
        self.referenced_meetings: List[str] = []
        self.handed_to: Dict[str, str] = {}
        self.device_recording_key = ""
        self.record_press: List[str] = []
        # 종료 사유: "manual"(사용자 종료) | "auto"(장시간 자동 종료).
        self.stop_reason: str = "manual"
        # 끊긴 녹음을 다른 사람이 끝냈을 때의 기록: {"id", "name", "at"}.
        self.stopped_by: Dict[str, Any] = {}
        # 녹음 기기 없이 받은 음성으로 마무리를 확정한 사람의 기록: {"id", "name", "at"}.
        self.finalized_by: Dict[str, Any] = {}
        # 마지막으로 음성 조각을 받은 서버 시각(ISO). 끊긴 녹음 판정에 쓴다.
        self.last_audio_at: Optional[str] = None
        self.last_chunk_at: Optional[str] = None
        # "cloud"면 클라우드 접수 가져오기가 조각을 늦게(최대 한 회차) 넘겨 주는 녹음이다.
        # 서버는 기기 연결을 모르므로 끊김으로 판정하지 않는다.
        self.recording_relay: str = ""
        self.relay_item: str = ""
        self._relay_reused = False
        self.recording_finish_requested: Dict[str, str] = {}
        self.recording_finish_unverified = False
        self.recording_finish_acknowledged = False
        self.device_recovery: Dict[str, Any] = {}
        # 예비 녹음(#314): 이 녹음이 붙은 회의 번호. 회의 쪽은 붙은 예비 녹음의 기록을 backup_sources에 둔다.
        self.backup_of: str = ""
        self.backup_sources: List[Dict[str, Any]] = []
        # 예비 녹음 합치기(#319): 합친 전사 입력(audio.merged.wav)과 구간별 출처 기록. 비면 합친 적이 없다.
        self.merge_info: Dict[str, Any] = {}
        # 일시정지(2026-10-18): 지금 멈춰 있으면 멈춘 서버 시각(ISO), 아니면 None. 지난 정지 시간의 합(초)은
        # paused_total_sec에, 마지막으로 다시 시작한 서버 시각은 pause_ended_at에 둔다(끊김 판정의 기준점). 모두 저장한다.
        self.paused_since: Optional[str] = None
        self.paused_total_sec: float = 0.0
        # Keep completed intervals so a historical audio anchor excludes only
        # pause time before it, even after resuming or reloading the session.
        self.pause_intervals: List[Tuple[datetime.datetime, datetime.datetime]] = []
        self.pause_ended_at: Optional[str] = None
        self.relay_resume_id: Optional[str] = None
        # 가져오기가 마지막으로 알려 온 클라우드 상태: (서버 시각, 클라우드에 새 조각이 없던 초). 저장하지 않는다.
        self.relay_seen: Optional[Tuple[datetime.datetime, float]] = None
        # 가져오기가 알려 온 따라잡기 상태: 서버로 아직 못 옮긴 조각 수·기기가 마침을 눌렀는지·받은 시각. 저장하지 않는다.
        self.relay_progress: Optional[Dict[str, Any]] = None
        self.transcribe_status = "idle"  # idle, transcribing, completed, failed, cancelled
        self.duration_seconds: float = 0.0
        # 끝부분 잘라내기(2026-09-18): 원본은 그대로 두고 잘라낸 사본으로
        # 전사한다. {"end_sec", "suggested_from", "trimmed_file",
        # "original_duration_sec", "at"}. 비어 있으면 잘라내기 없음.
        self.trim_info: Dict[str, Any] = {}
        # 녹음 시각 근거(2026-09-17): 회의록 일시는 녹음 기록으로 정하므로
        # 시작 시각·파일 시각을 세션에 저장해 작성·검토 지시문에 넘긴다.
        # 없는 값은 빈 문자열 또는 None이며 기존 세션 복원이 깨지지 않는다.
        source = (recording_source or "").strip()
        self.recording_source = source if source in ("portal_recording", "upload") else ""
        # 회의 시간대(2026-09-21): 화면이 현재 위치에서 감지해 보낸 IANA 이름.
        # 비면 서버 현지 시간대로 적는다(예전 세션·화면 호환).
        self.time_zone = normalize_time_zone(time_zone) or ""
        self.recording_started_at = (recording_started_at or "").strip() or None
        if self.recording_source == "portal_recording" and not self.recording_started_at:
            if self.time_zone:
                from zoneinfo import ZoneInfo
                self.recording_started_at = self.created_at.astimezone(
                    ZoneInfo(self.time_zone)).isoformat(timespec="seconds")
            else:
                self.recording_started_at = self.created_at.isoformat()
        self.source_file_modified_at = (source_file_modified_at or "").strip() or None
        self.audio_creation_time = (audio_creation_time or "").strip() or None
        self.chunks_received = 0
        self.bytes_written = 0
        # 중단복구(표 2): 청크 번호→{바이트 수, sha256} 기록. 응답 유실 뒤
        # 같은 seq 재전송은 중복 append 없이 기존 바이트 수를 돌려주고,
        # 순서 역전·누락은 이어보내기 안내(expected_seq/missing)에 쓴다.
        # metadata.json에 함께 저장돼 재시작 뒤에도 유지된다.
        self.chunk_index: Dict[str, Dict[str, Any]] = {}
        # P0-1 순서 보장: seq>=0 청크는 조각 파일(chunks/<seq>.part)에 따로
        # 받아 연속된 앞부분만 오디오에 이어 붙인다. 0,2,1 도착도 파일은
        # 항상 ABC 순서이며, 1이 올 때까지 C는 대기한다. 조립된 앞 끝은
        # assembled_seq(다음 기대 번호), 방식은 chunk_mode에 둔다.
        # chunk_mode: none(미사용) | chunked(seq 방식) | single(단건 파일).
        self.assembled_seq: int = 0
        # 조립된 앞 끝의 오디오 바이트 경계. 조립 기록(chunks/assembly.json)에
        # assembled_seq와 함께 먼저 확정한 뒤에만 조각 파일을 지운다(#33).
        self.assembled_bytes: int = 0
        # chunk_index·chunk_mode 변경이 metadata.json에 아직 확정되지 않았다.
        # 이 동안에는 조각 파일이 그 수신의 유일한 근거라 지우지 않는다(#33).
        self._receipts_unsaved: bool = False
        self._receipt_epoch: int = 0  # bumped per new receipt; lets a save clear only what it covered
        # 수신 번호 최댓값 캐시(#88): 매 청크마다 chunk_index 전체를 훑어
        # 최댓값을 구하면 청크 수에 비례해 느려지므로 증분으로 유지한다.
        self._max_chunk_seq: int = -1
        self.chunk_mode: str = "none"
        # (3차) 클라이언트가 생성한 최종 청크 수. 서버가 모르는 마지막
        # 번호를 알 수 없어 게이트를 통과하던 결함을 막는다. stop 때 1회
        # 확정된다. None이면 구 동작(수신 최댓값 기준)이다.
        self.expected_chunks: Optional[int] = None
        self.expected_source: str = ""
        # A count claim can precede a rejected stop. Only a fully saved stop
        # closes ordinary recovery; accepted-gap fills have their own window.
        self.client_finalized: bool = False
        # Keep valid client declarations even when final-count confirmation
        # fails. A later retry cannot erase a previously declared missing tail.
        self.pending_expected_chunks: Optional[int] = None
        # 입력 저장 경고(표 2b): 필드별 미저장 사유. 유효 재저장 시 해당
        # 필드만 지운다. 전사 접수는 경고가 남아 있으면 막힌다.
        self.input_warnings: List[Dict[str, Any]] = []
        # 누락 수용 기록(표 2): stop(allow_gaps=true)으로 확정한 빠진 번호.
        self.audio_gap_ack: Dict[str, Any] = {}
        # 녹음 문제 기록(#219): [{kind, label, detail, ranges, fallback,
        # outcome, at}]. 화면 목록 배지·상세·회의록 끝 「녹음 상태」의 원천이다.
        self.recording_issues: List[Dict[str, Any]] = []
        self.chunk_rejected: List[int] = []
        # 오디오 손상 기록(#96): 파일이 조립 기록(assembled_bytes)보다 짧아
        # 남은 조각으로 되살릴 수 없을 때의 안내문. 비어 있지 않으면 새 조각
        # 수신을 거절하고, 마침·전사는 있는 음성 그대로 진행한다.
        self.audio_damaged: str = ""
        # 녹음 재시작으로 생긴 구간 시작 [{seq, offset}] (seq>0, 새 EBML 머리말).
        # 비어 있으면 단일 구간이며 오디오 경로는 그대로다.
        self.audio_segments: List[Dict[str, int]] = []
        self._join_lock = threading.Lock()
        self._playback_lock = threading.Lock()
        # (5차-R2) 업로드 접수 시도 키. 원장이 깨져도 세션에서 근거를 찾는다.
        self.upload_key: str = ""
        # (6차-1) 정책 제외 조각(자동 종료 뒤 늦은 조각). 전사 범위 밖이며
        # 개수·번호를 기록해 조용한 누락으로 바꾸지 않는다.
        self.audio_excluded: List[int] = []
        self.notes: List[Dict[str, Any]] = []

        # Phase 2-C Integration attributes
        self.pipeline_bundle_path: str = ""
        self.canonical_raw_path: str = ""
        self.canonical_wiki_path: str = ""
        self.canonical_written: bool = False
        # 설계 1·2단계: 회의록 판본·검토 단계 (입력 번들로 완료 표시 금지)
        self.review_stage: str = "idle"
        self.minutes_current_version: Optional[int] = None
        # 메모-only 재작성으로 등록된 첫 판본 (#282): 무음 낡은 전사로 수정을
        # 막는 면제 근거. 번들 표식은 작성 전에 이미 서므로, 성공 등록 때만 둔다.
        self.memo_only_rebuilt_version: Optional[int] = None
        # 결함 4·5: 답변 대기 질문·완료 보고(Body/Side-channel 분리 표시용)
        self.pending_questions: List[Dict[str, Any]] = []
        self.pending_questions_version: Optional[int] = None
        self.excerpts_yes_for = ""
        self.last_report_text: str = ""
        # 전사 완료 영수증 — 작성 단계 실패 시 전사부터 반복하지 않고 재개용
        self.last_transcript_receipt: Dict[str, Any] = {}
        self.rebuild_edit_baseline: Dict[str, Any] = {}
        # 전사 분량 검사(2026-10-02): 기준 미달이면 작성 전에 멈춘다. ack는
        # 사용자가 "그대로 작성"을 고른 전사(음성 해시·엔진)다.
        self.transcript_check: Dict[str, Any] = {}
        # 녹음 소리 검사(measure_audio_check + 파일 크기·수정 시각). 무음 녹음을 목록·노트에 표시한다.
        self.audio_check: Dict[str, Any] = {}
        # 녹음 시작 2분이 무음이었다는 기록(녹음 중 선전사 일꾼이 남긴다). 화면은 나중에 읽는다.
        self.early_silence: bool = False
        # 녹음 기기의 마이크 정보(clean_mic_info)와 녹음 중 경고 기록(clean_mic_events).
        self.mic_info: Dict[str, Any] = {}
        self.mic_events: List[Dict[str, Any]] = []
        self.transcript_ack: Dict[str, Any] = {}
        self.legacy_delivery: Dict[str, Any] = {}
        # metadata.json을 읽지 못한 세션(#35): 사유. 비어 있지 않으면 목록에
        # "정보 손상"으로만 보이고, 원본 파일을 덮어쓰지 않으며 작업도 받지 않는다.
        self.metadata_damaged: str = ""

        self._lock = _SessionLock()
        # Serializes metadata publication across overlapping saves so an older
        # snapshot cannot replace a newer one (#299). Separate from _lock so a
        # paused save never blocks chunk ingestion.
        self._save_lock = threading.Lock()
        # Also detect a newer lifecycle save when no receipt has arrived (#83).
        self._save_epoch = 0
        # Only a successful publication supersedes an older save (#382).
        # Guarded by _save_lock; failed/deferred saves never advance it.
        self._published_save_epoch = 0
        if initialize_files:
            self._init_files()

    def _init_files(self) -> None:
        self.session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.audio_path.exists():
            open_session_write(self.audio_path, "wb").close()
        if not self.notes_path.exists():
            header = f"# 회의 메모: {self.title}\n# 생성일시: {self.created_at.strftime('%Y-%m-%d %H:%M:%S')}\n# 프로젝트: {self.project}\n\n"
            write_session_text(self.notes_path, header, encoding="utf-8")
        self._save_metadata()

    def _late_chunk_recovery_open(self) -> bool:
        return self.status != "recording" and self.stop_reason == "auto" \
            and not self.client_finalized and not self.device_recovery and not self.audio_gap_ack

    def late_chunk_recovery_open(self) -> bool:
        with self._lock:
            return self._late_chunk_recovery_open()

    def finish_meeting(self) -> RecordingSession:
        return self

    def request_recording_finish(self, principal: str, expected_sources: set[str] | None) -> str:
        with self._lock:
            if self.recording_finish_requested:
                return ""
            if self._retired or self.recording_source != "portal_recording":
                return "not-recording"
            active = {source["session_id"] for source in self.backup_sources
                      if source.get("status") == "recording" and source.get("session_id")}
            if self.status == "recording":
                active.add(self.session_id)
            if not active:
                return "not-recording"
            if active != expected_sources:
                return "finish-sources-changed"
            self.recording_finish_requested = {
                "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "by": principal,
            }
            previous_save = self._published_save_epoch
            try:
                self._save_metadata()
                if self._published_save_epoch == previous_save:
                    raise safe_to_show(OSError("녹음 종료 요청을 보관하지 못했습니다."))
            except Exception:
                self.recording_finish_requested = {}
                raise
            return ""

    def acknowledge_recording_finish_hold(self, finish_at: Any) -> bool:
        meeting = self.finish_meeting()
        with self._lock, meeting._lock:
            marker = meeting.recording_finish_requested
            if not marker or finish_at != marker["at"] or self.client_finalized or self.device_recovery:
                return False
            if self.recording_finish_acknowledged and self.recording_finish_unverified:
                return True
            previous = self.recording_finish_acknowledged, self.recording_finish_unverified
            self.recording_finish_acknowledged = self.recording_finish_unverified = True
            try:
                self._save_metadata()
            except Exception:
                self.recording_finish_acknowledged, self.recording_finish_unverified = previous
                raise
            return True

    def finish_stop_block(self, finish_at: Any) -> Optional[Dict[str, Any]]:
        if self.device_recovery:
            return {"ok": False, "block": "recording-recovered",
                    "error": "복구한 음성이 이미 저장되어 있습니다. 회의를 다시 열어 확인해 주세요."}
        marker = self.finish_meeting().recording_finish_requested
        if marker and self.recording_finish_request_active() and finish_at != marker["at"]:
            return {"ok": False, "block": "finish-cutoff", "recording_finish_requested": marker,
                    "error": "전체 녹음 종료 요청이 있습니다. 녹음한 기기에서 보관을 확인해 주세요."}
        return None

    def recording_upload_complete(self) -> bool:
        return self.status == "completed" and (self.client_finalized or bool(self.device_recovery)) \
            and self.bytes_written > 0 \
            and not self._metadata_unsaved and not self.audio_damaged

    def recording_finish_request_active(self) -> bool:
        meeting = self.finish_meeting()
        marker = meeting.recording_finish_requested
        if not marker:
            return False
        try:
            requested_at = datetime.datetime.fromisoformat(str(marker.get("at") or ""))
        except ValueError:
            return True
        if requested_at.tzinfo is not None:
            requested_at = requested_at.astimezone().replace(tzinfo=None)
        if (datetime.datetime.now() - requested_at).total_seconds() < RECORDING_FINISH_REQUEST_STALL_SEC:
            return True
        try:
            return meeting._finish_sources_silence_sec() < RECORDING_STALL_SEC
        except (ValueError, TypeError, OverflowError):
            return True

    def _finish_sources_silence_sec(self) -> float:
        quiet = self._shown_silence_sec()
        backups = self.registry.backups if self.registry is not None else None
        if backups is None:
            return quiet
        for source in self.backup_sources:
            if source.get("status") != "recording":
                continue
            try:
                backup = backups.get_session_for_write(str(source.get("session_id") or ""))
            except SessionDamagedError:
                continue
            if backup is not None:
                quiet = min(quiet, backup._shown_silence_sec())
        return quiet

    def recording_finish_pending(self) -> bool:
        if not self.recording_finish_request_active():
            return False
        return bool(not self.recording_upload_complete()
                    or any(source.get("status") == "recording" or source.get("finish_pending")
                           for source in self.backup_sources))

    def _finish_accepts_chunk(self, marker: dict, finish_at: Any, captured_before: Any) -> bool:
        if not marker:
            return True
        if finish_at != marker["at"] or not isinstance(captured_before, str) or len(captured_before) > 40:
            return False
        try:
            captured = datetime.datetime.fromisoformat(captured_before)
            cutoff = datetime.datetime.fromisoformat(marker["at"])
            return captured.tzinfo is not None and captured <= cutoff
        except (OverflowError, ValueError):
            return False

    def client_stop_unconfirmed(self) -> bool:
        with self._lock:
            return self._metadata_unsaved or self.expected_source == "auto" \
                or (self.stop_reason == "auto" and not self.client_finalized)

    def stopped_by_owner(self) -> Optional[bool]:
        """끊긴 녹음을 끝낸 사람이 녹음한 사람 본인이면 True, 다른 사람이면 False, 사람 기록이 없으면 None."""
        by = self.stopped_by or {}
        who = str(by.get("id") or "").strip()
        if not who and not str(by.get("name") or "").strip():
            return None
        return bool(who and self.owner and who == self.owner)

    def unconfirmed_recording_notice(self) -> str:
        owned = self.stopped_by_owner()
        if owned is None:
            cause = "녹음이 자동으로 끝났습니다."
        elif owned:
            cause = "음성이 끊겨 녹음을 종료했습니다."
        else:
            cause = "연결이 끊긴 뒤 다른 사람이 끝낸 녹음입니다."
        notice = (
            f"{cause} 마지막 음성이 모두 도착했는지 확인하지 못했습니다. "
            "녹음한 기기에서 이 회의를 다시 열어 남은 음성을 보내 주세요."
        )
        if self.finalize_received_open():
            notice += " 그 기기를 쓸 수 없다면 「받은 음성으로 회의록 만들기」를 선택해 주세요."
        return notice

    def finalize_received_block(self) -> Optional[Dict[str, Any]]:
        """받은 음성으로 마무리할 수 없는 이유(없으면 None). self._lock 안에서 부른다."""
        if self.recording_finish_request_active():
            return {"block": "finish-pending", "error": "녹음한 기기에서 보관을 확인해 주세요."}
        if self.status != "completed" or self.chunk_mode != "chunked" \
                or self.stop_reason != "auto" or self.client_finalized:
            return {"block": "not-unconfirmed",
                    "error": "녹음 기기의 마침을 기다리는 자동 종료 녹음이 아니어서 받은 음성으로 마무리할 수 없습니다."}
        if not self.chunk_index:
            return {"block": "no-chunks", "error": "받은 음성이 없어 마무리할 수 없습니다."}
        quiet = self.audio_silence_sec()
        behind = (self.relay_progress or {}).get("behind_parts") if self.recording_relay == "cloud" else 0
        if quiet < RECORDING_STALL_SEC or behind:
            return {"block": "still-active",
                    "error": "녹음 기기에서 음성이 아직 들어오고 있거나 클라우드에 남은 음성이 있습니다. "
                             f"{RECORDING_STALL_SEC // 60}분 넘게 새 음성이 없을 때 다시 눌러 주세요."}
        return None

    def finalize_received_open(self) -> bool:
        with self._lock:
            return self.finalize_received_block() is None

    def finalize_received(self, by: Optional[Dict[str, Any]] = None,
                          confirmed_damaged: Optional[List[int]] = None) -> Dict[str, Any]:
        """녹음 기기의 마침 없이, 지금까지 받은 조각을 최종으로 확정한다. 실패하면 {"ok": False, "block", "error"}.

        빠진 번호가 하나라도 있으면 거절한다.
        확정 뒤 기기가 보내는 조각은 다른 확정된 녹음과 같이 거절된다.
        """
        with self._lock:
            blocked = self.finalize_received_block()
            if blocked:
                return {"ok": False, **blocked}
            gate = self._gap_stop_gate_locked(None, confirmed_damaged)
            if gate.get("damaged_ranges") and not gate.get("missing_ranges"):
                return {"ok": False, "block": "damaged-parts",
                        "damaged_ranges": gate["damaged_ranges"], "gap_times": gate["gap_times"],
                        "error": "서버가 받은 녹음 일부가 손상됐습니다. 빠진 구간을 확인해야 받은 음성으로 마칠 수 있습니다."}
            if not gate.get("ok"):
                ranges = gate.get("missing_ranges") or []
                text = ", ".join(str(r) for r in ranges[:10]) or "일부"
                return {"ok": False, "block": "chunk-gap", "missing_ranges": ranges,
                        "error": f"중간에 빠진 조각({text}번)이 있어 받은 음성으로 마무리할 수 없습니다. "
                                 "녹음한 기기에서 회의록 화면을 다시 열어 남은 조각을 보내게 하세요."}
            if gate.get("accepted_damaged"):
                try:
                    self._accept_audio_gaps_locked([], None, gate["accepted_damaged"])
                except GapAudioUnusable as exc:
                    return {"ok": False, "block": "gap-unusable", "error": public_error(exc)}
            n = max(int(k) for k in self.chunk_index) + 1
            if not self.set_expected_chunks(n, None, "client"):
                return {"ok": False, "block": "chunk-gap",
                        "error": "받은 조각을 최종으로 확정하지 못했습니다."}
            who = by or {}
            self.finalized_by = {
                "id": str(who.get("id") or "").strip()[:200],
                "name": str(who.get("name") or "").strip()[:100],
                "at": datetime.datetime.now().isoformat(),
            }
            result = self.stop(check_chunks=True)
            if not result.get("ok", True) or not self.client_finalized:
                return {"ok": False, "block": str(result.get("block") or "chunk-gap"),
                        "error": str(result.get("error") or "마무리를 저장하지 못했습니다.")}
            return {"ok": True}

    def absorb_late_chunks(self) -> None:
        """After a recovered late chunk, take over its expected count.

        Runs under the append lock and does nothing once a client
        confirmation has closed recovery, so it cannot reset expected_source
        to "auto" or change the finalized duration.
        """
        with self._lock:
            if not self._late_chunk_recovery_open():
                return
            seqs = {int(k) for k in (self.chunk_index or {}).keys()}
            if seqs and (self.expected_chunks is None
                         or max(seqs) + 1 > int(self.expected_chunks or 0)):
                self.expected_chunks = max(seqs) + 1
                self.expected_source = "auto"
            self._save_metadata()

    def append_chunk_checked(
        self, data: bytes | Path, seq: Optional[int] = None,
        recover_auto_stop: bool = False, *, finish_at: Any = None, captured_before: Any = None,
    ) -> Dict[str, Any]:
        """청크를 번호·해시로 검증한 뒤에만 이어 붙인다 (표 2·P0-1).

        - 같은 seq·같은 내용 재전송 → append 없이 기존 바이트 수 반환
          (dedup=True, 중복 음성 방지). 다만 오디오가 손상됐으면(#96)
          붙지 않은 조각이므로 rejected=True, damaged=True로 알린다.
        - 같은 seq·다른 내용 → append 없이 conflict=True (임의 재전송 금지,
          운영 확인 필요).
        - seq>=0 청크는 조각 파일에 받아 연속된 앞부분만 오디오에 조립한다.
          0,2,1 도착도 파일은 ABC 순서가 보장되고, 빠진 번호는 missing으로
          알린다. 거절 대신 대기하므로 음성이 유실되지 않는다.
        - 범위를 벗어난 seq(절대 상한·수신 최댓값 기준 점프 폭 초과)는 저장
          없이 rejected=True로 돌려준다. 거대 번호의 missing 전체 스캔이
          세션 락을 오래 잡아 다른 청크까지 멈추게 하므로(2026-10-11),
          정상 순서 역전·누락(대기)과 달리 즉시 거절한다.
        - seq가 None이면 단건 파일 업로드로 보고 그대로 append한다
          (chunk_mode=single, 조각 게이트 대상 아님).
        - 수동 종료 뒤의 append는 덧붙지 않고 거부한다(stopped=True).
          본문 수신 중에 stop이 끝나면 핸들러의 사전 검사를 통과해도
          여기서 막히므로, 종료 보고 뒤 오디오는 자라지 않는다 (#50).
          같은 seq·같은 내용 재전송은 중복 저장 없이 돌려준다.
          stopped 거부는 해시 충돌이 아니다(conflict=False): 호출자는
          stopped를 먼저 보고 chunk-conflict(영구 실패)가 아닌 종료-뒤-도착
          으로 다뤄야 한다.
        - recover_auto_stop=True(회의 API)일 때만, 자동 종료 뒤의 미수신
          번호 조각은 복구 수신한다: 번호·해시 검증을
          통과하면 저장하고 stopped=True, recovered=True로 돌려준다. 서버
          강제 종료는 사용자 확정이 아니므로, 늦은 조각을 이어붙여 사용자
          마침 게이트(chunk_total/chunk_produced)가 닫히게 한다. 같은 번호·
          다른 내용은 여전히 conflict=True(해시 충돌)이며 stopped를 달지
          않아 호출자가 chunk-conflict로 구분한다. 단건 업로드(seq=None)는
          자동 종료 뒤에도 복구하지 않고 거부한다.
        """
        meeting = self.finish_meeting()
        with self._lock, meeting._lock:
            if self._retired:
                return {
                    "ok": False,
                    "block": "session-deleted",
                    "error": "삭제된 회의에는 저장할 수 없습니다.",
                    "retired": True,
                    "rejected": True,
                    "stopped": True,
                    "bytes_written": self.bytes_written,
                    "chunks_received": self.chunks_received,
                    "dedup": False,
                    "conflict": False,
                    "expected_seq": self._expected_chunk_seq(),
                    "missing": self._missing_chunk_seqs(),
                }
            digest = hashlib.sha256(data).hexdigest() if data and not isinstance(data, Path) else ""
            try:
                seq_no = int(seq) if seq is not None else None
            except (TypeError, ValueError):
                seq_no = None
            key = str(seq_no) if seq_no is not None else None
            seen = self.chunk_index.get(key) if key is not None else None
            completed = self.status != "recording"
            marker = meeting.recording_finish_requested
            if marker and self.recording_finish_request_active() and seen is None and (
                (completed and (self.client_finalized or self.device_recovery))
                or not self._finish_accepts_chunk(marker, finish_at, captured_before)
            ):
                return {"finish_cutoff": True}
            auto_recover = recover_auto_stop and completed \
                and self._late_chunk_recovery_open() \
                and seq_no is not None and seq_no >= 0
            gap_recover = recover_auto_stop and completed and self._can_fill_audio_gap_locked(seq_no)
            if completed and not auto_recover and not gap_recover:
                if isinstance(seen, dict) and seen.get("sha") == digest \
                        and seen.get("len") == len(data):
                    # 손상됐는데 같은 조각을 다시 보내면(#96) 붙지 않았으므로
                    # 중복 성공으로 알리지 않는다. 종료 뒤라 새로 붙이지는
                    # 않고 경계만 확인한다.
                    if self.audio_damaged or not self._ensure_audio_boundary():
                        return self._damaged_append_result()
                    return {
                        "bytes_written": self.bytes_written,
                        "chunks_received": self.chunks_received,
                        "dedup": True,
                        "conflict": False,
                        "stopped": True,
                        "expected_seq": self._expected_chunk_seq(),
                        "missing": self._missing_chunk_seqs(),
                    }
                return {
                    "bytes_written": self.bytes_written,
                    "chunks_received": self.chunks_received,
                    "dedup": False,
                    "conflict": False,
                    "stopped": True,
                    "expected_seq": self._expected_chunk_seq(),
                    "missing": self._missing_chunk_seqs(),
                }
            if self.audio_damaged:
                # 손상된 오디오(#96): 붙지 않는 조각을 성공으로 알리지 않는다.
                return self._damaged_append_result()
            if seq is None:
                if self.chunk_mode == "chunked":
                    return {
                        "bytes_written": self.bytes_written,
                        "chunks_received": self.chunks_received,
                        "dedup": False,
                        "conflict": True,
                        "expected_seq": self._expected_chunk_seq(),
                        "missing": self._missing_chunk_seqs(),
                    }
                with open_session_write(self.audio_path, "ab") as f:
                    if isinstance(data, Path):
                        with open(data, "rb") as source:
                            shutil.copyfileobj(source, f, 1024 * 1024)
                        self.bytes_written += data.stat().st_size
                    else:
                        f.write(data)
                        self.bytes_written += len(data)
                self.chunks_received += 1
                self.last_audio_at = self.last_chunk_at = datetime.datetime.now().isoformat()
                self.chunk_mode = "single"
                return {
                    "bytes_written": self.bytes_written,
                    "chunks_received": self.chunks_received,
                    "dedup": False,
                    "conflict": False,
                    "expected_seq": self._expected_chunk_seq(),
                    "missing": self._missing_chunk_seqs(),
                }
            try:
                seq_int = int(seq)
            except (TypeError, ValueError):
                seq_int = -1
            if seq_int < 0:
                if self.chunk_mode == "chunked" and not self._ensure_audio_boundary():
                    return self._damaged_append_result()
                with open_session_write(self.audio_path, "ab") as f:
                    f.write(data)
                self.bytes_written += len(data)
                self.chunks_received += 1
                self.last_audio_at = self.last_chunk_at = datetime.datetime.now().isoformat()
                if self.chunk_mode == "chunked":
                    # 조립 경계 밖에 붙은 바이트는 다음 조립이 잘라 내므로
                    # 경계도 함께 옮긴다.
                    try:
                        self._checkpoint_assembly(
                            self.assembled_seq, self.assembled_bytes + len(data))
                    except OSError:
                        pass
                return {
                    "bytes_written": self.bytes_written,
                    "chunks_received": self.chunks_received,
                    "dedup": False,
                    "conflict": False,
                    "expected_seq": self._expected_chunk_seq(),
                    "missing": self._missing_chunk_seqs(),
                }
            if self.chunk_mode == "single" or (self.recording_source == "upload" and self.upload_key):
                return {
                    "bytes_written": self.bytes_written,
                    "chunks_received": self.chunks_received,
                    "dedup": False,
                    "conflict": True,
                    "expected_seq": self._expected_chunk_seq(),
                    "missing": self._missing_chunk_seqs(),
                }
            key = str(seq_int)
            seen = self.chunk_index.get(key)
            if seen is None and self._chunk_part_path(seq_int).is_file():
                # A recovery read may have failed. Verify the retained evidence
                # before allowing a retransmission to overwrite it.
                try:
                    saved = read_session_bytes(self._chunk_part_path(seq_int))
                except OSError:
                    return {
                        "bytes_written": self.bytes_written,
                        "chunks_received": self.chunks_received,
                        "dedup": False,
                        "conflict": False,
                        "rejected": True,
                        "error": "기존 녹음 조각을 확인할 수 없습니다. 다시 시도해 주세요.",
                        "expected_seq": self._expected_chunk_seq(),
                        "missing": self._missing_chunk_seqs(),
                    }
                if saved:
                    self._record_chunk_receipt(seq_int, len(saved), hashlib.sha256(saved).hexdigest())
                    self._persist_receipts()
                    seen = self.chunk_index[key]
            if isinstance(seen, dict) and seen.get("sha") == digest \
                    and seen.get("len") == len(data):
                # 앞선 조립이 확정 실패로 멈췄다면 재전송을 계기로 다시
                # 시도한다. 새 조각이 더 오지 않는 마지막 조각도 복구된다(#33).
                # 오디오가 손상됐으면(#96) 이번 재전송은 붙지 않았으므로
                # 중복 성공으로 알리지 않는다.
                self.restore_chunk_part(seq_int, data)
                self._retry_pending_assembly()
                if self.audio_damaged or not self._ensure_audio_boundary():
                    return self._damaged_append_result()
                if gap_recover:
                    self._refresh_gap_audio()
                res = {
                    "bytes_written": self.bytes_written,
                    "chunks_received": self.chunks_received,
                    "dedup": True,
                    "conflict": False,
                    "expected_seq": self._expected_chunk_seq(),
                    "missing": self._missing_chunk_seqs(),
                }
                if completed:
                    res["stopped"] = True
                    if gap_recover:
                        res["recovered"] = True
                return res
            if isinstance(seen, dict):
                return {
                    "bytes_written": self.bytes_written,
                    "chunks_received": self.chunks_received,
                    "dedup": False,
                    "conflict": True,
                    "expected_seq": self._expected_chunk_seq(),
                    "missing": self._missing_chunk_seqs(),
                }
            top = self._max_chunk_seq
            if top < 0 and self.chunk_index:
                try:
                    top = max(int(k) for k in self.chunk_index.keys())
                    self._max_chunk_seq = top
                except (TypeError, ValueError):
                    top = -1
            if seq_int > CHUNK_SEQ_HARD_MAX or seq_int > top + 1 + CHUNK_SEQ_MAX_GAP:
                if seq_int not in self.chunk_rejected:
                    self.chunk_rejected = [*self.chunk_rejected, seq_int][:500]
                    self._save_metadata()
                return {
                    "bytes_written": self.bytes_written,
                    "chunks_received": self.chunks_received,
                    "dedup": False,
                    "conflict": False,
                    "rejected": True,
                    "error": f"거절: 조각 번호({seq_int})가 범위를 벗어났습니다.",
                    "expected_seq": self._expected_chunk_seq(),
                    "missing": self._missing_chunk_seqs(),
                }
            self._store_chunk_part(seq_int, data)
            self._record_chunk_receipt(seq_int, len(data), digest)
            if auto_recover and (self.expected_chunks is None or seq_int >= self.expected_chunks):
                # Publish the extended bound with the receipt, before a stop
                # can acquire this lock or the upload can report success.
                self.expected_chunks = seq_int + 1
                self.expected_source = "auto"
            self.last_audio_at = self.last_chunk_at = datetime.datetime.now().isoformat()
            self._assemble_chunk_prefix()
            self._persist_receipts()
            if gap_recover:
                self._refresh_gap_audio()
            if self.audio_damaged:
                # 조립이 손상을 확정했으면 이번 조각은 붙지 않았으므로
                # 성공으로 알리지 않는다(#96).
                return self._damaged_append_result()
            res = {
                "bytes_written": self.bytes_written,
                "chunks_received": self.chunks_received,
                "dedup": False,
                "conflict": False,
                "expected_seq": self._expected_chunk_seq(),
                "missing": self._missing_chunk_seqs(),
            }
            if completed:
                # 자동 종료 뒤 복구 수신: 저장됐지만 종료 뒤 도착이다.
                res["stopped"] = True
                res["recovered"] = True
            return res

    @property
    def chunk_parts_dir(self) -> Path:
        return self.session_dir / "chunks"

    def _chunk_part_path(self, seq_int: int) -> Path:
        return self.chunk_parts_dir / f"{seq_int:08d}.part"

    def _store_chunk_part(self, seq_int: int, data: bytes) -> None:
        target = self._chunk_part_path(seq_int)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".part.tmp")
        write_session_bytes(tmp, data)
        tmp.replace(target)

    def _matches_receipt(self, seq_int: int, data: bytes) -> bool:
        entry = self.chunk_index[str(seq_int)]
        return entry.get("len", len(data)) == len(data) and (
            "sha" not in entry or entry["sha"] == (hashlib.sha256(data).hexdigest() if data else ""))

    def _part_needs_resend(self, seq_int: Optional[int]) -> bool:
        if str(seq_int) not in self.chunk_index or seq_int < self.assembled_seq:
            return False
        try:
            return not self._matches_receipt(seq_int, read_session_bytes(self._chunk_part_path(seq_int)))
        except OSError:
            return True

    def _damaged_part_seqs(self) -> set:
        damaged = set()
        for key in self.chunk_index:
            seq_int = int(key)
            if seq_int < self.assembled_seq:
                continue
            try:
                intact = self._matches_receipt(seq_int, read_session_bytes(self._chunk_part_path(seq_int)))
            except FileNotFoundError:
                intact = False
            except OSError:
                continue
            if not intact:
                damaged.add(seq_int)
        return damaged

    def _accepted_damaged_seqs(self) -> set:
        return {seq for seq in self.audio_gap_ack.get("damaged", []) if self._part_needs_resend(seq)}

    def accepted_damaged_ranges(self) -> List[List[int]]:
        with self._lock:
            return chunk_seq_ranges(sorted(self._accepted_damaged_seqs()))

    def _playable_receipt_count(self) -> int:
        return len(self.chunk_index) - len(self._accepted_damaged_seqs())

    def restore_chunk_part(self, seq_int: int, data: bytes) -> None:
        with self._lock:
            if not self._retired and self._part_needs_resend(seq_int) and self._matches_receipt(seq_int, data):
                self._store_chunk_part(seq_int, data)

    def _record_chunk_receipt(self, seq_int: int, size: int, digest: str) -> None:
        """Record one new receipt, whether uploaded or recovered from a part."""
        self.chunk_index[str(seq_int)] = {"len": size, "sha": digest}
        self._max_chunk_seq = max(self._max_chunk_seq, seq_int)
        self.chunks_received += 1
        self.chunk_mode = "chunked"
        self._receipt_epoch += 1
        self._receipts_unsaved = True

    @property
    def assembly_journal_path(self) -> Path:
        return self.chunk_parts_dir / "assembly.json"

    def _read_assembly_journal(self) -> Optional[Tuple[int, int]]:
        """조립 기록(다음 번호, 오디오 바이트 경계). 없거나 깨졌으면 None."""
        try:
            doc = json.loads(read_session_text(self.assembly_journal_path, encoding="utf-8"))
            seq_int, size = int(doc["seq"]), int(doc["bytes"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if seq_int < 0 or size < 0:
            return None
        return seq_int, size

    def _checkpoint_assembly(self, seq_int: int, size: int) -> None:
        """조립 진행을 metadata.json과 따로 원자적으로 확정한다.

        metadata 전체를 쓰지 않으므로 재시작 복원 도중(다른 필드 복원 전)에
        불려도 저장된 세션 정보를 덮어쓰지 않는다. 실패하면 OSError를 올리고
        메모리의 진행은 그대로 둔다.
        """
        path = self.assembly_journal_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("assembly.json.tmp")
        with open_session_write(tmp, "w", encoding="utf-8") as fh:
            json.dump({"seq": seq_int, "bytes": size}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
        self.assembled_seq, self.assembled_bytes = seq_int, size

    def _persist_receipts(self, *, force: bool = False) -> bool:
        """Persist bounded receipts, or flush the full snapshot when forced.

        Large sessions retain parts until a lifecycle/recovery snapshot. No
        count or time deadline may trigger a growing snapshot during ingestion.
        """
        try:
            try:
                self._save_metadata(_defer_receipts=not force)
            except TypeError:
                # 인자 없는 대역(_save_metadata 덮어쓰기 시험)과 호환.
                self._save_metadata()
        except Exception:
            log.warning("chunk receipts not saved for %s", self.session_id, exc_info=True)
            self._receipts_unsaved = True
            return False
        return True

    def _retry_pending_assembly(self) -> None:
        """받아 둔 다음 조각이 조립되지 않은 채 남아 있으면 다시 조립한다."""
        if self.chunk_mode != "chunked" \
                or not self._chunk_part_path(self.assembled_seq).is_file():
            return
        self._assemble_chunk_prefix()
        self._persist_receipts()

    def retry_pending_assembly(self) -> None:
        """잠금을 잡고 _retry_pending_assembly를 부른다(재전송 단축 경로용)."""
        with self._lock:
            self._retry_pending_assembly()
            if self.audio_gap_ack and self.transcribe_status == "idle" \
                    and not self.audio_gap_ack.get("frozen") and not self.last_transcript_receipt:
                self._refresh_gap_audio()

    def _unassembled_chunk_seqs(self) -> List[int]:
        """받았지만 오디오에 아직 붙지 않은 연속 앞부분 번호(최대 200개)."""
        try:
            seqs = {int(k) for k in self.chunk_index.keys()}
        except (TypeError, ValueError):
            return []
        out: List[int] = []
        n = self.assembled_seq
        if n in self._accepted_damaged_seqs():
            return []
        while n in seqs and len(out) < 200:
            out.append(n)
            n += 1
        return out

    def _recover_receipts_from_parts(self) -> None:
        if self.device_recovery:
            return
        try:
            parts = sorted(self.chunk_parts_dir.glob("*.part"))
        except OSError:
            return
        for part in parts:
            try:
                seq_int = int(part.stem)
            except ValueError:
                continue
            key = str(seq_int)
            if key in self.chunk_index:
                continue
            try:
                data = read_session_bytes(part)
            except OSError:
                continue
            if data:
                self._record_chunk_receipt(seq_int, len(data), hashlib.sha256(data).hexdigest())

    def _drop_assembled_parts(self, below: int, covered: Optional[Dict[str, Any]] = None) -> None:
        """Drop assembled parts only when their receipts are in the saved index."""
        if self.audio_damaged:
            return
        try:
            parts = list(self.chunk_parts_dir.glob("*.part"))
        except OSError:
            return
        for part in parts:
            try:
                seq_int = int(part.stem)
                if seq_int < below and str(seq_int) in (self.chunk_index if covered is None else covered):
                    require_session_folders(part)
                    part.unlink()
            except (ValueError, OSError):
                pass

    def _audio_file_size(self) -> int:
        """현재 오디오 파일 크기. 없거나 읽지 못하면 0."""
        try:
            return self.audio_path.stat().st_size
        except OSError:
            return 0

    def _heal_audio_prefix(self) -> bool:
        """짧아진 오디오를 남은 조각 파일로 되살린다(#96).

        살아남은 앞부분은 그대로 두고, 그 뒤의 모자란 꼬리만 되살린다.
        수신 기록(chunk_index)의 길이로 조립된 각 조각의 구간을 알아내어,
        살아남은 크기가 닿은 조각부터 끝까지의 조각 파일이 남아 있을 때만
        (부분적으로 남은 조각은 모자란 뒷부분만) 다시 붙인다. 온전한
        앞부분 조각의 파일은 지워졌어도 되살릴 수 있다. 재구성은 임시
        파일에 쓰고 검증한 뒤 원자적으로 교체하므로, 실패해도 살아남은
        앞부분은 그대로 남는다.
        """
        if self._audio_file_size() >= self.assembled_bytes:
            return True
        if self.chunk_mode != "chunked" or self.assembled_seq <= 0:
            return self._audio_file_size() >= self.assembled_bytes
        try:
            lengths: List[Optional[int]] = []
            for seq_int in range(self.assembled_seq):
                entry = self.chunk_index.get(str(seq_int))
                lengths.append(int(entry["len"]) if isinstance(entry, dict) else None)
        except (TypeError, ValueError):
            return False
        if any(n is None or n < 0 for n in lengths):
            return False
        if sum(n for n in lengths if n is not None) != self.assembled_bytes:
            return False
        size = self._audio_file_size()
        offset = 0
        first = 0
        while first < len(lengths) and offset + (lengths[first] or 0) <= size:
            offset += lengths[first] or 0
            first += 1
        try:
            prefix = read_session_bytes(self.audio_path) if size > 0 else b""
        except OSError:
            return False
        if len(prefix) != size:
            return False
        tail: List[bytes] = []
        for seq_int in range(first, self.assembled_seq):
            try:
                data = read_session_bytes(self._chunk_part_path(seq_int))
            except OSError:
                return False
            if len(data) != (lengths[seq_int] or -1) or not self._matches_receipt(seq_int, data):
                return False
            if seq_int == first:
                skip = size - offset
                if skip < 0 or skip > len(data):
                    return False
                data = data[skip:]
            tail.append(data)
        rebuilt = prefix + b"".join(tail)
        if len(rebuilt) != self.assembled_bytes:
            return False
        try:
            self.audio_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        tmp = self.audio_path.with_name(self.audio_path.name + ".heal.tmp")
        try:
            with open_session_write(tmp, "wb") as dst:
                dst.write(rebuilt)
                dst.flush()
                os.fsync(dst.fileno())
            if tmp.stat().st_size != self.assembled_bytes:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return False
            tmp.replace(self.audio_path)
        except OSError:
            log.warning("chunk audio heal failed for %s", self.session_id,
                        exc_info=True)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        if self._audio_file_size() != self.assembled_bytes:
            return False
        log.warning("chunk audio healed from retained parts for %s", self.session_id)
        return True

    def _ensure_audio_boundary(self) -> bool:
        """오디오가 조립 기록 경계를 만족하는지 확인한다(#96).

        남은 조각으로 되살릴 수 있으면 되살리고 True. 아니면 오디오 손상을
        기록하고(False) 이후 조각 수신을 거절·마침을 통과시키는 근거로 쓴다.
        조립·게이트·재시작 복원이 같은 경로를 공유한다.
        """
        if self.chunk_mode != "chunked":
            return True
        if self._heal_audio_prefix():
            if self.audio_damaged:
                self.audio_damaged = ""
                self.bytes_written = self._audio_file_size()
                try:
                    self._save_metadata()
                except Exception:
                    pass
            return True
        if self.audio_damaged:
            return False
        size = self._audio_file_size()
        self.audio_damaged = AUDIO_DAMAGED_ERROR
        self.bytes_written = size
        try:
            self._save_metadata()
        except Exception:
            pass
        log.warning("chunk audio damaged for %s: file is %d bytes, expected %d",
                    self.session_id, size, self.assembled_bytes)
        return False

    def _damaged_append_result(self) -> Dict[str, Any]:
        """손상 세션의 조각 수신 거절 응답(#96). 성공으로 알리지 않는다."""
        size = self._audio_file_size()
        self.bytes_written = size
        return {
            "bytes_written": size,
            "chunks_received": self.chunks_received,
            "dedup": False,
            "conflict": False,
            "rejected": True,
            "damaged": True,
            "error": self.audio_damaged or AUDIO_DAMAGED_ERROR,
            "expected_seq": self._expected_chunk_seq(),
            "missing": self._missing_chunk_seqs(),
        }

    def _assemble_chunk_prefix(self) -> None:
        if self.device_recovery:
            return
        if not self._ensure_audio_boundary():
            self.bytes_written = self._audio_file_size()
            return
        journal = self._read_assembly_journal()
        if journal is not None and not self._receipts_unsaved:
            self._drop_assembled_parts(journal[0])
        while True:
            part = self._chunk_part_path(self.assembled_seq)
            if not part.is_file() or str(self.assembled_seq) not in self.chunk_index:
                break
            # 조각을 지우기 전에 그 수신 기록(번호·해시·방식)부터 확정한다.
            # 확정 못 하면 조각을 그대로 두어 재시작 복원의 근거로 남긴다.
            if self._receipts_unsaved and not self._persist_receipts():
                break
            boundary = self.assembled_bytes
            size = self._audio_file_size()
            if size < boundary:
                # 확정된 오디오가 줄었다: 되살리거나 손상으로 기록한다.
                if not self._ensure_audio_boundary():
                    self.bytes_written = self._audio_file_size()
                    break
                size = self._audio_file_size()
                if size < boundary:
                    break
            try:
                data = read_session_bytes(part)
                if not self._matches_receipt(self.assembled_seq, data):
                    log.warning("chunk part %d differs from its receipt for %s",
                                self.assembled_seq, self.session_id)
                    break
                self._note_audio_segment(self.assembled_seq, boundary, data)
                with open_session_write(self.audio_path, "r+b" if os.path.lexists(self.audio_path) else "wb") as dst:
                    dst.truncate(boundary)
                    dst.seek(boundary)
                    dst.write(data)
                    dst.flush()
                    os.fsync(dst.fileno())
            except OSError:
                # 읽기·붙이기 실패도 확정 실패와 같이 멈춘다. 조각은 남아
                # 미조립으로 잡히므로 게이트가 마침·전사를 막는다.
                log.warning("chunk assembly append failed at seq %d", self.assembled_seq,
                               exc_info=True)
                try:
                    with open_session_write(self.audio_path, "r+b") as dst:
                        dst.truncate(boundary)
                except OSError:
                    pass
                break
            try:
                self._checkpoint_assembly(self.assembled_seq + 1, boundary + len(data))
            except OSError:
                log.warning("chunk assembly checkpoint failed at seq %d", self.assembled_seq,
                               exc_info=True)
                try:
                    with open_session_write(self.audio_path, "r+b") as dst:
                        dst.truncate(boundary)
                except OSError:
                    pass
                break
            if self._receipts_unsaved:
                # #88 미루기 동안에는 조각을 근거로 남긴다. 전체 저장이
                # 끝나면 _save_metadata가 확정 번호 미만을 지운다.
                pass
            else:
                try:
                    require_session_folders(part)
                    part.unlink()
                except OSError:
                    pass
        self.bytes_written = self.assembled_bytes

    def _note_audio_segment(self, seq_int: int, offset: int, data: bytes) -> None:
        """seq>0 조각이 새 EBML 머리말로 시작하면 구간 시작으로 기록한다.

        조각 시작 바이트만 본다(파일 전체를 훑으면 Opus 페이로드에서 오탐한다).
        같은 seq 재조립은 같은 값을 다시 쓰므로 멱등이다. 쓰기 전에 저장해
        두면 쓰다 죽어도 재조립이 같은 위치를 만든다.
        """
        if seq_int <= 0 or not data.startswith(EBML_MAGIC):
            return
        entry = {"seq": seq_int, "offset": offset}
        known = [e for e in self.audio_segments if e.get("seq") != seq_int]
        if entry in self.audio_segments or len(known) >= MAX_AUDIO_SEGMENTS:
            return
        self.audio_segments = sorted([*known, entry], key=lambda e: e["seq"])
        try:
            self._save_metadata()
        except Exception:
            log.warning("audio segment metadata save failed for %s", self.session_id,
                        exc_info=True)

    def _segment_offsets(self, limit: int) -> List[int]:
        return sorted({int(e["offset"]) for e in self.audio_segments
                       if 0 < int(e.get("offset", 0)) < limit})

    @property
    def joined_dir(self) -> Path:
        return self.session_dir / "derived"

    def _joined_copy(self, base: Path, offsets: List[int], name: str, build: bool = True) -> Path:
        """base를 offsets에서 이어 붙인 디코드 가능한 사본 경로. 만들지 못하면 base."""
        if not offsets or not base.is_file():
            return base
        dest = self.joined_dir / f"{name}{base.suffix or '.webm'}"
        sidecar = dest.with_name(dest.name + ".json")
        try:
            st = base.stat()
        except OSError:
            return base
        key = {"size": st.st_size, "offsets": offsets}

        def cached() -> bool:
            try:
                return dest.is_file() and json.loads(read_session_text(sidecar, encoding="utf-8")) == key
            except (OSError, ValueError):
                return False

        # Peeking never waits on a running build (no _join_lock).
        if cached():
            return dest
        if not build:
            return base
        with self._join_lock:
            if cached():
                return dest
            self.joined_dir.mkdir(parents=True, exist_ok=True)
            if not join_audio_segments(base, offsets, dest):
                return base
            try:
                write_session_text(sidecar, json.dumps(key), encoding="utf-8")
            except OSError:
                pass
            return dest

    def decodable_audio_path(self, build: bool = True) -> Path:
        """ffmpeg·전사가 읽을 오디오. 구간이 둘 이상이면 이어 붙인 사본, 아니면 원본/누락 제외 사본.

        녹음 중에는 파일이 계속 자라므로 만들지 않고 원본을 돌려준다.
        build=False(표시·메타데이터·명령 문구용)는 ffmpeg를 돌리지 않고, 이미 유효한
        사본이 있을 때만 그 경로를 돌려준다. 세션 락을 잡은 채 build=True를 부르지 않는다.
        """
        if self.audio_gap_ack:
            offsets = [int(o) for o in self.audio_gap_ack.get("segment_offsets") or []
                       if isinstance(o, int) and o > 0]
            base, name = self.gap_audio_path, "audio.gaps.joined"
        else:
            base, name = self.audio_path, "audio.joined"
            offsets = self._segment_offsets(self.assembled_bytes or (1 << 62))
        if self.status in ("recording", "preparing") or not offsets:
            return base
        return self._joined_copy(base, offsets, name, build)

    @property
    def playback_dir(self) -> Path:
        # Separate from "derived" (joined copies): a single-segment session has no derived dir.
        return self.session_dir / "playback"

    def _playback_key(self, source: Path) -> Dict[str, Any]:
        st = Path(source).stat()
        return {"fmt": PLAYBACK_FORMAT, "src": Path(source).name, "size": st.st_size,
                "mtime_ns": st.st_mtime_ns, "offsets": self._segment_offsets(st.st_size)}

    def playback_wanted(self, source: Path) -> bool:
        """Whether `source` should get a light AAC rendition (one stat, no other I/O)."""
        try:
            size = Path(source).stat().st_size
        except OSError:
            return False
        suffix = Path(source).suffix.lower()
        if suffix in (".m4a", ".aac", ".mp4"):
            return size > PLAYBACK_SMALL_AAC_BYTES
        if suffix == ".mp3":
            return size > PLAYBACK_SMALL_MP3_BYTES
        return True

    def playback_copy(self, source: Path) -> Optional[Path]:
        """Valid light AAC-LC .m4a rendition of `source`, or None.

        Never runs ffmpeg: it only checks the cached copy against its sidecar
        key (format, source name, size, mtime, segment offsets). Safe on any path.
        """
        dest = self.playback_dir / "audio.playback.m4a"
        sidecar = dest.with_name(dest.name + ".json")
        try:
            key = self._playback_key(source)
            if dest.is_file() and dest.stat().st_size > 0 \
                    and json.loads(read_session_text(sidecar, encoding="utf-8")) == key:
                return dest
        except (OSError, ValueError):
            pass
        return None

    def playback_ready(self) -> bool:
        """True when there is nothing to wait for: the copy exists or none is wanted.

        Cheap cache check only; never builds. Used by display paths.
        """
        if self.status in ("recording", "preparing"):
            return False
        try:
            source = self.effective_audio_path(build=False)
            return (not self.playback_wanted(source)) or self.playback_copy(source) is not None
        except Exception:
            return False

    def _build_playback_copy(self, source: Path) -> Optional[Path]:
        """Encode mono AAC-LC 64 kbps with faststart; the original is untouched.

        Builds are serialized process-wide and run at low priority. Returns None
        (and logs a warning) on failure so callers fall back to the original.
        """
        with _PLAYBACK_BUILD_LOCK:
            existing = self.playback_copy(source)
            if existing is not None:
                return existing
            dest = self.playback_dir / "audio.playback.m4a"
            tmp = dest.with_name(dest.name + ".tmp")
            sidecar = dest.with_name(dest.name + ".json")
            try:
                self.check_own_audio(source)
                key = self._playback_key(source)
                self.playback_dir.mkdir(parents=True, exist_ok=True)
                try:
                    sidecar.unlink()
                except OSError:
                    pass
                with session_output(tmp) as produced:
                    cmd = ["ffmpeg", "-y", "-v", "error", "-nostats", "-i", str(source),
                           "-vn", "-ac", "1", "-c:a", "aac", "-b:a", "64k",
                           "-movflags", "+faststart", "-f", "mp4", str(produced)]
                    nice = shutil.which("nice")
                    if nice:
                        cmd = [nice, "-n", "10", *cmd]
                    proc = media_process.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                          text=True, timeout=3600)
                if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size <= 0:
                    raise RuntimeError((proc.stderr or "ffmpeg failed")[-300:])
                os.replace(tmp, dest)
                write_session_text(sidecar, json.dumps(key), encoding="utf-8")
                return dest
            except Exception as exc:  # fall back to the original
                log.warning("playback copy failed for %s: %s", self.session_id, exc)
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return None

    def schedule_playback_copy(self, source: Optional[Path] = None) -> bool:
        """Build the playback copy once in a daemon thread. Never blocks the caller.

        Skipped while recording/preparing and when no copy is wanted. Callers must
        not hold the session lock: the thread may build the joined copy and encodes.
        """
        if self.status in ("recording", "preparing"):
            return False
        if source is not None and not self.playback_wanted(Path(source)):
            return False
        if not self._playback_lock.acquire(blocking=False):
            return False
        src = Path(source) if source is not None else None

        def run() -> None:
            try:
                path = src if src is not None else self.effective_audio_path(build=False)
                if src is None and (self.audio_segments or self.audio_gap_ack) \
                        and path in (self.audio_path, self.gap_audio_path):
                    return  # joined copy not built yet; the first audio request supplies it
                if path.is_file() and self.playback_wanted(path):
                    self._build_playback_copy(path)
            except Exception:
                log.warning("playback copy thread failed for %s", self.session_id, exc_info=True)
            finally:
                self._playback_lock.release()

        threading.Thread(target=run, name=f"playback-{self.session_id}", daemon=True).start()
        return True

    def _expected_chunk_seq(self) -> int:
        # #88: 캐시된 최댓값으로 O(1). 비어 있으면 0이다.
        if not self.chunk_index:
            return 0
        if self._max_chunk_seq >= 0:
            return self._max_chunk_seq + 1
        try:
            top = max(int(k) for k in self.chunk_index.keys())
        except (TypeError, ValueError):
            return 0
        self._max_chunk_seq = top
        return top + 1

    def _missing_chunk_seqs(self) -> List[int]:
        # 빠진 번호를 앞에서부터 limit개만 센다. 예전처럼 range(top+1) 전체를
        # 만들면 거대 번호 하나에 수천만 순회가 락 안에서 돈다(2026-10-11).
        # 정렬된 수신 목록의 틈만 훑으므로 받은 조각 수에만 비례한다.
        # #88: 틈 없이 0부터 차곡차곡 온 동안에는 개수·최댓값만으로 O(1)에
        # 빈 목록을 돌려준다. 매 청크 정렬(O(n log n))이 청크당 비용을 키웠다.
        declared = self.expected_chunks
        if self.pending_expected_chunks is not None:
            declared = max(declared or 0, self.pending_expected_chunks)
        if declared is None:
            n = len(self.chunk_index)
            if n == 0:
                return []
            if self._max_chunk_seq >= 0 and n == self._max_chunk_seq + 1:
                return []
        try:
            seqs = {int(k) for k in self.chunk_index.keys()}
        except (TypeError, ValueError):
            return []
        if not seqs and declared is None:
            return []
        if declared is not None:
            try:
                total = max(int(declared), (max(seqs) + 1) if seqs else 0)
            except (TypeError, ValueError):
                total = (max(seqs) + 1) if seqs else 0
            if total <= 0:
                return []
            # (3차) 최종 수가 확정됐으면 그 범위 전체와 대조한다. 서버가 모르는
            # 마지막 번호도 빠짐으로 잡힌다. 클라이언트 수가 수신보다 작으면
            # 수신 최댓값을 기준으로 삼는다(막히지 않게).
            limit = 200
            ordered = sorted(seqs)
            missing: List[int] = []
            expect = 0
            for s in ordered:
                if s < 0:
                    continue
                upper = min(s, total)
                while expect < upper and len(missing) < limit:
                    missing.append(expect)
                    expect += 1
                if len(missing) >= limit or expect >= total:
                    break
                if expect < s + 1:
                    expect = s + 1
                if expect >= total:
                    break
            while expect < total and len(missing) < limit:
                missing.append(expect)
                expect += 1
            return missing
        limit = 50
        missing = []
        expect = 0
        for s in sorted(seqs):
            if s < 0:
                continue
            while expect < s and len(missing) < limit:
                missing.append(expect)
                expect += 1
            if len(missing) >= limit:
                break
            if expect < s + 1:
                expect = s + 1
        return missing

    def set_expected_chunks(self, total: int, produced: Optional[int] = None,
                            source: str = "client", *,
                            accept_gaps: bool = False,
                            unrecoverable: Optional[List[int]] = None, finish_at: Any = None,
                            finish_unverified: bool = False) -> bool:
        """마침 때 최종 청크 수 확정 (5차-R1/R3, 6차-1).

        client(사용자 마침)가 auto(자동 종료) 값을 덮어쓰는 것은 주장 범위
        [0, total)이 실제로 다 수신됐을 때만 허용한다. 빠진 번호를 제외
        범위로 숨겨 확정하는 세탁을 막는다. 오디오가 손상됐으면(#96) 빠진
        번호를 다시 보내도 붙지 않으므로 완성 검사 없이 확정하고 있는
        음성 그대로 마치게 한다. produced(생성 총수)가 total보다
        크면 차이는 정책 제외(자동 종료 뒤 늦은 조각)로 기록한다.
        Returns True on success; failures keep the confirmed count unchanged.
        Valid client declarations remain pending across failed confirmations.
        """
        meeting = self.finish_meeting()
        with self._lock, meeting._lock:
            if self.finish_stop_block(finish_at) is not None:
                return False
            try:
                n = int(total)
            except (TypeError, ValueError):
                return False
            if n < 0 or n > CHUNK_SEQ_HARD_MAX:
                return False
            if produced is not None:
                try:
                    p = int(produced)
                except (TypeError, ValueError):
                    return False
                if p < n:
                    return False
            if meeting.recording_finish_requested and finish_unverified and not self.client_finalized:
                if len(self.chunk_index) != n or self.assembled_seq != n:
                    return False
                self.pending_expected_chunks = None
                self.expected_chunks = None
            if source == "client" and (self.status == "recording"
                                       or self.expected_source == "auto"):
                pending = max(self.pending_expected_chunks or 0, n)
                if self.pending_expected_chunks != pending:
                    self.pending_expected_chunks = pending
                    # Heal before a lifecycle save can discard retained parts.
                    self._ensure_audio_boundary()
                    try:
                        self._save_metadata()
                    except Exception:
                        pass
            if self.expected_chunks is not None \
                    and not (source == "client"
                             and self.expected_source == "auto"):
                # A refused stop leaves the session recording, and the client
                # may since have produced more chunks. Accept a larger client
                # total on retry so the new tail cannot hide behind the old
                # count; a smaller total keeps the stored count (no laundering).
                try:
                    n_old = int(self.expected_chunks)
                except (TypeError, ValueError):
                    return False
                if not (source == "client"
                        and self.expected_source == "client"
                        and self.status == "recording"
                        and n > n_old):
                    return n == n_old
                # Keep the confirmed count on failure; the pending declaration
                # still gates reduced-count and omitted-count retries. Damaged
                # audio cannot accept more chunks, so it may finish as before.
                try:
                    have = {int(k) for k in self.chunk_index.keys()}
                except (TypeError, ValueError):
                    have = set()
                damaged = bool(self.audio_damaged) \
                    or not self._ensure_audio_boundary()
                allowed = set(clean_seq_list(unrecoverable, CHUNK_SEQ_HARD_MAX))
                if accept_gaps:
                    allowed.update(self.audio_gap_ack.get("missing", []))
                if not damaged and not set(range(n)).issubset(have | allowed):
                    return False
                # fall through to record the larger total below
            try:
                seqs = {int(k) for k in self.chunk_index.keys()}
            except (TypeError, ValueError):
                seqs = set()
            if source == "client" and self.expected_source == "auto":
                # 오디오가 손상됐으면(#96) 못 받은 번호를 다시 보내도 붙지
                # 않으므로, 있는 음성 그대로 마치게 확정한다. 멀쩡한 세션의
                # 완성 검사는 그대로 둔다.
                damaged = bool(self.audio_damaged) \
                    or not self._ensure_audio_boundary()
                if not damaged:
                    allowed = set(clean_seq_list(unrecoverable, CHUNK_SEQ_HARD_MAX))
                    if accept_gaps:
                        allowed.update(self.audio_gap_ack.get("missing", []))
                    seqs |= allowed
                    if n > len(seqs):
                        return False
                    claimed = set(range(n))
                    if not claimed.issubset(seqs):
                        return False
            self.expected_chunks = n
            self.expected_source = "client" if source == "client" else "auto"
            if self.pending_expected_chunks is not None \
                    and n >= self.pending_expected_chunks:
                self.pending_expected_chunks = None
            if produced is not None and int(produced) > n:
                self.audio_excluded = list(range(n, min(int(produced), n + 500)))
            # A failed write leaves the confirmation in memory only; stop()
            # retries it (and reports a failure it cannot fix) instead of the
            # stored session silently keeping the old value.
            self._metadata_unsaved = True
            try:
                self._save_metadata()
                self._metadata_unsaved = False
            except Exception:
                pass
            return True

    def device_receipts(self) -> Dict[str, Any]:
        with self._lock:
            receipts = dict(self.chunk_index)
            complete = (self.status == "completed" and self.client_finalized
                        and not self.audio_damaged and not self.audio_gap_ack
                        and self.assembled_seq == len(receipts))
            if complete:
                try:
                    with open_session_file(self.audio_path) as audio:
                        for seq in range(len(receipts)):
                            receipt = receipts.get(str(seq))
                            if not receipt or hashlib.sha256(audio.read(receipt["len"])).hexdigest() != receipt["sha"]:
                                complete = False
                                break
                        complete = complete and audio.tell() == self.assembled_bytes and not audio.read(1)
                except OSError:
                    complete = False
            segmented = bool(self._segment_offsets(self.assembled_bytes))
        if complete and segmented:
            complete = self.decodable_audio_path() != self.audio_path
        return {"receipts": receipts, "complete": complete, "status": self.status}

    def chunk_gate(self) -> Dict[str, Any]:
        """조각 연속성 게이트 (P0-1·P0-2): stop·전사·작성 전에 호출한다.

        chunked 방식인데 빠진 번호가 있으면 ok=False. single·none 방식은
        조각 규약 대상이 아니라 ok=True다.

        오디오가 손상됐으면(#96) 더 기다려도 붙지 않으므로 ok=True에
        damaged를 함께 돌려준다. 마침·전사는 있는 음성 그대로 진행하고,
        새 조각 수신은 거절된다.
        """
        with self._lock:
            return self._chunk_gate_locked()

    def gap_stop_gate(self, unrecoverable: Optional[List[int]] = None,
                      confirmed_damaged: Optional[List[int]] = None) -> Dict[str, Any]:
        with self._lock:
            return self._gap_stop_gate_locked(unrecoverable, confirmed_damaged)

    def _gap_stop_gate_locked(self, unrecoverable: Optional[List[int]],
                              confirmed_damaged: Optional[List[int]] = None) -> Dict[str, Any]:
        gate = self._chunk_gate_locked()
        if gate.get("damaged"):
            return gate
        allowed = set(clean_seq_list(unrecoverable, CHUNK_SEQ_HARD_MAX))
        allowed.update(self.audio_gap_ack.get("missing", []))
        # The ordinary recovery response is capped. Acceptance checks the full
        # declaration, including pending tails, so a later gap cannot disappear.
        received = {int(k) for k in self.chunk_index}
        total = max(self.expected_chunks or 0, self.pending_expected_chunks or 0,
                    max(received, default=-1) + 1)
        missing = set(range(total)) - received
        gate["missing_ranges"] = chunk_seq_ranges(sorted(missing - allowed))
        damaged = set() if gate["ok"] else self._damaged_part_seqs()
        accepted_damaged = (damaged & set(confirmed_damaged or [])) | self._accepted_damaged_seqs()
        damaged -= accepted_damaged
        gate["damaged_ranges"] = chunk_seq_ranges(sorted(damaged))
        gate["gap_times"] = missing_time_ranges(sorted((missing - allowed) | damaged))
        gate["accepted_damaged"] = sorted(accepted_damaged)
        if not allowed and not accepted_damaged:
            return gate
        gate["missing"] = sorted(missing - allowed)
        gate["accepted_missing"] = sorted(missing & allowed)
        unassembled = set() if self.assembled_seq in accepted_damaged else set(gate.get("unassembled") or [])
        # Receipts after a hole have not reached the contiguous assembly
        # frontier. They must still have their original, verified bytes.
        for seq in sorted(received - accepted_damaged):
            if seq < self.assembled_seq:
                continue
            entry = self.chunk_index[str(seq)]
            try:
                data = read_session_bytes(self._chunk_part_path(seq))
                valid = len(data) == entry["len"] and hashlib.sha256(data).hexdigest() == entry["sha"]
            except (OSError, KeyError, TypeError):
                valid = False
            if not valid:
                unassembled.add(seq)
        gate["unassembled"] = sorted(unassembled)
        gate["ok"] = not gate["missing"] and not gate["unassembled"]
        return gate

    def _stopper_audio_unused_locked(self, stopper: Optional[Dict[str, Any]]) -> bool:
        """멈춘 기기 자신의 근거로 그 기기의 조각이 하나도 받아들여지지
        않았으면 True(#475). 근거(total·거절 영수증)가 없으면 기기를 특정할
        수 없으므로 세션 전체의 충돌만으로는 판단하지 않는다. 보관 영수증과
        어긋남이 확인된 거절만 셈한다: sha/len이 함께 오면 다름을 확인하고,
        번호만 오면 보관 영수증 존재로 확인한다. 하나라도 보관본과 같으면
        그 기기의 음성이 쓰인 것이므로 False."""
        try:
            if not isinstance(stopper, dict):
                return False
            total = stopper.get("total")
            if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
                return False
            claimed = stopper.get("conflicted") or {}
            if not isinstance(claimed, dict):
                return False
            for seq in range(total):
                entry = claimed.get(seq)
                if not isinstance(entry, dict):
                    return False
                stored = self.chunk_index.get(str(seq))
                if not isinstance(stored, dict):
                    return False
                sha = entry.get("sha")
                length = entry.get("len")
                if sha is None and length is None:
                    continue
                if sha is not None and sha != stored.get("sha"):
                    continue
                if sha is None and length is not None \
                        and length != stored.get("len"):
                    continue
                return False
            return True
        except (TypeError, ValueError):
            return False

    @property
    def gap_audio_path(self) -> Path:
        return self.session_dir / f"audio.gaps{self.audio_path.suffix or '.webm'}"

    def _refresh_gap_audio(self) -> None:
        """Publish ordered surviving bytes; retain the original assembly journal.

        The contiguous original remains crash-recoverable through PR250/371.
        This derived copy includes verified receipts beyond accepted holes and
        can be replaced when a late chunk fills one before transcription starts.
        """
        tmp = self.gap_audio_path.with_suffix(self.gap_audio_path.suffix + ".tmp")
        digest = hashlib.sha256()
        accepted_damaged = self._accepted_damaged_seqs()
        seg_offsets = self._segment_offsets(self.assembled_bytes)
        written = self.assembled_bytes
        try:
            with open_session_write(tmp, "wb") as dst:
                with (open_session_file(self.audio_path) if self.assembled_bytes
                      else open(os.devnull, "rb")) as src:
                    remaining = self.assembled_bytes
                    while remaining:
                        piece = src.read(min(1024 * 1024, remaining))
                        if not piece:
                            raise OSError("assembled audio prefix is incomplete")
                        dst.write(piece)
                        digest.update(piece)
                        remaining -= len(piece)
                for seq in sorted(int(k) for k in self.chunk_index):
                    if seq < self.assembled_seq or seq in accepted_damaged:
                        continue
                    data = read_session_bytes(self._chunk_part_path(seq))
                    entry = self.chunk_index[str(seq)]
                    if len(data) != entry["len"] or hashlib.sha256(data).hexdigest() != entry["sha"]:
                        raise OSError("received chunk bytes do not match the receipt")
                    if written == 0 and self.audio_path.suffix == ".webm" \
                            and not data.startswith(EBML_MAGIC):
                        header = _front_header()
                        dst.write(header)
                        digest.update(header)
                        written += len(header)
                    if seq > 0 and data.startswith(EBML_MAGIC):
                        seg_offsets.append(written)
                    dst.write(data)
                    digest.update(data)
                    written += len(data)
                dst.flush()
                os.fsync(dst.fileno())
            if not gap_audio_usable(tmp):
                raise GapAudioUnusable("남은 녹음에서 소리를 읽을 수 없어 회의록을 만들지 않았습니다.")
            tmp.replace(self.gap_audio_path)
        finally:
            tmp.unlink(missing_ok=True)
        self.audio_gap_ack["segment_offsets"] = seg_offsets[:MAX_AUDIO_SEGMENTS]
        self.audio_gap_ack["audio_sha256"] = digest.hexdigest()
        self.audio_gap_ack["media_sha256"] = digest.hexdigest()
        self.audio_gap_ack["receipt_count"] = self._playable_receipt_count()
        # A changed source invalidates audio checks made before a late fill.
        self.audio_check = {}
        self._mark_filled_audio_gaps_locked()
        self._save_metadata()

    def _mark_filled_audio_gaps_locked(self) -> None:
        remaining = sorted(self.gap_fill_seqs())
        if not remaining:
            for issue in list(self.recording_issues):
                if issue.get("kind") == "audio_gap":
                    self._add_recording_issue_locked(
                        "audio_gap", label="녹음 복구됨",
                        detail="늦게 도착한 음성으로 빠진 구간을 모두 채웠습니다.",
                        ranges=issue["ranges"], fallback="늦게 도착한 조각을 전사 전에 모두 복구",
                        outcome="fixed")
            return
        if any(i.get("kind") == "audio_gap" and i.get("outcome") == "partial" for i in self.recording_issues):
            self._replace_gap_issue_locked(remaining, self._gap_cause_locked(remaining, {}))

    def _gap_cause_locked(self, lost: List[int], evidence: Dict[str, Any]) -> str:
        damaged = self._accepted_damaged_seqs()
        missing = [seq for seq in lost if seq not in damaged]
        causes = []
        if missing:
            causes.append(self.audio_gap_ack.get("cause") or audio_gap_cause(
                missing, evidence, self.mic_events, self.chunk_rejected)[2])
        if damaged.intersection(lost):
            causes.append(DAMAGED_PART_CAUSE)
        return " ".join(causes)

    def accept_audio_gaps(self, missing: List[int],
                          evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            return self._accept_audio_gaps_locked(missing, evidence)

    def _accept_audio_gaps_locked(self, missing: List[int],
                          evidence: Optional[Dict[str, Any]] = None,
                          damaged: Optional[List[int]] = None) -> Dict[str, Any]:
        received = {int(k) for k in self.chunk_index}
        missing = sorted(set(clean_seq_list(missing, CHUNK_SEQ_HARD_MAX)) - received)
        if not missing and not damaged:
            return {}
        previous_ack = dict(self.audio_gap_ack)
        acked = set(previous_ack.get("missing", []))
        acked_damaged = set(previous_ack.get("damaged", []))
        combined = sorted(acked | set(missing))
        combined_damaged = sorted(acked_damaged | set(damaged or []))
        unchanged = combined == sorted(acked) and combined_damaged == sorted(acked_damaged)
        lost_missing = sorted(set(combined) - received)
        reason, _, missing_cause = audio_gap_cause(
            lost_missing, evidence or {}, self.mic_events, self.chunk_rejected)
        if not unchanged:
            self.audio_gap_ack = {"missing": combined, "at": datetime.datetime.now().isoformat()}
            if lost_missing:
                self.audio_gap_ack["cause"] = missing_cause
            if combined_damaged:
                self.audio_gap_ack["damaged"] = combined_damaged
        lost = sorted(self.gap_fill_seqs())
        detail = self._gap_cause_locked(lost, evidence or {})
        span, ranges = self._gap_span_locked(lost)
        if span.over_limit:
            self._record_gap_recovery_locked(span, ranges, reason if lost_missing else "server")
        existing = next((i for i in self.recording_issues
                         if i.get("kind") == "audio_gap" and i.get("ranges") == ranges[:20]), None)
        if unchanged and existing is not None:
            return existing
        if self.audio_gap_ack.get("receipt_count") != self._playable_receipt_count():
            try:
                self._refresh_gap_audio()
            except GapAudioUnusable:
                self.audio_gap_ack = previous_ack
                self._replace_gap_issue_locked(lost, detail, unusable=True)
                raise
            except OSError:
                self.audio_gap_ack = previous_ack
                raise
        return self._replace_gap_issue_locked(lost, detail)

    def _gap_span_locked(self, lost: List[int]) -> Tuple[GapSpan, List[List[str]]]:
        received = {int(k) for k in self.chunk_index}
        total = max(self.expected_chunks or 0, self.pending_expected_chunks or 0,
                    max(received, default=-1) + 1, max(lost, default=-1) + 1)
        return audio_gap_span(lost, total), missing_time_ranges(lost)

    def _replace_gap_issue_locked(self, lost: List[int], cause: str, *,
                                  unusable: bool = False) -> Dict[str, Any]:
        span, ranges = self._gap_span_locked(lost)
        if unusable:
            label, outcome = "녹음 빠짐 · 작성 멈춤", "unresolved"
            cause = "남은 녹음에서 소리를 읽을 수 없어 회의록 작성을 멈췄습니다."
            fallback = "보관 조각 재전송 후 남은 음성 읽기 확인"
        else:
            label, outcome = span.label, "partial"
            fallback = "기기 보관 조각 재전송 후 복구할 수 없는 구간만 제외하고 계속"
        if span.over_limit:
            fallback = "운영자가 복구할 수 있게 기록"
        detail = " ".join(part for part in (span.text + ".", span.limit_notice, cause) if part)
        self.recording_issues = [i for i in self.recording_issues
                                 if i.get("kind") != "audio_gap" or i.get("outcome") == "fixed"
                                 or i.get("ranges") == ranges[:20]]
        return self._add_recording_issue_locked(
            "audio_gap", label=label, detail=detail, ranges=ranges,
            fallback=fallback, outcome=outcome)

    def _record_gap_recovery_locked(self, span: GapSpan, ranges: List[List[str]], cause: str) -> None:
        record = {"kind": "audio_gap_over_limit", "session_id": self.session_id,
                  "missing_seconds": span.seconds, "summary": span.text, "ranges": ranges,
                  "cause": cause, "at": datetime.datetime.now().isoformat()}
        path = self.session_dir.parent / OPS_RECOVERY_LEDGER
        with _ops_recovery_lock:
            try:
                with open(path, "a+", encoding="utf-8", errors="replace") as ledger:
                    ledger.seek(0)
                    line = "\n"
                    for line in ledger:
                        try:
                            seen = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(seen, dict) and all(
                                seen.get(k) == record[k] for k in ("kind", "session_id", "ranges")):
                            return
                    torn = "" if line.endswith("\n") else "\n"
                    ledger.write(torn + json.dumps(record, ensure_ascii=False) + "\n")
                    ledger.flush()
                    os.fsync(ledger.fileno())
            except OSError:
                log.error("ops recovery record not written: %s", json.dumps(record, ensure_ascii=False),
                          exc_info=True)
                return
        log.warning("ops recovery: audio gap over limit session=%s seconds=%d cause=%s",
                    self.session_id, span.seconds, cause)

    def gap_fill_seqs(self) -> set:
        return (set(self.audio_gap_ack.get("missing", [])) - {int(k) for k in self.chunk_index}) \
            | self._accepted_damaged_seqs()

    def can_fill_audio_gap(self, seq: Optional[int]) -> bool:
        with self._lock:
            return self._can_fill_audio_gap_locked(seq)

    def _can_fill_audio_gap_locked(self, seq: Optional[int]) -> bool:
        return bool(self.audio_gap_ack) \
            and (seq in self.audio_gap_ack.get("missing", []) or self._part_needs_resend(seq)) \
            and self.transcribe_status == "idle" \
            and not self.last_transcript_receipt and not self.trim_info \
            and not self.audio_gap_ack.get("frozen")

    def _chunk_gate_locked(self) -> Dict[str, Any]:
        """Check chunk readiness while the caller holds the session lock."""
        retry_failed = False
        gated = self.chunk_mode == "chunked" \
            or (self.chunk_mode != "single"
                and (self.expected_chunks is not None
                     or self.pending_expected_chunks is not None))
        if self.chunk_mode == "chunked":
            try:
                self._ensure_audio_boundary()
                self._retry_pending_assembly()
            except Exception:
                # Assembly retry failures must keep the gate closed.
                log.warning("chunk gate assembly retry failed for %s", self.session_id,
                               exc_info=True)
                retry_failed = True
        if self.audio_damaged:
            return {
                "ok": True,
                "missing": [],
                "unassembled": [],
                "mode": self.chunk_mode,
                "assembled_seq": self.assembled_seq,
                "chunks_received": self.chunks_received,
                "damaged": True,
                "damage_error": self.audio_damaged,
            }
        missing = self._missing_chunk_seqs() if gated else []
        unassembled = (self._unassembled_chunk_seqs()
                       if gated else [])
        if retry_failed and not unassembled:
            unassembled = [self.assembled_seq]
        return {
            "ok": not missing and not unassembled,
            "missing": missing,
            "unassembled": unassembled,
            "mode": self.chunk_mode,
            "assembled_seq": self.assembled_seq,
            "chunks_received": self.chunks_received,
        }

    def note_input_warning(self, field: str, reason: str) -> None:
        """선택 입력 미저장 경고 기록 (표 2b). 같은 필드는 최신 사유로 교체."""
        with self._lock:
            self.input_warnings = [
                w for w in self.input_warnings
                if not isinstance(w, dict) or w.get("field") != field
            ]
            self.input_warnings.append({
                "field": field,
                "reason": str(reason)[:300],
                "at": datetime.datetime.now().isoformat(),
            })
            try:
                self._save_metadata()
            except Exception:
                pass

    def clear_input_warnings(self, fields: List[str]) -> None:
        """유효 재저장된 필드의 경고를 지운다."""
        with self._lock:
            keep = [w for w in self.input_warnings
                    if not isinstance(w, dict) or w.get("field") not in set(fields)]
            if len(keep) != len(self.input_warnings):
                self.input_warnings = keep
                try:
                    self._save_metadata()
                except Exception:
                    pass

    def pending_input_warnings(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(w) for w in self.input_warnings if isinstance(w, dict)]

    def audio_sha256(self) -> str:
        """현재 수신본 전체 해시 (표 2·2c 파일 재선택 중복 대조용)."""
        try:
            h = hashlib.sha256()
            with open_session_file(self.audio_path) as f:
                for piece in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(piece)
            return h.hexdigest()
        except OSError:
            return ""

    def _gap_audio_verified_locked(self) -> bool:
        try:
            digest = hashlib.sha256()
            with open(self.gap_audio_path, "rb") as src:
                for piece in iter(lambda: src.read(1024 * 1024), b""):
                    digest.update(piece)
            valid = self.audio_gap_ack.get("receipt_count") == self._playable_receipt_count() \
                and self.audio_gap_ack.get("audio_sha256") == digest.hexdigest()
            if valid and self.audio_gap_ack.get("media_sha256") != digest.hexdigest():
                valid = gap_audio_usable(self.gap_audio_path)
            return valid
        except OSError:
            return False

    def verify_effective_audio(self) -> Dict[str, Any]:
        """전사 입력 오디오 검증 (4차-D8·표 2a).

        승인된 잘라내기 사본이 있으면 존재·해시를 확인한다. 사본이
        사라졌거나 바뀌었으면 원본으로 조용히 전환하지 않고 실패로 돌려
        작업을 차단한다 (원본 보존·명시 선택이 복구 경로다).
        """
        with self._lock:
            trim = dict(self.trim_info) if isinstance(self.trim_info, dict) else {}
            trimmed_rel = trim.get("trimmed_file")
            if not trimmed_rel:
                if self.audio_gap_ack:
                    if not self._gap_audio_verified_locked():
                        return {"ok": False, "mode": "gap-unverified",
                                "error": "빠진 구간을 제외한 음성 사본을 확인하지 못했습니다."}
                    return {"ok": True, "mode": "gaps"}
                return {"ok": True, "mode": "original"}
            try:
                trimmed = Path(str(trimmed_rel))
            except (TypeError, ValueError):
                return {"ok": False, "mode": "trim-missing",
                        "error": "잘라낸 사본 경로가 올바르지 않습니다."}
            if not trimmed.is_file():
                return {"ok": False, "mode": "trim-missing",
                        "error": "승인한 잘라내기 사본이 없습니다. 원본은 보존돼 있습니다."}
            want = str(trim.get("trimmed_sha256") or "")
            if want:
                try:
                    got = hashlib.sha256(read_session_bytes(trimmed)).hexdigest()
                except OSError:
                    got = ""
                if not got or got != want:
                    return {"ok": False, "mode": "trim-changed",
                            "error": "잘라낸 사본이 바뀌었습니다. 원본은 보존돼 있습니다."}
            return {"ok": True, "mode": "trimmed"}

    def add_note(self, seconds: float, text: str) -> Dict[str, Any]:
        with self._lock:
            self._ensure_writable()
            formatted_time = format_seconds_to_time(seconds)
            note_entry = {
                "seconds": seconds,
                "time_formatted": formatted_time,
                "note": text.strip(),
                "created_at": datetime.datetime.now().isoformat(),
            }
            self.notes.append(note_entry)

            # notes.txt 에 전사 모듈 메모 파서와 100% 호환되는 형식으로 기록
            line = f"[{formatted_time}] {text.strip()}\n"
            with open_session_write(self.notes_path, "a", encoding="utf-8") as f:
                f.write(line)

            self._save_metadata()
            return note_entry

    def stop(self, duration_seconds: Optional[float] = None,
             reason: str = "manual",
             gap_ack: Optional[List[int]] = None, *,
             check_chunks: bool = False,
             gap_evidence: Optional[Dict[str, Any]] = None,
             stopper_chunks: Optional[Dict[str, Any]] = None,
             confirmed_damaged: Optional[List[int]] = None,
             finish_at: Any = None, finish_unverified: bool = False) -> Dict[str, Any]:
        """Stop and return readiness; checked stops leave blocked sessions open.

        Final validation shares the receipt/count lock with completion. Internal
        automatic stops retain their policy by leaving check_chunks disabled.
        """
        meeting = self.finish_meeting()
        with self._lock, meeting._lock:
            blocked = self.finish_stop_block(finish_at)
            if blocked is not None:
                return blocked
            if meeting.recording_finish_requested and self.recording_finish_request_active() \
                    and not self.recording_upload_complete() \
                    and (not check_chunks or (self.bytes_written <= 0 and not finish_unverified)):
                return {"ok": False, "block": "finish-pending",
                        "error": "종료 전에 녹음한 음성이 아직 확인되지 않았습니다."}
            completed = self.status == "completed"
            if completed and not check_chunks:
                if self._metadata_unsaved:
                    self._save_metadata()
                    self._metadata_unsaved = False
                return {"ok": True}
            if not completed and duration_seconds is not None and not is_finite_number(
                    duration_seconds):
                raise ValueError(
                    "duration_seconds must be a finite number, "
                    f"got {duration_seconds!r}")
            gate = self._gap_stop_gate_locked(gap_ack, confirmed_damaged) if check_chunks else {"ok": True}
            if not gate.get("ok"):
                return gate
            completed_gap_stop = bool(self.audio_gap_ack) and completed and self.client_finalized
            if reason != "auto" and self.pending_expected_chunks is not None \
                    and (self.audio_damaged or not self._missing_chunk_seqs()
                         or (check_chunks and gate.get("ok"))):
                # An omitted-count retry can complete after the missing tail
                # arrives. Confirm it so repeated stops see the same final count.
                self.expected_chunks = max(self.expected_chunks or 0,
                                           self.pending_expected_chunks)
                self.expected_source = "client"
                self.pending_expected_chunks = None
            try:
                if check_chunks and not completed_gap_stop \
                        and (gate.get("accepted_missing") or gate.get("accepted_damaged")):
                    self._accept_audio_gaps_locked(
                        gate.get("accepted_missing") or [], gap_evidence, gate.get("accepted_damaged"))
                if check_chunks and self.audio_gap_ack:
                    # Receipt completion does not certify the derived copy.
                    # Recover interrupted publication before any successful stop,
                    # but never replace audio already selected for transcription.
                    ready = self._gap_audio_verified_locked()
                    if not ready and self.transcribe_status == "idle" \
                            and not self.last_transcript_receipt and not self.trim_info \
                            and not self.audio_gap_ack.get("frozen"):
                        self._refresh_gap_audio()
                        ready = self._gap_audio_verified_locked()
                    if not ready:
                        return {**gate, "ok": False, "block": "gap-unverified",
                                "error": "빠진 구간을 제외한 음성 사본을 확인하지 못했습니다."}
                    # Publication may have completed before issue persistence.
                    self._mark_filled_audio_gaps_locked()
            except GapAudioUnusable as exc:
                return {**gate, "ok": False, "block": "gap-unusable", "error": public_error(exc)}
            unreadable = [i for i in self.recording_issues if i.get("kind") == "audio_gap"
                          and i.get("outcome") == "unresolved"]
            if check_chunks and not self.audio_gap_ack and unreadable and gap_audio_usable(self.audio_path):
                for issue in unreadable:
                    self._add_recording_issue_locked(
                        "audio_gap", label="녹음 복구됨",
                        detail="빠진 조각을 다시 받아 녹음을 모두 복구했습니다.",
                        ranges=issue["ranges"], fallback="보관 조각 재전송 후 음성 읽기 확인",
                        outcome="fixed")
            cloud_recording = self.recording_source == "portal_recording" \
                and self.recording_relay == "cloud"
            received_sec = self._received_audio_sec()
            late_recording = self.upload_late(until=self.last_audio_moment()) or (
                completed and bool(self.device_recording_key) and not cloud_recording
                and abs(self.duration_seconds - received_sec) > RECORDING_STALL_SEC)
            measured_duration: Optional[float] = None
            remeasure = (cloud_recording or late_recording) and (
                (not completed and (duration_seconds is None or reason == "auto"))
                or (completed and check_chunks and not self.client_finalized and self.stop_reason == "auto")
            )
            if remeasure:
                measured_path = self.decodable_audio_path(build=False)
                # 머리말이 여럿인 파일은 이어 붙이기 전에 재면 한 구간 길이만 나온다.
                if not (late_recording and self.audio_segments
                        and measured_path in (self.audio_path, self.gap_audio_path)):
                    measured_duration = _transcriber().measure_audio_duration_sec(measured_path, timeout=2.0)
            if not completed:
                # Resolve the last-audio cap before closing the active pause
                # (#606), including cloud audio from before a resume. Resume
                # also resets the stall clock without proving audio arrived.
                anchor_cap: Optional[float] = None
                if self.recording_source == "portal_recording" and (
                    duration_seconds is not None or cloud_recording
                ):
                    has_audio = self.bytes_written > 0 or any(
                        isinstance(receipt, dict)
                        and type(receipt.get("len")) is int and receipt["len"] > 0
                        for receipt in self.chunk_index.values())
                    if has_audio:
                        _anchor = self.last_audio_moment()
                        if _anchor is not None:
                            anchor_cap = max(0.0, self.recording_elapsed_sec(until=_anchor))
                marker = meeting.recording_finish_requested
                if marker:
                    self.stopped_at = datetime.datetime.fromisoformat(marker["at"]).astimezone().replace(tzinfo=None)
                    if anchor_cap is not None:
                        anchor_cap = min(anchor_cap, self.recording_elapsed_sec(until=self.stopped_at))
                else:
                    self.stopped_at = datetime.datetime.now()
                if self.paused_since is not None:
                    # 정지한 채 끝났다: 멈춘 시간은 녹음 길이에 넣지 않는다. 다시 시작이 아니므로 마지막 수신은 그대로 둔다.
                    keep_audio = self.last_audio_at
                    self._end_pause_locked(self.stopped_at)
                    self.last_audio_at = keep_audio
                self.status = "completed"
                self.stop_reason = "auto" if reason == "auto" else "manual"
                if measured_duration is not None:
                    self.duration_seconds = measured_duration
                elif duration_seconds is not None:
                    claimed = max(0.0, float(duration_seconds))
                    # A slept/stalled tab must not file an hour-long meeting for
                    # seconds of audio (#606): anchor portal claims at the last
                    # received audio, the way _stop_without_client already does.
                    # Other sources keep the claim: uploads measure duration
                    # from media, and sessions with no audio evidence have no
                    # anchor to cap against.
                    if anchor_cap is not None:
                        claimed = min(claimed, anchor_cap)
                    self.duration_seconds = claimed
                elif cloud_recording:
                    self.duration_seconds = anchor_cap if anchor_cap is not None else 0.0
                elif late_recording:
                    self.duration_seconds = received_sec
                elif self.recording_source == "upload" and self.duration_seconds:
                    # Uploaded duration is measured from media, not wall time.
                    pass
                elif self.created_at and self.stopped_at:
                    self.duration_seconds = self.recording_elapsed_sec() if self.prepared_by \
                        else max(0.0, (self.stopped_at - self.created_at).total_seconds() - self.paused_total_sec)
                self._default_meeting_time()
                if not check_chunks and gap_ack:
                    self.audio_gap_ack = {
                        "missing": sorted({int(n) for n in gap_ack})[:50],
                        "at": self.stopped_at.isoformat(),
                    }
            elif measured_duration is not None:
                self.duration_seconds = measured_duration
            elif remeasure and late_recording:
                self.duration_seconds = received_sec if duration_seconds is None \
                    else max(0.0, float(duration_seconds))
            # Only the final write, after assembly and optional input saves,
            # certifies client completion. Append holds this same lock.
            was_finalized = self.client_finalized
            was_unverified = self.recording_finish_unverified
            was_acknowledged = self.recording_finish_acknowledged
            if meeting.recording_finish_requested and finish_at == meeting.recording_finish_requested["at"]:
                self.recording_finish_unverified = was_unverified or finish_unverified
                self.recording_finish_acknowledged = True
            self.client_finalized = was_finalized or check_chunks or reason != "auto"
            self._metadata_unsaved = True
            try:
                self._save_metadata()
            except OSError as exc:
                self.client_finalized = was_finalized
                self.recording_finish_unverified = was_unverified
                self.recording_finish_acknowledged = was_acknowledged
                raise StopMetadataSaveError(public_error(exc)) from exc
            except Exception:
                self.client_finalized = was_finalized
                self.recording_finish_unverified = was_unverified
                self.recording_finish_acknowledged = was_acknowledged
                raise
            self._metadata_unsaved = False
            if meeting.recording_finish_requested:
                self._announce()
            if check_chunks and self._stopper_audio_unused_locked(stopper_chunks):
                gate = {**gate, "own_audio_unused": True,
                        "warning": OWN_AUDIO_UNUSED_MESSAGE}
            return gate

    def recording_elapsed_sec(self, until: Optional[datetime.datetime] = None) -> float:
        """녹음 시작부터 지금(또는 until, 서버 현지 naive 시각)까지의 경과(초). 일시정지는 뺀다."""
        try:
            base = self.recording_started_at or self.created_at.isoformat()
            start = datetime.datetime.fromisoformat(base.replace("Z", "+00:00"))
            end = until or datetime.datetime.now()
            if start.tzinfo is not None:
                start = start.astimezone().replace(tzinfo=None)
            paused = self.paused_sec(end) if until is None else self._paused_sec_until(end)
            return max(0.0, (end - start).total_seconds() - paused)
        except Exception:
            return 0.0

    def last_audio_moment(self) -> Optional[datetime.datetime]:
        """마지막 음성 조각이 들어온 때(서버 현지 naive). 모르면 None.

        클라우드 녹음은 서버 도착(가져오기가 늦을 수 있다)이 아니라 클라우드에 마지막 새 조각이 온 때다.
        """
        if self.recording_relay == "cloud" and self.relay_seen:
            at, quiet = self.relay_seen
            return at - datetime.timedelta(seconds=quiet)
        chunk = _parse_naive(getattr(self, "last_chunk_at", None))
        audio = _parse_naive(self.last_audio_at)
        if chunk is not None and audio is not None:
            return min(chunk, audio)
        return chunk if chunk is not None else audio

    def paused_sec(self, now: Optional[datetime.datetime] = None) -> float:
        """Full pause aggregate plus the active pause, for current elapsed time."""
        moment = now or datetime.datetime.now()
        total = self.paused_total_sec
        since = _parse_naive(self.paused_since)
        if since is not None:
            total += max(0.0, (moment - since).total_seconds())
        return total

    def _paused_sec_until(self, moment: datetime.datetime) -> float:
        """Subtract only pause time proven to precede a historical anchor."""
        known_total = sum((end - start).total_seconds()
                          for start, end in self.pause_intervals)
        total = sum(max(0.0, (min(end, moment) - start).total_seconds())
                    for start, end in self.pause_intervals)
        residual = max(0.0, self.paused_total_sec - known_total)
        since = _parse_naive(self.paused_since)
        completed_end = _parse_naive(self.pause_ended_at)
        # Legacy metadata cannot locate its residual pauses. A reliable latest
        # endpoint bounds how much residual could fit after the audio anchor;
        # only the remainder is guaranteed to be before it. Missing or
        # contradictory endpoints leave the residual in current accounting.
        if completed_end is not None \
                and all(end <= completed_end for _, end in self.pause_intervals) \
                and (since is None or completed_end <= since):
            known_after = known_total - total
            available_after = max(0.0, max(0.0, (completed_end - moment).total_seconds())
                                  - known_after)
            total += max(0.0, residual - available_after)
        if since is not None:
            total += max(0.0, (moment - since).total_seconds())
        return total

    def paused_now(self, now: Optional[datetime.datetime] = None) -> bool:
        """일시정지 중이고 아직 RECORDING_PAUSE_MAX_SEC 안이다. 한도를 넘기면 버려진 녹음으로 보고 False."""
        since = _parse_naive(self.paused_since)
        if since is None or self.status != "recording":
            return False
        return ((now or datetime.datetime.now()) - since).total_seconds() < RECORDING_PAUSE_MAX_SEC

    def set_paused(self, paused: bool, now: Optional[datetime.datetime] = None,
                   *, relay_resume_id: Optional[str] = None) -> Dict[str, Any]:
        """녹음 기기가 알린 일시정지/다시 시작을 기록한다. 같은 값을 다시 보내도 그대로다(멱등).

        녹음 중인 화면 녹음에만 적용한다(다른 상태는 {"ok": False, "block": ...}). 다시 시작하면 그 시각을
        마지막 수신으로 쳐서 끊김 시계를 다시 시작한다(정지 전의 오래된 수신 시각이 곧바로 끊김이 되지 않게).
        """
        meeting = self.finish_meeting()
        with self._lock, meeting._lock:
            if meeting.recording_finish_requested and self.recording_finish_request_active():
                return {"ok": False, "block": "finish-pending"}
            if self.status != "recording" or self.recording_source != "portal_recording":
                return {"ok": False, "block": "not-recording"}
            moment = now or datetime.datetime.now()
            changed = False
            if paused and self.paused_since is None:
                self.paused_since = moment.isoformat()
                changed = True
            elif not paused and self.paused_since is not None:
                self._end_pause_locked(moment)
                changed = True
            self.relay_resume_id = None if paused else relay_resume_id
            if changed:
                self._save_metadata()
        return {"ok": True, "changed": changed, "paused": self.paused_since is not None}

    def note_mic_events(self, events: List[Dict[str, Any]]) -> Dict[str, Any]:
        """녹음 중 기기가 주기적으로 보낸 마이크 경고 기록을 남긴다. 가장 긴 목록만 둔다.

        마침·봉인이 오기 전에 창이 닫혀도 그때까지의 기록이 남게, 기기는 녹음 중에
        전체 목록을 매번 보낸다(best effort). 짧은 목록이 긴 기록을 밀어내지 않는다.
        직접 녹음은 pause 경로로, 클라우드 녹음은 Worker pause 표시→relay-seen으로 온다(#552).
        """
        cleaned = [e for e in events or [] if isinstance(e, dict)]
        with self._lock:
            if self.status != "recording" or self.recording_source != "portal_recording":
                return {"ok": False, "block": "not-recording"}
            if self._store_longer_mic_events_locked(cleaned):
                return {"ok": True, "kept": True, "count": len(cleaned)}
            return {"ok": True, "kept": False, "count": len(self.mic_events or [])}

    def keep_longer_mic_events(self, events: List[Dict[str, Any]]) -> int:
        """마침이 가진 목록으로 기록을 갱신한다. 이미 받은 목록이 더 길면 둔다.

        녹음 중 보고와 마침이 겹쳐도 짧은 목록이 긴 기록을 지우지 않게 비교·교체·저장을
        같은 세션 잠금 안에서 한다(#552). 지금 keeping된 목록 길이를 돌려준다.
        """
        cleaned = [e for e in events or [] if isinstance(e, dict)]
        with self._lock:
            self._store_longer_mic_events_locked(cleaned)
            return len(self.mic_events or [])

    def _store_longer_mic_events_locked(self, cleaned: List[Dict[str, Any]]) -> bool:
        """더 긴 목록이면 교체·저장한다. self._lock 안에서 부른다. 교체했으면 True."""
        if len(cleaned) > len(self.mic_events or []):
            self.mic_events = list(cleaned)
            self._save_metadata()
            return True
        return False

    def _end_pause_locked(self, moment: datetime.datetime) -> None:
        """멈춘 시간을 합에 더하고 정지를 푼다. self._lock 안에서 부른다."""
        since = _parse_naive(self.paused_since)
        if since is not None:
            self.paused_total_sec += max(0.0, (moment - since).total_seconds())
            if moment > since:
                self.pause_intervals.append((since, moment))
        self.paused_since = None
        self.pause_ended_at = moment.isoformat()
        if not getattr(self, "last_chunk_at", None) and self.last_audio_at:
            self.last_chunk_at = self.last_audio_at
        self.last_audio_at = moment.isoformat()

    def _received_audio_sec(self) -> float:
        return self._expected_chunk_seq() * CHUNK_SECONDS

    def upload_late(self, until: Optional[datetime.datetime] = None) -> bool:
        started = _parse_naive(self.recording_started_at)
        if not self.device_recording_key or self.recording_relay == "cloud" or started is None:
            return False
        end = until or datetime.datetime.now()
        paused = self.paused_sec(end) if until is None else self._paused_sec_until(end)
        return (end - started).total_seconds() - paused - self._received_audio_sec() > RECORDING_STALL_SEC

    def awaits_held_audio(self) -> bool:
        return self.upload_late() and self._received_audio_sec() <= RECORDING_AUTO_STOP_SEC

    def auto_stop_if_overdue(self) -> bool:
        """제한을 넘긴 녹음을 서버에서 강제 종료한다. 종료했으면 True.

        (4차-D1) 자동 종료는 클라이언트가 없으므로 수신 최댓값+1을 기대
        수로 확정한다. 녹음 API의 늦은 조각은 세션 종료로 거절돼(#50) 기대
        밖 번호가 생기지 않는다. 회의 API의 미수신 번호 조각은 복구 수신돼
        사용자 마침 때 확정된다. 수동 종료와 달리 강제이므로 기록에 남긴다.
        """
        with self._lock:
            if self.recording_relay == "cloud":
                # Relay backlog is not recording time. Unknown/stale relay state
                # cannot prove silence; preserve the session until delivery catches up.
                quiet = self.cloud_quiet_sec()
                backlog = (self.relay_progress or {}).get("behind_parts", 0)
                overdue = self.status == "recording" and quiet is not None \
                    and quiet >= RECORDING_AUTO_STOP_SEC and not backlog and not self.paused_now()
            else:
                overdue = self.status == "recording" and (
                    self.recording_elapsed_sec() >= RECORDING_AUTO_STOP_SEC)
            return overdue and self._stop_without_client()

    def audio_silence_sec(self) -> float:
        """마지막 음성 조각을 받은 뒤 흐른 시간(초). 받은 적 없으면 녹음 시작부터."""
        last = _parse_naive(self.last_audio_at)
        if last is None:
            return self.recording_elapsed_sec()
        return max(0.0, (datetime.datetime.now() - last).total_seconds())

    def note_relay(self, quiet_sec: float, behind_parts: Optional[int] = None,
                   sealed: Optional[bool] = None) -> None:
        """가져오기가 본 클라우드 상태: 이 녹음에 클라우드에도 quiet_sec초째 새 조각이 없다.
        behind_parts = 클라우드에 있지만 서버로 아직 못 옮긴 조각 수, sealed = 기기가 마침(취소)을 눌렀다."""
        with self._lock:
            now = datetime.datetime.now()
            self.relay_seen = (now, max(0.0, float(quiet_sec)))
            was_sealed = bool((self.relay_progress or {}).get("sealed"))
            if behind_parts is not None:
                self.relay_progress = {"behind_parts": max(0, int(behind_parts)), "sealed": bool(sealed),
                                       "seen_at": now.isoformat()}
            sealed_now = bool((self.relay_progress or {}).get("sealed"))
        if sealed_now != was_sealed:
            self._announce()

    def cloud_quiet_sec(self) -> Optional[float]:
        """클라우드에도 새 조각이 없던 시간(초). 가져오기 소식이 오래됐으면 모른다(None)."""
        if not self.relay_seen:
            return None
        at, quiet = self.relay_seen
        now = datetime.datetime.now()
        age = (now - at).total_seconds()
        if not 0 <= age <= RELAY_FRESH_SEC:
            return None
        quiet += max(0.0, age)
        # 일시정지에서 다시 시작했으면 그때부터 잰다(클라우드의 마지막 새 조각 시각은 정지 전이다).
        resumed = _parse_naive(self.pause_ended_at)
        if resumed is not None:
            quiet = min(quiet, max(0.0, (now - resumed).total_seconds()))
        return quiet

    def recording_stalled(self) -> bool:
        """녹음 중인데 RECORDING_STALL_SEC 넘게 조각이 오지 않았다.

        화면 녹음만 본다. 올린 파일 세션도 음성을 다 받기 전에는 recording이지만
        (예약 업로드는 세션을 먼저 만든다) 조각을 1초마다 보내지 않으므로 끊김이 아니다.
        클라우드 녹음은 서버 도착이 아니라 클라우드에 조각이 오는지로 본다. 가져오기가 밀려
        서버에 늦게 오는 것은 끊김이 아니다(그때 끝내면 클라우드에 남은 조각이 늦게 붙는다).
        가져오기 소식이 없으면 기기 상태를 모르므로 끊김으로 보지 않는다.
        """
        if self.status != "recording" or self.recording_source != "portal_recording" \
                or self.recording_finish_request_active():
            return False
        if self.paused_now():
            return False  # 일시정지 중에는 조각이 없는 게 정상이다(한도를 넘기면 아래 일반 판정으로 돌아간다)
        if self.recording_relay == "cloud":
            quiet = self.cloud_quiet_sec()
            return quiet is not None and quiet >= RECORDING_STALL_SEC
        return self.audio_silence_sec() >= RECORDING_STALL_SEC

    def paused_end_allowed(self) -> bool:
        with self._lock:
            if self.status != "recording" or self.recording_source != "portal_recording":
                return False
            if _parse_naive(self.paused_since) is None:
                return False
            if not any(e.get("status") == "completed" for e in self.backup_sources or []):
                return False
            if self.recording_relay == "cloud":
                behind = (self.relay_progress or {}).get("behind_parts")
                if not isinstance(behind, int) or behind > 0:
                    return False
            return True

    def stop_stalled(self, by: Optional[Dict[str, Any]] = None) -> bool:
        """끊긴 녹음을 녹음 기기 없이 끝낸다. 끝냈으면 True.

        자동 종료와 같은 길로 끝내므로, 녹음 기기가 다시 연결되면 아직 못 보낸
        조각을 이어 받고 그 기기의 마침으로 확정된다. 끊기지 않은 녹음은 끝내지
        않는다(다른 사람이 진행 중인 녹음을 멈추지 못하게).
        """
        meeting = self.finish_meeting()
        with self._lock, meeting._lock:
            if (meeting.recording_finish_requested and self.recording_finish_request_active()) \
                    or not (self.recording_stalled() or self.paused_end_allowed()):
                return False
            who = by or {}
            self.stopped_by = {
                "id": str(who.get("id") or "").strip()[:200],
                "name": str(who.get("name") or "").strip()[:100],
                "at": datetime.datetime.now().isoformat(),
            }
            return self._stop_without_client()

    def _stop_without_client(self) -> bool:
        """녹음 기기의 마침 없이 서버에서 끝낸다(자동 종료·끊긴 녹음 종료).

        (4차-D1) 클라이언트가 없으므로 수신 최댓값+1을 기대 수로 둔다. 회의
        API의 미수신 번호 조각은 복구 수신돼 녹음 기기의 마침 때 확정된다.
        """
        with self._lock:
            # 녹음 기기의 마침이 먼저 끝났으면 그 기록을 덮지 않는다.
            if self.status != "recording" or self.recording_finish_request_active():
                return False
            try:
                seqs = [int(k) for k in self.chunk_index.keys()]
            except (TypeError, ValueError):
                seqs = []
            if self.chunk_mode == "chunked" and self.expected_chunks is None:
                self.expected_chunks = (max(seqs) + 1) if seqs else 0
                # (5차-R3) 자동 확정은 검증 완료가 아니다. 전사·복구에서
                # client 확정과 구분한다.
                self.expected_source = "auto"
        # 녹음 기기 없이 끝내는 때는 조각이 끊기고 한참 뒤일 수 있다. 끊긴 뒤 기다린 시간은 녹음 길이가 아니다.
        anchor = self.last_audio_moment()
        duration = self.recording_elapsed_sec(until=anchor)
        if anchor is not None and _parse_naive(self.pause_ended_at) is None:
            # Preserve the existing server-generated estimate for legacy auto
            # stops without a completed-pause endpoint. This is a claim, not
            # proof for the historical cap applied independently by stop().
            residual = max(0.0, self.paused_total_sec - sum(
                (end - start).total_seconds() for start, end in self.pause_intervals))
            duration = max(0.0, duration - residual)
        if self.upload_late(until=anchor):
            duration = max(self._received_audio_sec(), float(RECORDING_MIN_AUDIO_SEC))
        return bool(self.stop(duration_seconds=duration, reason="auto").get("ok"))

    # ------------------------------------------------------------------
    # 끝부분 잘라내기 (원본 보존 + 잘라낸 사본으로 전사)
    # ------------------------------------------------------------------
    @property
    def trimmed_audio_path(self) -> Path:
        return self.session_dir / f"audio.trimmed{self.audio_path.suffix or '.webm'}"

    def merged_audio_path(self) -> Optional[Path]:
        """예비 녹음을 합친 전사 입력(#319). 합치는 데 쓴 예비 녹음이 모두 아직 붙어 있을 때만."""
        info = self.merge_info or {}
        name = str(info.get("merged_file") or "")
        used = {str(s.get("label")) for s in (info.get("sources") or [])[1:] if isinstance(s, dict)}
        attached = {str(e.get("session_id")) for e in self.backup_sources}
        path = self.session_dir / name
        return path if name and used and used <= attached and path.is_file() else None

    def effective_audio_path(self, build: bool = True) -> Path:
        """전사가 실제로 읽을 파일. 예비 녹음을 합쳤으면 그 파일, 잘라내기가 있으면 사본, 없으면 원본."""
        merged = self.merged_audio_path()
        if merged is not None:
            return merged
        if self.trim_info.get("trimmed_file"):
            trimmed = Path(str(self.trim_info["trimmed_file"]))
            if trimmed.is_file():
                return trimmed
        return self.decodable_audio_path(build)

    def check_own_audio(self, path: Path) -> None:
        if not path.resolve().is_relative_to(self.session_dir.resolve()):
            raise SessionFileRefused(f"not a plain session file: {path.name}")
        open_session_file(path).close()

    def check_transcription_audio(self) -> None:
        for path in (self.audio_path, self.effective_audio_path()):
            if path.is_file() or path.is_symlink():
                self.check_own_audio(path)

    def suggest_trim_end(self) -> Dict[str, Any]:
        """꼬리 무음 기준으로 잘라내기 지점을 제안한다.

        파일 끝이 무음으로 이어지면 그 시작점을, 소리(잡음)가 끝까지
        이어지면 제안을 포기하고 직접 입력을 안내한다. 원본은 건드리지
        않는다.
        """
        try:
            self.check_transcription_audio()
        except OSError:
            return {"ok": False, "error": UNUSABLE_AUDIO_ERROR}
        source_audio = self.decodable_audio_path()
        try:
            get_audio_duration_sec = _transcriber().get_audio_duration_sec
            duration = get_audio_duration_sec(source_audio)
        except Exception:
            log.warning("trim: duration unreadable", exc_info=True)
            return {"ok": False, "error": "오디오 길이를 읽지 못했습니다."}
        if not duration or duration <= 0:
            # 이어붙인 webm은 길이 헤더가 비는 경우가 있다 — 세션 기록으로 대신한다.
            duration = self.duration_seconds or 0.0
        if not duration or duration <= 0:
            return {"ok": False, "error": "오디오 길이를 잴 수 없습니다."}
        cmd = ["ffmpeg", "-hide_banner", "-i", str(source_audio),
               "-af", (f"silencedetect=noise={TRIM_SILENCE_NOISE_DB}dB:"
                       f"d={TRIM_SILENCE_MIN_DUR_SEC}"),
               "-f", "null", "-"]
        try:
            proc = media_process.run(cmd, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, timeout=300)
        except Exception:
            log.warning("trim: silence analysis failed", exc_info=True)
            return {"ok": False, "error": "무음 분석에 실패했습니다."}
        starts: List[float] = []
        ends: List[float] = []
        for line in (proc.stderr or "").splitlines():
            m = re.search(r"silence_start:\s*([0-9.]+)", line)
            if m:
                starts.append(float(m.group(1)))
                continue
            m = re.search(r"silence_end:\s*([0-9.]+)", line)
            if m:
                ends.append(float(m.group(1)))
        trailing_sec = 0.0
        suggested: Optional[float] = None
        # 마지막 무음이 파일 끝까지 이어지면(닫히지 않거나 끝에서 닫히면)
        # 그 시작점을 잘라내기 지점으로 제안한다.
        if starts:
            last_start = starts[-1]
            last_end = ends[len(ends) - 1] if len(ends) >= len(starts) else duration
            if last_end >= duration - 1.0:
                trailing_sec = max(0.0, duration - last_start)
                if trailing_sec >= TRIM_TAIL_SILENCE_SUGGEST_SEC:
                    suggested = round(last_start, 1)
        base: Dict[str, Any] = {
            "ok": True,
            "duration_sec": round(duration, 1),
            "duration_formatted": format_seconds_to_time(duration),
            "trailing_silence_sec": round(trailing_sec, 1),
            "suggested_end_sec": suggested,
        }
        if suggested is not None:
            base["suggested_formatted"] = format_seconds_to_time(suggested)
            base["message"] = (
                f"끝 {trailing_sec:.0f}초가 무음이므로 "
                f"{format_seconds_to_time(suggested)}까지만 남기기를 제안합니다.")
        else:
            base["message"] = (
                "꼬리에 소리가 계속 있어 자동 제안을 못 합니다. "
                "실제 회의 종료 시각을 직접 입력해 잘라내세요.")
        return base

    def apply_trim(self, end_sec: float,
                   suggested_from: Optional[float] = None) -> Dict[str, Any]:
        """end_sec까지만 남긴 사본을 만든다. 원본은 그대로 둔다.

        완료된 세션에만 적용하며, 전사는 이후 사본으로 실행된다.
        """
        if self.status == "completed":
            try:
                self.check_transcription_audio()
                self.decodable_audio_path()
            except OSError:
                return {"ok": False, "error": UNUSABLE_AUDIO_ERROR}
        with self._lock:
            if self.status != "completed":
                return {"ok": False, "error": "녹음이 끝난 세션에만 잘라내기를 적용합니다."}
            source_audio = self.decodable_audio_path()
            try:
                get_audio_duration_sec = _transcriber().get_audio_duration_sec
                duration = get_audio_duration_sec(source_audio)
            except Exception:
                log.warning("trim: duration unreadable", exc_info=True)
                return {"ok": False, "error": "오디오 길이를 읽지 못했습니다."}
            if not duration or duration <= 0:
                duration = self.duration_seconds or 0.0
            if not duration or duration <= 0:
                return {"ok": False, "error": "오디오 길이를 잴 수 없습니다."}
            try:
                end = float(end_sec)
            except (TypeError, ValueError):
                return {"ok": False, "error": "잘라내기 지점이 숫자가 아닙니다."}
            if not 1.0 <= end < duration - 1.0:
                return {"ok": False, "error":
                        f"잘라내기 지점은 1초~{duration - 1.0:.0f}초 사이여야 합니다."}
            out = self.trimmed_audio_path
            partial = out.with_name(f".trim-{uuid.uuid4().hex}{out.suffix}")
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(source_audio),
                    "-t", f"{end:.1f}", "-c", "copy"]
            try:
                with session_output(partial) as produced:
                    proc = media_process.run([*cmd, str(produced)], stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, text=True, timeout=600)
                if proc.returncode != 0 or not partial.is_file():
                    log.warning("trim: ffmpeg failed: %s", (proc.stderr or "").strip()[-500:])
                    return {"ok": False, "error": "잘라내기에 실패했습니다. 원본은 그대로 있습니다."}
                trimmed_dur = get_audio_duration_sec(partial) or end
                trimmed_sha = hashlib.sha256(read_session_bytes(partial)).hexdigest()
                os.replace(partial, out)
            except Exception:
                log.warning("trim: cut failed", exc_info=True)
                return {"ok": False, "error": "잘라내기에 실패했습니다. 원본은 그대로 있습니다."}
            finally:
                partial.unlink(missing_ok=True)
            self.trim_info = {
                "end_sec": round(end, 1),
                "end_formatted": format_seconds_to_time(end),
                "suggested_from": suggested_from,
                "trimmed_file": str(out.resolve()),
                "trimmed_sha256": trimmed_sha,
                "trimmed_duration_sec": round(trimmed_dur, 1),
                "original_duration_sec": round(duration, 1),
                "original_duration_formatted": format_seconds_to_time(duration),
                "at": datetime.datetime.now().isoformat(),
            }
            # 잘라낸 뒤에는 잘라낸 기준으로 전사 재사용을 판정한다.
            self.last_transcript_receipt = {}
            self._save_metadata()
            return {"ok": True, "trim": dict(self.trim_info)}

    def adopt_transcript_retry_language(self) -> None:
        receipt = self.last_transcript_receipt
        if not isinstance(receipt, dict) or receipt.get("mode") != "live":
            return
        if receipt.get("operation") == "transcript_only":
            return
        if self.transcribe_status != "completed" or receipt.get("adopted_speech_language"):
            return
        requested = receipt.get("speech_language")
        detected = receipt.get("transcribed_language")
        if not isinstance(requested, str) or not isinstance(detected, str) or not detected.strip():
            return
        actual = clean_meeting_language(detected)
        if not actual or actual == self.speech_language or clean_meeting_language(requested) != self.speech_language:
            return
        issue = next((issue for issue in reversed(self.recording_issues)
                      if issue.get("kind") == "language_mismatch"), {})
        if issue.get("outcome") == "fixed":
            self.speech_language = actual
            receipt["adopted_speech_language"] = actual

    def add_recording_issue(self, kind: str, *, label: str, detail: str,
                            ranges: Optional[List[Any]] = None,
                            fallback: str = "",
                            outcome: str = "unresolved") -> Dict[str, Any]:
        with self._lock:
            return self._add_recording_issue_locked(
                kind, label=label, detail=detail, ranges=ranges,
                fallback=fallback, outcome=outcome)

    def _add_recording_issue_locked(self, kind: str, *, label: str, detail: str,
                            ranges: Optional[List[Any]] = None,
                            fallback: str = "",
                            outcome: str = "unresolved") -> Dict[str, Any]:
        """Record or update matching kind/ranges across the bounded issue list."""
        norm_ranges = [[str(a), str(b)] for a, b in (ranges or [])[:20]]
        issue = {
            "kind": kind,
            "label": label.strip()[:80],
            "detail": detail.strip()[:500],
            "ranges": norm_ranges,
            "fallback": fallback.strip()[:300],
            "outcome": outcome,
            "at": datetime.datetime.now().isoformat(),
        }
        issues = clean_recording_issues(self.recording_issues)
        matches = [previous for previous in issues
                   if previous["kind"] == kind
                   and previous["ranges"] == issue["ranges"]]
        if matches and all(matches[-1].get(key) == issue[key]
                           for key in ("label", "detail", "fallback", "outcome")):
            issue = matches[-1]
            if len(matches) == 1:
                return issue
        # Collapse duplicates from older multi-issue imports as well as
        # updating current records. New observations stay within the cap.
        issues = [previous for previous in issues
                  if previous["kind"] != kind
                  or previous["ranges"] != issue["ranges"]]
        issues.append(issue)
        self.recording_issues = issues[-RECORDING_ISSUES_MAX:]
        try:
            self._save_metadata()
        except Exception:
            pass
        return issue

    # ------------------------------------------------------------------
    # 선택 자료 원본 보존 (결함 1·2): 바이트 그대로 저장, 의미 판단 없음
    # ------------------------------------------------------------------
    def _ensure_writable(self) -> None:
        if self._retired:
            raise SessionRetiredError("삭제된 회의에는 저장할 수 없습니다.")

    def save_memo_raw(self, text: str) -> Path:
        """자유 메모 원문을 바이트 그대로 저장한다. 파싱·축소하지 않는다."""
        self._ensure_writable()
        with self._lock:
            self._ensure_writable()
            atomic_write_bytes(self.memo_raw_path, text.encode("utf-8"))
            return self.memo_raw_path

    def save_memo_blocks(self, blocks: List[Dict[str, Any]]) -> Path:
        """시간 메모 블록을 원문 그대로 저장한다. memo_raw와 병존한다."""
        self._ensure_writable()
        with self._lock:
            self._ensure_writable()
            payload = json.dumps(blocks, ensure_ascii=False, indent=2)
            atomic_write_bytes(self.memo_blocks_path, payload.encode("utf-8"))
            return self.memo_blocks_path

    def save_speaker_mapping(self, text: str) -> Path:
        """화자 매핑 힌트를 바이트 그대로 저장한다. 파싱·축소하지 않는다."""
        self._ensure_writable()
        with self._lock:
            self._ensure_writable()
            atomic_write_bytes(self.speaker_mapping_path, text.encode("utf-8"))
            return self.speaker_mapping_path

    def save_participants_text(self, text: str) -> Path:
        """회의 정보 참석자(선택) 원문을 바이트 그대로 저장한다 (§9.1).

        파싱은 색인 계산 시점(compute_index)에서 하고 여기서는 저장만 한다.
        """
        self._ensure_writable()
        with self._lock:
            self._ensure_writable()
            atomic_write_bytes(self.participants_raw_path, text.encode("utf-8"))
            return self.participants_raw_path

    def _optional_input_path(self, field: str) -> Path:
        return {"participants_text": self.participants_raw_path,
                "speaker_mapping": self.speaker_mapping_path}[field]

    def clear_optional_input(self, field: str) -> None:
        self._ensure_writable()
        with self._lock:
            self._ensure_writable()
            path = self._optional_input_path(field)
            atomic_write_bytes(path.with_suffix(".cleared"), b"", fsync_dir=True)
            path.unlink(missing_ok=True)

    def has_saved_optional_input(self, field: str) -> bool:
        with self._lock:
            path = self._optional_input_path(field)
            for candidate in (path, path.with_suffix(".cleared")):
                try:
                    candidate.stat()
                except FileNotFoundError:
                    continue
                return True
            return False

    def save_attachment_stream(self, filename: str, reader, chunk_size: int = ATTACHMENT_STREAM_CHUNK,
                               max_files: Optional[int] = None) -> Path:
        """참고 첨부 파일 1건을 청크 스트리밍으로 저장한다. 경로를 반환.

        reader는 `reader(chunk_size) -> bytes`(빈 바이트면 EOF) 호출형이거나
        `.read(chunk_size)` 파일형이다. 메모리는 청크 크기로 고정된다.
        임시파일(`.part`)에 받아 원자 이동하므로 실패 시 부분 파일이 남지
        않는다. 동명 충돌 시 덮어쓰지 않고 번호를 붙인다.
        `max_files`가 있으면 개수 검사와 확정을 같은 잠금 안에서 한다: 동시에 올라온 요청이
        모두 사전 검사를 통과해도 상한을 넘는 파일은 첨부 폴더에 들어가지 않는다.
        """
        import uuid

        self._ensure_writable()
        safe = sanitize_filename(filename) or "attachment"
        if len(safe.encode("utf-8")) > ATTACHMENT_FILENAME_BYTES_MAX:
            raise AttachmentNameTooLongError(
                "파일 이름이 너무 깁니다. 이름을 짧게 바꿔 다시 올려 주세요.")
        chunk_size = max(65536, int(chunk_size or ATTACHMENT_STREAM_CHUNK))
        if hasattr(reader, "read") and not callable(reader):
            stream = reader.read
        elif callable(reader):
            stream = reader
        else:
            raise TypeError("reader는 호출형 또는 .read 파일형이어야 합니다.")
        self.attachments_dir.mkdir(parents=True, exist_ok=True)
        self.attachment_staging_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.attachment_staging_dir / f".{safe}.{uuid.uuid4().hex}.part"
        try:
            with open_session_write(tmp, "wb") as f:
                while True:
                    piece = stream(chunk_size)
                    if not piece:
                        break
                    if not isinstance(piece, (bytes, bytearray)):
                        raise TypeError("reader 청크는 바이트여야 합니다.")
                    f.write(piece)
        except BaseException:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise
        with self._lock:
            try:
                self._ensure_writable()
            except SessionRetiredError:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            if max_files is not None and self.attachments_usage()[0] >= max_files:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise AttachmentLimitError(f"첨부는 최대 {max_files}개입니다.")
            target = self.attachments_dir / safe
            # 동명 충돌 시 덮어쓰지 않고 번호를 붙인다
            counter = 1
            while target.exists():
                counter += 1
                stem, suffix = safe.rsplit(".", 1) if "." in safe else (safe, "")
                target = self.attachments_dir / (
                    f"{stem}_{counter}.{suffix}" if suffix else f"{stem}_{counter}"
                )
            try:
                tmp.replace(target)
            except OSError:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise
            return target

    def attachments_usage(self) -> Tuple[int, int]:
        """(첨부 개수, 전체 바이트). 합계 상한 검사용 읽기 전용 집계."""
        try:
            files = [p for p in self.attachments_dir.iterdir() if p.is_file()]
        except OSError:
            return 0, 0
        total = 0
        for p in files:
            try:
                total += p.stat().st_size
            except OSError:
                continue
        return len(files), total

    def list_attachments(self) -> List[str]:
        """저장된 첨부 파일의 세션 내 상대경로 목록."""
        if not self.attachments_dir.is_dir():
            return []
        return sorted(
            f"inputs/attachments/{p.name}"
            for p in self.attachments_dir.iterdir()
            if p.is_file()
        )

    def save_extra_paths(self, paths: List[str], intent_note: str = "") -> Path:
        """로컬 경로 지정 + 지정 의도 메모를 JSON으로 저장한다."""
        self._ensure_writable()
        with self._lock:
            self._ensure_writable()
            payload = {
                "paths": list(paths),
                "intent_note": intent_note,
                "saved_at": datetime.datetime.now().isoformat(),
            }
            atomic_write_bytes(
                self.extra_paths_path,
                json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            return self.extra_paths_path

    def get_transcribe_cli(self, dry_run: bool = True) -> str:
        """Phase 1 전사 실행 CLI 명령어 생성."""
        script = _host_config.transcribe_script()
        cmd = [
            (f"python3 {Path(script).resolve()}" if script else "python3 -m realminute.transcribe"),
            "transcribe",
            f"--audio '{self.effective_audio_path(build=False).resolve()}'",
            f"--notes '{self.notes_path.resolve()}'",
            f"--output-md '{self.bundle_path.resolve()}'",
        ]
        if self.project:
            cmd.append(f"--project '{self.project}'")
        cmd.extend(transcribe_engine_args(self.speech_language))
        if dry_run:
            cmd.append("--dry-run")
        return " \\\n    ".join(cmd)

    # ------------------------------------------------------------------
    # 색인 파생 (2차 개편 §9.1): 사용자가 직접 고치는 값이 아니다. 저장·조회
    # 시점마다 현재 상태(판본·참석자 입력)에서 다시 계산한다 — 별도 캐시를
    # 두지 않으므로 갱신 시점을 따로 훅할 필요가 없다.
    # ------------------------------------------------------------------
    def _read_current_minutes_text(self) -> Optional[str]:
        try:
            idx_path = self.session_dir / "minutes" / "index.json"
            if not idx_path.is_file():
                return None
            index = json.loads(read_session_text(idx_path, encoding="utf-8"))
            vnum = index.get("current_version") if isinstance(index, dict) else None
            if not vnum:
                return None
            md_path = self.session_dir / "minutes" / f"v{int(vnum)}" / "minutes.md"
            if not md_path.is_file():
                return None
            return read_session_text(md_path, encoding="utf-8")
        except (OSError, ValueError, TypeError):
            return None

    def current_minutes_title(self) -> str:
        text = self._read_current_minutes_text() or ""
        match = re.search(r"^#\s+(.+?)\s*$", text, re.MULTILINE)
        title = match.group(1).strip() if match else ""
        if title == "회의":
            # 예전 판본의 H1은 보존하고, 이미 적힌 부제로 목록만 개선한다.
            subtitle = re.search(r"^#\s+회의\s*\n\s*-\s*(.+?)\s*$", text, re.MULTILINE)
            title = subtitle.group(1).strip() if subtitle else ""
        return title if title and title != "회의" else ""

    def display_title(self) -> str:
        if self.title_source != "explicit":
            return self.current_minutes_title() or self.title
        return self.title

    def sync_inferred_title(self) -> None:
        if self.title_source != "explicit":
            self.title = self.current_minutes_title() or self.title

    @property
    def meeting_date(self) -> Optional[str]:
        return self._meeting_date

    @meeting_date.setter
    def meeting_date(self, value: Optional[str]) -> None:
        self._meeting_date = (value or "").strip() or None
        self.meeting_date_source = "user"

    def memo_blocks_count(self) -> int:
        try:
            from realminute import memo_lines
            return len(memo_lines.read_blocks(self))
        except (OSError, ValueError):
            return 0

    def timestamped_notes_count(self) -> int:
        try:
            parse_timestamped_notes = _transcriber().parse_timestamped_notes
            return len(parse_timestamped_notes(read_session_text(self.notes_path, encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            return len(self.notes)

    def _read_participants_raw(self) -> Optional[str]:
        try:
            if self.participants_raw_path.is_file():
                return read_session_text(self.participants_raw_path, encoding="utf-8")
        except OSError:
            pass
        return None

    def _derive_participants(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """참석자 색인 원천: 회의 정보 입력(정본) 우선, 없으면 현재 판본 회의록 (§9.1)."""
        raw_text = self._read_participants_raw()
        if raw_text:
            participants = parse_participants_from_text(raw_text)
            if participants:
                return participants, "input"
        minutes_text = self._read_current_minutes_text()
        if minutes_text:
            participants = parse_participants_from_minutes(minutes_text, session=self)
            if participants:
                return participants, "minutes"
        return [], None

    def _default_meeting_time(self) -> None:
        """녹음 근거로 회의 시간 기본값을 채운다. 사람·모델이 정한 값은 건드리지 않는다. 실패해도 조용히 넘어간다."""
        try:
            from realminute.meeting_info import ensure_default_meeting_time
            ensure_default_meeting_time(self)
        except Exception:
            log.debug("default meeting_time failed for %s", self.session_id, exc_info=True)

    @property
    def info_rev(self) -> str:
        from realminute.info_cas import unit_values
        parts = [json.dumps(unit_values(self), ensure_ascii=False, sort_keys=True),
                 self.meeting_date or "", self.meeting_time or ""]
        return hashlib.sha1("\x1f".join(parts).encode("utf-8")).hexdigest()[:12]

    def compute_index(self) -> Dict[str, Any]:
        """색인 파생 필드를 현재 상태에서 다시 계산한다 (§9.1)."""
        meeting_kind = "project" if (self.project or "").strip() else "ops"
        project_key = normalize_project_key(
            getattr(self, "project_id", "") or self.project
        )
        participants, participants_source = self._derive_participants()
        basis_date = (self.meeting_date or "")[:10] or None
        basis_date_source = "meeting_date"
        if not basis_date:
            basis_date = self.created_at.strftime("%Y-%m-%d")
            basis_date_source = "created_at"
        return {
            "meeting_kind": meeting_kind,
            "project_key": project_key,
            "participants": participants,
            "participants_source": participants_source,
            "basis_date": basis_date,
            "basis_date_source": basis_date_source,
        }

    def _stop_metadata(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "stopped_at": self.stopped_at.isoformat() if self.stopped_at else None,
            "stop_reason": self.stop_reason,
            "stopped_by": self.stopped_by,
            "finalized_by": self.finalized_by,
            "trim_info": self.trim_info,
            "duration_seconds": self.duration_seconds,
            "duration_formatted": format_seconds_to_time(self.duration_seconds),
            "bytes_written": self.bytes_written,
            "bytes_formatted": format_bytes(self.bytes_written),
            "chunk_mode": self.chunk_mode,
            "expected_chunks": self.expected_chunks,
            "expected_source": self.expected_source or "",
            "client_finalized": self.client_finalized,
            "recording_finish_requested": self.recording_finish_requested,
            "recording_finish_unverified": self.recording_finish_unverified,
            "recording_finish_acknowledged": self.recording_finish_acknowledged,
            "device_recovery": self.device_recovery,
            "pending_expected_chunks": self.pending_expected_chunks,
            "audio_gap_ack": self.audio_gap_ack,
            "chunk_rejected": list(self.chunk_rejected or [])[:500],
            "recording_issues": clean_recording_issues(self.recording_issues),
            "audio_damaged": self.audio_damaged or "",
            "audio_excluded": self.audio_excluded or [],
            "effective_audio_file": str(self.effective_audio_path(build=False).resolve()),
            "transcribe_cli_dry_run": self.get_transcribe_cli(dry_run=True),
            "transcribe_cli": self.get_transcribe_cli(dry_run=False),
        }

    def save_handover(self, handed_to: Dict[str, str]) -> None:
        with self._lock:
            self._save_metadata(handover=handed_to)

    def _save_metadata(self, _defer_receipts: bool = False, *, notify: bool = True,
                       recovery_work: Optional[Path] = None, handover: Optional[Dict[str, str]] = None,
                       preserve_index: bool = False) -> None:
        with self._lock:
            if self.metadata_damaged:
                if handover is not None:
                    raise OSError("recording metadata is unreadable")
                # 읽지 못한 원본이 복구의 유일한 근거다. 기본값으로 덮어쓰지 않는다.
                self._receipts_unsaved = False
                return
            # The ingestion guard is independent of the dirty flag: a pre-assembly
            # save must not cause append's trailing save to serialize a large index.
            # Small-session snapshots remain compatible and have a fixed size cap.
            if _defer_receipts and len(self.chunk_index) >= RECEIPT_FULL_SAVE_LIMIT:
                return
            # assembled_seq first: any part below it already has its receipt.
            self._save_epoch += 1
            save_epoch = snapshot_save_epoch = self._save_epoch
            handed_to = self.handed_to if handover is None else handover
            stop_data = self._stop_metadata()
            epoch = self._receipt_epoch
            saved_assembled = self.assembled_seq
            saved_received = self.chunks_received
            saved_index = dict(self.chunk_index)
        data = {
            "session_id": self.session_id,
            "note_revision": self.note_revision,
            "title": self.title,
            "title_source": self.title_source,
            "title_input": self.title_input,
            "title_ui_snapshot": self.title_ui_snapshot,
            "project": self.project,
            "project_source": self.project_source,
            "project_id": self.project_id,
            "venue": self.venue,
            "agenda": self.agenda,
            "meeting_purpose": self.meeting_purpose,
            "participants_status": self.participants_status,
            "author_model": self.author_model,
            "speech_language": self.speech_language,
            "transcribe_status": self.transcribe_status,
            "mime_type": self.mime_type,
            "created_at": self.created_at.isoformat(),
            "meeting_date": self.meeting_date,
            "meeting_date_source": getattr(self, "meeting_date_source", "") or "",
            "meeting_time": self.meeting_time,
            "meeting_time_source": self.meeting_time_source,
            "info_changes": list(self.info_changes),
            "owner": self.owner,
            "owner_name": self.owner_name,
            "doc_profile": self.doc_profile,
            "audience": self.audience,
            "review_stage": self.review_stage,
            "minutes_current_version": self.minutes_current_version,
            "memo_only_rebuilt_version": self.memo_only_rebuilt_version,
            "pending_questions": self.pending_questions,
            "pending_questions_version": self.pending_questions_version,
            "last_report_text": self.last_report_text,
            "last_transcript_receipt": self.last_transcript_receipt,
            "rebuild_edit_baseline": self.rebuild_edit_baseline,
            "transcript_check": getattr(self, "transcript_check", {}),
            "audio_check": getattr(self, "audio_check", {}),
            "early_silence": bool(getattr(self, "early_silence", False)),
            "mic_info": getattr(self, "mic_info", {}),
            "mic_events": getattr(self, "mic_events", []),
            "audio_segments": list(getattr(self, "audio_segments", [])),
            "transcript_ack": getattr(self, "transcript_ack", {}),
            "index": (json.loads(read_session_text(self.meta_path)).get("index", {})
                      if preserve_index else self.compute_index()),
            "device_recording_key": self.device_recording_key,
            **({"record_press": self.record_press} if self.record_press else {}),
            "prepared_by": self.prepared_by,
            **({"project_history": self.project_history} if self.project_history != [] else {}),
            **({"handed_to": handed_to} if handed_to else {}),
            **({"referenced_meetings": self.referenced_meetings} if self.referenced_meetings else {}),
            "last_audio_at": self.last_audio_at,
            "last_chunk_at": self.last_chunk_at,
            "recording_relay": self.recording_relay,
            "relay_item": self.relay_item,
            "backup_of": self.backup_of,
            "backup_sources": self.backup_sources,
            "merge_info": self.merge_info,
            "paused_since": self.paused_since,
            "paused_total_sec": round(self.paused_total_sec, 3),
            "pause_intervals": [[start.isoformat(), end.isoformat()]
                                for start, end in self.pause_intervals],
            "pause_ended_at": self.pause_ended_at,
            "recording_limits": recording_limits(),
            "recording_source": self.recording_source,
            "time_zone": self.time_zone,
            "recording_started_at": self.recording_started_at,
            "source_file_modified_at": self.source_file_modified_at,
            "audio_creation_time": self.audio_creation_time,
            "chunks_received": saved_received,
            "chunk_index": saved_index,
            "assembled_seq": saved_assembled,
            "input_warnings": self.input_warnings,
            "upload_key": self.upload_key or "",
            "audio_file": str(self.audio_path.resolve()),
            "notes_file": str(self.notes_path.resolve()),
            "bundle_file": str(self.bundle_path.resolve()),
            "canonical_raw_path": self.canonical_raw_path,
            "canonical_wiki_path": self.canonical_wiki_path,
            "canonical_written": self.canonical_written,
            "notes_count": self.timestamped_notes_count() + self.memo_blocks_count(),
            "timestamped_notes_count": self.timestamped_notes_count(),
            "memo_blocks_count": self.memo_blocks_count(),
        }
        for key, value in self.legacy_delivery.items():
            data.setdefault(key, value)
        data.update(stop_data)
        while True:
            with self._save_lock:
                if self._published_save_epoch > save_epoch:
                    # The newer publication covers this save. Do not overwrite
                    # its edits or clear receipts that arrived after it.
                    return
                if self._receipt_epoch == epoch and self._save_epoch == snapshot_save_epoch:
                    if self._retired or not self.session_dir.is_dir():
                        if handover is not None:
                            raise FileNotFoundError(self.session_id)
                        return
                    if recovery_work is not None:
                        atomic_write_bytes(self.meta_path, json.dumps(data, ensure_ascii=False, indent=2).encode(),
                                           fsync_dir=True, refuse_symlink=True, temporary_dir=recovery_work)
                    else:
                        atomic_write_json(self.meta_path, data)
                    if handover is not None:
                        self.handed_to = handover
                    self._published_save_epoch = save_epoch
                    try:
                        self._drop_assembled_parts(saved_assembled, saved_index)
                    except Exception:
                        pass
                    break
            # A receipt or a newer save arrived while this snapshot was built.
            # Refresh receipt/stop fields and retry instead of publishing a stale
            # snapshot (which would move the received count backwards, #299)
            # or dropping the save (which would lose a mandatory memo edit
            # when no newer publication supersedes it). Release _save_lock
            # before refreshing under _lock so ingestion can still proceed.
            with self._lock:
                snapshot_save_epoch = self._save_epoch
                stop_data = self._stop_metadata()
                epoch = self._receipt_epoch
                saved_assembled = self.assembled_seq
                saved_received = self.chunks_received
                saved_index = dict(self.chunk_index)
            data.update(stop_data)
            data["chunks_received"] = saved_received
            data["chunk_index"] = saved_index
            data["assembled_seq"] = saved_assembled
        published_epoch = epoch
        with self._lock:
            if self._receipt_epoch == published_epoch:
                self._receipts_unsaved = False
        if notify:
            self._announce()

    def _announce(self) -> None:
        """열린 화면들에 보이는 상태가 바뀌었으면 알린다(바뀐 게 없으면 아무것도 보내지 않는다)."""
        if (pending := _pending_live_updates.get()) is not None:
            pending.add(self)
            return
        try:
            live.HUB.session_changed(live.summary_of(self))
        except Exception:
            pass

    def _shown_silence_sec(self) -> float:
        """화면에 보일 수신 없음 시간. 클라우드 녹음은 가져오기 소식이 있으면 클라우드 기준이다."""
        quiet = self.cloud_quiet_sec() if self.recording_relay == "cloud" else None
        return self.audio_silence_sec() if quiet is None else quiet

    def _live_fields(self) -> Dict[str, Any]:
        with self._lock:
            recording = self.status == "recording"
            return {
                "owner": self.owner,
                "owner_name": self.owner_name,
                "stopped_by": self.stopped_by,
                "finalized_by": self.finalized_by,
                "stopped_by_owner": self.stopped_by_owner(),
                "finalize_received_open": self.finalize_received_open(),
                "received_chunks": len(self.chunk_index or {}),
                # Large receipt indexes are checkpointed lazily; display counters
                # must still describe the current in-memory recording (#444).
                "chunks_received": self.chunks_received,
                "bytes_written": self.bytes_written,
                "assembled_seq": self.assembled_seq,
                "prepared_by": self.prepared_by,
                **({"handed_to": self.handed_to} if self.handed_to else {}),
                "last_audio_at": self.last_audio_at,
                # 서버 시계로 잰 값이라 보는 기기의 시계가 틀려도 맞다.
                "audio_silence_sec": (round(self._shown_silence_sec())
                                      if recording and self.recording_source == "portal_recording" else None),
                "recording_stalled": self.recording_stalled(),
                "paused_end_allowed": self.paused_end_allowed(),
                "recording_relay": self.recording_relay,
                "recording_finish_requested": self.finish_meeting().recording_finish_requested or None,
                "recording_finish_pending": self.recording_finish_pending(),
                "recording_upload_complete": self.recording_upload_complete(),
                "recording_finish_main_unverified": self.recording_finish_unverified,
                "device_recovery": self.device_recovery or None,
                "recording_finish_acknowledged": self.recording_finish_acknowledged,
                "recording_finish_unverified": self.recording_finish_unverified or any(
                    source.get("recording_finish_unverified") for source in self.backup_sources),
                "backup_sources": [
                    {**source, "finish_pending": not source.get("upload_complete")}
                    if self.recording_finish_request_active() and source.get("status") == "recording" else source
                    for source in self.backup_sources
                ],
                # 일시정지(2026-10-18): 녹음 기기가 멈춰 두었다. 한도(RECORDING_PAUSE_MAX_SEC)를 넘기면 False로 돌아가 끊김으로 본다.
                "paused": self.paused_now(),
                "paused_since": self.paused_since if recording else None,
                **self._relay_fields(),
            }

    def _relay_fields(self) -> Dict[str, Any]:
        """클라우드로 녹음한 세션이 서버로 옮겨지는 진행(가져오기가 알려 준 값). 소식이 없으면 키를 내지 않는다."""
        info = self.relay_progress if self.recording_relay == "cloud" else None
        if not info:
            return {}
        return {"relay_behind_parts": info["behind_parts"], "relay_sealed": info["sealed"],
                "relay_seen_at": info["seen_at"]}

    def to_dict(self, *, include_chunk_index: bool = True) -> Dict[str, Any]:
        # 손상 세션(#35)은 저장 파일을 다시 읽지 않는다. 읽히더라도 복원에
        # 실패한 내용이라, 목록에는 폴더 이름의 식별자와 손상 표시만 낸다.
        if self.meta_path.exists() and not self.metadata_damaged:
            try:
                data = json.loads(read_session_text(self.meta_path, encoding="utf-8"))
                if isinstance(data, dict):
                    data.pop("deleted_at", None)
                    data.pop("record_press", None)
                    data.pop("purge_after", None)
                if "index" not in data:
                    # 기존 세션(색인 필드 도입 전 metadata.json)은 읽을 때만
                    # 계산해 채운다 — 파일에 쓰는 것은 다음 저장 때다 (§9.1).
                    data["index"] = self.compute_index()
                if "venue" not in data:
                    # 장소 입력 도입 전 세션은 빈 값으로 둔다(회귀: 키 없음 취급).
                    data["venue"] = getattr(self, "venue", "") or ""
                if "meeting_time" not in data:
                    data["meeting_time"] = getattr(self, "meeting_time", "") or ""
                if "info_changes" not in data:
                    data["info_changes"] = list(getattr(self, "info_changes", []))
                if "author_model" not in data:
                    # 작성 모델 선택 도입 전 세션은 spark(기본)로 둔다.
                    data["author_model"] = getattr(self, "author_model", "") or "spark"
                if "audience" not in data:
                    # 공유 대상 도입 전 세션은 빈 값으로 둔다(회귀: 키 없음 취급).
                    data["audience"] = getattr(self, "audience", "") or ""
                if "recording_issues" not in data:
                    # 문제 기록 도입 전 세션은 비어 있다(회귀: 키 없음 취급).
                    data["recording_issues"] = clean_recording_issues(
                        getattr(self, "recording_issues", []))
                # 진행단계 버킷은 판정 정본(session_status_bucket)에서 그때그때
                # 계산한다 — 저장된 값이 아니라 현재 단계의 파생값이다.
                data["status_bucket"] = session_status_bucket(self)
                data["note_revision"] = self.note_revision
                data["speech_language"] = self.speech_language
                data.update(self._live_fields())
                data["chunk_index_partial"] = len(data.get("chunk_index") or {}) != data["received_chunks"]
                if not include_chunk_index:
                    # List/job/event payloads carry counts only (#556): the full
                    # per-chunk receipt index would grow every list fetch with
                    # recording length. Detail callers keep the default True.
                    data.pop("chunk_index", None)
                    data["chunk_index_omitted"] = True
                data["title"] = self.display_title()
                data["notes_count"] = self.timestamped_notes_count() + self.memo_blocks_count()
                data["timestamped_notes_count"] = self.timestamped_notes_count()
                data["memo_blocks_count"] = self.memo_blocks_count()
                data["playback_ready"] = self.playback_ready()
                return data
            except Exception:
                pass
        return {
            "session_id": self.session_id,
            "note_revision": self.note_revision,
            "title": self.display_title(),
            "title_source": self.title_source,
            "title_input": self.title_input,
            "title_ui_snapshot": self.title_ui_snapshot,
            "project": self.project,
            "project_source": self.project_source,
            "project_id": self.project_id,
            **({"project_history": self.project_history} if self.project_history != [] else {}),
            "venue": self.venue,
            "agenda": self.agenda,
            "meeting_purpose": self.meeting_purpose,
            "participants_status": self.participants_status,
            "author_model": self.author_model,
            "speech_language": self.speech_language,
            "status": self.status,
            "metadata_damaged": bool(self.metadata_damaged),
            "stop_reason": getattr(self, "stop_reason", "manual"),
            "recording_limits": recording_limits(),
            "trim_info": getattr(self, "trim_info", {}),
            "transcribe_status": self.transcribe_status,
            "meeting_date": self.meeting_date,
            "meeting_date_source": getattr(self, "meeting_date_source", "") or "",
            "meeting_time": self.meeting_time,
            "meeting_time_source": self.meeting_time_source,
            "info_changes": list(self.info_changes),
            "doc_profile": self.doc_profile,
            "audience": self.audience,
            "status_bucket": session_status_bucket(self),
            **self._live_fields(),
            "review_stage": self.review_stage,
            "minutes_current_version": self.minutes_current_version,
            "memo_only_rebuilt_version": getattr(self, "memo_only_rebuilt_version", None),
            "pending_questions": self.pending_questions,
            "pending_questions_version": self.pending_questions_version,
            "last_report_text": self.last_report_text,
            "last_transcript_receipt": self.last_transcript_receipt,
            "transcript_check": getattr(self, "transcript_check", {}),
            "audio_check": getattr(self, "audio_check", {}),
            "early_silence": bool(getattr(self, "early_silence", False)),
            "mic_info": getattr(self, "mic_info", {}),
            "mic_events": getattr(self, "mic_events", []),
            "audio_segments": list(getattr(self, "audio_segments", [])),
            "transcript_ack": getattr(self, "transcript_ack", {}),
            "recording_issues": clean_recording_issues(
                getattr(self, "recording_issues", [])),
            "index": self.compute_index(),
            "audio_file": str(self.audio_path.resolve()),
            "effective_audio_file": str(self.effective_audio_path(build=False).resolve()),
            "playback_ready": self.playback_ready(),
            "notes_file": str(self.notes_path.resolve()),
            "bundle_file": str(self.bundle_path.resolve()),
            "canonical_raw_path": self.canonical_raw_path,
            "canonical_wiki_path": self.canonical_wiki_path,
            "canonical_written": self.canonical_written,
            "canonical_raw_path": self.canonical_raw_path,
            "canonical_wiki_path": self.canonical_wiki_path,
            "canonical_written": self.canonical_written,
            "duration_seconds": self.duration_seconds,
            "duration_formatted": format_seconds_to_time(self.duration_seconds),
            "recording_source": self.recording_source,
            "time_zone": self.time_zone,
            "recording_started_at": self.recording_started_at,
            "source_file_modified_at": self.source_file_modified_at,
            "audio_creation_time": self.audio_creation_time,
            "chunks_received": self.chunks_received,
            "bytes_written": self.bytes_written,
            "bytes_formatted": format_bytes(self.bytes_written),
            "audio_damaged": self.audio_damaged or "",
            "notes_count": self.timestamped_notes_count() + self.memo_blocks_count(),
            "timestamped_notes_count": self.timestamped_notes_count(),
            "memo_blocks_count": self.memo_blocks_count(),
            "transcribe_cli_dry_run": self.get_transcribe_cli(dry_run=True),
            "transcribe_cli": self.get_transcribe_cli(dry_run=False),
        }


def _metadata_less_audio_bytes(s_dir: Path) -> int:
    """Total bytes of audio evidence in a dir without metadata.json (audio* + chunks)."""
    total = 0
    try:
        for child in s_dir.iterdir():
            if child.is_file() and child.name.startswith("audio"):
                try:
                    total += child.stat().st_size
                except OSError:
                    pass
    except OSError:
        return 0
    try:
        chunks = s_dir / "chunks"
        if chunks.is_dir():
            for child in chunks.iterdir():
                if child.is_file():
                    try:
                        total += child.stat().st_size
                    except OSError:
                        pass
    except OSError:
        pass
    return total


# Defined in later parts that import this one; bound after every definition above.
from .manager import SessionDamagedError, session_status_bucket  # noqa: E402
