"""RecordingServer: the recording service and its jobs."""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from copy import deepcopy
from dataclasses import replace
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Dict
from typing import List
from typing import NamedTuple
from typing import Optional
from typing import Tuple

from .. import access, prior_minutes, search_scope
from .. import meeting_info
from ..failure_cause import safe_to_show, public_error, stored_error_for_reply, user_facing_error
from ..fileio import _is_link, atomic_write_bytes, read_session_bytes, read_session_text, remove_folder, require_session_folders
from ..job import AUTHOR_ONLY_KINDS
from ..job import JobStore
from ..job import PAID_MODEL_LOCK
from ..job import SessionLock
from ..job import SingleJobRunner
from ..job import TRANSCRIBE_PROGRESS_ENV
from ..job import _artifact_minutes_index
from ..job import _load_minutes_index
from ..job import append_chat_message
from ..job import atomic_write_json
from ..job import build_authoring_argv
from ..job import build_authoring_runner
from ..job import build_claude_authoring_argv
from ..job import build_revise_message
from ..job import call_paid_model
from ..job import collect_minutes_outputs
from .. import glossary_layers
from ..job import harvest_user_edit_glossary
from ..job import is_user_edit_record
from ..job import job_lane_for
from ..job import next_minutes_version
from ..job import normalize_doc_profile
from ..job import read_declared_pending_questions
from ..job import read_transcribe_progress
from ..job import register_skill_outputs
from ..job import reference_sources_by_version
from ..job import save_user_edit_version
from ..job import sha256_text
from ..job import skill_version_digest
from ..job import transcribe_progress_path
from ..job import user_revise_requests
from ..job import validate_minutes_text
from ..mcp_context import authoring_reference, is_status_only
from ..meeting_purpose import clean_purpose
from .. import press as presses
from .. import reference_consent
from .. import text_authoring
from ..source_writer import ToolRun
from ..authoring_choices import CHOOSE_AI, Choice, may_send_sources, refusal, resolve, runner_for, writer_for
from ..text_runner import TextRunner
from ..transcribe import receipt_engine_matches
from ..meeting_purpose import purpose_clause
from ..minutes_header import apply_info_header, participant_lines
from ..minutes_artifacts import MinutesArtifacts, artifact_text, bind_minutes
from ..model_guard import guard_model_inputs
from ..pretranscribe import PretranscribeWorker
from ..pretranscribe import pretranscribe_enabled
from ..speech_languages import clean_meeting_language, normalize_meeting_language
from .meeting_paths import AUDIO_CHECK_START_DELAY_SEC, AWAITING_SWEEP_INTERVAL_SEC, SILENT_AUDIO_CHAT, prepare_weekly_plan_input, session_meeting_meta
from .manager import DAMAGED_SESSION_ERROR, SessionDamagedError, SessionManager
from .config import _transcriber, log, transcribe_command, transcribe_engine_args, transcribe_engine_for
from .config import manual_trash_purge_enabled
from .session import EventBroadcaster, RecordingSession
from .inputs import (_transcript_base_is_torn, _transcript_bundle_data, parse_participants_from_minutes,
                     roster_signature, edited_roster, saved_roster, same_roster_tail)
from .inputs import CLOUD_ERASE_FILE, RESTORE_RETENTION_FILE, _TRASH_DIR_TS_RE, TRASH_RETENTION_DAYS, _TRASH_LOCK, _completed_memo_only_replacement, _trash_deletion_time, begin_memo_only, prepare_memo_only_bundle, refresh_session_inputs_bundle, session_has_memo_inputs, session_inputs_bundle_is_complete, silent_legacy_bundle_error, sweep_merge_workdirs, sweep_orphan_upload_temps, sweep_stale_memo_archives, sweep_superseded_archives
from .transcript_publish import begin_publication, discard_publication, recover_publications, restore_publication
from .transcribing import TranscribeCancelled, TranscribeStalled, _run_cancellable, classify_transcribe_failure, transcribe_failure_next_step, transcribe_stall_seconds, transcribe_timeout_for, write_transcribe_log
from .pipeline import _build_execution_trace, _collect_authoring_result, _reset_pending_questions, _run_review_pass, _session_extra_inputs, _simulated_pipeline_result, judge_unfinished, trigger_meeting_pipeline_integration
from .rebuild import project_identity, source_rebuild_inputs, usable_transcript_id
from .mcp_attempt import McpAuthoringAttempt
from .audio import _format_range_time, apply_transcript_audio_issues, describe_low_transcript, describe_mic_cause


_CHAT_QUESTION_FROM_UNRECORDED_RUN = re.compile(r"^질문: .*?\n(?=답변: )", re.MULTILINE | re.DOTALL)


def _drop_source_questions(choice: Choice, session: RecordingSession, prior: Dict[str, Any],
                           version: Optional[int], meeting_meta: Dict[str, Any]) -> bool:
    if choice.places is not None or choice.may_send_sourced_text:
        return False
    recorded = reference_sources_by_version(session.session_dir / "minutes")
    if choice.tools is None and not any(recorded.values()):
        return False
    meeting_meta["user_requests"] = [
        _CHAT_QUESTION_FROM_UNRECORDED_RUN.sub("", text)
        for text in meeting_meta["user_requests"]]
    used = [prior.get("reference_sources"), *([recorded.get(version)] if version else [])]
    if not any(used) and (choice.tools is None or None not in used):
        return False
    meeting_meta["confirmed_answers"] = [
        {"answer": item["answer"]} for item in meeting_meta["confirmed_answers"]
        if isinstance(item, dict) and item.get("answer")]
    prior_may_carry_sources = True
    return prior_may_carry_sources


def _asked_by(record: Dict[str, Any], requester: Optional[Dict[str, Any]]) -> bool:
    asked = (record.get("request") or {}).get("requested_by") or {}
    return not access.enabled() or asked.get("id") == (requester or {}).get("id")


def _without_conversation(result: Dict[str, Any]) -> Dict[str, Any]:
    kept = {key: value for key, value in result.items() if key != "opencode_session"}
    if isinstance(kept.get("pending_resume"), dict):
        kept["pending_resume"] = {**kept["pending_resume"], "opencode_session": None}
    return kept


def _restore_target_missing(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _empty_damaged_entry(folder: Path) -> bool:
    try:
        for child in folder.iterdir():
            if child.name in ("inputs", "minutes"):
                return False
            if child.name.startswith("audio") and child.lstat().st_size:
                return False
            if child.name == "chunks":
                if _is_link(child.lstat()) or any(part.lstat().st_size for part in child.iterdir()):
                    return False
    except OSError:
        return False
    return True


_REVIEW_SOURCE_CHANGED = "요청 뒤 판본이 바뀌었습니다. 최신 판본을 다시 확인하세요."
_REVIEW_SOURCE_UNREADABLE = "작성본 파일을 읽을 수 없습니다."


class _ReviewSource(NamedTuple):
    base_version: int
    source_registration: str
    source_sha: str
    registered_sha: str

    def request_fields(self) -> dict:
        if self.source_registration == "index_only":
            return {"base_version": self.base_version, "source_sha": self.source_sha}
        return self._asdict()

    def matches_request(self, request: dict) -> bool:
        return (type(request.get("base_version")) is int
                and all(request.get(key) == value for key, value in self.request_fields().items())
                and (self.source_registration != "index_only"
                     or ("source_registration" not in request and "registered_sha" not in request)))

    def matches_interrupted_request(self, request: Any) -> bool:
        if not isinstance(request, dict) or request.get("kind") != "review_only":
            return True
        if type(request.get("base_version")) is not int:
            return False
        if request["base_version"] != self.base_version:
            return True
        if "source_registration" not in request and "registered_sha" not in request:
            return request.get("source_sha") == self.source_sha
        return self.matches_request(request)


def _review_source_registration(record: dict) -> str:
    if "origin" in record and not is_user_edit_record(record):
        return ""
    if "files" not in record:
        return "local" if "origin" not in record else ""
    files = record["files"]
    if not isinstance(files, list):
        return ""
    names = set()
    for item in files:
        if not isinstance(item, dict):
            return ""
        name = item.get("name")
        if not isinstance(name, str) or name in names:
            return ""
        if name == "minutes.md":
            if item.get("kind") != "main" or item.get("sha256") != record.get("sha256"):
                return ""
        elif item.get("kind") != "external":
            return ""
        elif "origin" not in record:
            digest = item.get("sha256")
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                return ""
        names.add(name)
    if "minutes.md" not in names:
        return ""
    return "user_edit" if is_user_edit_record(record) else "skill"


class RecordingServer:
    """Session manager, event broadcaster and jobs that a host serves over its own HTTP routes."""

    rebuilds_inputs_bundle = True

    takes_press = True
    always_needs_press = True
    pretranscribes = True
    reads_local_receipts = False

    def __init__(
        self,
        host: str,
        port: int,
        recordings_dir: Path,
        authoring_runner: Any = None,
        bind: bool = False,
    ):
        # `host`, `port` and `bind` stay because hosts pass them.
        if bind:
            raise ValueError("RecordingServer does not listen; serve it with a host such as realminute.teamserver")
        self.recordings_dir = recordings_dir
        self.job_store = JobStore(recordings_dir / "_jobs")
        recover_publications(recordings_dir, self.job_store)
        self.session_manager = SessionManager(base_dir=recordings_dir)
        glossary_layers.start(recordings_dir)
        from .backups import open_manager as _open_backups
        self.backup_manager = _open_backups(recordings_dir, self.session_manager)  # 예비 녹음(#314)
        self.broadcaster = EventBroadcaster()
        self.caption_input = None
        self._owned_caption_provider = None
        self._owned_caption_translator = None
        self._caption_error = None
        self._caption_translate_error = None
        self._captions_closed = False
        # 작성 실행기: 명시적 live 요청에서 지정 모델·출력 전용 권한으로 실행.
        # 기본값은 실제 어댑터이며, 테스트에서는 가짜 실행기를 주입한다.
        # 유료 호출 없이 계약만 검증하려면 dry-run을 사용한다.
        # 실행 경로는 `MINUTES_RUNNER` 스위치가 고른다 (기본 server = 상주형).
        self.authoring_runner = authoring_runner if authoring_runner is not None else build_authoring_runner()
        self._owned_authoring_runner = self.authoring_runner if authoring_runner is None else None
        # 백그라운드 단일 작업 실행기 + 재시작 복구 (유실·덮어쓰기 방지)
        # 답변 재개 접수와 취소 발행의 직렬화 잠금 (#182): 취소가 실행기
        # 플래그를 세우고 `cancelled`를 기록하는 사이 재개가 플래그를 지우면
        # 취소된 턴이 그대로 다시 시작된다. 플래그 세움·지움과 단계 전이를
        # 같은 잠금 아래에 둬 현행 취소를 묵은 플래그로 오인하지 않게 한다.
        # 오래 도는 작성 자체는 잠금 밖에서 돌아 취소가 멈추지 않는다.
        self._minutes_cancel_lock = threading.Lock()
        self._mcp_attempts: Dict[str, McpAuthoringAttempt] = {}
        self._mcp_searches: set[str] = set()
        self._mcp_workspace_root = McpAuthoringAttempt.workspace_root(recordings_dir)
        reference_consent.revoke_all_tickets(self.session_manager.base_dir)
        self.job_runner = SingleJobRunner(self.job_store)
        self.session_manager._session_running = self.job_runner.session_running
        self.require_press = self.takes_press and self.always_needs_press
        self._record_presses: Dict[str, frozenset] = {}
        for record in self.job_store.recover_incomplete(reason="서버 재시작"):
            try:
                self._keep_interrupted_minutes(record)
            except Exception:
                log.exception("중단된 작성 산출물 등록 실패: %s", record.get("job_id"))
        self._mark_interrupted_authoring()
        self._release_stale_authoring()
        self._auto_retry_interrupted_transcribe()
        self._closing = False
        self._maintenance_stop = threading.Event()
        # 끊김 알림 latch(#626): 이미 알린 끊김은 다시 알리지 않는다. 회복·종료 때 푼다.
        self._stalled_notified: set = set()
        # 답변 대기 sweeper: 만료된 대기를 기본값으로 자동 재개한다.
        # 데몬 스레드라 프로세스 종료와 함께 끝나고, 테스트용 임시 디렉터리에서는
        # 만료 기록이 없어 무동작이다.
        self._sweep_thread = threading.Thread(target=self._sweep_loop, daemon=True)
        self._sweep_thread.start()
        self._audio_check_thread = threading.Thread(target=self._audio_check_first_pass, daemon=True)
        self._audio_check_thread.start()
        # 녹음 중 선전사(MINUTES_PRETRANSCRIBE, 기본 켬): 다 찬 청크를 마치기 전에 받아 적어 둔다.
        self.pretranscriber = PretranscribeWorker(
            self.session_manager, self.job_store, recordings_dir, _transcriber, transcribe_engine_for,
            may_send=lambda session: self.record_may_send(session.session_id, presses.VOICE))
        if self.pretranscribes and pretranscribe_enabled():
            try:
                _compatible = bool(getattr(_transcriber(), "PRETRANSCRIBE_COMPATIBLE", False))
            except Exception:
                _compatible = False
            if _compatible:
                self.pretranscriber.start()
            else:
                log.warning("pretranscribe is off: transcriber module does not declare PRETRANSCRIBE_COMPATIBLE")
        self._open_owned_captions()

    def note_record_press(self, session_id: str, shown: Any) -> None:
        places = frozenset(presses.shown_places(shown) or ())
        self._record_presses[session_id] = places
        try:
            session = self.session_manager.get_session_for_write(session_id)
        except SessionDamagedError:
            return
        if session is None or session.record_press == sorted(places):
            return
        try:
            with session._lock:
                session.record_press = sorted(places)
                session._save_metadata()
        except OSError:
            log.warning("recording press not saved for %s", session_id, exc_info=True)

    def record_may_send(self, session_id: str, place: str) -> bool:
        if not self.require_press:
            return True
        places = self._record_presses.get(session_id)
        if places is None:
            session = self.session_manager.sessions.get(session_id)
            places = session.record_press if session is not None else ()
        return place in places

    def record_places(self) -> list[str]:
        places = {presses.VOICE} if self.pretranscribes and pretranscribe_enabled() else set()
        if self.caption_input is not None:
            places.update((presses.CAPTIONS, presses.TRANSLATION))
        return sorted(places)

    def _refusal(self, session: RecordingSession, shown: Any, *, write: bool = True,
                 transcribe: bool = False, choice: Optional[Choice] = None,
                 account_id: Optional[str] = None) -> Optional[str]:
        return presses.refusal(session.session_dir.parent, session.author_model, shown,
                               write=write, transcribe=transcribe, required=self.require_press,
                               choice=choice, press_only_to_send=self.always_needs_press, account_id=account_id)

    def finish_refusal(self, session: RecordingSession, shown: Any,
                       account_id: Optional[str] = None) -> Optional[str]:
        chosen = resolve(session.session_dir.parent, session.author_model, account_id)
        return self._refusal(session, shown, write=chosen is None or chosen.id != "none",
                             transcribe=True, account_id=account_id)

    @staticmethod
    def _note_press(session: RecordingSession, press: Any) -> None:
        yes = isinstance(press, dict) and press.get("excerpts") is True
        shown = press.get("excerpts_for") if yes else None
        session.excerpts_yes_for = shown if isinstance(shown, str) else ""

    def _refuse_job(self, job_id: str, session: RecordingSession, message: str) -> None:
        self.job_store.update(job_id, stage="failed", error=message)
        self._drop_ack_of_ended_job(job_id, session)
        self._chat(session, "system", "error", message, job_id=job_id)

    def _effective_reference_choice(
        self,
        choice: Optional[Choice],
        *,
        allow_excerpts: Optional[bool],
        reference_proof: Optional[Any],
        review_only: bool = False,
        job_id: str = "",
        session_id: str,
    ) -> Tuple[Optional[Choice], bool, List[str]]:
        if choice is None:
            return choice, False, []
        if not reference_consent.supports_reference_consent(choice.id):
            places = sorted(presses.writer_places(choice.id)) if choice.places is None else []
            if may_send_sources(
                    self.session_manager.base_dir, choice, reference_proof, places, session_id=session_id):
                return replace(choice, legacy_reference_confirmed=True), False, places
            return choice, False, []
        mcp_mode = reference_consent.uses_mcp_tools(choice.id)
        places = sorted(
            choice.places if choice.places is not None
            else presses.review_places(choice.id) if review_only else presses.writer_places(choice.id)
        )
        root = self.session_manager.base_dir
        if allow_excerpts is False or not choice.excerpts:
            return replace(choice, excerpts=False, tools=ToolRun(root, choice.id, None, job_id, choice.account_id)), mcp_mode, []
        if may_send_sources(root, choice, reference_proof, places, session_id=session_id):
            if mcp_mode:
                return replace(choice, tools=ToolRun(root, choice.id, reference_proof, job_id, choice.account_id)), True, places
            return replace(choice, legacy_reference_confirmed=True), False, places
        return replace(choice, excerpts=False), mcp_mode, []

    def _reference_blocked(self, choice: Optional[Choice], **consent: Any) -> str:
        return reference_consent.blocked_run(self._effective_reference_choice(choice, **consent)[0])

    def _consent_gate(self, session: RecordingSession, choice: Optional[Choice],
                      proof: Optional[Any], places: List[str]) -> Callable[[], Optional[str]]:
        def gate() -> Optional[str]:
            root = self.session_manager.base_dir
            if places and not may_send_sources(
                    root, writer_for(root, choice.id, choice.account_id), proof, places, session_id=session.session_id):
                return reference_consent.WITHDRAWN
            return None

        return gate

    def _review_gate(self, session: RecordingSession, press: Optional[Dict[str, Any]], choice: Optional[Choice],
                     proof: Optional[Any], places: List[str], account_id: Optional[str]) -> Callable[[], Optional[str]]:
        consent = self._consent_gate(session, choice, proof, places)
        return lambda: consent() or self._refusal(session, press, account_id=account_id)

    def _hold_for_low_transcript(self, job_id: str, session: RecordingSession) -> bool:
        """Warn and continue with usable partial text; hold only an empty transcript.

        A failed density measurement alone cannot prove there is no usable content.
        """
        receipt = getattr(session, "last_transcript_receipt", None) or {}
        engine = receipt.get("engine", "transcribe")
        usable = False
        read_bundle = False
        try:
            bundle_path = session.session_dir / "transcription_bundle.json"
            bundle_bytes = read_session_bytes(bundle_path)
            data = json.loads(bundle_bytes.decode("utf-8"))
            bundle_sha256 = hashlib.sha256(bundle_bytes).hexdigest()
            segments = data.get("segments") or []
            usable = any(isinstance(segment, dict) and str(segment.get("text") or "").strip()
                         for segment in segments)
            read_bundle = True
            transcript_density = _transcriber().transcript_density
            check = transcript_density(
                segments, session.effective_audio_path(),
                session.duration_seconds or None)
        except Exception:
            check = None
        if read_bundle and not usable:
            if check:
                check = dict(check, low=True,
                             reasons=[*(check.get("reasons") or []), "empty"])
            else:
                check = {"low": True, "reasons": ["empty"], "windows": [],
                         "per_min": None, "active_min": 0.0, "chars": 0}
        if not check:
            return False
        check = dict(check, engine=engine, audio_sha256=receipt.get("audio_sha256"),
                     bundle_sha256=bundle_sha256,
                     speech_language=getattr(session, "speech_language", "ko"),
                     at=datetime.datetime.now().isoformat())
        prev = getattr(session, "transcript_check", None) or {}
        # 사용자가 "그대로 작성"을 고른 전사(음성 해시·엔진)는 보류하지 않고 이어 쓴다.
        ack = getattr(session, "transcript_ack", None) or {}
        if ack and (ack.get("engine") or "transcribe") == engine \
                and ack.get("audio_sha256") == receipt.get("audio_sha256"):
            if not ack.get("bundle_sha256") or ack.get("bundle_sha256") == bundle_sha256:
                # 승인은 한 번만 쓴다. acknowledged는 승인 없는 재시도가
                # 중복 실패로 닫히지 않고 다시 보류되어 묻게 한다.
                session.transcript_ack = {}
                session.transcript_check = dict(check, acknowledged=True)
                session._save_metadata()
                return False
        # 같은 녹음·같은 전사로 다시 시도해 또 보류되는 반복은 없앤다:
        # 내용이 바뀌지 않았으면 같은 보류를 다시 세우지 않고 실패로 알린다.
        # 실제 보류(쓸 내용 없는 비어 있음)에만 적용한다: 분량이 적어도 쓸
        # 내용이 있어 이어 쓴 전사(low=true·usable=true)는 다시 써도 된다.
        current_usable = any(isinstance(segment, dict) and str(segment.get("text") or "").strip()
                             for segment in data.get("segments") or []) \
            and "no_speech" not in (check.get("reasons") or [])
        if check.get("low") and not current_usable \
                and prev.get("low") and not prev.get("usable") \
                and not prev.get("acknowledged") \
                and prev.get("audio_sha256") == receipt.get("audio_sha256") \
                and prev.get("engine") == engine \
                and (not prev.get("bundle_sha256") or prev.get("bundle_sha256") == bundle_sha256):
            error = ("같은 녹음으로 다시 시도했지만 내용이 바뀌지 않아 다시 보류하지 않았습니다. "
                     "녹음에서 들을 말을 찾지 못했습니다. 보류를 취소하고 녹음만 남기거나, "
                     "메모가 있으면 메모만으로 작성하세요.")
            session.transcript_check = check
            session.review_stage = "failed"
            session._save_metadata()
            self.job_store.update(job_id, stage="failed", error=error,
                                  result={"transcript_check": check})
            self._chat(session, "system", "error", error, job_id=job_id)
            self.broadcaster.broadcast("transcribe_status", {
                "session_id": session.session_id, "status": "failed",
                "job_id": job_id, "message": error,
            })
            return False
        session.transcript_check = check
        if not check.get("low"):
            issues = [item for item in (getattr(session, "recording_issues", []) or [])
                      if not isinstance(item, dict) or item.get("kind") != "transcript_low"]
            if len(issues) != len(getattr(session, "recording_issues", []) or []):
                session.recording_issues = issues
            session._save_metadata()
            return False
        usable = current_usable
        check["usable"] = usable
        # Keep writing from usable text, with explicit missing ranges.
        low_windows = [w for w in check.get("windows") or [] if w.get("low")]
        issue_ranges = [
            [_format_range_time(float(w.get("start_sec") or 0.0)),
             _format_range_time(float(w.get("end_sec") or 0.0))]
            for w in low_windows[:20]]
        per_min = check.get("per_min")
        session.add_recording_issue(
            "transcript_low", label="전사 분량 부족",
            detail=(f"전사된 분량이 적습니다(말소리 1분당 {per_min}자)." if per_min is not None
                    else "전사된 분량이 적습니다."),
            ranges=issue_ranges,
            fallback="사용 가능한 전사 내용으로 회의록 작성을 계속합니다." if usable else "",
            outcome="partial" if usable else "unresolved")
        if usable:
            self._chat(session, "system", "stage",
                       "사용 가능한 전사 내용으로 회의록 작성을 계속합니다.",
                       job_id=job_id)
            return False
        session.review_stage = "transcript_low"
        session._save_metadata()
        message = describe_low_transcript(check)
        # 말소리가 거의 없으면(30초 미만) 유력한 원인을 한 줄로 붙인다(#217).
        try:
            active_min = float(check.get("active_min") or 0.0)
        except (TypeError, ValueError):
            active_min = 0.0
        if active_min < 0.5:
            cause = describe_mic_cause(
                getattr(session, "mic_info", {}) or {},
                getattr(session, "mic_events", []) or [])
            if not cause and (getattr(session, "audio_check", {}) or {}).get("silent"):
                cause = ("녹음 파일에 소리가 전혀 없습니다. "
                         "녹음한 PC의 마이크 음소거·입력 장치·마이크 권한을 확인하세요.")
            if cause:
                message = f"{message} 유력한 원인: {cause}"
        self.job_store.update(job_id, stage="transcript_low",
                              result={"transcript_check": check})
        self._chat(session, "system", "error", message, job_id=job_id)
        self.broadcaster.broadcast("transcribe_status", {
            "session_id": session.session_id, "status": "transcript_low",
            "job_id": job_id, "message": message,
        })
        return True

    def _verified_transcript_available(
        self, session: RecordingSession, *, author_only: bool = False, account_id: Optional[str] = None,
    ) -> bool:
        """검증된 전사 산출물이 있으면 True: 음성 해시(+live 영수증) 기준.

        결함 6 최소 수정: 전사 재사용 판정을 음성 해시 기준으로 분리한다.
        메모·첨부·프로젝트 변경은 전사 재실행 사유가 아니다 — 메모·자료만
        바뀌면 기존 전사를 재사용해 작성 단계부터 재개한다. 음성이 바뀌었을
        때만 전사를 다시 실행한다. 영수증에 남는 메모·번들 해시는 provenance
        기록용으로만 유지하고 판정에 쓰지 않는다.
        """
        receipt = getattr(session, "last_transcript_receipt", None) or {}
        if receipt.get("mode") != "live":
            return False
        # Legacy LLM receipts were produced only for Korean + Mongolian.
        engine = receipt.get("engine", "transcribe")
        receipt_language = normalize_meeting_language(
            receipt.get("speech_language") or ("ko-mn" if engine == "llm" else "ko"))
        if engine != transcribe_engine_for(receipt_language) and not (
                getattr(self, "reads_local_receipts", False)
                and receipt_engine_matches(engine, self.engine_for(receipt_language, account_id))):
            return False
        accepted_language = receipt.get("adopted_speech_language") or receipt_language
        if not author_only and accepted_language != normalize_meeting_language(
                getattr(session, "speech_language", "ko")):
            return False
        try:
            audio_hash = hashlib.sha256(
                read_session_bytes(session.effective_audio_path())).hexdigest()
            transcript_json = session.session_dir / "transcription_bundle.json"
            if not transcript_json.is_file():
                return False
            if author_only and not usable_transcript_id(session):
                return False
        except Exception:
            return False
        return audio_hash == receipt.get("audio_sha256")

    def transcribe_command(self) -> List[str]:
        return transcribe_command()

    def engine_args(self, language: str, account_id: Optional[str] = None) -> List[str]:
        return transcribe_engine_args(language)

    def engine_for(self, language: str, account_id: Optional[str] = None) -> str:
        return transcribe_engine_for(language)

    def transcribe_env(self, account_id: Optional[str] = None) -> Dict[str, str]:
        return {}

    def _run_dryrun_simulation(
        self,
        job_id: str,
        session: RecordingSession,
        profile: Optional[Dict[str, Any]],
        meeting_date: Optional[str],
    ) -> None:
        """dry-run: 세션 live 상태를 바꾸지 않고 모의 결과만 기록한다.

        전사 subprocess는 simulated 출력 경로로만 실행한다. 세션 메타데이터
        저장·영수증·판본·검토 단계 갱신을 하지 않는다.
        """
        sim_bundle = session.session_dir / "simulated_input_bundle.md"
        sim_json = session.session_dir / "simulated_transcription.json"
        self.broadcaster.broadcast("transcribe_status", {
            "session_id": session.session_id,
            "status": "transcribing",
            "mode": "dry-run",
            "job_id": job_id,
            "message": "Phase 1 Gemini Transcribe dry-run 실행 시작...",
        })

        session.check_transcription_audio()
        cmd = [
            *self.transcribe_command(),
            "transcribe",
            "--audio", str(session.effective_audio_path().resolve()),
            "--notes", str(session.session_dir.resolve() / session.notes_path.name),
            "--output-md", str(session.session_dir.resolve() / sim_bundle.name),
            "--output-json", str(session.session_dir.resolve() / sim_json.name),
            "--dry-run",
        ]
        if session.project:
            cmd.extend(["--project", session.project])
        cmd.extend(self.engine_args(getattr(session, "speech_language", ""), self._requester_id(job_id)))

        try:
            res = _run_cancellable(
                cmd, timeout=transcribe_timeout_for(session.effective_audio_path()),
                should_cancel=lambda: self._minutes_job_cancelled(job_id))
        except Exception as e:
            if self._minutes_job_cancelled(job_id):
                return
            err_msg = public_error(e)
            self.broadcaster.broadcast("transcribe_status", {
                "session_id": session.session_id,
                "status": "failed",
                "mode": "dry-run",
                "job_id": job_id,
                "returncode": -1,
                "output": err_msg,
                "message": f"dry-run 실행 중 예외 발생: {err_msg}",
            })
            self.job_store.update(job_id, stage="failed", error=err_msg)
            return

        output = res.stdout + ("\nERRORS:\n" + res.stderr if res.stderr else "")
        if res.returncode != 0:
            if self._minutes_job_cancelled(job_id):
                return
            self.broadcaster.broadcast("transcribe_status", {
                "session_id": session.session_id,
                "status": "failed",
                "mode": "dry-run",
                "job_id": job_id,
                "returncode": res.returncode,
                "output": output,
                "message": "dry-run 전사 실패",
            })
            self.job_store.update(
                job_id, stage="failed",
                error=f"dry-run 전사 실패 (returncode={res.returncode})",
                result={"output_tail": output[-2000:]},
            )
            return

        self.broadcaster.broadcast("transcribe_status", {
            "session_id": session.session_id,
            "status": "completed",
            "mode": "dry-run",
            "job_id": job_id,
            "returncode": 0,
            "output": output,
            "message": "Phase 1 Gemini Transcribe dry-run 완료",
        })
        self.broadcaster.broadcast("transcribe_completed", {
            "session_id": session.session_id,
            "mode": "dry-run",
            "job_id": job_id,
            "audio_file": str(session.audio_path.resolve()),
            "notes_file": str(session.session_dir.resolve() / session.notes_path.name),
            "bundle_file": str(session.session_dir.resolve() / sim_bundle.name),
            "project": session.project,
            "title": session.title,
            "transcript_reused": False,
            "output": output,
        })

        self.job_store.update(job_id, stage="authoring")
        try:
            bundle_content = read_session_text(sim_bundle, encoding="utf-8")
        except Exception as e:
            self.job_store.update(job_id, stage="failed", error=f"모의 번들 읽기 실패: {public_error(e)}")
            return
        pipeline_res = _simulated_pipeline_result(
            session,
            sim_bundle_path=sim_bundle,
            bundle_content=bundle_content,
            profile=profile,
            meeting_date=meeting_date,
        )
        try:
            updated = self.job_store.update(job_id, stage="simulated", result=pipeline_res)
        except Exception:
            updated = None
        if updated is None:
            try:
                self.job_store.update(job_id, stage="simulated", result=pipeline_res)
            except Exception as exc:
                self.job_store.update(job_id, stage="failed", error=f"모의 기록 저장 실패: {public_error(exc)}")
                return
        self.broadcaster.broadcast("pipeline_completed", dict(pipeline_res, job_id=job_id))

    def _clear_stale_cancel_flag(self, session: Any) -> None:
        """새 작업 시작 시 이전 취소가 남긴 실행기 취소 플래그를 지운다 (#306).

        전사 중·대기 중 취소는 작성 실행기가 플래그를 소비하지 못해 플래그가
        남고, 그러면 같은 세션의 다음 작성이 시작하자마자 조용히 중단된다.
        """
        runner = self.authoring_runner
        if hasattr(runner, "clear_cancel"):
            try:
                runner.clear_cancel(session.session_dir)
            except Exception:
                pass

    def _minutes_job_cancelled(self, job_id: str) -> bool:
        """취소된 잡인지 확인한다 — 늦게 도착한 결과가 세션에 남지 않게 한다."""
        try:
            return (self.job_store.load(job_id) or {}).get("stage") == "cancelled"
        except Exception:
            return False

    def _mcp_project_changed(self, session: Any, project: list[str] | None) -> bool:
        if project is None:
            return False
        with session._lock:
            return project_identity(session) != project

    def _drop_late_minutes_versions(
        self, session: Any, keep_versions: set, keep_current: Any,
        keep_report: str = "", keep_title: str = "", job_versions: Any = None,
    ) -> None:
        # Backfill holds edit.lock through both version and session persistence.
        # Wait for an accepted edit to finish before inspecting its directories
        # or reading the index; rejecting cleanup would leave late job results.
        lock = SessionLock(Path(session.session_dir) / "edit.lock")
        while True:
            # SessionLock.acquire creates its parent directory. Never let an
            # old cancellation callback recreate a deleted/restored meeting.
            with _TRASH_LOCK:
                if getattr(session, "_retired", False) or not Path(session.session_dir).is_dir():
                    return
                if lock.acquire():
                    break
            time.sleep(0.05)
        try:
            self._drop_late_minutes_versions_locked(
                session, keep_versions, keep_current, keep_report, keep_title,
                job_versions,
            )
        finally:
            lock.release()

    def _drop_late_minutes_versions_locked(
        self, session: Any, keep_versions: set, keep_current: Any,
        keep_report: str = "", keep_title: str = "", job_versions: Any = None,
    ) -> None:
        """취소 뒤 늦게 도착한 판본을 버리고 세션을 취소 상태로 되돌린다.

        취소 뒤에 승인된 사용자 백필 판본(origin=user_edit)은 그 잡의 산출물이
        아니므로 지우지 않는다: 작업 잠금(job.lock)을 쥔 취소 잡 말고는
        파이프라인 판본을 쓸 수 없어, 새 판본 중 사용자 판본이 아닌 것은
        취소된 잡의 늦은 결과(등록 실패 잔재 포함)다. index·현재 판본은
        살아남은 판본 기준으로 고치고, 결과 파생 필드(보고·추론 제목)는 취소
        전 값으로 되돌린다 — 단 자동 제목은 살아남은 현재 판본에서 다시
        맞춘다(사용자 수정 H1 보존).
        """
        keep_set = set(keep_versions or ())
        owned: Optional[set] = None
        if job_versions is not None:
            try:
                owned = {int(v) for v in job_versions}
            except (TypeError, ValueError):
                owned = set()
        try:
            minutes_dir = Path(session.session_dir) / "minutes"
        except Exception:
            minutes_dir = None
        dropped: set = set()
        new_current = keep_current
        try:
            if minutes_dir is not None and minutes_dir.is_dir():
                fresh: list = []
                for child in list(minutes_dir.iterdir()):
                    if not child.is_dir() or not child.name.startswith("v"):
                        continue
                    try:
                        ver = int(child.name[1:])
                    except (TypeError, ValueError):
                        continue
                    if ver not in keep_set:
                        fresh.append(ver)
                for ver in fresh:
                    if self._is_user_edit_version(minutes_dir, ver):
                        continue
                    if owned is not None and ver not in owned:
                        # 그 잡이 등록한 판본이 아닌 등록 판본은 남의 것이므로
                        # 손대지 않는다 — 미등록 잔재만 치운다.
                        if (minutes_dir / f"v{ver}" / "meta.json").is_file():
                            continue
                    try:
                        with _TRASH_LOCK:
                            if getattr(session, "_retired", False) or not Path(session.session_dir).is_dir():
                                return
                            require_session_folders(minutes_dir / f"v{ver}" / "meta.json")
                            shutil.rmtree(minutes_dir / f"v{ver}")
                            dropped.add(ver)
                    except OSError:
                        pass
            if minutes_dir is not None:
                index_path = minutes_dir / "index.json"
                if index_path.is_file():
                    try:
                        index = json.loads(read_session_text(index_path, encoding="utf-8"))
                    except (OSError, ValueError):
                        index = None
                    if isinstance(index, dict):
                        kept = []
                        for v in (index.get("versions") or []):
                            try:
                                vnum = int(v.get("version", 0)) if isinstance(v, dict) else 0
                            except (TypeError, ValueError):
                                continue
                            if isinstance(v, dict) and vnum not in dropped:
                                kept.append(v)
                        index["versions"] = sorted(
                            kept, key=lambda v: int(v.get("version", 0)))
                        try:
                            cur = int(index.get("current_version") or 0)
                        except (TypeError, ValueError):
                            cur = 0
                        if cur in dropped:
                            surviving = []
                            for v in kept:
                                try:
                                    surviving.append(int(v.get("version", 0)))
                                except (TypeError, ValueError):
                                    continue
                            cur = max(surviving) if surviving else 0
                        index["current_version"] = cur
                        new_current = cur if cur else None
                        try:
                            with _TRASH_LOCK:
                                if getattr(session, "_retired", False) or not Path(session.session_dir).is_dir():
                                    return
                                atomic_write_json(index_path, index)
                        except OSError:
                            pass
        except Exception:
            pass
        try:
            session.minutes_current_version = new_current if new_current else None
            session.review_stage = "cancelled"
            session.pending_questions = []
            session.pending_questions_version = None
            session.last_report_text = keep_report or ""
            if getattr(session, "title_source", "") != "explicit":
                # 늦은 결과가 바꾼 추론 제목을 되돌린다: 살아남은 현재 판본에서
                # 다시 맞추고(사용자 수정 H1 보존), 찾을 수 없으면 취소 전 값이다.
                inferred = session.current_minutes_title() if new_current else ""
                with session._lock:
                    session.title = inferred or keep_title or session.title
            session._save_metadata()
        except Exception:
            pass
        try:
            with _TRASH_LOCK:
                if not getattr(session, "_retired", False) and Path(session.session_dir).is_dir():
                    _reset_pending_questions(session.session_dir)
        except Exception:
            pass

    @staticmethod
    def _is_user_edit_version(minutes_dir: Path, ver: int) -> bool:
        """사용자 백필 판본인지 확인한다 (origin=user_edit 표지)."""
        try:
            meta = json.loads(
                read_session_text(minutes_dir / f"v{int(ver)}" / "meta.json", encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return bool(is_user_edit_record(meta))

    @staticmethod
    def _minutes_version_numbers(session: Any) -> set:
        """세션 minutes/에 있는 판본 번호 집합 (취소 전 스냅샷용)."""
        try:
            minutes_dir = Path(session.session_dir) / "minutes"
        except Exception:
            return set()
        numbers: set = set()
        try:
            if minutes_dir.is_dir():
                for child in minutes_dir.iterdir():
                    if child.is_dir() and child.name.startswith("v"):
                        try:
                            numbers.add(int(child.name[1:]))
                        except (TypeError, ValueError):
                            continue
        except OSError:
            pass
        return numbers

    def _reset_stage_for_new_minutes_job(self, session: Any) -> None:
        """Clear a prior terminal stage for a newly admitted minutes job (#571).

        Admission calls this before the new job is visible. Worker callers must
        hold _minutes_cancel_lock and recheck cancellation before resetting, so
        a fresh cancellation cannot be mistaken for the previous job's stage.
        """
        if getattr(session, "review_stage", "") in (
                "transcript_low", "cancelled", "failed", "unclear_retry_needed"):
            session.review_stage = "idle"
            session._save_metadata()

    def _run_transcribe_process(
        self, cmd: List[str], job_id: str, session: RecordingSession, audio: Path,
    ) -> subprocess.CompletedProcess:
        progress_path = transcribe_progress_path(session.session_dir)
        try:
            progress_path.unlink()
        except OSError:
            pass
        account_id = self._requester_id(job_id)
        key = None
        if getattr(self, "isolated_keys", False):
            additions, source = self.transcribe_launch(account_id)
            key = additions.get("GEMINI_API_KEY")
            request = (self.job_store.load(job_id) or {}).get("request") or {}
            shown = request.get("press") or {}
            expected = shown.get("voice_key_source")
            if expected is None and request.get("own_voice_at_press") is True:
                expected = "own"
            if source != (expected or ""):
                raise safe_to_show(ValueError(presses.CHANGED_PLACES if expected else presses.NEEDS_PRESS))
            if key and presses.VOICE not in (presses.shown_places(shown) or ()):
                raise safe_to_show(ValueError(presses.NEEDS_PRESS))
        else:
            additions = self.transcribe_env(account_id)
        env = {**os.environ, **additions}
        env[TRANSCRIBE_PROGRESS_ENV] = str(progress_path)
        env[glossary_layers.LAYERS_ENV] = glossary_layers.layers_env(glossary_layers.scope_for(session.session_dir))
        stop = threading.Event()
        watcher = threading.Thread(
            target=self._watch_transcribe_progress,
            args=(job_id, session, stop),
            daemon=True,
        )
        watcher.start()
        try:
            result = _run_cancellable(
                cmd,
                timeout=transcribe_timeout_for(audio, session.duration_seconds),
                env=env,
                should_cancel=lambda: self._minutes_job_cancelled(job_id),
                progress_path=progress_path,
                stall_sec=transcribe_stall_seconds(),
            )
            if key:
                result.stdout = result.stdout.replace(key, "[API key]")
                result.stderr = result.stderr.replace(key, "[API key]")
            return result
        finally:
            stop.set()
            watcher.join()

    def _publish_transcript_only(
        self, job_id: str, session: RecordingSession, bundle: bytes, transcript: bytes, receipt: dict,
    ) -> None:
        self._publish_transcript(job_id, session, bundle, transcript, receipt, local_authoring=False)

    def _publish_transcript(
        self, job_id: str, session: RecordingSession, bundle: bytes, transcript: bytes, receipt: dict,
        *, local_authoring: bool,
    ) -> None:
        journal = begin_publication(session.session_dir, job_id, local_authoring=local_authoring)
        previous = (
            session.last_transcript_receipt, session.transcribe_status,
            session.transcript_check, session.transcript_ack,
            list(getattr(session, "recording_issues", []) or []),
        )
        try:
            atomic_write_bytes(session.bundle_path, bundle, fsync_dir=True)
            atomic_write_bytes(session.session_dir / "transcription_bundle.json", transcript, fsync_dir=True)
            session.last_transcript_receipt = receipt
            session.transcribe_status = "completed"
            session.transcript_check = {}
            session.transcript_ack = {}
            try:
                bundle_meta = json.loads(transcript.decode("utf-8")).get("metadata", {})
            except Exception:
                bundle_meta = {}
            if not isinstance(bundle_meta, dict):
                bundle_meta = {}
            try:
                apply_transcript_audio_issues(session, bundle_meta)
            except Exception:
                pass
            session._save_metadata()
            if local_authoring:
                completed = self.job_store.update(job_id, stage="authoring")
            else:
                completed = self.job_store.update(
                    job_id, stage="transcript_completed", result=self._carry_progress_fields(job_id, {
                        "operation": "transcript_only", "transcript_receipt": receipt,
                    }),
                )
            expected = "authoring" if local_authoring else "transcript_completed"
            if not completed or completed.get("stage") != expected:
                raise safe_to_show(OSError("전사 완료 기록을 저장하지 못했습니다."))
        except Exception:
            (session.last_transcript_receipt, session.transcribe_status,
             session.transcript_check, session.transcript_ack,
             session.recording_issues) = previous
            restore_publication(journal)
            discard_publication(journal)
            raise
        else:
            try:
                discard_publication(journal)
            except OSError:
                log.warning("Cannot remove transcript publication journal: %s", session.session_id)

    def _run_transcript_only(
        self, job_id: str, session: RecordingSession, speech_language: str,
    ) -> None:
        account_id = self._requester_id(job_id)
        candidate_md = session.session_dir / f".{job_id}.transcript.md"
        candidate_json = session.session_dir / f".{job_id}.transcript.json"
        try:
            try:
                self.check_session_audio(session)
            except Exception:
                pass
            if (session.audio_check or {}).get("silent"):
                raise safe_to_show(ValueError("녹음 파일에 소리가 없습니다."))
            with session._lock:
                session.check_transcription_audio()
                audio = session.effective_audio_path().resolve()
                notes = session.session_dir.resolve() / session.notes_path.name
                trim = dict(session.trim_info)
                project = session.project
            with audio.open("rb") as stream:
                audio_hash = hashlib.file_digest(stream, "sha256").hexdigest()
            notes_hash = hashlib.sha256(read_session_bytes(notes)).hexdigest() if notes.is_file() else ""
            session.check_transcription_audio()
            cmd = [
                *self.transcribe_command(), "transcribe", "--audio", str(audio),
                "--notes", str(notes), "--output-md", str(candidate_md),
                "--output-json", str(candidate_json),
                *self.engine_args(speech_language, account_id),
            ]
            if project:
                cmd.extend(["--project", project])
            res = self._run_transcribe_process(cmd, job_id, session, audio)
            logfile = write_transcribe_log(
                session.session_dir, job_id, cmd, res.returncode, res.stdout, res.stderr)
            if res.returncode != 0:
                kind, cause = classify_transcribe_failure(res.stdout + "\n" + res.stderr)
                with self._minutes_cancel_lock:
                    if not self._minutes_job_cancelled(job_id):
                        self.job_store.update(job_id, stage="failed", error=f"전사 실패: {cause}", result={
                            "failure_kind": kind, "log_path": str(logfile) if logfile else None,
                        })
                return
            bundle = read_session_bytes(candidate_md)
            bundle_text = bundle.decode("utf-8")
            transcript = read_session_bytes(candidate_json)
            data = _transcript_bundle_data(transcript)
            if (not data or not any(seg["text"].strip() for seg in data["segments"])
                    or _transcript_base_is_torn(bundle_text, data["segments"])):
                raise safe_to_show(ValueError("저장할 녹취록이 없거나 전사 결과가 온전하지 않습니다."))
            receipt = {
                "audio_sha256": audio_hash,
                "audio_file": str(audio),
                "audio_trim": trim,
                "notes_sha256": notes_hash,
                "project": project,
                "mode": "live",
                "operation": "transcript_only",
                "engine": self.engine_for(speech_language, account_id),
                "speech_language": speech_language,
                "bundle_sha256": sha256_text(bundle_text),
                "transcript_json_sha256": hashlib.sha256(transcript).hexdigest(),
                "bundle_path": str(session.bundle_path.resolve()),
                "at": datetime.datetime.now().isoformat(),
            }
            metadata = data.get("metadata")
            if isinstance(metadata, dict):
                raw_language = metadata.get("transcribed_language")
                actual = clean_meeting_language(raw_language) if raw_language else None
                if actual:
                    receipt["transcribed_language"] = actual
                if isinstance(metadata.get("audio_cleanup"), dict):
                    receipt["audio_cleanup"] = metadata["audio_cleanup"]
            with self._minutes_cancel_lock:
                if self._minutes_job_cancelled(job_id):
                    return
                with session._lock:
                    with audio.open("rb") as stream:
                        current_audio_hash = hashlib.file_digest(stream, "sha256").hexdigest()
                    if session.effective_audio_path().resolve() != audio or current_audio_hash != audio_hash:
                        raise safe_to_show(ValueError("전사 중 녹음 파일이 바뀌었습니다. 다시 전사해 주세요."))
                    self._publish_transcript_only(job_id, session, bundle, transcript, receipt)
        except (OSError, ValueError, subprocess.SubprocessError, TranscribeCancelled, TranscribeStalled) as exc:
            with self._minutes_cancel_lock:
                if not self._minutes_job_cancelled(job_id):
                    self.job_store.update(job_id, stage="failed", error=f"전사 실패: {public_error(exc)}")
        finally:
            for path in (candidate_md, candidate_json):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    log.warning("Cannot remove temporary transcription output: %s", path.name)

    def run_minutes_job(
        self,
        job_id: str,
        session_id: str,
        dry_run: bool,
        profile: Optional[Dict[str, Any]],
        meeting_date: Optional[str],
        reuse_transcript: bool = True,
        memo_only: bool = False,
        operation: str = "",
        speech_language: str = "",
        press: Optional[Dict[str, Any]] = None,
        allow_excerpts: Optional[bool] = None,
        reference_proof: Optional[Any] = None,
    ) -> None:
        """백그라운드 작업 본체: 전사 → 작성 연계 → 검증·판본 저장.

        memo_only: 소리 없는 녹음이면 전사 없이 메모·참석자·첨부만으로 쓴다.

        HTTP 워커가 아니라 단일 백그라운드 스레드에서 실행된다. 세션 파일
        잠금으로 중복 실행을 막고, 단계·해시·실패 근거를 작업 기록에 남긴다.
        실행 중 종료된 유료 작업은 호출 측에서 재시도 여부를 판단한다.
        dry-run은 live 상태를 바꾸지 않는 모의 분기로 조기 분리된다.
        live는 같은 입력의 성공 전사가 검증되면 자동으로 재사용한다.
        """
        # 대기 중 취소된 잡은 실행하지 않는다 (#305) — 단계도 건드리지 않는다.
        if self._minutes_job_cancelled(job_id):
            return
        try:
            session = self.session_manager.get_session_for_write(session_id)
        except SessionDamagedError:
            self.job_store.update(job_id, stage="failed", error=DAMAGED_SESSION_ERROR)
            return
        if session is None:
            self.job_store.update(job_id, stage="failed", error="회의를 찾을 수 없습니다.")
            return

        if not dry_run and session.audio_gap_ack:
            with session._lock:
                session.audio_gap_ack["frozen"] = True
                session._save_metadata()

        if not dry_run and not memo_only and operation != "author_only":
            self._merge_backup_sources(job_id, session)
            if self._minutes_job_cancelled(job_id):
                return

        # 승인된 잘라내기 사본이 사라지거나 바뀌었으면 원본으로 조용히
        # 전사하지 않고 멈춘다. effective_audio_path()는 표시용으로 원본
        # 대체를 유지하므로, 전사 진입점에서 검증기로 차단한다.
        try:
            trim_check = session.verify_effective_audio()
        except Exception:
            # 검증하지 못한 사본은 승인된 것으로 보지 않는다 (fail closed).
            trim_check = {
                "ok": False, "mode": "trim-unverified",
                "error": "승인한 잘라내기 사본을 확인하지 못했습니다.",
            }
        if not trim_check.get("ok"):
            if self._minutes_job_cancelled(job_id):
                return
            err = (str(trim_check.get("error") or "사용할 음성을 확인하지 못했습니다.")
                   + " 전사 대상을 다시 정한 뒤 요청하세요.")
            mode = "dry-run" if dry_run else "live"
            if not dry_run and not operation:
                # dry-run은 live 세션 상태(완료·전사 중 등)를 건드리지 않는다.
                try:
                    session.transcribe_status = "failed"
                    session._save_metadata()
                except Exception:
                    pass
            self.broadcaster.broadcast("transcribe_status", {
                "session_id": session.session_id,
                "status": "failed",
                "mode": mode,
                "job_id": job_id,
                "returncode": -1,
                "output": err,
                "message": err,
            })
            self.job_store.update(
                job_id, stage="failed", error=err,
                result={"trim_mode": str(trim_check.get("mode") or "trim-missing")},
            )
            if not dry_run:
                self._drop_ack_of_ended_job(job_id, session)
                self._chat(session, "system", "error", err, job_id=job_id)
            return

        if dry_run:
            self._run_dryrun_simulation(
                job_id=job_id,
                session=session,
                profile=profile,
                meeting_date=meeting_date,
            )
            return

        lock = SessionLock(session.session_dir / "job.lock")
        if not lock.acquire():
            if self._minutes_job_cancelled(job_id):
                return
            self.job_store.update(job_id, stage="failed", error="중복 실행 방지: 세션 잠금 획득 실패")
            return
        self._note_press(session, press)
        handed_off = False
        try:
            if self._minutes_job_cancelled(job_id):
                return
            account_id = self._requester_id(job_id)
            chosen = None if operation else resolve(session.session_dir.parent, session.author_model, account_id)
            if chosen is not None and chosen.id == "none":
                if (press or {}).get("key_source"):
                    self._refuse_job(job_id, session, presses.CHANGED_PLACES)
                    return
                transcribed = self._verified_transcript_available(session, account_id=account_id)
                if memo_only or (transcribed and reuse_transcript):
                    self._refuse_job(job_id, session, CHOOSE_AI)
                    return
                operation = "transcript_only"
                request = (self.job_store.load(job_id) or {}).get("request") or {}
                self.job_store.update(job_id, request={**request, "operation": operation, "first_transcript": not transcribed})
            if operation == "transcript_only":
                # Measuring the audio takes a while, and a key added meanwhile must meet the check below.
                try:
                    self.check_session_audio(session)
                except Exception:
                    pass
                refused = self._refusal(session, press, write=False, transcribe=True, account_id=account_id)
                if refused:
                    self._refuse_job(job_id, session, refused)
                    return
                self._run_transcript_only(job_id, session, speech_language or session.speech_language)
                return
            if writer_for(session.session_dir.parent, session.author_model, account_id) is None:
                reason = refusal(session.session_dir.parent, session.author_model, account_id)
                self.job_store.update(job_id, stage="failed", error=reason)
                self._drop_ack_of_ended_job(job_id, session)
                self._chat(session, "system", "error", reason, job_id=job_id)
                return
            may_transcribe = operation != "author_only" and not memo_only and not (
                reuse_transcript and self._verified_transcript_available(session, account_id=account_id))
            refused = self._refusal(session, press, transcribe=may_transcribe, account_id=account_id)
            if refused:
                self._refuse_job(job_id, session, refused)
                return
            self._clear_stale_cancel_flag(session)
            if operation == "author_only" and not self._verified_transcript_available(
                    session, author_only=True, account_id=account_id):
                self.job_store.update(
                    job_id, stage="failed", error="현재 녹음에 사용할 수 있는 녹취록이 없습니다.",
                    result={"failure_kind": "transcript_unavailable"},
                )
                return
            mode = "dry-run" if dry_run else "live"
            if profile is not None:
                session.doc_profile, _ = normalize_doc_profile(profile)
            if meeting_date:
                session.meeting_date = meeting_date
            # The earlier check can become stale before this write. Serialize
            # this check and reset with cancellation of the current job (#571).
            with self._minutes_cancel_lock:
                if self._minutes_job_cancelled(job_id):
                    return
                self._reset_stage_for_new_minutes_job(session)
            self._chat(session, "system", "stage", "회의록 작업을 접수했습니다.", job_id=job_id)

            # 소리 없는 녹음은 전사를 보내지도, 남은 전사를 다시 쓰지도, 「그대로 작성」으로 작성하지도 않는다.
            # 그 전사는 지어낸 내용이다.
            try:
                self.check_session_audio(session)
            except Exception:
                pass
            silent = bool((getattr(session, "audio_check", {}) or {}).get("silent"))
            memo_only_used = False
            if memo_only and not dry_run and session_has_memo_inputs(session):
                begin_memo_only(session, silent=silent)
                memo_only_used = True
                self._chat(session, "system", "stage",
                           "녹음에 소리가 없어 전사 없이 메모·참석자·참고 자료만으로 회의록을 씁니다."
                           if silent else
                           "전사 내용이 없어 메모·참석자·참고 자료만으로 회의록을 씁니다.", job_id=job_id)
            elif silent:
                if self._minutes_job_cancelled(job_id):
                    return
                kind, cause = classify_transcribe_failure("녹음 파일에 소리가 없습니다")
                if memo_only:
                    cause += ". 메모·참석자·참고 파일이 하나도 없어 메모만으로도 쓸 내용이 없습니다"
                session.transcribe_status = "failed"
                session._save_metadata()
                self.job_store.update(job_id, stage="failed", error=f"전사 실패: {cause}",
                                      result={"failure_kind": kind})
                self._chat(session, "system", "error",
                           f"회의록을 만들지 않았습니다. {cause}. {transcribe_failure_next_step(kind)}",
                           job_id=job_id)
                self.broadcaster.broadcast("transcribe_status", {
                    "session_id": session.session_id, "status": "failed", "job_id": job_id,
                    "message": cause,
                })
                return

            # 전사 시작 알림 (SSE는 화면 갱신용 — 상태 기록은 job 레코드)
            session.transcribe_status = "transcribing"
            session._save_metadata()
            self.broadcaster.broadcast("transcribe_status", {
                "session_id": session.session_id,
                "status": "transcribing",
                "mode": mode,
                "job_id": job_id,
                "message": "Phase 1 Gemini Transcribe dry-run 실행 시작..." if dry_run else "Gemini Transcribe 실행 시작...",
            })

            # 전사는 argv 리스트로 실행 (shell 문자열 금지). 백그라운드이므로
            # 긴 회의에 맞춰 제한을 넉넉히 둔다. 검증된 전사 산출물이 있으면
            # 재사용 요청 시 전사를 건너뛰고 작성 단계부터 재개한다.
            transcript_reused = False
            transcribe_log: Optional[Path] = None
            if memo_only_used or operation == "author_only":
                transcript_reused = True
            elif reuse_transcript:
                transcript_reused = self._verified_transcript_available(session, account_id=account_id)
            if transcript_reused and self._minutes_job_cancelled(job_id):
                # 재사용 판정과 취소가 엇갈리면 완료 표시를 남기지 않는다.
                try:
                    session.transcribe_status = "cancelled"
                    session._save_metadata()
                except Exception:
                    pass
                self._drop_late_minutes_versions(
                    session, self._minutes_version_numbers(session),
                    getattr(session, "minutes_current_version", None),
                    getattr(session, "last_report_text", "") or "",
                    getattr(session, "title", "") or "",
                )
                return
            if transcript_reused:
                output = (
                    ("녹음에 소리가 없어 전사 없이 메모만으로 작성함." if silent else
                     "사용할 수 있는 전사 내용이 없어 메모만으로 작성함.") if memo_only_used else
                    "검증된 전사 완료 산출물을 재사용 — 전사 subprocess를 실행하지 않고 "
                    "작성 단계부터 재개함."
                )
                session.transcribe_status = "completed"
                session._save_metadata()
                self.broadcaster.broadcast("transcribe_status", {
                    "session_id": session.session_id,
                    "status": "completed",
                    "mode": mode,
                    "job_id": job_id,
                    "transcript_reused": True,
                    "message": "검증된 전사 산출물 재사용 — 작성 단계부터 재개",
                })
                res_returncode: Optional[int] = 0
            else:
                refused = self._refusal(session, press, transcribe=True, account_id=account_id)
                if refused:
                    self._refuse_job(job_id, session, refused)
                    return
                session.check_transcription_audio()
                cmd = [
                    *self.transcribe_command(),
                    "transcribe",
                    "--audio", str(session.effective_audio_path().resolve()),
                    "--notes", str(session.session_dir.resolve() / session.notes_path.name),
                    "--output-md", str(session.session_dir.resolve() / session.bundle_path.name),
                    "--output-json", str(session.session_dir.resolve() / "transcription_bundle.json"),
                ]
                if dry_run:
                    cmd.append("--dry-run")
                if session.project:
                    cmd.extend(["--project", session.project])
                requested_language = normalize_meeting_language(session.speech_language)
                cmd.extend(self.engine_args(requested_language, account_id))

                try:
                    res = self._run_transcribe_process(cmd, job_id, session, session.effective_audio_path())
                except Exception as e:
                    if self._minutes_job_cancelled(job_id):
                        return
                    session.transcribe_status = "failed"
                    session._save_metadata()
                    err_msg = public_error(e)
                    write_transcribe_log(
                        session.session_dir, job_id, cmd, None,
                        str(getattr(e, "stdout", "") or ""),
                        f"{type(e).__name__}: {err_msg}\n" + str(getattr(e, "stderr", "") or ""))
                    self.broadcaster.broadcast("transcribe_status", {
                        "session_id": session.session_id,
                        "status": "failed",
                        "mode": mode,
                        "job_id": job_id,
                        "returncode": -1,
                        "output": err_msg,
                        "message": f"전사 실행 중 예외 발생: {err_msg}",
                    })
                    failure_kind = "transient" if isinstance(e, (subprocess.TimeoutExpired, TimeoutError, TranscribeStalled)) else "unknown"
                    self.job_store.update(job_id, stage="failed", error=f"전사 실패: {err_msg}",
                                          result={"failure_kind": failure_kind})
                    self._chat(
                        session, "system", "error", f"음성 정리에 실패했습니다: {err_msg}",
                        job_id=job_id,
                    )
                    return

                output = res.stdout + ("\nERRORS:\n" + res.stderr if res.stderr else "")
                res_returncode = res.returncode
                transcribe_log = write_transcribe_log(
                    session.session_dir, job_id, cmd, res.returncode, res.stdout, res.stderr)
            is_ok = (res_returncode == 0)
            if self._minutes_job_cancelled(job_id):
                # 늦게 도착한 전사 결과는 취소 상태를 덮지 않는다. 성공 경로는
                # 아래에서 completed를 저장·방송하기 전에 여기서 끊는다.
                # 재사용 전사는 completed를 이미 저장·방송했고 취소도 그것을
                # 유지하므로 덮지 않고 늦은 판본만 버린다.
                if is_ok:
                    if not transcript_reused:
                        try:
                            session.transcribe_status = "cancelled"
                            session._save_metadata()
                        except Exception:
                            pass
                    self._drop_late_minutes_versions(
                        session, self._minutes_version_numbers(session),
                        getattr(session, "minutes_current_version", None),
                        getattr(session, "last_report_text", "") or "",
                        getattr(session, "title", "") or "",
                    )
                return
            session.transcribe_status = "completed" if is_ok else "failed"
            if is_ok and not transcript_reused:
                # 전사 완료 영수증: 입력 전수 해시와 함께 보관해 재시도 시 재개에 쓴다.
                # dry-run 분기는 이 경로에 도달하지 않으므로 영수증은 live 전용이다.
                def _file_sha256(path: Path, text: bool) -> str:
                    try:
                        if text:
                            return sha256_text(read_session_text(path, encoding="utf-8"))
                        return hashlib.sha256(read_session_bytes(path)).hexdigest()
                    except Exception:
                        return ""

                session.last_transcript_receipt = {
                    "audio_sha256": _file_sha256(session.effective_audio_path(), False),
                    "audio_file": str(session.effective_audio_path().resolve()),
                    "audio_trim": dict(session.trim_info),
                    "notes_sha256": _file_sha256(session.notes_path, False),
                    "project": session.project,
                    "mode": mode,
                    "engine": self.engine_for(requested_language, account_id),
                    "speech_language": requested_language,
                    "bundle_sha256": _file_sha256(session.bundle_path, True),
                    "transcript_json_sha256": _file_sha256(
                        session.session_dir / "transcription_bundle.json", False
                    ),
                    "bundle_path": str(session.bundle_path.resolve()),
                    "at": datetime.datetime.now().isoformat(),
                }
                # 소리 정리(#219): 전사 하위 프로세스가 번들에 남긴 소리 문제
                # 기록을 세션으로 옮기고 정리본 사용 여부를 영수증에 남긴다.
                # 읽기 실패는 전사 성공을 막지 않는다.
                try:
                    bundle_meta = json.loads(
                        read_session_text(session.session_dir / "transcription_bundle.json", encoding="utf-8")).get("metadata", {})
                except Exception:
                    bundle_meta = {}
                if isinstance(bundle_meta, dict):
                    actual = bundle_meta.get("transcribed_language")
                    if isinstance(actual, str) and actual.strip():
                        actual = clean_meeting_language(actual)
                        if actual:
                            session.last_transcript_receipt["transcribed_language"] = actual
                    if isinstance(bundle_meta.get("audio_cleanup"), dict):
                        session.last_transcript_receipt["audio_cleanup"] = bundle_meta["audio_cleanup"]
                try:
                    apply_transcript_audio_issues(session, bundle_meta)
                    session.adopt_transcript_retry_language()
                except Exception:
                    pass
            session._save_metadata()

            self.broadcaster.broadcast("transcribe_status", {
                "session_id": session.session_id,
                "status": session.transcribe_status,
                "mode": mode,
                "job_id": job_id,
                "returncode": res_returncode,
                "transcript_reused": transcript_reused,
                "output": output,
                "message": "Phase 1 Gemini Transcribe 완료" if is_ok else "Phase 1 Gemini Transcribe 실패",
            })
            if not is_ok:
                kind, cause = classify_transcribe_failure(output)
                self.job_store.update(
                    job_id, stage="failed",
                    error=f"전사 실패: {cause}",
                    result={"output_tail": output[-2000:], "returncode": res_returncode,
                            "failure_kind": kind,
                            "log_path": str(transcribe_log) if transcribe_log else None},
                )
                chat_cause = re.sub(r"\(HTTP \d{3}\)$", "", cause)
                self._chat(
                    session, "system", "error",
                    f"음성 정리에 실패했습니다. {chat_cause}. {transcribe_failure_next_step(kind)}", job_id=job_id,
                )
                return

            # Authoring may wait behind another meeting. Keep the whole minutes
            # job active so recovery, duplicate submission and UI polling agree.
            self.job_store.update(job_id, stage="queued")
            # 전사 중 취소됨: 작성 단계로 가지 않고 취소 상태를 유지한다.
            # 유료 작성 호출을 새로 시작하지 않는다.
            if self._minutes_job_cancelled(job_id):
                self._drop_late_minutes_versions(
                    session, self._minutes_version_numbers(session),
                    getattr(session, "minutes_current_version", None),
                    getattr(session, "last_report_text", "") or "",
                    getattr(session, "title", "") or "",
                )
                return
            # 전사가 끝난 작업의 작성·검토는 작성 차선으로 넘긴다 (#187):
            # 전사 차선을 비워 다른 회의의 전사가 바로 이어간다. 세션
            # 소유권은 틈 없이 이어지고, 세션 잠금도 함께 넘긴다(받은 쪽이
            # 끝나면 푼다). 이미 작성 차선이면 그대로 이어간다.
            def _continued() -> None:
                try:
                    self._run_minutes_authoring_phase(
                        job_id, session, dry_run=dry_run, profile=profile,
                        meeting_date=meeting_date, output=output,
                        transcript_reused=transcript_reused,
                        memo_only_used=memo_only_used, mode=mode,
                        allow_transcription=may_transcribe, press=press,
                        allow_excerpts=allow_excerpts, reference_proof=reference_proof,
                    )
                finally:
                    lock.release()

            if self.job_runner.handoff_to_lane(
                    job_id, session.session_id, "author", _continued):
                handed_off = True
                return
            self._run_minutes_authoring_phase(
                job_id, session, dry_run=dry_run, profile=profile,
                meeting_date=meeting_date, output=output,
                transcript_reused=transcript_reused,
                memo_only_used=memo_only_used, mode=mode,
                allow_transcription=may_transcribe, press=press,
                allow_excerpts=allow_excerpts, reference_proof=reference_proof,
            )
        finally:
            if not handed_off:
                self._drop_ack_of_ended_job(job_id, session)
                lock.release()

    def _drop_ack_of_ended_job(self, job_id: str, session: RecordingSession) -> None:
        # 보류 검사 전에 실패·취소된 작업의 승인이 다음 재시도로 넘어가지 않게 한다.
        try:
            if (self.job_store.load(job_id) or {}).get("stage") not in ("failed", "cancelled"):
                return
            with session._lock:
                if session.transcript_ack:
                    session.transcript_ack = {}
                    session._save_metadata()
        except Exception:
            log.warning("Cannot clear write-anyway approval: %s", session.session_id)

    def _run_minutes_authoring_phase(
        self, job_id: str, session: Any, *, dry_run: bool,
        profile: Optional[Dict[str, Any]], meeting_date: Optional[str],
        output: str, transcript_reused: bool, memo_only_used: bool,
        mode: str, allow_transcription: bool = True, press: Optional[Dict[str, Any]] = None,
        allow_excerpts: Optional[bool] = None, reference_proof: Optional[Any] = None,
    ) -> None:
        """전사 완료 뒤 작성·검토 연계 — 작성 차선에서 돈다 (#187).

        전사 차선에서 넘어올 때는 세션 소유권·세션 잠금을 함께 넘겨받아,
        끝나면 잠금을 푼다(잠금 해제는 부른 쪽·이어할 일 감싸개가 맡는다).
        """
        # 작성 차선에서 기다리는 동안 취소됐을 수 있다. 진행 알림·분량 확인
        # (사람에게 묻는 상태 기록)보다 먼저 닫아, 취소가 다시 열리지 않게 한다.
        if self._minutes_job_cancelled(job_id):
            self._drop_late_minutes_versions(
                session, self._minutes_version_numbers(session),
                getattr(session, "minutes_current_version", None),
                getattr(session, "last_report_text", "") or "",
                getattr(session, "title", "") or "",
            )
            return
        if not memo_only_used:
            self._chat(
                session, "system", "stage",
                "음성 정리를 마쳤습니다 (기존 전사 재사용)." if transcript_reused
                else "음성 정리를 마쳤습니다.",
                job_id=job_id,
            )
        # 전사 분량 검사: 기준 미달이면 작성하지 않고 사람에게 묻는다.
        if not dry_run and not memo_only_used and self._hold_for_low_transcript(job_id, session):
            return
        # 같은 녹음·같은 전사의 중복 재시도는 위 검사가 실패로 기록하고 False를
        # 돌려준다. 작성으로 이어지면 유료 작성을 빈 전사에 쓰고 실패를 덮어쓰므로,
        # 실패가 남았으면 여기서 멈춘다.
        if not dry_run and not memo_only_used \
                and (self.job_store.load(job_id) or {}).get("stage") == "failed":
            return
        requester = self._requester(job_id)
        account_id = requester.get("id") if isinstance(requester, dict) else None
        choice = writer_for(session.session_dir.parent, session.author_model, account_id)
        refused = None if dry_run else self._refusal(session, press, choice=choice, account_id=account_id)
        if refused:
            self._refuse_job(job_id, session, refused)
            return
        choice, mcp_mode, ticket_places = self._effective_reference_choice(
            choice, allow_excerpts=allow_excerpts, reference_proof=reference_proof,
            job_id=job_id, session_id=session.session_id,
        )
        write_gate = self._consent_gate(session, choice, reference_proof, ticket_places)
        gate = self._review_gate(session, press, choice, reference_proof, ticket_places, account_id)
        with session._lock:
            queried_project = project_identity(session)
        mcp_reference = ""
        scope = None if dry_run else search_scope.prepare(session.session_dir, self._requester(job_id))
        if (not dry_run and not mcp_mode and queried_project[0] and choice and choice.legacy_reference_confirmed
                and not write_gate()):
            with self._minutes_cancel_lock:
                if self._minutes_job_cancelled(job_id):
                    return
                self._mcp_searches.add(job_id)
            try:
                mcp_reference = authoring_reference(
                    queried_project[0], lambda: self._minutes_job_cancelled(job_id), *([scope] if scope else []),
                )
            finally:
                with self._minutes_cancel_lock:
                    self._mcp_searches.discard(job_id)
        # With nothing quoted there is nothing to keep private, so the meeting stays editable while it is written.
        search_status = ""
        if is_status_only(mcp_reference):
            search_status, mcp_reference = mcp_reference, ""
        if self._minutes_job_cancelled(job_id):
            return
        bundled_participants = {}
        with session._lock:
            if project_identity(session) != queried_project:
                mcp_reference = ""
            try:
                refresh_session_inputs_bundle(session, participants_snapshot=bundled_participants)
            except Exception:
                pass
            bundle_complete = dry_run or session_inputs_bundle_is_complete(session)
        mcp_project = queried_project if mcp_reference else None

        def should_cancel() -> bool:
            return self._minutes_job_cancelled(job_id) or self._mcp_project_changed(session, mcp_project)

        if not bundle_complete:
            if self._minutes_job_cancelled(job_id):
                return
            error = ("저장된 전사 내용이 온전한지 확인할 수 없어 회의록 작성을 멈췄습니다. "
                     "저장된 메모와 녹음은 그대로 있습니다. 다시 전사해 주세요.")
            session.review_stage = "failed"
            session._save_metadata()
            self.job_store.update(job_id, stage="failed", error=error,
                                  result={"failure_kind": "bundle_incomplete"})
            self._chat(session, "system", "error", error, job_id=job_id)
            return
        self.broadcaster.broadcast("transcribe_completed", {
            "session_id": session.session_id,
            "mode": mode,
            "job_id": job_id,
            "audio_file": str(session.audio_path.resolve()),
            "notes_file": str(session.session_dir.resolve() / session.notes_path.name),
            "bundle_file": str(session.bundle_path.resolve()),
            "project": session.project,
            "title": session.title,
            "transcript_reused": transcript_reused,
            "output": output,
        })

        # 입력 번들 → 회의록 작성 연계 (정본 쓰기·실제 알림 없음)
        # 작성 진입 직전 스냅샷: 취소 뒤 늦게 도착한 판본을 버리는 기준이다.
        # 보고·제목도 함께 둔다 — 늦은 결과가 남긴 값은 취소 전으로 되돌린다.
        pre_versions = self._minutes_version_numbers(session)
        pre_current = getattr(session, "minutes_current_version", None)
        pre_report = getattr(session, "last_report_text", "") or ""
        pre_title = getattr(session, "title", "") or ""
        if self._minutes_job_cancelled(job_id):
            self._drop_late_minutes_versions(
                session, pre_versions, pre_current, pre_report, pre_title)
            return
        with self._minutes_cancel_lock:
            if self._minutes_job_cancelled(job_id):
                return
            self._begin_authoring(job_id, session, dry_run=dry_run)
            if not dry_run:
                session.review_stage = "authoring"
                session._save_metadata()
        self._chat(session, "system", "stage", "회의록 작성을 시작했습니다.", job_id=job_id)
        try:
            select_prior = not dry_run and access.enabled() and bool(choice and choice.excerpts)
            if mcp_project is not None or select_prior:
                with session._lock:
                    project = project_identity(session)
                    if project != mcp_project:
                        mcp_project, mcp_reference = None, ""
                    attempt = (McpAuthoringAttempt(session, project, mcp_reference, self._mcp_workspace_root,
                                                  select_prior=select_prior)
                               if mcp_project is not None or select_prior else None)
                if attempt is not None:
                    self._mcp_attempts[job_id] = attempt
                    try:
                        search_scope.prepare(attempt.root, self._requester(job_id),
                                             root=Path(session.session_dir).parent)
                        copy_gate = attempt.prior.checked_copy if attempt.prior else None
                        with self._bind_progress(job_id, publish=not select_prior), guard_model_inputs(copy_gate):
                            result = trigger_meeting_pipeline_integration(
                                session=attempt.shadow, transcription_output=output, dry_run=False,
                                profile=profile, meeting_date=meeting_date,
                                authoring_runner=self.authoring_runner, allow_transcription=False,
                                bundled_participants=bundled_participants or None,
                                should_cancel=should_cancel, mcp_reference_path=attempt.reference,
                                choice=choice,
                                account_id=account_id,
                                gate=gate,
                                write_gate=write_gate,
                                prior_selection=attempt.prior,
                                search_status=search_status,
                            )
                        result.update(transcript_reused=transcript_reused, memo_only_used=memo_only_used)
                        self._commit_mcp_attempt(job_id, attempt, result)
                    finally:
                        self._finish_mcp_attempt(job_id)
                    return
                mcp_project = None
            if not dry_run:
                self._prepare_references(session, choice, job_id)
            with self._bind_progress(job_id):
                pipeline_res = trigger_meeting_pipeline_integration(
                    session=session,
                    transcription_output=output,
                    dry_run=dry_run,
                    write_canonical=False,
                    notify_telegram=False,
                    profile=profile,
                    meeting_date=meeting_date,
                    authoring_runner=None if dry_run else self.authoring_runner,
                    choice=choice,
                    account_id=account_id,
                    allow_transcription=allow_transcription,
                    gate=gate,
                    write_gate=write_gate,
                    bundled_participants=bundled_participants or None,
                    should_cancel=should_cancel,
                    search_status=search_status,
                )
            pipeline_res["transcript_reused"] = transcript_reused
            # Preparation alone is insufficient; carry the explicit choice through pauses.
            pipeline_res["memo_only_used"] = memo_only_used
        except Exception as e:
            if self._minutes_job_cancelled(job_id):
                self._drop_late_minutes_versions(
                    session, pre_versions, pre_current, pre_report, pre_title)
                return
            if not dry_run:
                session.review_stage = "failed"
                session._save_metadata()
            self.job_store.update(job_id, stage="failed", error=f"작성 연계 실패: {public_error(e)}")
            self._chat(
                session, "system", "error", f"회의록 작성에 실패했습니다: {public_error(e)}", job_id=job_id
            )
            return

        # 취소된 잡의 완료 처리 차단 (2026-09-16): 실행기가 늦게 정상
        # 결과를 돌려줘도 판본·대화·stage·result 덮어쓰기를 모두 건너뛰고
        # 기존 취소 정보를 보존한 채 opencode_session만 병합한다.
        # trigger_meeting_pipeline_integration이 세션에 이미 저장한
        # 늦은 결과도 되돌린다 (그 잡의 판본 폴더·index·보고·제목 — 취소 뒤
        # 승인된 사용자 백필 판본은 살린다).
        try:
            fresh = self.job_store.load(job_id) or {}
        except Exception:
            fresh = {}
        if fresh.get("stage") == "cancelled" or (
            isinstance(pipeline_res, dict) and pipeline_res.get("aborted")
        ):
            if fresh.get("stage") == "cancelled":
                if isinstance(pipeline_res, dict) and pipeline_res.get("inputs_refused"):
                    return
                job_versions = None
                if isinstance(pipeline_res, dict):
                    job_versions = pipeline_res.get("minutes_versions") or []
                self._drop_late_minutes_versions(
                    session, pre_versions, pre_current, pre_report, pre_title,
                    job_versions,
                )
            try:
                existing = fresh.get("result") or {}
                merged = dict(existing) if isinstance(existing, dict) else {}
                late_session = (pipeline_res or {}).get("opencode_session")
                if late_session:
                    merged["opencode_session"] = late_session
                self.job_store.update(job_id, stage="cancelled", result=merged)
                if fresh.get("stage") != "cancelled":
                    session.review_stage = "cancelled"
                    session._save_metadata()
            except Exception:
                pass
            return

        # 저장 성공 후 상태 저장만 실패해도 유료 작성이 반복되지 않게 1회 재시도
        final_stage = pipeline_res.get("review_stage", "review_pending")
        pipeline_res = self._carry_progress_fields(job_id, pipeline_res)
        with self._minutes_cancel_lock:
            cancelled = self._minutes_job_cancelled(job_id)
            if not cancelled:
                error = str(pipeline_res.get("author_error") or "") if final_stage == "failed" else ""
                if not dry_run:
                    self._chat_for_result(session, job_id, pipeline_res)
                try:
                    updated = self.job_store.update(job_id, stage=final_stage, result=pipeline_res, error=error)
                except OSError:
                    updated = self.job_store.update(job_id, stage=final_stage, result=pipeline_res, error=error)
                if not updated or updated.get("stage") != final_stage:
                    return
                rebuilt = None if pipeline_res.get("inputs_refused") else _completed_memo_only_replacement(session, pipeline_res)
                if (rebuilt is not None and final_stage == "review_pending"
                        and rebuilt > max(pre_versions, default=0)
                        and getattr(session, "memo_only_rebuilt_version", None) is None):
                    session.memo_only_rebuilt_version = rebuilt
                    session._save_metadata()
                self.broadcaster.broadcast("pipeline_completed", dict(pipeline_res, job_id=job_id))
        if cancelled and not pipeline_res.get("inputs_refused"):
            self._drop_late_minutes_versions(
                session, pre_versions, pre_current, pre_report, pre_title,
                pipeline_res.get("minutes_versions") or [],
            )

    def _requester(self, job_id: str) -> Optional[Dict[str, Any]]:
        request = (self.job_store.load(job_id) or {}).get("request") or {}
        return request.get("requested_by")

    def _requester_id(self, job_id: str) -> Optional[str]:
        requester = self._requester(job_id)
        account_id = requester.get("id") if isinstance(requester, dict) else None
        return account_id if isinstance(account_id, str) and account_id else None

    def _prepare_references(self, session, choice, job_id: str, *, into: Optional[Path] = None) -> Optional[Path]:
        search_scope.prepare(into or session.session_dir, self._requester(job_id),
                             root=Path(session.session_dir).parent)
        return prior_minutes.prepare(session, excerpts=bool(choice and choice.excerpts), into=into)

    def _finish_mcp_attempt(self, job_id: str) -> None:
        with self._minutes_cancel_lock:
            record = self.job_store.load(job_id) or {}
            if record.get("stage") == "awaiting_answer":
                return
            attempt = self._mcp_attempts.pop(job_id, None)
        if attempt is not None:
            try:
                attempt.close()
            except OSError:
                log.warning("MCP authoring workspace cleanup failed")

    def _commit_mcp_attempt(self, job_id, attempt, result, *, source=None, source_gate=None):
        session = attempt.session
        with self._minutes_cancel_lock, session._lock, (
            access.audience_lock if attempt.prior is not None else contextlib.nullcontext()
        ):
            record = self.job_store.load(job_id) or {}
            active = self.job_store.find_active(session.session_id, "minutes") or {}
            if record.get("stage") != "authoring" or active.get("job_id") != job_id:
                return {"ok": False, "stage": record.get("stage"), "job_id": job_id}
            error = (attempt.prior and attempt.prior.check()) or (source_gate and source_gate())
            if error:
                session.review_stage = "failed"
                session._save_metadata(preserve_index=True)
                self.job_store.update(job_id, stage="failed", error=error, result={"inputs_refused": True})
                self._chat(session, "system", "error", error, job_id=job_id)
                return {"ok": False, "stage": "failed", "job_id": job_id, "error": error}
            binding = record.get("minutes_binding")
            try:
                with MinutesArtifacts(session.session_dir) as live:
                    owned = live.owns_minutes(binding) and attempt.owns_workspace(attempt.root)
            except OSError:
                owned = False
            if not owned:
                error = result.get("author_error") or "작성 중 회의 입력이 바뀌었거나 작업이 중단됐습니다. 다시 작성하세요."
                result = {"inputs_refused": True, "review_stage": "failed", "author_error": error,
                          "minutes_versions": [], "minutes_files": [], "minutes_version": None, "questions": []}
                session.review_stage = "failed"
                session._save_metadata(preserve_index=True)
                self.job_store.update(job_id, stage="failed", result=result, error=error)
                self._chat_for_result(session, job_id, result, source=source)
                self.broadcaster.broadcast("pipeline_completed", dict(result, job_id=job_id))
                return {"ok": False, "job_id": job_id, "stage": "failed", "result": result}
            if result.get("aborted") or not attempt.matches():
                error = "작성 중 회의 입력이 바뀌었거나 작업이 중단됐습니다. 다시 작성하세요."
                self.job_store.update(job_id, stage="cancelled", error=error)
                session.review_stage = "cancelled"
                session._save_metadata(preserve_index=True)
                return {"ok": False, "stage": "cancelled", "job_id": job_id}
            result = self._carry_progress_fields(job_id, result)
            result["bundle_path"] = str(session.bundle_path)
            result.pop("authoring_argv", None)
            result.pop("authoring_argv_display", None)
            pending = result.get("pending_resume")
            if pending:
                if attempt.prior is not None:
                    result["private_prior_attempt"] = True
                if "extra_inputs" in pending:
                    attempt.extra_inputs = tuple(Path(p) for p in pending.pop("extra_inputs"))
            stage = result["review_stage"]
            try:
                with attempt.publication(result, binding) as target, attempt.session_publication(result):
                    target.check()
                    updated = self.job_store.update(
                        job_id, stage=stage, result=result, error=str(result.get("author_error") or ""),
                    )
                    if not updated or updated.get("stage") != stage:
                        raise safe_to_show(OSError("작성 결과를 확정할 수 없습니다. 다시 작성하세요."))
                    target.commit()
            except Exception:
                latest = self.job_store.load(job_id) or {}
                if latest.get("stage") == stage:
                    self.job_store.update(job_id, stage="authoring", result=record.get("result"),
                                          error=record.get("error") or "")
                raise
            session._announce()
            self._chat_for_result(session, job_id, result, source=source)
            self.broadcaster.broadcast("pipeline_completed", dict(result, job_id=job_id))
            return {"ok": True, "stage": stage, "job_id": job_id, "result": result}

    def resume_minutes_job(
        self, job_id: str, answers: List[Dict[str, Any]], source: Optional[str] = None,
        *, background: bool = False, press: Optional[Dict[str, Any]] = None,
        allow_excerpts: Optional[bool] = None, reference_proof: Optional[Any] = None,
        requester: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """답변 재개: `awaiting_answer` 작업을 같은 실행 세션으로 이어간다 (결함 4).

        `{job_id, answers[]}`를 받아 `--session` 재개 argv로 실행한다. 기존
        `/transcribe` 재호출이 아니라 답변 전달 전용이다. 모든 선택 정보를
        사전 필수 입력으로 강제하지 않는다.

        `background=True`(HTTP 경로)는 잠금·단계 전환·답변 기록까지만 하고 바로
        돌려주며, 작성·검토는 별도 스레드가 끝내고 잠금을 푼다. 이미 답변을 받아
        작성 중 같은 답변의 재전송만 `already`로 받고, 다른 답변은 입력 보존을 위해 거절한다.
        """
        record = self.job_store.load(job_id)
        if record is None:
            return {"ok": False, "error": f"작업을 찾을 수 없습니다: {job_id}"}
        def accepted_retry(current):
            if background and current.get("stage") == "authoring":
                if current.get("accepted_answers") == answers:
                    return {"ok": True, "job_id": job_id, "stage": "authoring", "already": True}
                return {"ok": False, "status": 409, "block": "answer-already-submitted",
                        "error": "다른 답변으로 이미 작성 중입니다. 이번 답변은 접수되지 않았습니다. 입력을 보관한 뒤 작성이 끝나면 다시 보내 주세요."}
            return None

        retry = accepted_retry(record)
        if retry is not None:
            return retry
        if record.get("stage") != "awaiting_answer":
            return {
                "ok": False,
                "error": f"답변 대기 상태가 아닙니다 (현재: {record.get('stage')})",
            }
        if not isinstance(answers, list) or not answers:
            return {"ok": False, "error": "답변(answers[])이 비어있습니다."}
        session = self.session_manager.get_session_for_write(record.get("session_id", ""))
        if session is None:
            return {"ok": False, "error": "회의를 찾을 수 없습니다."}
        account_id = (requester or {}).get("id")
        choice = writer_for(session.session_dir.parent, session.author_model, account_id)
        if choice is None:
            return {"ok": False, "status": 409, "error": refusal(session.session_dir.parent, session.author_model, account_id)}
        refused = self._refusal(session, press, choice=choice, account_id=account_id)
        if refused:
            return {"ok": False, "status": 409, "error": refused}
        choice, _, ticket_places = self._effective_reference_choice(
            choice, allow_excerpts=allow_excerpts, reference_proof=reference_proof,
            job_id=job_id, session_id=session.session_id,
        )
        blocked = reference_consent.blocked_run(choice)
        if blocked:
            return {"ok": False, "status": 409, "error": blocked}
        prior = record.get("result") or {}
        mcp_project = prior.get("mcp_project")
        private_attempt = bool(mcp_project or prior.get("private_prior_attempt"))
        mcp_attempt = self._mcp_attempts.get(job_id) if private_attempt else None
        pending = prior.get("pending_resume") or {}
        kept = not requester or _asked_by(record, requester)
        opencode_session = pending.get("opencode_session") if kept else None
        if not kept:
            prior = _without_conversation(prior)
        profile = pending.get("profile") or {}
        meeting_meta = dict(pending.get("meeting_meta") or session_meeting_meta(session))
        confirmed_answers = list(prior.get("confirmed_answers") or [])
        asked = {str(q.get("id")): str(q.get("question"))
                 for q in (prior.get("questions") or []) if isinstance(q, dict)}
        for answer in answers:
            if not isinstance(answer, dict):
                continue
            qid = str(answer.get("id") or answer.get("question_id") or "")
            value = str(answer.get("answer") or answer.get("text") or "").strip()
            if qid in asked and value:
                confirmed_answers.append({"question": asked[qid], "answer": value})
        meeting_meta["confirmed_answers"] = confirmed_answers
        meeting_meta["user_requests"] = user_revise_requests(session.session_dir)
        if isinstance(meeting_meta, dict):
            # 구 잡 기록의 meeting_meta에는 출처가 없어 세션 값으로 보완한다.
            meeting_meta.setdefault(
                "project_source", getattr(session, "project_source", "") or ""
            )
            meeting_meta.setdefault(
                "project_id", getattr(session, "project_id", "") or ""
            )
        extra_inputs = tuple(
            Path(p) for p in (pending.get("extra_inputs") or []) if isinstance(p, str)
        )
        fresh_without_sources = _drop_source_questions(
            choice, session, prior, session.minutes_current_version or prior.get("minutes_version"), meeting_meta)
        confirmed_answers = meeting_meta["confirmed_answers"]
        if choice.tools is not None:
            mcp_project = None
            opencode_session = None
            extra_inputs = ()
        used_prior = bool(mcp_attempt and mcp_attempt.prior and mcp_attempt.prior.sources)
        new_attempt_requester = private_attempt and not kept
        excerpt_inputs = any(p.name in ("weekly_plan.md", prior_minutes.INPUT_NAME) for p in extra_inputs)
        if (new_attempt_requester and prior.get("mcp_project")) or (
            not choice.excerpts and (new_attempt_requester or mcp_project or used_prior or excerpt_inputs)
        ):
            return {"ok": False, "status": 409,
                    "error": "작성 당시 참고 자료나 회의 입력이 바뀌었습니다. 작업을 취소한 뒤 다시 작성하세요."}
        if source is None:
            # 2026-09-17 pass-through: 자동 진행이 없으므로 재개 답변은 사용자 발신이다.
            source = "user"
        lock = SessionLock(session.session_dir / "job.lock")
        if not lock.acquire():
            again = self.job_store.load(job_id) or {}
            retry = accepted_retry(again)
            if retry is not None:
                return retry
            return {"ok": False, "error": "중복 실행 방지: 세션 잠금 획득 실패"}
        self._note_press(session, press)
        handed_off = False
        with self._minutes_cancel_lock:
            # 취소 발행과 접수 경합 (#182): 먼저 끝난 취소가 있으면 단계가
            # `awaiting_answer`가 아니므로 플래그를 건드리지 않고 물러난다.
            # 대기 중이면 묵은 플래그만 지우고 `authoring`으로 옮긴다 — 취소는
            # 이 잠금을 쥐고 플래그를 세우므로 현행 취소를 지울 수 없다.
            admitted = self.job_store.load(job_id) or {}
            if admitted.get("stage") != "awaiting_answer":
                lock.release()
                retry = accepted_retry(admitted)
                if retry is not None:
                    return retry
                return {
                    "ok": False,
                    "error": f"답변 대기 상태가 아닙니다 (현재: {admitted.get('stage')})",
                }
            binding = (admitted["minutes_binding"] if "minutes_binding" in admitted
                       else bind_minutes(session.session_dir))
            try:
                with MinutesArtifacts(session.session_dir) as live:
                    owned = live.owns_minutes(binding)
            except OSError:
                owned = False
            if not owned:
                lock.release()
                return {"ok": False, "status": 409,
                        "error": "작성 당시 참고 자료나 회의 입력이 바뀌었습니다. 작업을 취소한 뒤 다시 작성하세요."}
            if private_attempt:
                with session._lock:
                    if mcp_attempt is None or not mcp_attempt.matches():
                        lock.release()
                        return {"ok": False, "status": 409,
                                "error": "작성 당시 참고 자료나 회의 입력이 바뀌었습니다. 작업을 취소한 뒤 다시 작성하세요."}
                    if mcp_attempt.prior is not None and (error := mcp_attempt.prior.before_call()):
                        lock.release()
                        self.job_store.update(job_id, stage="cancelled", error=error, result={})
                        session.review_stage = "cancelled"
                        session.pending_questions = []
                        session.pending_questions_version = None
                        session._save_metadata()
                        self._mcp_attempts.pop(job_id).close()
                        return {"ok": False, "status": 409, "stage": "cancelled", "error": error}
            # 전사 중 취소가 남긴 실행기 플래그가 답변 재개를 즉시 중단시키지 않게 한다 (#182).
            self._clear_stale_cancel_flag(session)
            if requester:
                self.job_store.update(
                    job_id, request={**(admitted.get("request") or {}), "requested_by": requester},
                    **({} if kept else {"result": _without_conversation(admitted.get("result") or {})}))
            self._begin_authoring(job_id, session, accepted_answers=answers, minutes_binding=binding)
        try:
            runner = runner_for(choice, self.authoring_runner)
            if runner is None or not hasattr(runner, "resume"):
                self.job_store.update(job_id, stage="failed", error="작성 실행기 미연결 — 재개 불가")
                return {"ok": False, "error": "작성 실행기 미연결 — 재개 불가"}
            # 대화창에는 내부 질문 id(q1) 대신 질문 번호를 쓴다 — 에이전트 질문이 "1. …"로 번호를 단다.
            order = [str(q.get("id")) for q in (prior.get("questions") or []) if isinstance(q, dict)]

            def _answer_line(a: dict) -> str:
                qid = str(a.get("id", "?"))
                label = f"{order.index(qid) + 1}." if qid in order else ("덧붙임:" if qid == "note" else f"{qid}:")
                return f"{label} {a.get('answer', a.get('text', '')) or '(미확인으로 진행)'}"

            def should_cancel() -> bool:
                return self._minutes_job_cancelled(job_id) or self._mcp_project_changed(session, mcp_project)

            self._chat(
                session, "user", "answer",
                "\n".join(_answer_line(a) for a in answers if isinstance(a, dict)),
                job_id=job_id,
                question_ids=[
                    str(a.get("id", "")) for a in answers
                    if isinstance(a, dict) and str(a.get("id", "")) != "note"
                ],
                source=source,
            )
            # 화면은 세션 단계로 질문 패널을 그린다. 작성이 끝날 때까지 `awaiting_answer`로 두면
            # 답한 질문이 다시 보여 또 누르게 된다. 끝나면 아래에서 결과 단계로 바꾼다.
            session.review_stage = "authoring"
            session._save_metadata(preserve_index=True)
            passed = answers if kept or fresh_without_sources else [
                {**a, "answer": f"{asked[str(a.get('id'))]} → {a.get('answer', a.get('text', ''))}"}
                if isinstance(a, dict) and str(a.get("id")) in asked else a for a in answers]

            def _finish() -> Dict[str, Any]:
                nonlocal extra_inputs
                try:
                    write_gate = self._consent_gate(session, choice, reference_proof, ticket_places)
                    gate = self._review_gate(session, press, choice, reference_proof, ticket_places, account_id)
                    if refused := write_gate():
                        self._refuse_job(job_id, session, refused)
                        return {"ok": False, "job_id": job_id, "stage": "failed", "error": refused}
                    if mcp_attempt is not None and not isinstance(runner, TextRunner):
                        shadow = mcp_attempt.shadow
                        selection = mcp_attempt.prior
                        author_inputs = mcp_attempt.extra_inputs
                        if selection is not None:
                            author_inputs = prior_minutes.replace_input(
                                author_inputs, selection.path if selection.sources else None,
                            )
                        if mcp_attempt.reference is not None and mcp_attempt.reference not in author_inputs:
                            author_inputs = (*author_inputs, mcp_attempt.reference)
                        current = mcp_attempt.resume_version(prior)
                        baseline = next_minutes_version(shadow.session_dir / "minutes") - 1
                        _reset_pending_questions(shadow.session_dir)
                        copy_gate = selection.checked_copy if selection else None

                        def resume_gate():
                            if new_attempt_requester and search_scope.prepare(
                                mcp_attempt.root, requester, root=self.session_manager.base_dir,
                            ) == search_scope.NOTHING:
                                return "참고 자료의 열람 권한을 확인할 수 없습니다. 다시 작성하세요."
                            return (selection.before_call() if selection else None) or write_gate()

                        with self._bind_progress(job_id, publish=selection is None), guard_model_inputs(copy_gate):
                            run_res = call_paid_model(
                                runner.resume, shadow.bundle_path, profile, meeting_meta, passed,
                                opencode_session, extra_inputs=author_inputs,
                                current_version=current, next_version=baseline + 1,
                                should_cancel=should_cancel, before_call=resume_gate,
                                still_on=choice.still_on,
                            )
                            collected = _collect_authoring_result(
                                session=shadow, run_res=run_res, doc_profile=profile,
                                meeting_date=meeting_meta.get("meeting_date"),
                                needs_confirmation=list(prior.get("needs_confirmation") or []),
                                skill_version=skill_version_digest(), transcript_reused=True,
                                resumed_from_answer=True, runner=runner, meeting_meta=meeting_meta,
                                extra_inputs=author_inputs, should_cancel=should_cancel,
                                prior_version=baseline, rebuild_inputs=pending.get("rebuild_inputs"),
                                mcp_project=mcp_project, choice=choice,
                                gate=gate,
                                write_gate=write_gate,
                                prior_selection=selection,
                            )
                        records = collected["minutes_records"]
                        result = {**prior, **{key: collected[key] for key in (
                            "report_text", "questions", "opencode_session", "review_stage",
                            "author_error", "validation_errors", "review", "unfinished_notices",
                        )}, "minutes_versions": [r["version"] for r in records],
                            "minutes_files": [{"version": r["version"], "files": r["files"],
                                               "stage": r["stage"]} for r in records],
                            "minutes_version": collected["current_version"],
                            "minutes_sha256": next((r["sha256"] for r in records
                                                   if r["version"] == collected["current_version"]), None),
                            "confirmed_answers": confirmed_answers,
                            "resumed_from_answer": True,
                            "aborted": collected.get("aborted", False)}
                        result.pop("pending_resume", None)
                        if collected.get("inputs_refused"):
                            result["inputs_refused"] = True
                        return self._commit_mcp_attempt(job_id, mcp_attempt, result, source=source)
                    extra_inputs = prior_minutes.replace_input(
                        extra_inputs, self._prepare_references(session, choice, job_id))
                    # Exclude both the original baseline and all files predating this resume.
                    resume_base_version = max(
                        int(prior.get("authoring_base_version") or 0),
                        next_minutes_version(session.session_dir / "minutes") - 1,
                    )
                    with self._bind_progress(job_id):
                        # 판본이 있는 세션이면 판본 재개 문구로 실행해 새 판본을 쌓는다.
                        # 판본이 없으면(작성 전 차단 질문 답변) 기존 문구를 쓴다.
                        _cur = getattr(session, "minutes_current_version", None) or prior.get("minutes_version")
                        try:
                            _cur_int = int(_cur) if _cur else None
                        except (TypeError, ValueError):
                            _cur_int = None
                        if _cur_int:
                            _next_int = max(
                                next_minutes_version(session.session_dir / "minutes"),
                                _cur_int + 1,
                            )
                        else:
                            _next_int = None
                        _reset_pending_questions(session.session_dir, binding=binding)
                        admit = None
                        if isinstance(runner, TextRunner):
                            basis = text_authoring.basis(session)
                            run_res = call_paid_model(
                                runner.resume, session.bundle_path, meeting_meta,
                                session.session_dir, answers=answers,
                                base_version=None if fresh_without_sources else _cur_int,
                                **text_authoring.inputs(session, should_cancel, choice), should_cancel=should_cancel,
                                still_on=choice.still_on,
                                before_call=write_gate if choice.legacy_reference_confirmed else None,
                            )
                            admit = partial(text_authoring.admit, session, basis)
                        else:
                            run_res = call_paid_model(
                                runner.resume, session.bundle_path, profile, meeting_meta, passed,
                                opencode_session, extra_inputs=extra_inputs,
                                current_version=_cur_int, next_version=_next_int,
                                should_cancel=should_cancel, before_call=write_gate,
                                still_on=choice.still_on,
                            )
                    # 취소된 잡의 완료 처리 차단 (2026-09-16): 판본 등록·검토·대화·
                    # stage·result 덮어쓰기를 건너뛰고 취소 정보 보존 + 세션만 병합.
                    try:
                        fresh = self.job_store.load(job_id) or {}
                    except Exception:
                        fresh = {}
                    if fresh.get("stage") == "cancelled" or (
                        isinstance(run_res, dict) and run_res.get("aborted")
                    ):
                        try:
                            existing = fresh.get("result") or {}
                            merged = dict(existing) if isinstance(existing, dict) else {}
                            late_session = (run_res or {}).get("opencode_session")
                            if late_session:
                                merged["opencode_session"] = late_session
                            self.job_store.update(job_id, stage="cancelled", result=merged)
                            if fresh.get("stage") != "cancelled":
                                session.review_stage = "cancelled"
                                session._save_metadata()
                        except Exception:
                            pass
                        return {"ok": False, "job_id": job_id, "stage": "cancelled",
                                "error": "사용자 취소"}
                    needs_confirmation = list(prior.get("needs_confirmation") or [])
                    collected = _collect_authoring_result(
                        session=session,
                        run_res=run_res,
                        doc_profile=profile,
                        meeting_date=meeting_meta.get("meeting_date") or session.meeting_date,
                        needs_confirmation=needs_confirmation,
                        skill_version=skill_version_digest(),
                        transcript_reused=bool(prior.get("transcript_reused")),
                        resumed_from_answer=True,
                        questions_asked=bool(prior.get("questions")),
                        runner=runner,
                        meeting_meta=meeting_meta,
                        extra_inputs=tuple(extra_inputs),
                        should_cancel=should_cancel,
                        prior_version=resume_base_version,
                        admit=admit,
                        gate=gate,
                        write_gate=write_gate,
                        rebuild_inputs=pending.get("rebuild_inputs"),
                        mcp_project=mcp_project,
                        choice=choice,
                        base_version=None if fresh_without_sources else _cur_int,
                    )
                    if collected.get("inputs_refused"):
                        if self._minutes_job_cancelled(job_id):
                            return {"ok": False, "job_id": job_id, "stage": "cancelled"}
                    elif collected.get("aborted") or should_cancel():
                        if not self._minutes_job_cancelled(job_id):
                            self.job_store.update(job_id, stage="cancelled")
                        versions = {int(r["version"]) for r in collected["minutes_records"]}
                        self._drop_late_minutes_versions(
                            session, self._minutes_version_numbers(session) - versions,
                            getattr(session, "minutes_current_version", None),
                            getattr(session, "last_report_text", "") or "",
                            getattr(session, "title", "") or "", versions,
                        )
                        return {"ok": False, "job_id": job_id, "stage": "cancelled",
                                "error": "사용자 취소"}
                    pipeline_res = dict(prior)
                    pipeline_res.update({
                        "minutes_versions": [r["version"] for r in collected["minutes_records"]],
                        "minutes_files": [
                            {"version": r["version"], "files": r.get("files", []), "stage": r.get("stage")}
                            for r in collected["minutes_records"]
                        ],
                        "minutes_version": collected["current_version"],
                        "minutes_sha256": next(
                            (r["sha256"] for r in collected["minutes_records"]
                             if r["version"] == collected["current_version"]), None),
                        "review": collected["review"],
                        "unfinished_notices": collected["unfinished_notices"],
                        "report_text": collected["report_text"] or (
                            "" if collected["unfinished_notices"] else prior.get("report_text", "")),
                        "questions": collected["questions"],
                        "opencode_session": collected["opencode_session"],
                        "validation_errors": collected["validation_errors"],
                        "author_error": collected["author_error"],
                        "review_stage": collected["review_stage"],
                        "needs_confirmation": needs_confirmation,
                        "resumed_from_answer": True,
                        "resume_count": int(prior.get("resume_count") or 0) + 1,
                        "confirmed_answers": confirmed_answers,
                        "reference_sources": collected["reference_sources"],
                        "mcp_project": mcp_project,
                    })
                    if collected["review_stage"] == "awaiting_answer":
                        pipeline_res["pending_resume"] = {
                            "opencode_session": collected["opencode_session"],
                            "profile": profile,
                            "meeting_meta": meeting_meta,
                            "rebuild_inputs": pending.get("rebuild_inputs"),
                            "extra_inputs": [str(p) for p in extra_inputs],
                        }
                    else:
                        pipeline_res.pop("pending_resume", None)
                    refused = bool(collected.get("inputs_refused"))
                    if refused:
                        pipeline_res["inputs_refused"] = True
                    pipeline_res = self._carry_progress_fields(job_id, pipeline_res)
                    with self._minutes_cancel_lock:
                        if self._minutes_job_cancelled(job_id):
                            return {"ok": False, "job_id": job_id, "stage": "cancelled"}
                        session.review_stage = collected["review_stage"]
                        preserve_index = refused or session.review_stage == "failed"
                        if collected["current_version"] or not preserve_index:
                            if collected["current_version"]:
                                session.minutes_current_version = collected["current_version"]
                                rebuilt = None if refused else _completed_memo_only_replacement(session, pipeline_res)
                                if (rebuilt is not None and rebuilt > resume_base_version
                                        and getattr(session, "memo_only_rebuilt_version", None) is None):
                                    session.memo_only_rebuilt_version = rebuilt
                                if not refused and not collected["validation_errors"]:
                                    session.sync_inferred_title()
                            session.pending_questions = collected["questions"]
                            session.pending_questions_version = collected["current_version"] if session.pending_questions else None
                            if collected["report_text"]:
                                session.last_report_text = collected["report_text"][:4000]
                        session._save_metadata(preserve_index=preserve_index)
                        self._chat_for_result(session, job_id, pipeline_res, source=source)
                        updated = self.job_store.update(
                            job_id, stage=collected["review_stage"], result=pipeline_res,
                            error=str(collected.get("author_error") or "") if collected["review_stage"] == "failed" else ""
                        )
                        if not updated or updated.get("stage") != collected["review_stage"]:
                            return {"ok": False, "job_id": job_id, "stage": (updated or {}).get("stage")}
                    self.broadcaster.broadcast(
                        "pipeline_completed", dict(pipeline_res, job_id=job_id)
                    )
                    return {"ok": True, "job_id": job_id, "stage": collected["review_stage"],
                            "result": pipeline_res}
                except Exception as exc:
                    self._resume_failed(job_id, session, exc)
                    if background:
                        log.exception("답변 재개 실패: %s", job_id)
                        return {"ok": False, "job_id": job_id, "stage": "failed", "error": public_error(exc)}
                    raise
                finally:
                    if mcp_attempt is not None:
                        self._finish_mcp_attempt(job_id)
                    lock.release()

            handed_off = True
            if background:
                # 작성·검토는 몇 분 걸린다. 요청을 그동안 붙잡으면 팀 서버 중계가 먼저 끊겨
                # 화면이 실패로 오인한다(2026-10-02·10-06 운영 사례). 접수까지만 하고 응답한다.
                threading.Thread(
                    target=_finish, name=f"answer-resume-{job_id}"[:64], daemon=True,
                ).start()
                return {"ok": True, "job_id": job_id, "stage": "authoring", "accepted": True}
            return _finish()
        finally:
            if not handed_off:
                lock.release()

    def _resume_failed(self, job_id: str, session: Any, exc: BaseException) -> None:
        reason = f"{type(exc).__name__}: {public_error(exc)}"
        record: Dict[str, Any] = {}
        try:
            record = self.job_store.load(job_id) or {}
            if record.get("stage") == "cancelled":
                return
        except Exception:
            pass
        try:
            session.review_stage = self._current_version_stage(
                session, record.get("result") or {}) or "failed"
            session._save_metadata(preserve_index=True)
        except Exception:
            pass
        try:
            self._chat(session, "system", "error", f"답변을 반영하지 못했습니다: {reason}", job_id=job_id)
        except Exception:
            log.exception("답변 재개 실패 사유를 대화에 남기지 못함: %s", job_id)
        try:
            self.job_store.update(job_id, stage="failed", error=reason)
        except Exception:
            pass

    @staticmethod
    def _current_version_stage(session: Any, result: Dict[str, Any]) -> Optional[str]:
        """Restore the document stage only for an attempt with registered output."""
        if not isinstance(result, dict):
            return None
        version = result.get("minutes_version")
        if not version or version not in (result.get("minutes_versions") or []):
            return None
        current = getattr(session, "minutes_current_version", None)
        if not current:
            return None
        try:
            index = json.loads(
                read_session_text(session.session_dir / "minutes" / "index.json", encoding="utf-8"))
            for ver in (index.get("versions") or []):
                if int(ver.get("version", 0)) == int(current) and ver.get("stage") == "validation_failed":
                    return "validation_failed"
        except (OSError, ValueError, TypeError):
            pass
        return "review_pending"

    def _auto_retry_interrupted_transcribe(self) -> None:
        """Restart auto-retry (#508): re-queue a transcribe-killed minutes job once.

        서버 재시작으로 전사 중에 끊긴 작업은 서버가 스스로 한 번 다시 돌린다.
        전사가 끝나고 작성 단계에서 끊긴 작업은 기존처럼 두지 않는다
        (유료 작성의 중복 실행 방지). 같은 계열을 끝없이 반복하지 않게
        재접수한 기록에 `auto_restarted`를 남기고, 다음 재시작에서는 건드리지
        않는다.
        """
        try:
            jobs_dir = self.job_store.jobs_dir
            latest_by_session: Dict[str, Dict[str, Any]] = {}
            for path in sorted(jobs_dir.glob("*.json")):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if record.get("phase") != "minutes":
                    continue
                sid = str(record.get("session_id") or "")
                if not sid:
                    continue
                key = (str(record.get("created_at") or ""),
                       str(record.get("updated_at") or ""),
                       str(record.get("job_id") or ""))
                prev = latest_by_session.get(sid)
                if prev is None or key >= (
                        str(prev.get("created_at") or ""),
                        str(prev.get("updated_at") or ""),
                        str(prev.get("job_id") or "")):
                    latest_by_session[sid] = record
            candidates: List[Dict[str, Any]] = []
            # Select the latest minutes attempt across all stages first: a
            # newer cancellation or terminal result supersedes old work.
            # Recovery rewrites updated_at, so created_at orders attempts (#508).
            for sid in sorted(latest_by_session):
                record = latest_by_session[sid]
                if record.get("stage") != "unclear_retry_needed":
                    continue
                req = record.get("request")
                # Author-only attempts still supersede older transcription,
                # but recovery must preserve their operation for a user retry.
                if isinstance(req, dict) and (req.get("operation")
                        or str(req.get("kind") or "") in AUTHOR_ONLY_KINDS):
                    continue
                if record.get("auto_restarted"):
                    continue
                if record.get("auto_restart_of"):
                    continue
                if isinstance(req, dict) and req.get("auto_restart_of"):
                    continue
                try:
                    attempts = int(record.get("attempts") or 0)
                except (TypeError, ValueError):
                    attempts = 0
                if attempts >= 2:
                    continue
                pre_stage = None
                for entry in reversed(record.get("stages") or []):
                    stage = entry.get("stage") if isinstance(entry, dict) else None
                    if stage != "unclear_retry_needed":
                        pre_stage = stage
                        break
                if pre_stage not in ("queued", "running"):
                    continue
                if (pre_stage == "queued" and attempts == 0
                        and job_lane_for(record.get("phase"), req) == "author"):
                    continue
                candidates.append(record)
        except Exception:
            log.exception("중단된 전사 자동 재시도 대상 조회 실패")
            return
        for record in candidates:
            try:
                self._auto_retry_interrupted_job(record)
            except Exception:
                log.exception("중단된 전사 자동 재시도 접수 실패: %s",
                              record.get("job_id"))

    def _auto_retry_interrupted_job(self, record: Dict[str, Any]) -> None:
        """Unclear transcribe-phase job one retry, reusing its stored request."""
        job_id = str(record.get("job_id") or "")
        session_id = str(record.get("session_id") or "")
        if not job_id or not session_id:
            return
        try:
            session = self.session_manager.get_session_for_write(session_id)
        except SessionDamagedError:
            return
        if session is None:
            return
        if getattr(session, "transcribe_status", "idle") != "unclear_retry_needed":
            return
        request = record.get("request")
        if not isinstance(request, dict):
            request = {}
        is_dry_run = bool(request.get("dry_run"))
        profile = request.get("profile")
        meeting_date = request.get("meeting_date")
        reuse_transcript = request.get("reuse_transcript", True)
        if not isinstance(reuse_transcript, bool):
            reuse_transcript = True
        memo_only = bool(request.get("memo_only", False))
        press_kw = {"press": request["press"]} if isinstance(request.get("press"), dict) else {}
        request_info = {
            **press_kw,
            "dry_run": is_dry_run,
            "profile": profile,
            "meeting_date": meeting_date,
            "reuse_transcript": reuse_transcript,
            "memo_only": memo_only,
            "mode": "dry-run" if is_dry_run else "live",
            "auto_restart_of": job_id,
            **({"requested_by": request["requested_by"]} if request.get("requested_by") else {}),
            **({"own_voice_at_press": True} if request.get("own_voice_at_press") is True else {}),
        }

        def _factory(new_job_id: str) -> Callable[[], None]:
            def _run() -> None:
                saved_press = press_kw.get("press", {})
                if (not is_dry_run and getattr(self, "isolated_keys", False)
                        and "shared" in (saved_press.get("key_source"), saved_press.get("voice_key_source"))):
                    with self._minutes_cancel_lock:
                        if not self._minutes_job_cancelled(new_job_id):
                            self._refuse_job(new_job_id, session, presses.NEEDS_PRESS)
                    return
                self.run_minutes_job(
                    job_id=new_job_id,
                    session_id=session_id,
                    dry_run=is_dry_run,
                    profile=profile,
                    meeting_date=meeting_date,
                    reuse_transcript=reuse_transcript,
                    memo_only=memo_only,
                    **press_kw,
                )

            return _run

        on_accept = (None if is_dry_run
                     else lambda: self._reset_stage_for_new_minutes_job(session))
        # 쓴 예산을 먼저 남긴다. 대체 작업이 생기기 전에 원본에 표시해야
        # 그 사이 재시작이 같은 계열을 또 자동 재시도하지 않는다 (#508).
        self.job_store.update(
            job_id, auto_restarted=True,
            error=(stored_error_for_reply(record)
                   + " 서버 재시작 시 전사부터 한 번 자동 재시도 접수함.").strip())
        # 대체 작업은 태어난 순간부터 재시도 불가로 접수한다. 접수 뒤에
        # 표시를 쓰면 워커의 running 전이와 경합해 표시가 지워지고,
        # 그 표시 없는 대체 작업을 다음 재시작이 또 자동 재시도한다.
        # 요청 안의 계열(request.auto_restart_of)은 덮어쓰기에서도 살아
        # 표시 유실의 안전망이 된다.
        self.job_runner.submit(
            session_id, "minutes", request_info, _factory, on_accept=on_accept,
            initial={"auto_restarted": True, "auto_restart_of": job_id})

    def _begin_authoring(self, job_id: str, session: Any, *, dry_run=False, **fields: Any) -> None:
        if not dry_run and "minutes_binding" not in fields:
            fields["minutes_binding"] = bind_minutes(session.session_dir)
        self.job_store.update(
            job_id, stage="authoring",
            first_new_version=next_minutes_version(Path(session.session_dir) / "minutes"), **fields)

    def _keep_interrupted_minutes(self, record: Dict[str, Any]) -> None:
        stages = [s.get("stage") for s in record.get("stages") or []]
        if record.get("phase") != "minutes" or "authoring" not in stages[-2:]:
            return
        session = self.session_manager.get_session_for_write(str(record.get("session_id") or ""))
        if session is None:
            return
        with MinutesArtifacts(session.session_dir) as artifacts:
            if not artifacts.owns_minutes(record.get("minutes_binding"), restored=True):
                return
            minutes_id = artifacts.directory_id(("minutes",))
            index = _artifact_minutes_index(artifacts)
        listed = {v.get("version") for v in index["versions"]}
        first_new = record.get("first_new_version")
        files = [f for f in collect_minutes_outputs(session.session_dir, expected_minutes_id=minutes_id)
                 if first_new and f["version"] >= first_new and f["version"] not in listed]
        if any(f["kind"] == "main" for f in files):
            keep_current, notice = judge_unfinished(
                session, files, "서버가 다시 켜져 작성이 중단됐습니다", current_version=index["current_version"])
            doc_profile, needs_confirmation = normalize_doc_profile(getattr(session, "doc_profile", None))
            if register_skill_outputs(
                session.session_dir, files, doc_profile, session.meeting_date,
                [*needs_confirmation, notice], {"reference_sources": True}, keep_current=keep_current,
                expected_minutes_id=minutes_id,
            ):
                self._chat(session, "agent", "notice", notice, job_id=record.get("job_id"))
        with MinutesArtifacts(session.session_dir) as artifacts:
            if artifacts.directory_id(("minutes",)) != minutes_id:
                return
            current = _artifact_minutes_index(artifacts)["current_version"]
        if current and not session.minutes_current_version:
            session.minutes_current_version = current
            session._save_metadata(preserve_index=True)

    def _interrupted_author_attempt(self, session: Any) -> Optional[Dict[str, Any]]:
        latest: Optional[Dict[str, Any]] = None
        try:
            paths = sorted(self.job_store.jobs_dir.glob("*.json"))
        except OSError:
            return None
        for path in paths:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if record.get("session_id") != session.session_id \
                    or record.get("phase") != "minutes":
                continue
            key = (str(record.get("created_at") or ""),
                   str(record.get("updated_at") or ""),
                   str(record.get("job_id") or ""))
            if latest is None:
                latest = record
                continue
            prev = (str(latest.get("created_at") or ""),
                    str(latest.get("updated_at") or ""),
                    str(latest.get("job_id") or ""))
            if key >= prev:
                latest = record
        if latest is None or latest.get("stage") != "unclear_retry_needed":
            return None
        if getattr(session, "transcribe_status", "idle") == "unclear_retry_needed":
            return None
        try:
            if self.job_store.find_active(session.session_id, "minutes") is not None:
                return None
        except Exception:
            return None
        req = latest.get("request")
        if not isinstance(req, dict):
            req = {}
        if req.get("dry_run") is True:
            return None
        pre_stage = None
        for entry in reversed(latest.get("stages") or []):
            stage = entry.get("stage") if isinstance(entry, dict) else None
            if stage != "unclear_retry_needed":
                pre_stage = stage
                break
        if pre_stage not in ("queued", "running", "authoring", "transcribed"):
            return None
        if job_lane_for(latest.get("phase"), req) != "author" \
                and pre_stage not in ("authoring", "transcribed"):
            return None
        if self._current_version_stage(session, latest.get("result") or {}) is not None:
            return None
        return latest

    def _mark_interrupted_authoring(self) -> None:
        for session in list(self.session_manager.sessions.values()):
            if getattr(session, "metadata_damaged", ""):
                continue
            if getattr(session, "review_stage", "") not in ("idle", "review_pending"):
                continue
            try:
                attempt = self._interrupted_author_attempt(session)
            except Exception:
                log.exception("중단된 작성 표시 조회 실패: %s", session.session_id)
                continue
            if attempt is None:
                continue
            try:
                session.review_stage = "unclear_retry_needed"
                session._save_metadata(preserve_index=True)
            except Exception:
                log.exception("중단된 작성 표시 실패: %s", session.session_id)

    def _release_stale_authoring(self) -> None:
        """Release persisted answer-resume state after startup job recovery.

        An interrupted attempt without registered output stays uncertain even
        when the session has preserved minutes from an earlier attempt.
        """
        reclaim_mcp = McpAuthoringAttempt.workspace_is_private(self._mcp_workspace_root)
        for session_id in list(self.session_manager.sessions):
            try:
                session = self.session_manager.get_session_for_write(session_id)
            except SessionDamagedError:
                continue
            if session is None:
                continue
            if reclaim_mcp:
                self._reclaim_abandoned_mcp_workspaces(session)
            if getattr(session, "review_stage", "") != "authoring":
                continue
            try:
                if self.job_store.find_active(session.session_id, "minutes") is not None:
                    continue
                latest = self._latest_minutes_job(session.session_id) or {}
                session.review_stage = self._current_version_stage(
                    session, latest.get("result") or {}) or "unclear_retry_needed"
                session._save_metadata(preserve_index=True)
            except Exception:
                log.exception("작성 중 세션 정리 실패: %s", session.session_id)

    def _reclaim_abandoned_mcp_workspaces(self, session: RecordingSession) -> None:
        lock = SessionLock(session.session_dir / "job.lock")
        for workspace in self._mcp_workspace_root.glob(McpAuthoringAttempt.workspace_prefix(session) + "*"):
            if not lock.acquire():
                continue
            try:
                McpAuthoringAttempt.discard_workspace(workspace)
            except OSError:
                log.warning("MCP authoring workspace cleanup failed")
            finally:
                lock.release()

    # ------------------------------------------------------------------
    # 대화 파일 쓰기 (계획 §4.3) — 세션 폴더 `chat/messages.jsonl`
    # ------------------------------------------------------------------
    def _merge_backup_sources(self, job_id: str, session: RecordingSession) -> None:
        """예비 녹음을 기다렸다가 합친 전사 입력을 만든다(#319).

        아직 보내는 예비 녹음은 주 녹음이 끝난 뒤 backup_merge.WAIT_SEC까지 기다린다. 그때도
        끝나지 않았으면 조각이 끊긴 예비 녹음만 끊긴 녹음처럼 서버가 끝내고 받은 만큼 합친다.
        아직 조각이 오는 예비 녹음은 끄지 않고 이번 합치기에서만 뺀다(서버가 끝낸 주 녹음 뒤에도
        예비는 이어 녹음한다). 쓸 예비 녹음이 없거나 합치지 못하면 주 녹음만으로 쓴다.
        """
        from . import backup_merge
        from .backups import find as find_backup
        if not session.backup_sources:
            if session.merge_info:
                with session._lock:
                    session.merge_info = {}
                    session._save_metadata()
            return
        deadline = (session.stopped_at or datetime.datetime.now()) \
            + datetime.timedelta(seconds=backup_merge.WAIT_SEC)
        told = False
        while True:
            found = [(e, find_backup(self, str(e.get("session_id") or ""))) for e in list(session.backup_sources)]
            waiting = [b for _, b in found if b is not None
                       and (b.status == "recording" or b.late_chunk_recovery_open())]
            if not waiting:
                break
            if datetime.datetime.now() >= deadline:
                for backup in waiting:
                    backup.stop_stalled({"name": "회의록 작성"})
                found = [(e, find_backup(self, str(e.get("session_id") or ""))) for e in list(session.backup_sources)]
                break
            if self._minutes_job_cancelled(job_id):
                return
            if not told:
                told = True
                self._chat(session, "system", "stage",
                           "예비 녹음이 다 올라오기를 기다립니다. 주 녹음이 끝나고 10분이 지나면 받은 만큼으로 씁니다.",
                           job_id=job_id)
            time.sleep(backup_merge.POLL_SEC)
        usable = [b for _, b in found if b is not None and b.status == "completed" and b.bytes_written > 0]
        skipped = [{"session_id": str(e.get("session_id") or ""),
                    "reason": "missing" if b is None else "recording" if b.status == "recording" else "empty"}
                   for e, b in found if b not in usable]
        info: Dict[str, Any] = {}
        if usable:
            try:
                end = session.trim_info.get("end_sec") if session.trim_info.get("trimmed_file") else None
                end_sec = float(end) if end is not None else None
                sources = [backup_merge.source_of(session, session.decodable_audio_path(), "main")]
                sources += [backup_merge.source_of(b, b.decodable_audio_path(), b.session_id) for b in usable]
                merged_path = session.session_dir / backup_merge.MERGED_NAME
                expected_fingerprint = backup_merge.source_fingerprint(sources, end_sec)
                with session._lock:
                    existing = dict(session.merge_info) if isinstance(session.merge_info, dict) else {}
                try:
                    merged_ready = merged_path.is_file() and merged_path.stat().st_size > 0
                except OSError:
                    merged_ready = False
                if (
                    merged_ready
                    and isinstance(expected_fingerprint, str)
                    and bool(expected_fingerprint)
                    and existing.get("input_fingerprint") == expected_fingerprint
                    and existing.get("merged_file") == backup_merge.MERGED_NAME
                ):
                    merge_skipped = [
                        item for item in (existing.get("skipped") or [])
                        if isinstance(item, dict) and "label" in item
                    ]
                    info = dict(existing)
                    info["skipped"] = skipped + merge_skipped
                else:
                    info = backup_merge.merge(sources, merged_path, end_sec=end_sec)
                    info["skipped"] = skipped + list(info.get("skipped") or [])
            except Exception as exc:
                log.warning("backup merge failed for %s: %s", session.session_id, exc)
                self._chat(session, "system", "stage",
                           "예비 녹음을 합치지 못해 주 녹음만으로 씁니다. 예비 녹음 파일은 그대로 있습니다.",
                           job_id=job_id)
                info = {}
        with session._lock:
            if session.merge_info != info:
                session.merge_info = info
                session._save_metadata()

    def _chat(
        self,
        session: Any,
        role: str,
        kind: str,
        text: str,
        job_id: Optional[str] = None,
        version: Optional[int] = None,
        question_ids: Optional[List[str]] = None,
        source: Optional[str] = None,
        questions: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """대화 한 줄 기록. 실패해도 잡 진행을 막지 않는다."""
        if session is None:
            return
        try:
            clean = user_facing_error(text) if kind == "error" else text
            append_chat_message(
                session.session_dir, role=role, kind=kind, text=clean,
                job_id=job_id, version=version, question_ids=question_ids, source=source,
                questions=questions, safe_error=kind in ("error", "review"),
            )
        except Exception:
            pass

    def _chat_for_result(
        self,
        session: Any,
        job_id: str,
        pipeline_res: Dict[str, Any],
        revision: bool = False,
        source: Optional[str] = None,
    ) -> None:
        """작성·재개·수정 결과를 대화로 남긴다 (질문·완료 보고·검토·오류).

        메시지 본문은 에이전트 출력 그대로다 — 연결부가 요약하거나 고쳐 쓰지 않는다.
        """
        if session is None or not isinstance(pipeline_res, dict):
            return
        for notice in [*(pipeline_res.get("attachment_notices") or []),
                       *(pipeline_res.get("unfinished_notices") or [])]:
            self._chat(
                session, "agent", "notice", user_facing_error(notice), job_id=job_id, source=source,
            )
        stage = pipeline_res.get("review_stage")
        questions = pipeline_res.get("questions") or []
        if questions:
            lines = [
                f"{i + 1}. {str(q.get('question', '')).strip()}"
                for i, q in enumerate(questions) if isinstance(q, dict)
            ]
            self._chat(
                session, "agent", "question", "\n".join(lines), job_id=job_id,
                question_ids=[str(q.get("id", "")) for q in questions if isinstance(q, dict)],
                source=source, questions=questions,
            )
            return
        version = pipeline_res.get("minutes_version")
        report_text = str(pipeline_res.get("report_text") or "")
        if stage in ("review_pending", "validation_failed") and report_text:
            self._chat(
                session, "agent", "revision" if revision else "report", report_text,
                job_id=job_id, version=version if isinstance(version, int) else None,
                source=source,
            )
        review = pipeline_res.get("review") or {}
        if review.get("ran"):
            if review.get("error"):
                review_text = f"검토 실패, 작성본 유지: {review['error']}"
            else:
                review_text = f"검토를 거쳐 v{review.get('version')}로 정리했습니다."
            self._chat(
                session, "agent", "review", review_text, job_id=job_id,
                version=review.get("current_version") if isinstance(
                    review.get("current_version"), int) else None,
                source=source,
            )
        if pipeline_res.get("author_error"):
            self._chat(
                session, "system", "error", str(pipeline_res["author_error"]),
                job_id=job_id, source=source,
            )

    # ------------------------------------------------------------------
    # 전사 분할 진행률 (계획 §3.2) — result.transcribe_progress
    # ------------------------------------------------------------------
    def _watch_transcribe_progress(
        self, job_id: str, session: Any, stop: threading.Event
    ) -> None:
        """전사 subprocess가 남기는 사이드카를 읽어 잡 기록에 옮긴다.

        분할 수를 모르는 실행(짧은 오디오·dry-run)은 사이드카가 없으므로
        필드도 생기지 않는다 — 화면은 그 경우 회전형 링으로 둔다.
        """
        path = transcribe_progress_path(session.session_dir)
        last: Optional[Dict[str, int]] = None
        while not stop.wait(2.0):
            progress = read_transcribe_progress(path)
            if progress is None or progress == last:
                continue
            last = progress
            try:
                record = self.job_store.load(job_id) or {}
                result = dict(record.get("result") or {})
                result["transcribe_progress"] = dict(progress)
                self.job_store.update(job_id, result=result)
            except Exception:
                continue

    def _carry_progress_fields(
        self, job_id: str, pipeline_res: Dict[str, Any]
    ) -> Dict[str, Any]:
        """실행 중 쌓인 진행 필드를 최종 결과에도 남긴다.

        최종 `result` 교체가 `transcribe_progress`·`progress_text`를 지워
        화면이 폴링으로 읽던 값이 사라지는 것을 막는다.
        """
        try:
            record = self.job_store.load(job_id) or {}
            prior = record.get("result") or {}
            for key in ("transcribe_progress", "progress_text", "context_status", "context_status_job"):
                value = prior.get(key)
                if value is not None and key not in pipeline_res:
                    pipeline_res[key] = value
        except Exception:
            pass
        return pipeline_res

    def _set_progress_text(self, job_id: str, text: str) -> None:
        """작성 중 최신 진행 문장 한 줄을 잡 기록에 갱신한다 (폴링 표시용)."""
        try:
            record = self.job_store.load(job_id) or {}
            result = dict(record.get("result") or {})
            if result.get("progress_text") == text:
                return
            result["progress_text"] = text
            self.job_store.update(job_id, result=result)
        except Exception:
            pass

    def _record_context_status(self, job_id: str) -> None:
        record = self.job_store.load(job_id)
        if not isinstance(record, dict) or (record.get("request") or {}).get("dry_run"):
            return
        if record.get("stage") not in ("queued", "running", "transcribed", "authoring", "awaiting_answer"):
            return
        prior = dict(record.get("result") or {})
        if prior.get("context_status_job") == job_id:
            return
        sid = str(record.get("session_id") or "")
        session = self.session_manager.get_session_for_write(sid)
        if session is None:
            return
        revision = getattr(session, "note_revision", "")
        from realminute.context import context_source_status
        project, _, project_id = access.plain_project(session.project, "", getattr(session, "project_id", "") or "")
        status = context_source_status(project, project_id, session.display_title(), getattr(session, "meeting_date", None))
        snapshot = {"job_id": job_id, "at": datetime.datetime.now().isoformat(), "sources": status}
        # Slow source checks must not publish into a cancelled, replaced or restored copy.
        # Match delete's lock order: admission, then trash/restore publication.
        from realminute.job import _SubmitFileLock
        with _SubmitFileLock(self.job_store.jobs_dir), _TRASH_LOCK:
            fresh = self.job_store.load(job_id)
            if not isinstance(fresh, dict) or fresh.get("stage") not in ("queued", "running", "transcribed", "authoring", "awaiting_answer"):
                return
            active = self.job_store.find_active(sid, "minutes")
            if isinstance(active, dict) and active.get("job_id") != job_id:
                return
            if self.session_manager.get_session_for_write(sid) is not session or getattr(session, "note_revision", "") != revision:
                return
            atomic_write_json(session.session_dir / "context-status.json", snapshot)
            self.job_store.update(job_id, result={**dict(fresh.get("result") or {}),
                                  "context_status": snapshot, "context_status_job": job_id})

    def _bind_progress(self, job_id: str, *, publish: bool = True) -> Any:
        """실행기에 진행 문장 콜백을 붙이고 끝나면 떼는 컨텍스트 매니저.

        기본 모델 회의는 한 실행기를 공유하면서 턴이 겹칠 수 있으므로,
        콜백은 바인딩한 스레드에만 붙는다 (#332). 공유 필드를 덮었다가
        지우는 방식은 남의 턴 문장을 자기 잡에 쓰고, 먼저 끝난 턴이
        나중 턴의 콜백까지 치운다. 같은 스레드 중첩은 이전 값을 살린다.

        Legacy runners with a shared callback hold the paid-model lock across
        binding, execution and restoration to keep other meetings isolated.
        """
        try:
            self._record_context_status(job_id)
        except Exception:
            log.exception("자료 연결 상태를 기록하지 못함: %s", job_id)
        runner = self.authoring_runner
        server = self

        class _Bound:
            def __enter__(self_inner):
                self_inner._locked = False
                callback = (lambda text: server._set_progress_text(job_id, text)) if publish else None
                local = getattr(runner, "_progress_local", None)
                if isinstance(local, threading.local):
                    self_inner._used_local = True
                    self_inner._prev = getattr(local, "callback", None)
                    local.callback = callback
                elif hasattr(runner, "progress_callback"):
                    PAID_MODEL_LOCK.acquire()
                    self_inner._locked = True
                    try:
                        self_inner._used_local = False
                        self_inner._prev = runner.progress_callback
                        runner.progress_callback = callback
                    except Exception:
                        PAID_MODEL_LOCK.release()
                        raise
                else:
                    self_inner._used_local = None
                return runner

            def __exit__(self_inner, *exc: Any) -> None:
                try:
                    if getattr(self_inner, "_used_local", None) is True:
                        local = getattr(runner, "_progress_local", None)
                        if isinstance(local, threading.local):
                            prev = getattr(self_inner, "_prev", None)
                            if prev is None:
                                try:
                                    del local.callback
                                except AttributeError:
                                    pass
                            else:
                                local.callback = prev
                    elif getattr(self_inner, "_used_local", None) is False:
                        if hasattr(runner, "progress_callback"):
                            runner.progress_callback = getattr(
                                self_inner, "_prev", None)
                except Exception:
                    pass
                finally:
                    if self_inner._locked:
                        PAID_MODEL_LOCK.release()

        return _Bound()

    # ------------------------------------------------------------------
    # 수정 요청 (계획 §4.4) — 항상 새 판본, 전사 재호출 없음
    # ------------------------------------------------------------------
    def _last_minutes_result(self, session_id: str) -> Dict[str, Any]:
        """같은 세션의 가장 최근 회의록 작업 결과 (opencode 세션·프로필 승계용)."""
        return self._last_minutes_record(session_id).get("result") or {}

    def _last_minutes_record(self, session_id: str) -> Dict[str, Any]:
        latest: Tuple[str, Dict[str, Any]] = ("", {})
        try:
            paths = sorted((self.recordings_dir / "_jobs").glob("*.json"))
        except OSError:
            return {}
        for path in paths:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if record.get("session_id") != session_id or record.get("phase") != "minutes":
                continue
            if (record.get("request") or {}).get("operation") == "transcript_only":
                continue
            if not isinstance(record.get("result"), dict):
                continue
            updated = str(record.get("updated_at") or "")
            if updated >= latest[0]:
                latest = (updated, record)
        return latest[1]

    def review_question_version(self, session: RecordingSession) -> Optional[int]:
        if session.review_stage != "review_pending" or not session.pending_questions:
            return None
        if session.pending_questions_version is not None:
            return session.pending_questions_version
        prior = self._last_minutes_result(session.session_id)
        version = prior.get("minutes_version")
        if prior.get("questions") == session.pending_questions and type(version) is int and version > 0:
            return version
        return None

    def _matches_review_questions(
        self, session: RecordingSession, version: Optional[int], answers: Dict[str, Tuple[str, str]],
    ) -> bool:
        with session._lock:
            if version is None or version != session.minutes_current_version or version != self.review_question_version(session):
                return False
            questions = {q["id"]: q["question"].strip() for q in session.pending_questions
                         if isinstance(q, dict) and isinstance(q.get("id"), str)
                         and isinstance(q.get("question"), str) and q["question"].strip()}
            return bool(answers) and all(questions.get(qid) == question for qid, (question, _) in answers.items())

    # ------------------------------------------------------------------
    # 사람 직접 수정 → 백필 (2026-10-01). 모델을 부르지 않는 동기 처리다.
    # ------------------------------------------------------------------
    USER_EDIT_MAX_CHARS = 400_000

    @staticmethod
    def _normalize_user_edit(text: str) -> str:
        """줄바꿈을 LF로, 끝 공백을 줄바꿈 하나로 맞춘다(같은 내용 판정·저장 공통)."""
        body = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
        return body.rstrip() + "\n" if body.strip() else ""

    @staticmethod
    def _minutes_h1(text: str) -> str:
        match = re.search(r"^#\s+(.+?)\s*$", text or "", re.MULTILINE)
        return match.group(1).strip() if match else ""

    def check_user_edit(self, session: Any, text: str) -> List[str]:
        """사람 수정본의 형식 검사. 제목은 고친 H1을 그대로 받는다 — 목록 제목이 따라간다.

        작성 모델 결과와 같은 `validate_minutes_text`를 쓴다. 다만 기대 제목을 고친 H1로
        두어 '제목 불일치'는 나지 않는다.
        """
        saved_h1 = self._minutes_h1(session._read_current_minutes_text() or "")
        reject_placeholder = getattr(session, "title_source", "") != "explicit" and saved_h1 != "회의"
        _ok, errors = validate_minutes_text(text, self._minutes_h1(text), reject_placeholder)
        return errors

    @contextmanager
    def shared_restore_source(self, session_id, room_base):
        from ..live import SharedRestoreConflict, SharedRestoreSource, restore_source_binding
        session = self.session_manager.get_session_for_write(session_id)
        if session is None:
            raise SharedRestoreConflict("회의를 다시 열어 주세요.")
        session_dir = Path(session.session_dir)
        edit = SessionLock(session_dir / "edit.lock")
        writer = SessionLock(session_dir / "job.lock")
        if not edit.acquire():
            raise SharedRestoreConflict("다른 저장을 처리하고 있습니다. 잠시 뒤 다시 확인해 주세요.")
        try:
            if not writer.acquire():
                raise SharedRestoreConflict("작성 작업이 끝난 뒤 다시 확인해 주세요.")
            active = self.job_store.find_active(session_id, "minutes")
            if active is not None and active.get("stage") != "awaiting_answer":
                raise SharedRestoreConflict("작성 작업이 끝난 뒤 다시 확인해 주세요.")
            with MinutesArtifacts(session_dir) as artifacts:
                identity = os.fstat(artifacts.directory(()))
                index = json.loads(artifacts.read(("minutes",), "index.json"))
                version = index.get("current_version")
                if type(version) is not int or version <= 0 or version != session.minutes_current_version:
                    raise SharedRestoreConflict("현재 저장 판본을 다시 확인해 주세요.")
                if not any(isinstance(record, dict) and record.get("version") == version
                           for record in index.get("versions", [])):
                    raise SharedRestoreConflict("현재 저장 판본을 읽을 수 없습니다.")
                text = artifacts.read(("minutes", f"v{version}"), "minutes.md").decode("utf-8")
                base_text = artifacts.read(("minutes", f"v{room_base}"), "minutes.md").decode("utf-8")
                revision = session.note_revision

                def validate_session():
                    try:
                        current_session = self.session_manager.get_session_for_write(session_id)
                    except SessionDamagedError as exc:
                        raise SharedRestoreConflict(public_error(exc)) from exc
                    if current_session is not session \
                            or session.note_revision != revision or session.minutes_current_version != version \
                            or Path(session.session_dir) != session_dir:
                        raise SharedRestoreConflict("회의나 저장 판본이 바뀌었습니다. 다시 열어 주세요.")

                source = SharedRestoreSource(version, text, base_text, revision,
                                             (identity.st_dev, identity.st_ino), artifacts, validate_session,
                                             restore_source_binding(artifacts, version, room_base, revision))
                source.check()
                yield source
        finally:
            writer.release()
            edit.release()

    def _edited_header(self, session, base_text, prior, body, header, changes, previous):
        if prior is None and previous and not session._read_participants_raw():
            verified = parse_participants_from_minutes(base_text, session=session, for_index=False)
            if not verified and changes.get("participants_text") == previous:
                changes.pop("participants_text")
                header.pop("participants_text", None)
            previous = "\n".join(row["raw"] for row in verified)
        rendered = set()
        body = self._normalize_user_edit(apply_info_header(
            body, header, clear_time=changes.get("meeting_time") == "",
            previous_participants=previous, verified_rows=prior, rendered_fields=rendered))
        if "participants_text" in rendered or changes.get("participants_text") == "":
            prior = [line.removeprefix("- ") for line in participant_lines(header.get("participants_text", ""))]
        if prior is not None:
            return body, roster_signature([{"raw": row} for row in prior])
        return body, roster_signature(parse_participants_from_minutes(
            body, confirmed=session._read_participants_raw() or ""))

    def backfill_user_edit(
        self, session_id: str, base_version: Any, text: Any, info: Any = None,
        info_base: Any = None, origin_versions: Any = None,
    ) -> Dict[str, Any]:
        """사람이 고친 본문을 새 판본으로 백필한다. `origin_versions`는 `save_user_edit_version`을 따른다.

        `info`(선택)는 같은 저장에 실어 온 회의 정보 {title, meeting_date, meeting_time, venue,
        participants_text, agenda, project}다. 검증을 모두 마친 뒤에야 세션에 넣고, 머리글을
        `apply_info_header`로 맞춘 본문을 판본 하나로 저장한다. 본문이 같아도 정보가 바뀌었으면 판본 하나를 만든다.

        기준 판본이 지금 현재 판본일 때만 받는다(그 사이 생긴 판본을 덮지 않게). 작업이
        진행 중이면 거절하되, 답변 대기는 막지 않는다 — 답변 재개는 그 시점의 현재 판본을
        기준으로 쓰므로 사람이 고친 판본 위에서 이어진다. 형식 검사에 걸리면 저장하지 않고
        사유를 돌려준다. 저장 뒤 목록 제목을 맞추고, 고친 표기는 단어집에 미확정으로
        학습한다(같은 쌍이 두 세션에서 나오면 확정, 실패해도 저장은 유지).
        """
        session = self.session_manager.get_session_for_write(session_id)
        if session is None:
            return {"ok": False, "status": 404, "error": "회의를 찾을 수 없습니다."}
        if not isinstance(text, str):
            return {"ok": False, "status": 400, "error": "고친 본문이 없습니다."}
        body = self._normalize_user_edit(text)
        info_values: Dict[str, str] = {}
        if info is not None:
            if not isinstance(info, dict):
                return {"ok": False, "status": 400, "error": "회의 정보 형식이 올바르지 않습니다."}
            info_values, bad_info = meeting_info.clean_info_values(info)
            if bad_info:
                return {"ok": False, "status": 400,
                        "error": f"입력값이 올바르지 않습니다: {', '.join(bad_info)}"}
        info_base_values: Dict[str, str] = {}
        if info_base is not None:
            if not isinstance(info_base, dict):
                return {"ok": False, "status": 400, "error": "회의 정보 기준 형식이 올바르지 않습니다."}
            info_base_values, bad_base = meeting_info.clean_info_values(info_base)
            if bad_base:
                return {"ok": False, "status": 400,
                        "error": f"입력값이 올바르지 않습니다: {', '.join(bad_base)}"}
        if not body:
            return {"ok": False, "status": 400, "error": "본문이 비어 있습니다."}
        if len(body) > self.USER_EDIT_MAX_CHARS:
            return {"ok": False, "status": 413, "error": "본문이 너무 깁니다."}
        try:
            base = int(base_version)
        except (TypeError, ValueError):
            return {"ok": False, "status": 400, "error": "기준 판본 번호가 올바르지 않습니다."}
        active = self.job_store.find_active(session_id, "minutes")
        if active is not None and active.get("stage") != "awaiting_answer":
            return {
                "ok": False, "status": 409,
                "error": f"작업이 진행 중이라 백필할 수 없습니다. 끝난 뒤 다시 누르세요 (현재: {active.get('stage')}).",
                "job_id": active.get("job_id"),
            }
        session_dir = Path(session.session_dir)
        lock = SessionLock(session_dir / "edit.lock")
        if not lock.acquire():
            return {"ok": False, "status": 409, "error": "다른 백필을 처리하는 중입니다. 잠시 뒤 다시 누르세요."}
        try:
            # 취소는 작업 기록을 바로 닫지만, 이미 들어간 작성 호출은 나중에 돌아와 취소 전에
            # 고른 판본 자리에 쓴다. 회의록을 쓰는 작업은 끝날 때까지 job.lock을 쥐므로,
            # 잠겨 있으면 아직 쓰는 중인 작업이 있다고 보고 그 판본 자리를 넘보지 않는다.
            writer = SessionLock(session_dir / "job.lock")
            if not writer.acquire():
                return {
                    "ok": False, "status": 409,
                    "error": "취소한 작업을 정리하는 중입니다. 잠시 뒤 다시 누르세요.",
                }
            writer.release()
            minutes_dir = session_dir / "minutes"
            try:
                index = json.loads(read_session_text(minutes_dir / "index.json", encoding="utf-8"))
                current = int(index.get("current_version") or 0)
            except (OSError, ValueError, TypeError, AttributeError):
                return {"ok": False, "status": 404, "error": "작성된 회의록이 아직 없습니다."}
            if base != current:
                try:
                    current_text = read_session_text(minutes_dir / f"v{current}" / "minutes.md", encoding="utf-8")
                except OSError:
                    current_text = None
                return {
                    "ok": False, "status": 409, "current_version": current,
                    "current_minutes": current_text,
                    "error": f"그 사이 새 판본 v{current}이 생겼습니다. 고친 내용은 그대로 두었으니, "
                             "새 판본을 확인한 뒤 그대로 다시 저장하세요.",
                }
            base_record = next(
                (v for v in (index.get("versions") or [])
                 if isinstance(v, dict) and v.get("version") == base), None)
            try:
                base_text = read_session_text(minutes_dir / f"v{base}" / "minutes.md", encoding="utf-8")
            except OSError:
                base_text = None
            if base_record is None or base_text is None:
                return {"ok": False, "status": 404, "error": f"판본 v{base}을 읽지 못했습니다."}
            # 회의 정보: 화면이 되돌려 보낸 같은 값은 바뀐 것이 아니다(추정 제목을 직접 입력으로 굳히지 않는다).
            effective = {
                f: v for f, v in info_values.items()
                if not (f == "title" and v == meeting_info.current_value(session, "title")
                        and session.title_source != "explicit")
            }
            if "meeting_time" in effective and session.meeting_time_source in ("recording", "ai"):
                shown = meeting_info.current_value(session, "meeting_time")
                legacy_echo = ("meeting_time" not in info_base_values and len(info_values) > 1
                               and effective["meeting_time"] == session.meeting_time)
                if effective["meeting_time"] == shown or legacy_echo:
                    effective.pop("meeting_time")
            if (session.participants_status == meeting_info.PARTICIPANTS_PLANNED
                    and effective.get("participants_text") == meeting_info.current_value(session, "participants_text")):
                effective.pop("participants_text")
            prior = edited_roster(session_dir, base_text, base, body, effective.get("participants_text"))
            if (prior is not None and "participants_text" not in effective
                    and session.participants_status != meeting_info.PARTICIPANTS_PLANNED):
                raw = session._read_participants_raw()
                updated = meeting_info.clean_participants("\n".join(prior))
                if raw and updated is not None and raw.strip() != updated:
                    signed = saved_roster(session_dir, base_text, base)
                    if (signed and [item["raw"] for item in signed] == raw.strip().splitlines()
                            and same_roster_tail(base_text, len(signed), body, len(prior))):
                        effective["participants_text"] = updated
            info_changed = any(v != meeting_info.current_value(session, f) for f, v in effective.items())
            if effective and info_base_values:
                clash = next(
                    (f for f in effective
                     if f in info_base_values
                     and info_base_values[f] != meeting_info.current_value(session, f)
                     and effective[f] != meeting_info.current_value(session, f)),
                    None,
                )
                if clash is not None:
                    try:
                        current_text = read_session_text(minutes_dir / f"v{current}" / "minutes.md", encoding="utf-8")
                    except OSError:
                        current_text = None
                    label = {"title": "회의명", "project": "사업", "meeting_date": "회의일",
                             "meeting_time": "시간", "venue": "장소", "participants_text": "참석자",
                             "agenda": "안건"}[clash]
                    return {
                        "ok": False, "status": 409, "block": "info-changed", "field": clash,
                        "current_version": current, "current_minutes": current_text,
                        "error": f"{label} 칸의 편집 기준과 현재 저장된 값이 다릅니다.",
                    }
            header = {
                f: v for f, v in meeting_info.header_info(effective).items()
                if f != "project" or v != meeting_info.current_value(session, "project")
                or session.project_source == "fixed"
            }
            body, rows = self._edited_header(
                session, base_text, prior, body, header, effective, meeting_info.previous_participants(session, effective))
            if self._normalize_user_edit(base_text) == body and not info_changed:
                return {"ok": True, "status": 200, "unchanged": True, "version": base,
                        "info": {f: meeting_info.current_value(session, f)
                                 for f in meeting_info.INFO_FIELDS}}
            errors = self.check_user_edit(session, body)
            if errors:
                return {
                    "ok": False, "status": 422, "errors": errors,
                    "error": "회의록 형식에 맞지 않아 백필하지 않았습니다.",
                }
            # 검증이 끝났다. 여기서부터 세션과 판본을 함께 바꾼다.
            if effective:
                meeting_info.apply_info(session, effective, source="user")
            info_fields = sorted(effective.keys()) if info_changed else []
            record = save_user_edit_version(
                session_dir, body, dict(base_record, edited_roster_sha256=rows["roster_sha256"]), sha256_text(base_text),
                info_fields=info_fields, origin_versions=origin_versions)
            version = int(record["version"])
            new_h1, old_h1 = self._minutes_h1(body), self._minutes_h1(base_text)
            title_changed = bool(new_h1) and new_h1 != old_h1
            with session._lock:
                session.minutes_current_version = version
                if title_changed and session.title_source == "explicit":
                    session.title = new_h1
                session.sync_inferred_title()
            session._save_metadata()
            info_snapshot = {f: meeting_info.current_value(session, f)
                             for f in meeting_info.INFO_FIELDS}
        finally:
            lock.release()
        harvest_user_edit_glossary(base_text, body, session_id, session_dir=session_dir)
        # 대화 파일이 없는 옛 세션은 잡 기록에서 대화를 파생해 보여 준다. 여기서 파일을
        # 새로 만들면 그 파생 대화가 가려지므로 이미 있을 때만 덧붙인다.
        if (session_dir / "chat" / "messages.jsonl").is_file():
            self._chat(session, "user", "revision",
                       f"회의록을 직접 고쳐 백필했습니다: 새 판본 v{version} (v{base} 기준 수정).",
                       version=version, source="user_edit")
        return {
            "ok": True, "status": 200, "version": version, "base_version": base,
            "title": session.display_title(), "title_changed": title_changed,
            "info_changed": info_changed, "info_fields": info_fields,
            "info": info_snapshot,
            "record": record,
        }

    def apply_info_undo(
        self, session_id: str, change_id: Any, direction: Any, *,
        deny_project_change: Optional[Callable[[Any], bool]] = None,
    ) -> Dict[str, Any]:
        """작성 모델이 바로잡은 회의 정보 한 건을 되돌리거나(undo) 다시 적용한다(redo).

        지금 값이 기록의 반대편 값과 같을 때만 움직인다(그 사이 사람이 고쳤으면 `info-changed` 409).
        값을 바꾼 뒤 현재 판본의 머리글을 맞춘 새 판본 하나(origin `info_undo`)를 만들고 기록의 상태를 뒤집는다.
        """
        session = self.session_manager.get_session_for_write(session_id)
        if session is None:
            return {"ok": False, "status": 404, "error": "회의를 찾을 수 없습니다."}
        if direction not in ("undo", "redo"):
            return {"ok": False, "status": 400, "error": "direction은 undo 또는 redo입니다."}
        change = meeting_info.find_change(session, change_id)
        if change is None:
            return {"ok": False, "status": 404, "error": "그 회의 정보 변경 기록을 찾을 수 없습니다."}
        undo = direction == "undo"
        if change.get("state") != ("applied" if undo else "undone"):
            return {"ok": False, "status": 409, "block": "info-changed",
                    "error": "이미 처리된 변경입니다. 화면을 새로 고쳐 주세요."}
        active = self.job_store.find_active(session_id, "minutes")
        if active is not None and active.get("stage") != "awaiting_answer":
            return {"ok": False, "status": 409, "block": "job-active", "job_id": active.get("job_id"),
                    "error": f"작업이 진행 중이라 지금은 바꿀 수 없습니다 (현재: {active.get('stage')})."}
        field = str(change.get("field") or "")
        target = str(change.get("before" if undo else "after") or "")
        expected = str(change.get("after" if undo else "before") or "")
        if field not in meeting_info.INFO_FIELDS:
            return {"ok": False, "status": 400, "error": "알 수 없는 회의 정보 칸입니다."}
        session_dir = Path(session.session_dir)
        lock = SessionLock(session_dir / "edit.lock")
        if not lock.acquire():
            return {"ok": False, "status": 409, "error": "다른 저장을 처리하는 중입니다. 잠시 뒤 다시 누르세요."}
        try:
            writer = SessionLock(session_dir / "job.lock")
            if not writer.acquire():
                return {"ok": False, "status": 409,
                        "error": "취소한 작업을 정리하는 중입니다. 잠시 뒤 다시 누르세요."}
            writer.release()
            moved = {"ok": False, "status": 409, "block": "info-changed",
                     "error": "그 사이 회의 정보가 바뀌어 되돌리지 않았습니다."}
            if meeting_info.current_value(session, field) != expected:
                return {**moved, "current": meeting_info.current_value(session, field)}
            minutes_dir = session_dir / "minutes"
            try:
                index = json.loads(read_session_text(minutes_dir / "index.json", encoding="utf-8"))
                current = int(index.get("current_version") or 0)
                base_text = read_session_text(minutes_dir / f"v{current}" / "minutes.md", encoding="utf-8")
            except (OSError, ValueError, TypeError, AttributeError):
                return {"ok": False, "status": 404, "error": "작성된 회의록이 아직 없습니다."}
            base_record = next((v for v in (index.get("versions") or [])
                                if isinstance(v, dict) and v.get("version") == current), None)
            if base_record is None:
                return {"ok": False, "status": 404, "error": f"판본 v{current}을 읽지 못했습니다."}
            prior = edited_roster(session_dir, base_text, current, base_text)
            new_text, rows = self._edited_header(
                session, base_text, prior, base_text, meeting_info.header_info({field: target}),
                {field: target}, expected if field == "participants_text" else "")
            fresh = [e for e in self.check_user_edit(session, new_text)
                     if e not in self.check_user_edit(session, self._normalize_user_edit(base_text))]
            if fresh:
                return {"ok": False, "status": 422, "errors": fresh,
                        "error": "회의록 형식에 맞지 않아 바꾸지 않았습니다."}
            with session._lock:
                if field == "project" and deny_project_change is not None and deny_project_change(session):
                    return {"ok": False, "status": 403, "error": "이 회의의 프로젝트를 바꿀 권한이 없습니다."}
                if meeting_info.current_value(session, field) != expected:
                    return {**moved, "current": meeting_info.current_value(session, field)}
                meeting_info.apply_info(session, {field: target}, source="undo")
            record = save_user_edit_version(
                session_dir, new_text, dict(base_record, edited_roster_sha256=rows["roster_sha256"]), sha256_text(base_text),
                origin=meeting_info.INFO_UNDO_ORIGIN, origin_versions=[])
            version = int(record["version"])
            with session._lock:
                change["state"] = "undone" if undo else "applied"
                session.minutes_current_version = version
                session.sync_inferred_title()
            session._save_metadata()
        finally:
            lock.release()
        if (session_dir / "chat" / "messages.jsonl").is_file():
            self._chat(session, "system", "revision",
                       f"회의 정보 변경을 {'되돌렸' if undo else '다시 적용했'}습니다: 새 판본 v{version}.",
                       version=version, source="info_undo")
        return {"ok": True, "status": 200, "version": version, "base_version": current,
                "change": dict(change), "record": record}

    def submit_revise_job(
        self, session_id: str, request_text: str, base_version: Optional[int] = None,
        meeting_purpose: Optional[str] = None, *, question_answers: Optional[Dict[str, Tuple[str, str]]] = None,
        press: Optional[Dict[str, Any]] = None, requester: Optional[Dict[str, Any]] = None,
        allow_excerpts: Optional[bool] = None, reference_proof: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """수정 요청 접수. 진행 중 작업이 있으면 거절한다 (계획 §4.4)."""
        session = self.session_manager.get_session_for_write(session_id)
        if session is None:
            return {"ok": False, "status": 404, "error": "회의를 찾을 수 없습니다."}
        account_id = (requester or {}).get("id")
        writer = writer_for(session.session_dir.parent, session.author_model, account_id)
        if writer is None:
            return {"ok": False, "status": 409, "error": refusal(session.session_dir.parent, session.author_model, account_id)}
        refused = self._refusal(session, press, account_id=account_id) or self._reference_blocked(
            writer, allow_excerpts=allow_excerpts, reference_proof=reference_proof, session_id=session_id)
        if refused:
            return {"ok": False, "status": 409, "error": refused}
        if question_answers is None:
            text = str(request_text or "").strip()
        else:
            if not self._matches_review_questions(session, base_version, question_answers):
                return {"ok": False, "status": 409,
                        "error": "회의록 판본이나 질문이 바뀌었습니다. 현재 판본의 질문을 확인해 다시 보내세요."}
            text = "\n\n".join(
                f"질문: {question}\n답변: {answer}" for question, answer in question_answers.values()
            )
        if not text or len(text) > 4000:
            return {"ok": False, "status": 400, "error": "수정 요청문이 올바르지 않습니다."}
        if meeting_purpose is not None and clean_purpose(meeting_purpose) is None:
            return {"ok": False, "status": 400, "error": "회의 성격이 올바르지 않습니다."}
        active = self.job_store.find_active(session_id, "minutes")
        if active is not None:
            return {
                "ok": False, "status": 409, "block": "job-active",
                "error": "진행 중인 작업이 있어 수정 요청을 접수할 수 없습니다. "
                         "작업이 끝난 뒤 다시 보내주세요. 입력 내용은 그대로 유지됩니다.",
                "job_id": active.get("job_id"),
            }
        # 위키 반영 중에는 회의록 작업을 겹치지 않는다.
        ingest = self.job_store.find_active(session_id, "ingest")
        if ingest is not None:
            return {
                "ok": False, "status": 409, "block": "job-active",
                "error": "진행 중인 작업이 있어 수정 요청을 접수할 수 없습니다. "
                         "작업이 끝난 뒤 다시 보내주세요. 입력 내용은 그대로 유지됩니다.",
                "job_id": ingest.get("job_id"),
            }
        silent_err = silent_legacy_bundle_error(session, base_version)
        if silent_err is not None:
            return {"ok": False, "status": 422, "error": silent_err}
        request_info = {
            "kind": "revise",
            "meeting_purpose": meeting_purpose,
            "request_text": text,
            "base_version": base_version,
            # 수정 요청은 유료 전사를 절대 다시 부르지 않는다 (계획 §4.4)
            "reuse_transcript": True,
            "mode": "live",
            **({"requested_by": requester} if requester else {}),
        }
        if question_answers is not None:
            request_info["question_answer_revision"] = True

        shown: Dict[str, Any] = {"press": press} if press else {}
        if allow_excerpts is not None:
            shown["allow_excerpts"] = allow_excerpts
        if reference_proof is not None:
            shown["reference_proof"] = reference_proof

        def _factory(job_id: str) -> Callable[[], None]:
            def _run() -> None:
                if question_answers is None:
                    self.run_revise_job(job_id, session_id, text, base_version, meeting_purpose, **shown)
                else:
                    self.run_revise_job(job_id, session_id, text, base_version, question_answers=question_answers,
                                        **shown)
            return _run

        try:
            record, is_new = self.job_runner.submit(session_id, "minutes", request_info, _factory)
        except RuntimeError as exc:
            return {"ok": False, "status": 503, "error": public_error(exc)}
        if not is_new:
            return {
                "ok": False, "status": 409,
                "error": "진행 중인 작업이 있어 수정 요청을 접수할 수 없습니다. "
                         "작업이 끝난 뒤 다시 보내주세요. 입력 내용은 그대로 유지됩니다.",
                "job_id": record.get("job_id"),
            }
        return {
            "ok": True, "status": 202, "job_id": record["job_id"],
            "stage": record["stage"], "session_id": session_id,
        }

    def run_revise_job(
        self, job_id: str, session_id: str, request_text: str, base_version: Optional[int],
        meeting_purpose: Optional[str] = None, *, question_answers: Optional[Dict[str, Tuple[str, str]]] = None,
        press: Optional[Dict[str, Any]] = None,
        allow_excerpts: Optional[bool] = None, reference_proof: Optional[Any] = None,
    ) -> None:
        """수정 요청 본체: 같은 회의 세션에 요청문을 그대로 전달해 새 판본을 만든다.

        전사 subprocess를 호출하지 않는다 (전사 재사용 강제). 요청문은 해석하지
        않고 프롬프트에 그대로 인용한다 — 판단은 스킬이 한다.
        """
        # 대기 중 취소된 잡은 실행하지 않는다 (#305) — 단계도 건드리지 않는다.
        if self._minutes_job_cancelled(job_id):
            return
        try:
            session = self.session_manager.get_session_for_write(session_id)
        except SessionDamagedError:
            self.job_store.update(job_id, stage="failed", error=DAMAGED_SESSION_ERROR)
            return
        if session is None:
            self.job_store.update(job_id, stage="failed", error="회의를 찾을 수 없습니다.")
            return
        lock = SessionLock(session.session_dir / "job.lock")
        if not lock.acquire():
            self.job_store.update(job_id, stage="failed", error="중복 실행 방지: 세션 잠금 획득 실패")
            return
        self._note_press(session, press)
        self._clear_stale_cancel_flag(session)
        prior_stage = None
        try:
            account_id = self._requester_id(job_id)
            choice = writer_for(session.session_dir.parent, session.author_model, account_id)
            refused = (refusal(session.session_dir.parent, session.author_model, account_id) if choice is None
                       else self._refusal(session, press, choice=choice, account_id=account_id))
            if refused:
                self.job_store.update(job_id, stage="failed", error=refused)
                self._chat(session, "system", "error", refused, job_id=job_id)
                return
            choice, _, ticket_places = self._effective_reference_choice(
                choice, allow_excerpts=allow_excerpts, reference_proof=reference_proof,
                job_id=job_id, session_id=session.session_id,
            )
            blocked = reference_consent.blocked_run(choice)
            if blocked:
                self.job_store.update(job_id, stage="failed", error=blocked)
                self._chat(session, "system", "error", blocked, job_id=job_id)
                return
            prior_record = self._last_minutes_record(session_id)
            prior = prior_record.get("result") or {}
            try:
                refresh_session_inputs_bundle(session)
            except Exception:
                pass
            doc_profile, needs_confirmation = normalize_doc_profile(
                getattr(session, "doc_profile", None)
            )
            meeting_meta = session_meeting_meta(session)
            if meeting_purpose is not None:
                meeting_meta["meeting_purpose"] = clean_purpose(meeting_purpose) or "auto"
            # 검토가 사용자 요청·확인 답변을 되돌리지 않도록 함께 넘긴다.
            meeting_meta["confirmed_answers"] = list(prior.get("confirmed_answers") or [])
            meeting_meta["user_requests"] = user_revise_requests(session.session_dir, request_text)
            if _drop_source_questions(choice, session, prior, base_version or session.minutes_current_version,
                                      meeting_meta) and question_answers is not None:
                request_text = "\n\n".join(f"답변: {answer}" for _, answer in question_answers.values())
            minutes_dir = session.session_dir / "minutes"
            existing = collect_minutes_outputs(session.session_dir)
            if base_version is None:
                base_version = getattr(session, "minutes_current_version", None) or (
                    max([f["version"] for f in existing]) if existing else 1
                )
            try:
                index = json.loads(read_session_text(minutes_dir / "index.json", encoding="utf-8"))
            except (OSError, ValueError):
                index = None
            rebuild_inputs = source_rebuild_inputs(index, base_version)
            # 무음 판정이 뒤늦게 들어와도 낡은 전사로 고치지 않는다.
            # 면제는 성공 등록된 메모-only 판본과 실제 수정 기준에 묶는다(#282):
            # 실패·중단된 재작성의 번들 표식만으로는 열지 않는다. 산출물은 지우지 않는다.
            try:
                self.check_session_audio(session)
            except Exception:
                pass
            silent_err = silent_legacy_bundle_error(session, base_version)
            if silent_err is not None:
                self.job_store.update(job_id, stage="failed", error=silent_err,
                                      result={"failure_kind": "silent"})
                self._chat(session, "system", "error",
                           f"수정을 만들지 않았습니다. {silent_err}", job_id=job_id)
                return
            if meeting_purpose is not None or question_answers is not None:
                edit_lock = SessionLock(session.session_dir / "edit.lock") if question_answers is not None else None
                error = None
                if edit_lock is not None and not edit_lock.acquire():
                    error = "회의록을 저장하는 중입니다. 저장이 끝난 뒤 질문을 확인해 다시 보내세요."
                else:
                    try:
                        if self._minutes_job_cancelled(job_id):
                            return
                        try:
                            index = json.loads(read_session_text(minutes_dir / "index.json", encoding="utf-8"))
                            current = int(index.get("current_version") or 0)
                        except (OSError, ValueError, TypeError, AttributeError):
                            current = 0
                        if current != base_version or not (minutes_dir / f"v{base_version}" / "minutes.md").is_file():
                            error = "기준 판본이 바뀌었거나 읽을 수 없습니다. 현재 판본을 확인한 뒤 "
                            error += "다시 답변을 보내주세요." if question_answers is not None else "다시 정리해주세요."
                        elif question_answers is not None:
                            if self._matches_review_questions(session, base_version, question_answers):
                                self._chat(session, "user", "revise_request", request_text, job_id=job_id, version=base_version)
                            else:
                                error = "확인 질문이 바뀌었습니다. 현재 판본의 질문을 확인해 다시 보내세요."
                    finally:
                        if edit_lock is not None:
                            edit_lock.release()
                if error is not None:
                    self.job_store.update(job_id, stage="failed", error=error)
                    self._chat(session, "system", "error", error, job_id=job_id)
                    return
            target_version = next_minutes_version(minutes_dir)
            external_name = next(
                (f["name"] for f in existing
                 if f.get("kind") == "external" and int(f.get("version", 0)) == int(base_version)),
                None,
            )
            message = build_revise_message(
                request_text, int(base_version), int(target_version), external_name,
                session_dir=session.session_dir,
            )
            message += purpose_clause(meeting_meta, target_version, session.session_dir)
            if meeting_purpose is not None:
                message += ("\n성격 변경 재정리: 기준 판본의 직접 수정한 사실·이름·수치·확인 답변과 내용을 우선 보존하고 "
                            "실제 전사·메모도 함께 참고하라. 강조점과 순서만 조정하며 이전 판본은 보존하라. "
                            "원문과 수정본의 충돌은 임의로 되돌리지 말고 명시하라.\n")
            attachment_notices: List[str] = []
            extra_inputs = list(_session_extra_inputs(
                session, extraction_notices=attachment_notices))
            needs_confirmation.extend(attachment_notices)
            weekly_plan_path = prepare_weekly_plan_input(
                session, meeting_meta.get("meeting_date")
            ) if choice.excerpts and choice.tools is None else None
            if weekly_plan_path is not None:
                extra_inputs.append(weekly_plan_path)
            extra_inputs = list(prior_minutes.replace_input(extra_inputs, self._prepare_references(session, choice, job_id)))
            # 새 세션으로 떨어질 때를 대비해 현재 판본 파일도 첨부 목록에 넣는다.
            for item in existing:
                if int(item.get("version", 0)) == int(base_version):
                    extra_inputs.append(Path(item["path"]))
            self._begin_authoring(job_id, session)
            prior_stage = session.review_stage
            session.review_stage = "authoring"
            session._save_metadata()
            self._chat(
                session, "system", "stage", "수정 요청을 접수해 새 판본 작성을 시작했습니다.",
                job_id=job_id,
            )
            runner = runner_for(choice, self.authoring_runner)
            # 이어 쓰는 대화에는 앞서 넣은 참고 자료가 남아 있다.
            opencode_session = (None if prior.get("mcp_project") or not choice.excerpts or session.referenced_meetings
                                or not _asked_by(prior_record, self._requester(job_id))
                                else prior.get("opencode_session"))
            _reset_pending_questions(session.session_dir)
            admit = None
            write_gate = self._consent_gate(session, choice, reference_proof, ticket_places)
            gate = self._review_gate(session, press, choice, reference_proof, ticket_places, account_id)
            if refused := write_gate():
                self._refuse_job(job_id, session, refused)
                return
            with self._bind_progress(job_id):
                if isinstance(runner, TextRunner):
                    if text_authoring.skips_attachments(session, choice) and _session_extra_inputs(session):
                        needs_confirmation.append(text_authoring.SKIPPED_ATTACHMENTS)
                    basis = text_authoring.basis(session)
                    run_res = call_paid_model(
                        runner.revise, session.bundle_path, meeting_meta, session.session_dir,
                        request=request_text, base_version=int(base_version),
                        **text_authoring.inputs(session, lambda: self._minutes_job_cancelled(job_id), choice),
                        should_cancel=lambda: self._minutes_job_cancelled(job_id),
                        still_on=choice.still_on,
                        before_call=write_gate if choice.legacy_reference_confirmed else None,
                    )
                    admit = partial(text_authoring.admit, session, basis)
                elif choice.id == "opus":
                    argv = build_claude_authoring_argv(
                        session.bundle_path, doc_profile, meeting_meta, session.session_dir,
                        extra_inputs=tuple(extra_inputs),
                        message_override=message,
                    )
                    run_res = call_paid_model(
                        runner.run, argv, session.bundle_path, doc_profile,
                        should_cancel=lambda: self._minutes_job_cancelled(job_id),
                        still_on=choice.still_on,
                        before_call=write_gate,
                    )
                elif hasattr(runner, "revise"):
                    run_res = call_paid_model(
                        runner.revise, session.bundle_path, doc_profile, meeting_meta, message,
                        opencode_session, extra_inputs=tuple(extra_inputs),
                        should_cancel=lambda: self._minutes_job_cancelled(job_id),
                        still_on=choice.still_on,
                        before_call=write_gate,
                    )
                else:
                    argv = build_authoring_argv(
                        session.bundle_path, doc_profile, meeting_meta, session.session_dir,
                        extra_inputs=tuple(extra_inputs),
                        opencode_session=opencode_session,
                        message_override=message,
                    )
                    run_res = call_paid_model(
                        runner.run, argv, session.bundle_path, doc_profile,
                        should_cancel=lambda: self._minutes_job_cancelled(job_id),
                        still_on=choice.still_on,
                        before_call=write_gate,
                    )
            # 취소된 잡의 완료 처리 차단 (2026-09-16): 실행기 결과를 받은 직후
            # 잡 기록을 다시 읽어 cancelled이거나 aborted면 등록·검토·대화·
            # stage·result 덮어쓰기를 건너뛰고 취소 정보 보존 + 세션만 병합.
            try:
                fresh = self.job_store.load(job_id) or {}
            except Exception:
                fresh = {}
            if fresh.get("stage") == "cancelled" or (
                isinstance(run_res, dict) and run_res.get("aborted")
            ):
                try:
                    existing = fresh.get("result") or {}
                    merged = dict(existing) if isinstance(existing, dict) else {}
                    late_session = (run_res or {}).get("opencode_session") or opencode_session
                    if late_session:
                        merged["opencode_session"] = late_session
                    self.job_store.update(job_id, stage="cancelled", result=merged)
                    if fresh.get("stage") != "cancelled":
                        session.review_stage = "cancelled"
                        session._save_metadata()
                except Exception:
                    pass
                return
            collected = _collect_authoring_result(
                session=session,
                run_res=run_res,
                doc_profile=doc_profile,
                meeting_date=meeting_meta.get("meeting_date"),
                needs_confirmation=needs_confirmation,
                skill_version=skill_version_digest(),
                transcript_reused=True,
                resumed_from_answer=False,
                runner=runner,
                meeting_meta=meeting_meta,
                extra_inputs=tuple(extra_inputs),
                should_cancel=lambda: self._minutes_job_cancelled(job_id),
                prior_version=target_version - 1,
                rebuild_inputs=rebuild_inputs,
                choice=choice,
                base_version=int(base_version),
                admit=admit,
                gate=gate,
                write_gate=write_gate,
            )
            if collected.get("inputs_refused"):
                if self._minutes_job_cancelled(job_id):
                    return
            elif collected.get("aborted") or self._minutes_job_cancelled(job_id):
                if not self._minutes_job_cancelled(job_id):
                    self.job_store.update(job_id, stage="cancelled")
                session.review_stage = "cancelled"
                session._save_metadata()
                versions = {int(r["version"]) for r in collected["minutes_records"]}
                self._drop_late_minutes_versions(
                    session, self._minutes_version_numbers(session) - versions,
                    getattr(session, "minutes_current_version", None),
                    getattr(session, "last_report_text", "") or "",
                    getattr(session, "title", "") or "", versions,
                )
                return
            pipeline_res = dict(prior)
            pipeline_res.update({
                "minutes_versions": [r["version"] for r in collected["minutes_records"]],
                "minutes_files": [
                    {"version": r["version"], "files": r.get("files", []), "stage": r.get("stage")}
                    for r in collected["minutes_records"]
                ],
                "minutes_version": collected["current_version"],
                "review": collected["review"],
                "unfinished_notices": collected["unfinished_notices"],
                "report_text": collected["report_text"] or (
                    "" if collected["unfinished_notices"] else prior.get("report_text", "")),
                "questions": collected["questions"],
                "opencode_session": collected["opencode_session"] or opencode_session,
                "validation_errors": collected["validation_errors"],
                "author_error": collected["author_error"],
                "review_stage": collected["review_stage"],
                "needs_confirmation": needs_confirmation,
                "attachment_notices": attachment_notices,
                "revise_request": request_text,
                "revise_base_version": int(base_version),
                "confirmed_answers": meeting_meta["confirmed_answers"],
                "reference_sources": collected["reference_sources"],
                "mcp_project": None,
                "transcript_reused": True,
                "mode": "live",
            })
            if collected["review_stage"] == "awaiting_answer":
                pipeline_res["pending_resume"] = {
                    "opencode_session": collected["opencode_session"] or opencode_session,
                    "profile": doc_profile,
                    "meeting_meta": meeting_meta,
                    "rebuild_inputs": rebuild_inputs,
                    "extra_inputs": [str(p) for p in extra_inputs],
                }
            else:
                pipeline_res.pop("pending_resume", None)
            if collected.get("inputs_refused"):
                pipeline_res["inputs_refused"] = True
            session.review_stage = collected["review_stage"]
            if collected["current_version"] or not collected.get("inputs_refused"):
                if collected["current_version"]:
                    session.minutes_current_version = collected["current_version"]
                    if not collected.get("inputs_refused") and not collected["validation_errors"]:
                        session.sync_inferred_title()
                session.pending_questions = collected["questions"]
                session.pending_questions_version = collected["current_version"] if session.pending_questions else None
                if collected["report_text"]:
                    session.last_report_text = collected["report_text"][:4000]
            session._save_metadata(preserve_index=bool(collected.get("inputs_refused")))
            pipeline_res = self._carry_progress_fields(job_id, pipeline_res)
            # 대화를 먼저 남기고 잡을 끝낸다 — 화면은 잡이 끝난 것을 보고 대화를 한 번 다시 읽는다.
            self._chat_for_result(session, job_id, pipeline_res, revision=True)
            self.job_store.update(
                job_id, stage=collected["review_stage"], result=pipeline_res,
                        error=str(collected.get("author_error") or "") if collected["review_stage"] == "failed" else ""
            )
            self.broadcaster.broadcast("pipeline_completed", dict(pipeline_res, job_id=job_id))
        except Exception:
            if prior_stage is not None and session.review_stage == "authoring":
                if prior_stage in ("queued", "running", "transcribed", "authoring", "awaiting_answer"):
                    prior_stage = "failed"
                try:
                    session.review_stage = prior_stage
                    session._save_metadata()
                except Exception:
                    pass
            raise
        finally:
            lock.release()

    # ------------------------------------------------------------------
    # 검토만 재개 (표 7 — 중단복구): 작성본 vN을 입력으로 검토 패스만 실행해
    # vN+1을 등록한다. 전사·작성은 다시 실행하지 않는다. 원본·전사·기존 판본은
    # 유지하고, 검토본 구조 검증 실패 시 기존 적격 판본을 유지한다.
    # ------------------------------------------------------------------
    def submit_review_only_job(
        self, session_id: str, version: int, *, press: Optional[Dict[str, Any]] = None,
        allow_excerpts: Optional[bool] = None, reference_proof: Optional[Any] = None,
        requester: Optional[Dict[str, Any]] = None, requester_admin: bool = False,
    ) -> Dict[str, Any]:
        """검토 누락·실패 판본의 검토만 재개 접수. 사용자 조작으로만 시작한다."""
        session = self.session_manager.get_session_for_write(session_id)
        if session is None:
            return {"ok": False, "status": 404, "error": "회의를 찾을 수 없습니다."}
        try:
            vnum = int(version)
        except (TypeError, ValueError):
            return {"ok": False, "status": 400, "error": "판본 번호가 올바르지 않습니다."}
        account_id = (requester or {}).get("id")
        if writer_for(session.session_dir.parent, session.author_model, account_id) is None:
            return {"ok": False, "status": 409, "error": refusal(session.session_dir.parent, session.author_model, account_id)}
        refused = self._refusal(session, press, account_id=account_id) or self._reference_blocked(
            writer_for(session.session_dir.parent, session.author_model, account_id),
            allow_excerpts=allow_excerpts, reference_proof=reference_proof, review_only=True, session_id=session_id)
        if refused:
            return {"ok": False, "status": 409, "error": refused}
        active = self.job_store.find_active(session_id, "minutes")
        if active is not None:
            return {
                "ok": False, "status": 409,
                "error": "진행 중인 작업이 있어 검토 재개를 접수할 수 없습니다. "
                         "작업이 끝난 뒤 다시 시도해 주세요.",
                "job_id": active.get("job_id"),
            }
        source, _, error, status = self._review_source(session, vnum)
        if source is None:
            return {"ok": False, "status": status, "error": error}
        interrupted = self._interrupted_author_attempt(session) or {}
        if not source.matches_interrupted_request(interrupted.get("request")):
            return {"ok": False, "status": 409, "error": _REVIEW_SOURCE_CHANGED}
        request_info = {
            "kind": "review_only",
            **source.request_fields(),
            "reuse_transcript": True,
            "mode": "live",
            **({"requested_by": requester} if requester else {}),
        }
        accepted = deepcopy(request_info)
        editor = access.ReferenceEditor(session_id, tuple((requester or {}).get("groups") or ()), requester_admin)

        def _factory(job_id: str) -> Callable[[], None]:
            def _run() -> None:
                self.run_review_only_job(
                    job_id, session_id, vnum, source.source_sha, press=press,
                    allow_excerpts=allow_excerpts, reference_proof=reference_proof,
                    accepted_request=accepted, editor=editor,
                )
            return _run

        try:
            job_record, is_new = self.job_runner.submit(
                session_id, "minutes", request_info, _factory)
        except RuntimeError as exc:
            return {"ok": False, "status": 503, "error": public_error(exc)}
        if not is_new:
            return {
                "ok": False, "status": 409,
                "error": "진행 중인 작업이 있어 검토 재개를 접수할 수 없습니다. "
                         "작업이 끝난 뒤 다시 시도해 주세요.",
                "job_id": job_record.get("job_id"),
            }
        return {
            "ok": True, "status": 202, "job_id": job_record["job_id"],
            "stage": job_record["stage"], "session_id": session_id,
            "base_version": vnum,
        }

    def _reviewable_version_record(
        self, session: Any, vnum: int
    ) -> Tuple[Optional[Dict[str, Any]], str, int]:
        """검토 대상 판본 기록 + 거절 사유. (기록, 오류, 상태코드)를 반환."""
        try:
            index = json.loads(
                read_session_text(session.session_dir / "minutes" / "index.json", encoding="utf-8"))
        except (OSError, ValueError):
            return None, "작성된 회의록이 아직 없습니다.", 404
        versions = index.get("versions") if isinstance(index, dict) else None
        matches = ([v for v in versions if isinstance(v, dict) and v.get("version") == vnum]
                   if isinstance(versions, list) else [])
        if not matches:
            return None, "해당 판본이 없습니다.", 404
        if len(matches) != 1 or type(matches[0]["version"]) is not int:
            return None, _REVIEW_SOURCE_CHANGED, 409
        record = matches[0]
        trace = record.get("trace") if isinstance(record.get("trace"), dict) else {}
        if isinstance(trace.get("review"), dict):
            return None, f"v{vnum}은 이미 검토된 판본입니다.", 409
        if record.get("validation_errors"):
            return None, (
                f"v{vnum}에 양식 오류가 있어 검토가 아니라 수정이 먼저 필요합니다. "
                "수정 대화에서 새 판본을 만드세요."), 422
        return record, "", 200

    def _review_source(
        self, session: Any, version: int,
    ) -> Tuple[Optional[_ReviewSource], Optional[Dict[str, Any]], str, int]:
        record, error, status = self._reviewable_version_record(session, version)
        if record is None:
            return None, None, error, status
        registration = _review_source_registration(record)
        try:
            if registration == "local" and record.get("name") == "minutes.md" and "path" not in record:
                try:
                    (session.session_dir / "minutes" / f"v{version}" / "meta.json").lstat()
                except FileNotFoundError:
                    registration = "index_only"
            source_sha = self._version_file_sha(session, version, record, registration)
        except OSError:
            return None, record, _REVIEW_SOURCE_UNREADABLE, 404
        except ValueError:
            return None, record, _REVIEW_SOURCE_CHANGED, 409
        return _ReviewSource(version, registration, source_sha, record["sha256"]), record, "", 200

    def _version_file_sha(
        self, session: Any, vnum: int, record: Optional[dict] = None, registration: str = "",
    ) -> str:
        folder = session.session_dir / "minutes" / f"v{vnum}"
        data = read_session_bytes(folder / "minutes.md")
        source_sha = hashlib.sha256(data).hexdigest()
        if record is None:
            return source_sha
        if registration == "index_only":
            data.decode("utf-8")
            if source_sha != record.get("sha256"):
                raise ValueError(_REVIEW_SOURCE_CHANGED)
            return source_sha
        meta = json.loads(read_session_text(folder / "meta.json", encoding="utf-8"))
        trace = meta.get("trace") if isinstance(meta, dict) else None
        if (not registration or not isinstance(meta, dict)
                or type(meta.get("version")) is not int or meta["version"] != vnum
                or _review_source_registration(meta) != registration
                or any(meta.get(key) != record.get(key) for key in ("origin", "files", "sha256"))
                or (isinstance(trace, dict) and isinstance(trace.get("review"), dict))
                or meta.get("validation_errors")):
            raise ValueError(_REVIEW_SOURCE_CHANGED)
        text = artifact_text(data) if registration == "skill" else data.decode("utf-8")
        registered_sha = sha256_text(text) if registration == "skill" else source_sha
        if registered_sha != record.get("sha256"):
            raise ValueError(_REVIEW_SOURCE_CHANGED)
        return source_sha

    def run_review_only_job(
        self, job_id: str, session_id: str, version: int, source_sha: str, press: Optional[Dict[str, Any]] = None,
        allow_excerpts: Optional[bool] = None, reference_proof: Optional[Any] = None,
        *, accepted_request: Optional[dict] = None, editor: Optional[access.ReferenceEditor] = None,
    ) -> None:
        """검토만 재개 본체: 잠금 안에서 판본·해시·활성 작업을 재검사한다."""
        # 대기 중 취소된 잡은 실행하지 않는다 (#305) — 단계도 건드리지 않는다.
        if self._minutes_job_cancelled(job_id):
            return
        try:
            session = self.session_manager.get_session_for_write(session_id)
        except SessionDamagedError:
            self.job_store.update(job_id, stage="failed", error=DAMAGED_SESSION_ERROR)
            return
        if session is None:
            self.job_store.update(job_id, stage="failed", error="회의를 찾을 수 없습니다.")
            return
        lock = SessionLock(session.session_dir / "job.lock")
        if not lock.acquire():
            self.job_store.update(job_id, stage="failed", error="중복 실행 방지: 세션 잠금 획득 실패")
            return
        self._note_press(session, press)
        self._clear_stale_cancel_flag(session)
        prior_stage = None
        attempt = None
        try:
            # 이 작업 기록은 아직 결과가 없어 직전 결과로 잡히지 않는다.
            requester = (accepted_request.get("requested_by") if accepted_request is not None
                         else self._requester(job_id))
            account_id = (requester or {}).get("id")
            prior_record = self._last_minutes_record(session_id)
            prior = prior_record.get("result") or {}
            if not _asked_by(prior_record, requester):
                prior = _without_conversation(prior)
            source, record, error, _ = self._review_source(session, version)
            if source is None or record is None:
                self.job_store.update(job_id, stage="failed", error=error)
                return

            changed = "실행 중 판본이 바뀌었습니다. 최신 판본을 다시 확인하세요."

            def request_gate() -> Optional[str]:
                if accepted_request is not None:
                    request = (self.job_store.load(job_id) or {}).get("request")
                    if request != accepted_request or not source.matches_request(request):
                        return _REVIEW_SOURCE_CHANGED
                if editor and access.enabled() and (not account_id or access.account_ended(account_id)
                        or not access.may_send_reference(session.session_dir.parent, account_id, editor)):
                    return "회의록을 검토할 권한이 없습니다."
                return None

            refused = changed if source.source_sha != source_sha else request_gate()
            if refused:
                self.job_store.update(job_id, stage="failed", error=refused)
                return

            def source_gate() -> Optional[str]:
                current, _, _, _ = self._review_source(session, version)
                return changed if current != source else request_gate()

            choice = writer_for(session.session_dir.parent, session.author_model, account_id)
            refused = (refusal(session.session_dir.parent, session.author_model, account_id) if choice is None
                       else self._refusal(session, press, choice=choice, account_id=account_id))
            if refused:
                self.job_store.update(job_id, stage="failed", error=refused)
                return
            choice, _, ticket_places = self._effective_reference_choice(
                choice, allow_excerpts=allow_excerpts, reference_proof=reference_proof, review_only=True,
                job_id=job_id, session_id=session.session_id,
            )
            blocked = reference_consent.blocked_run(choice)
            if blocked:
                self.job_store.update(job_id, stage="failed", error=blocked)
                self._chat(session, "system", "error", blocked, job_id=job_id)
                return
            runner = runner_for(choice, self.authoring_runner)
            if runner is None or not hasattr(runner, "review"):
                self.job_store.update(job_id, stage="failed", error="검토 실행기 미연결 — 재개 불가")
                self._chat(
                    session, "system", "error",
                    "검토 실행기가 연결되지 않아 검토 이어하기를 실행하지 못했습니다. 운영자에게 확인하세요.",
                    job_id=job_id,
                )
                return
            doc_profile, needs_confirmation = normalize_doc_profile(
                getattr(session, "doc_profile", None)
            )
            meeting_meta = session_meeting_meta(session)
            meeting_meta["confirmed_answers"] = list(prior.get("confirmed_answers") or [])
            meeting_meta["user_requests"] = user_revise_requests(session.session_dir)
            _drop_source_questions(choice, session, prior, int(version), meeting_meta)
            source_record = {
                "version": int(version),
                "files": record.get("files", []),
                "trace": record.get("trace", {}),
                "sha256": record.get("sha256", ""),
                "stage": record.get("stage"),
            }
            base_trace = _build_execution_trace(
                session=session, bundle_path=session.bundle_path, skill_version=skill_version_digest(),
                transcript_reused=True, questions_asked=False, resumed_from_answer=False,
            )
            trace = source_record["trace"]
            rebuild_inputs = trace.get("rebuild_inputs") if isinstance(trace, dict) else None
            base_trace["rebuild_inputs"] = {"legacy_version": version, **(rebuild_inputs or {})}
            if access.enabled() and choice.excerpts and not isinstance(runner, TextRunner):
                with session._lock:
                    attempt = McpAuthoringAttempt(session, project_identity(session), "", self._mcp_workspace_root,
                                                  select_prior=True)
                    self._mcp_attempts[job_id] = attempt
                with attempt.prior.locked():
                    prepared = attempt.prior.select()
                if prepared:
                    attempt.copy_review_source(version, record, source_sha)
                else:
                    self._finish_mcp_attempt(job_id)
                    attempt = None
            if attempt is None:
                prepared = prior_minutes.prepare(session, excerpts=False)
            work = attempt.shadow if attempt else session
            selection = attempt.prior if attempt else None
            search_scope.prepare(work.session_dir, requester, root=session.session_dir.parent)
            attachment_notices: List[str] = []
            extra_inputs = list(_session_extra_inputs(
                work, extraction_notices=attachment_notices))
            needs_confirmation.extend(attachment_notices)
            extra_inputs = list(prior_minutes.replace_input(extra_inputs, prepared))
            self._begin_authoring(job_id, session)
            prior_stage = session.review_stage
            session.review_stage = "authoring"
            session._save_metadata(preserve_index=True)
            self._chat(
                session, "system", "stage",
                f"검토 이어하기를 시작했습니다 (v{version} 검토만 실행, 전사·작성은 다시 실행하지 않음).",
                job_id=job_id,
            )
            _reset_pending_questions(work.session_dir)
            copy_gate = selection.checked_copy if selection else None
            with self._bind_progress(job_id, publish=attempt is None), guard_model_inputs(copy_gate):
                out = _run_review_pass(
                    session=work,
                    prior_selection=selection,
                    runner=runner,
                    minutes_records=[source_record],
                    doc_profile=doc_profile,
                    meeting_meta=meeting_meta,
                    extra_inputs=tuple(extra_inputs),
                    meeting_date=meeting_meta.get("meeting_date"),
                    needs_confirmation=list(needs_confirmation),
                    base_trace=base_trace,
                    should_cancel=lambda: self._minutes_job_cancelled(job_id),
                    choice=choice,
                    source_gate=source_gate,
                    gate=self._review_gate(session, press, choice, reference_proof, ticket_places, account_id),
                    fallback_gate=self._review_gate(
                        session, press, choice, reference_proof,
                        sorted(presses.writer_places(choice.id)) if ticket_places else [], account_id,
                    ),
                )
            try:
                fresh = self.job_store.load(job_id) or {}
            except Exception:
                fresh = {}
            if fresh.get("stage") == "cancelled":
                try:
                    self.job_store.update(job_id, result=fresh.get("result") or {})
                except Exception:
                    pass
                try:
                    session.review_stage = "cancelled"
                    session._save_metadata(preserve_index=True)
                except Exception:
                    pass
                return
            review = out.get("review") or {}
            new_records = out.get("records") or []
            if review.get("error") or not review.get("version"):
                err = review.get("error") or "검토 실행 실패 — 작성본 유지"
                notices = {"attachment_notices": attachment_notices,
                           "unfinished_notices": out.get("notices") or []}
                self._chat_for_result(session, job_id, notices)
                self._chat(session, "system", "error",
                           f"검토 이어하기 실패: {err}", job_id=job_id)
                if prior_stage in ("queued", "running", "transcribed", "authoring", "awaiting_answer"):
                    prior_stage = "failed"
                try:
                    session.review_stage = prior_stage
                    session._save_metadata(preserve_index=True)
                except Exception:
                    pass
                failure_result = {"review": review, **notices}
                if out.get("inputs_refused"):
                    failure_result["inputs_refused"] = True
                self.job_store.update(job_id, stage="failed", error=err, result=failure_result)
                return
            reviewed = max(new_records, key=lambda r: int(r.get("version", 0)))
            work.minutes_current_version = int(review.get("current_version") or reviewed["version"])
            try:
                cur_index = json.loads(
                    read_session_text(work.session_dir / "minutes" / "index.json", encoding="utf-8"))
                cur_rec = next(
                    (v for v in (cur_index.get("versions") or [])
                     if isinstance(v, dict)
                     and v.get("version") == work.minutes_current_version), {})
                work.review_stage = str(cur_rec.get("stage") or "review_pending")
                if not cur_rec.get("validation_errors"):
                    work.sync_inferred_title()
            except (OSError, ValueError):
                work.review_stage = "review_pending"
            questions: List[Dict[str, Any]] = []
            if prior.get("resumed_from_answer"):
                _reset_pending_questions(work.session_dir)
            else:
                declared = read_declared_pending_questions(work.session_dir)
                if declared:
                    questions = declared
                    work.review_stage = "awaiting_answer"
            work.pending_questions = questions
            work.pending_questions_version = (
                work.minutes_current_version if questions else None)
            if attempt is None:
                work._save_metadata()
            result = {
                "minutes_versions": [int(r.get("version", 0)) for r in new_records],
                "minutes_version": work.minutes_current_version,
                "review": review,
                "unfinished_notices": out.get("notices") or [],
                "review_only": True,
                "review_base_version": int(version),
                "questions": questions,
                "review_stage": work.review_stage,
                "attachment_notices": attachment_notices,
                # 다음 수정 요청이 직전 결과에서 확인 답변을 이어받는다.
                "confirmed_answers": meeting_meta["confirmed_answers"],
                "reference_sources": (reviewed.get("trace") or {}).get("reference_sources"),
                "transcript_reused": True,
                "mode": "live",
            }
            if work.review_stage == "awaiting_answer":
                result["pending_resume"] = {
                    "opencode_session": (
                        review.get("opencode_session") or prior.get("opencode_session")),
                    "profile": doc_profile,
                    "meeting_meta": meeting_meta,
                    "rebuild_inputs": base_trace.get("rebuild_inputs"),
                    "extra_inputs": [str(p) for p in extra_inputs],
                }
            if attempt is not None:
                result["minutes_sha256"] = reviewed["sha256"]
                self._commit_mcp_attempt(job_id, attempt, result, source_gate=source_gate)
                return
            result = self._carry_progress_fields(job_id, result)
            # 대화를 먼저 남기고 잡을 끝낸다 — 화면은 잡이 끝난 것을 보고 대화를 한 번 다시 읽는다.
            self._chat_for_result(session, job_id, result, revision=True)
            self.job_store.update(job_id, stage=session.review_stage, result=result)
            self.broadcaster.broadcast("pipeline_completed", dict(result, job_id=job_id))
        except Exception:
            if prior_stage is not None and session.review_stage == "authoring":
                if prior_stage in ("queued", "running", "transcribed", "authoring", "awaiting_answer"):
                    prior_stage = "failed"
                try:
                    session.review_stage = prior_stage
                    session._save_metadata(preserve_index=True)
                except Exception:
                    pass
            raise
        finally:
            lock.release()
            if attempt is not None:
                self._finish_mcp_attempt(job_id)

    # ------------------------------------------------------------------
    # 취소 (계획 §4.6-5) — abort → 남은 질문 reject → cancelled
    # ------------------------------------------------------------------
    def _latest_minutes_job(self, session_id: str) -> Optional[Dict[str, Any]]:
        """같은 세션의 가장 최근 회의록 작업 기록 (갱신 시각 기준)."""
        latest: Optional[Dict[str, Any]] = None
        try:
            paths = sorted((self.recordings_dir / "_jobs").glob("*.json"))
        except OSError:
            return None
        for path in paths:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if record.get("session_id") != session_id or record.get("phase") != "minutes":
                continue
            if latest is None or str(record.get("updated_at") or "") >= str(latest.get("updated_at") or ""):
                latest = record
        return latest

    def cancel_minutes_job(self, session_id: str) -> Dict[str, Any]:
        """진행 중 작업을 중단하고 `cancelled` 단계로 남긴다. 전사 영수증은 보존한다."""
        session = self.session_manager.get_session_for_write(session_id)
        if session is None:
            return {"ok": False, "status": 404, "error": "회의를 찾을 수 없습니다."}
        record = self.job_store.find_active(session_id, "minutes")
        if record is None:
            ingest = self.job_store.find_active(session_id, "ingest")
            if ingest is not None:
                if str(ingest.get("stage") or "") == "running":
                    return self._cancel_ingest_job(session_id, ingest, session_revision=session.note_revision)
                return {"ok": False, "status": 409, "error":
                        "게시(위키 발행) 진행 중에는 취소할 수 없습니다. "
                        "Publishing in progress and cannot be cancelled."}
            # 멱등: 이미 취소된 직후의 두 번째 취소는 오류가 아니라 성공이다 (#306).
            latest = self._latest_minutes_job(session_id)
            if latest is not None and latest.get("stage") == "cancelled":
                return {
                    "ok": True, "status": 200, "job_id": latest.get("job_id"),
                    "stage": "cancelled", "session_id": session_id,
                    "rejected_questions": [], "already_cancelled": True,
                }
            # 내용 없는 녹음의 보류(transcript_low)는 일하는 중이 아니라 멈춘
            # 상태라 find_active에 잡히지 않는다. '보류 취소'로 보류를 풀고
            # 녹음만 남긴다(회의는 녹음만 있는 상태로 남음).
            if latest is not None and latest.get("stage") == "transcript_low" \
                    and getattr(session, "review_stage", "") == "transcript_low":
                job_id = str(latest.get("job_id") or "")
                result = dict(latest.get("result") or {})
                result["cancelled"] = {
                    "at": datetime.datetime.now().isoformat(),
                    "aborted": False,
                    "rejected_questions": [],
                    "from_hold": "transcript_low",
                }
                self.job_store.update(job_id, stage="cancelled",
                                      error="사용자 취소", result=result)
                session.review_stage = "cancelled"
                session.transcript_ack = {}
                session.pending_questions = []
                session.pending_questions_version = None
                session._save_metadata()
                _reset_pending_questions(session.session_dir)
                self._chat(session, "system", "cancel",
                           "보류를 취소했습니다. 녹음은 그대로 있습니다.", job_id=job_id)
                self.broadcaster.broadcast("pipeline_cancelled", {
                    "session_id": session_id, "job_id": job_id, "stage": "cancelled",
                })
                return {
                    "ok": True, "status": 200, "job_id": job_id, "stage": "cancelled",
                    "session_id": session_id, "rejected_questions": [],
                }
            return {"ok": False, "status": 409, "error": "취소할 진행 중 작업이 없습니다."}
        job_id = str(record.get("job_id") or "")
        runner = self.authoring_runner
        opencode_session = (record.get("result") or {}).get("opencode_session")
        # 답변 재개 접수와 직렬화한다 (#182): 플래그 세움부터 `cancelled`
        # 기록까지를 한 잠금 아래에 둬, 그 사이 끼어든 재개가 현행 취소를
        # 묵은 플래그로 지우지 못하게 한다. 먼저 접수된 재개는 플래그를 다시
        # 세워 실행 중 턴을 멈춘다.
        with self._minutes_cancel_lock:
            record = self.job_store.load(job_id) or {}
            stage = record.get("stage")
            active = self.job_store.find_active(session_id, "minutes") or {}
            if (active.get("job_id") != job_id
                    or stage not in ("queued", "running", "transcribed", "authoring", "awaiting_answer")):
                return {"ok": False, "status": 409, "error": "취소할 진행 중 작업이 없습니다."}
            opencode_session = (record.get("result") or {}).get("opencode_session")
            mcp_attempt = self._mcp_attempts.get(job_id)
            runner_dir = mcp_attempt.root if mcp_attempt else session.session_dir
            searching = job_id in self._mcp_searches
            if (record.get("request") or {}).get("operation") == "transcript_only":
                fresh = self.job_store.load(job_id) or {}
                if fresh.get("stage") not in ("queued", "running"):
                    return {"ok": False, "status": 409, "error": "취소할 진행 중 작업이 없습니다."}
                self.job_store.update(job_id, stage="cancelled", error="사용자 취소")
                self.broadcaster.broadcast("pipeline_cancelled", {
                    "session_id": session_id, "job_id": job_id, "stage": "cancelled",
                })
                return {"ok": True, "status": 200, "job_id": job_id, "stage": "cancelled",
                        "session_id": session_id, "rejected_questions": []}
            # 2026-09-16: 실행 스레드가 세션 생성 전이어도 플래그가 먼저 서게 한다.
            if not searching and hasattr(runner, "request_cancel"):
                try:
                    runner.request_cancel(runner_dir)
                except Exception:
                    pass
            cancel_res: Dict[str, Any] = {}
            if not searching and opencode_session and hasattr(runner, "cancel"):
                try:
                    cancel_res = runner.cancel(runner_dir, opencode_session) or {}
                except Exception as exc:
                    cancel_res = {"ok": False, "error": f"{type(exc).__name__}: {public_error(exc)}"}
            else:
                # 중단할 상주 실행기가 없다. 대기·답변 대기는 기록만 닫고, 전사 중이면
                # 전사 subprocess가 취소 상태를 보고 스스로 끊는다. 작성 중 늦게 온
                # 결과는 `_minutes_job_cancelled`가 버린다.
                cancel_res = {"ok": True, "aborted": False, "rejected_questions": []}
            if not cancel_res.get("ok"):
                # abort 대상이 없어도 취소 자체는 성립한다 (세션 생성 전 경합).
                # 실행기가 ok=False를 돌려줘도 플래그는 이미 서 있어 실행 스레드가
                # 중단하고, 잡은 cancelled로 닫는다.
                # 실행기가 abort에 실패해도(상주 서버 불가 등) 취소 자체는 성립한다:
                # 플래그가 이미 서 있어 실행 스레드가 중단하고, 늦은 결과는 버려진다.
                # 오류 400으로 잡을 살려 두면 화면이 영원히 진행 중으로 남는다 (#306).
                cancel_res = {"ok": True, "aborted": False,
                              "rejected_questions": cancel_res.get("rejected_questions") or [],
                              "pending_at_cancel": opencode_session is None,
                              "abort_error": str(cancel_res.get("error") or "")}
            if not cancel_res.get("aborted") and opencode_session is None:
                cancel_res["pending_at_cancel"] = True
            result = dict(record.get("result") or {})
            result["review_stage"] = "cancelled"
            result.pop("pending_resume", None)
            result["cancelled"] = {
                "at": datetime.datetime.now().isoformat(),
                "aborted": bool(cancel_res.get("aborted")),
                "rejected_questions": cancel_res.get("rejected_questions") or [],
            }
            if cancel_res.get("abort_error"):
                result["cancelled"]["abort_error"] = cancel_res["abort_error"]
            if cancel_res.get("pending_at_cancel"):
                result["cancelled"]["pending_at_cancel"] = True
                result["aborted"] = False
                result["pending_at_cancel"] = True
            self.job_store.update(
                job_id, stage="cancelled", error="사용자 취소", result=result
            )
            reference_consent.revoke_job_tickets(self.session_manager.base_dir, job_id)
        if stage == "awaiting_answer" and mcp_attempt:
            self._finish_mcp_attempt(job_id)
        session.review_stage = "cancelled"
        if getattr(session, "transcribe_status", "idle") == "transcribing":
            # 전사 중 취소는 끝난 전사가 아니므로 전사 중 표시를 닫는다.
            # 그대로 두면 진행 중 작업도 없이 화면이 전사 중으로 멈춘다(2026-10-12).
            # 전사가 끝난 뒤(작성 중) 취소는 completed 표시를 유지한다.
            session.transcribe_status = "cancelled"
            self.broadcaster.broadcast("transcribe_status", {
                "session_id": session_id, "status": "cancelled", "job_id": job_id,
                "message": "사용자 요청으로 작업을 취소했습니다.",
            })
        session.transcript_ack = {}
        session.pending_questions = []
        session.pending_questions_version = None
        session._save_metadata(preserve_index=True)
        _reset_pending_questions(session.session_dir, binding=record.get("minutes_binding"))
        self._chat(session, "system", "cancel", "사용자 요청으로 작업을 취소했습니다.", job_id=job_id)
        self.broadcaster.broadcast("pipeline_cancelled", {
            "session_id": session_id, "job_id": job_id, "stage": "cancelled",
        })
        return {
            "ok": True, "status": 200, "job_id": job_id, "stage": "cancelled",
            "session_id": session_id,
            "rejected_questions": cancel_res.get("rejected_questions") or [],
        }

    def _cancel_ingest_job(self, session_id: str, job_record: Dict[str, Any], *,
                           session_revision: Optional[str] = None) -> Dict[str, Any]:
        from .. import publish as ingest_publish
        session = self.session_manager.get_session_for_write(session_id)
        if session is None:
            return {"ok": False, "status": 404, "error": "회의를 찾을 수 없습니다."}
        job_id = str(job_record.get("job_id") or "")
        request_id = str((job_record.get("request") or {}).get("ingest_request_id") or "")
        revision = session.note_revision if session_revision is None else session_revision
        owner = ingest_publish._capture_owner(self.session_manager.get_session, session_id, revision)

        def cancel_job() -> None:
            result = dict(job_record.get("result") or {})
            cancelled = dict(result.get("cancelled") or {})
            cancelled.update({"at": datetime.datetime.now().isoformat(), "aborted": False})
            result["cancelled"] = cancelled
            result["aborted"] = False
            self.job_store.update(job_id, stage="cancelled", error="사용자 취소", result=result)

        note = "cancelled"
        try:
            if request_id:
                cancel_res = ingest_publish.cancel_request(
                    session.session_dir, request_id, on_cancel=cancel_job,
                    job_id=job_id, job_store=self.job_store, session_revision=revision,
                    _owner_resolve=self.session_manager.get_session)
                if not cancel_res.get("ok"):
                    return {**cancel_res, "status": 409}
                note = str(cancel_res.get("note") or note)
            else:
                with ingest_publish._incarnation_lock(session.session_dir, revision, owner) as valid:
                    if not valid:
                        return {"ok": False, "status": 409, "error": "회의가 삭제되거나 복원되었습니다."}
                    cancel_job()
        except (OSError, ValueError, RuntimeError) as exc:
            log.warning("ingest 취소 기록 실패: %s", exc)
            return {"ok": False, "status": 500, "error": "위키 반영 취소 기록에 실패했습니다."}
        if note != "already_done":
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if not self.job_runner.session_running(session_id):
                    break
                time.sleep(0.05)
            stage = "cancelled"
        else:
            stage = "done"
        with ingest_publish._incarnation_lock(session.session_dir, revision, owner) as valid:
            if valid:
                self._chat(session, "system", "cancel", "사용자 요청으로 위키 반영을 취소했습니다.", job_id=job_id)
                self.broadcaster.broadcast("pipeline_cancelled", {
                    "session_id": session_id, "job_id": job_id, "stage": stage,
                })
        return {
            "ok": True, "status": 200, "job_id": job_id, "stage": stage,
            "session_id": session_id, "rejected_questions": [],
        }

    # ------------------------------------------------------------------
    # 질문 닫기 — 판본은 두고 확인 질문만 닫는다
    # ------------------------------------------------------------------
    def dismiss_minutes_questions(
        self, session_id: str, *, base_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        session = self.session_manager.get_session_for_write(session_id)
        if session is None:
            return {"ok": False, "status": 404, "error": "회의를 찾을 수 없습니다."}
        # Match backfill's full index/current/metadata transaction. Do not wait
        # for job.lock here: cancellation cleanup can own it and need edit.lock.
        lock = SessionLock(session.session_dir / "edit.lock")
        if not lock.acquire():
            return {"ok": False, "status": 409,
                    "error": "회의록을 직접 고치는 중입니다. 저장이 끝난 뒤 질문을 닫으세요."}
        try:
            with self._minutes_cancel_lock:
                if base_version is not None:
                    return self._dismiss_review_questions(session, base_version)
                active = self.job_store.find_active(session_id, "minutes") or {}
                if active and active.get("stage") != "awaiting_answer":
                    return {"ok": False, "status": 409, "error": "진행 중인 작업이 끝난 뒤 질문을 닫으세요."}
                result = self._dismiss_minutes_questions_locked(session)
        finally:
            lock.release()
        if result.get("ok") and active.get("job_id") in self._mcp_attempts:
            self._finish_mcp_attempt(active["job_id"])
        return result

    def _dismiss_review_questions(self, session: RecordingSession, version: int) -> Dict[str, Any]:
        sid = session.session_id
        if self.job_store.find_active(sid, "minutes") is not None:
            return {"ok": False, "status": 409, "error": "진행 중인 작업이 있습니다. 작업이 끝난 뒤 다시 시도하세요."}
        with session._lock:
            if version != session.minutes_current_version or version != self.review_question_version(session):
                return {"ok": False, "status": 409, "error": "회의록 판본이나 질문이 바뀌었습니다. 현재 판본을 확인해 주세요."}
            previous = session.pending_questions, session.pending_questions_version
            error = "질문 취소를 저장하지 못했습니다. 다시 시도하세요."
            session.pending_questions = []
            session.pending_questions_version = None
            try:
                session._save_metadata()
            except OSError:
                session.pending_questions, session.pending_questions_version = previous
                return {"ok": False, "status": 500, "error": error}
            message = append_chat_message(
                session.session_dir, role="agent", kind="cancel",
                text="확인 질문은 건너뛰었어요. 회의록에 반영할 내용이 있다면 알려주세요.",
                source="review_question_dismissal",
            )
            if message is None:
                session.pending_questions, session.pending_questions_version = previous
                session._save_metadata()
                return {"ok": False, "status": 500, "error": error}
            _reset_pending_questions(session.session_dir)
        self.broadcaster.broadcast("questions_dismissed", {"session_id": sid, "stage": "review_pending"})
        return {"ok": True, "status": 200, "session_id": sid, "stage": "review_pending"}

    def _dismiss_minutes_questions_locked(self, session: RecordingSession) -> Dict[str, Any]:
        """Close questions and persist completion proof while holding edit.lock."""
        session_id = session.session_id
        current = getattr(session, "minutes_current_version", None)
        if not current:
            return {"ok": False, "status": 400, "error": "판본이 없어 닫을 질문이 없습니다."}
        attempt = (self.job_store.find_active(session_id, "minutes")
                   or self._latest_minutes_job(session_id))
        if attempt is not None or session.review_stage == "awaiting_answer":
            # A preserved document cannot complete an output-free attempt, even
            # if a delayed dismiss arrives after that attempt has already failed.
            result = (attempt or {}).get("result") or {}
            version = result.get("minutes_version")
            if not version or version not in (result.get("minutes_versions") or []):
                return {"ok": False, "status": 400, "error":
                        "이번 작업에서 작성된 판본이 없어 질문을 닫을 수 없습니다. "
                        "답변을 보내 이어 쓰거나 작업을 취소하세요."}
        stage = "review_pending"
        try:
            index_path = session.session_dir / "minutes" / "index.json"
            index = json.loads(read_session_text(index_path, encoding="utf-8"))
            for ver in (index.get("versions") or []):
                if int(ver.get("version", 0)) == int(current):
                    if ver.get("stage") == "validation_failed":
                        stage = "validation_failed"
                    break
        except (OSError, ValueError, TypeError):
            pass
        session.review_stage = stage
        session.pending_questions = []
        session.pending_questions_version = None
        session._save_metadata()
        _reset_pending_questions(session.session_dir)
        # 같은 세션의 답변 대기 잡도 질문 닫힘으로 정리한다 — 화면이 잡
        # 단계로 질문 패널을 그릴 때 닫힌 상태가 반영되게 한다.
        try:
            jobs_dir = self.recordings_dir / "_jobs"
            for path in sorted(jobs_dir.glob("*.json")):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if record.get("session_id") != session_id or record.get("phase") != "minutes":
                    continue
                if record.get("stage") != "awaiting_answer":
                    continue
                result = dict(record.get("result") or {})
                result["questions"] = []
                result["review_stage"] = stage
                result.pop("pending_resume", None)
                updated = self.job_store.update(
                    str(record.get("job_id") or path.stem), stage=stage, result=result
                )
                # A user edit can move current beyond the job's validated replacement.
                rebuilt = _completed_memo_only_replacement(session, result)
                if (rebuilt is not None
                        and getattr(session, "memo_only_rebuilt_version", None) is None
                        and (updated or {}).get("stage") == "review_pending"
                        and not self._minutes_job_cancelled(str(record.get("job_id") or path.stem))):
                    session.memo_only_rebuilt_version = rebuilt
                    session._save_metadata()
        except OSError:
            pass
        self._chat(session, "system", "stage", "확인 질문을 닫았습니다. 판본은 그대로 둡니다.")
        self.broadcaster.broadcast("questions_dismissed", {
            "session_id": session_id, "stage": stage,
        })
        return {"ok": True, "status": 200, "session_id": session_id, "stage": stage}

    def _open_owned_caption_translator(self) -> Optional[Any]:
        self._caption_translate_error = None
        try:
            want = os.environ.get("REALMINUTE_CAPTION_TRANSLATE_PROVIDER", "").strip()
        except Exception:
            want = ""
        if not want:
            return None
        try:
            from realminute.caption_translate import translation_provider_names

            known = translation_provider_names()
        except Exception:
            known = ()
        if want not in known:
            self._caption_translate_error = "caption-translate-unknown-provider"
            log.warning("caption translator disabled: %s", self._caption_translate_error)
            return None
        try:
            if want == "gemini":
                api_key = (
                    os.environ.get("GEMINI_API_KEY", "").strip()
                    or os.environ.get("GOOGLE_API_KEY", "").strip()
                )
            else:
                api_key = os.environ.get("DEEPL_API_KEY", "").strip()
        except Exception:
            api_key = ""
        if not api_key:
            self._caption_translate_error = "caption-translate-missing-key"
            log.warning("caption translator disabled: %s", self._caption_translate_error)
            return None
        try:
            from realminute.caption_translate import CaptionTranslator
            from realminute.caption_translate import TranslationBudget
            from realminute.caption_translate import create_translation_provider
            from realminute.caption_translate import read_translation_ledger

            raw_ledger = os.environ.get("REALMINUTE_CAPTION_TRANSLATE_LEDGER", "").strip()
            if raw_ledger:
                ledger = Path(raw_ledger)
            else:
                ledger = Path.home() / ".local" / "state" / "realminute" / "caption-translate-ledger.json"
            read_translation_ledger(ledger)
            raw_url = os.environ.get("REALMINUTE_CAPTION_TRANSLATE_BASE_URL", "").strip()
            model = ""
            if want == "gemini":
                model = os.environ.get("REALMINUTE_CAPTION_TRANSLATE_MODEL", "").strip()
            client = create_translation_provider(
                want,
                api_key,
                base_url=raw_url or None,
                model=model or None,
            )
            budget = TranslationBudget(ledger)
            return CaptionTranslator(client, budget=budget)
        except Exception:
            self._caption_translate_error = "caption-translate-budget-error"
            log.warning("caption translator disabled: %s", self._caption_translate_error)
            return None

    def _open_owned_captions(self) -> None:
        self._caption_error = None
        self._caption_translate_error = None
        if self.caption_input is not None:
            return
        try:
            want = os.environ.get("REALMINUTE_CAPTION_PROVIDER", "")
        except Exception:
            want = ""
        if not want:
            return
        if want != "google-v1":
            self._caption_error = "caption-unknown-provider"
            log.warning("caption provider disabled: %s", self._caption_error)
            return
        quota_project = os.environ.get("REALMINUTE_CAPTION_QUOTA_PROJECT", "").strip()
        if not quota_project:
            self._caption_error = "caption-project-missing"
            log.warning(
                "caption provider disabled: %s; set REALMINUTE_CAPTION_QUOTA_PROJECT "
                "to the Google Cloud project ID used for Speech-to-Text",
                self._caption_error,
            )
            return
        try:
            import importlib.util

            if importlib.util.find_spec("google.cloud.speech_v1") is None:
                raise ImportError("google-cloud-speech")
            from realminute.caption_google import DEFAULT_ATTEMPT_AUDIO_SECONDS
            from realminute.caption_google import GoogleCaptionConfig
            from realminute.caption_google import GoogleCaptionProvider
            from realminute.caption_budget import read_ledger
            from realminute.caption_input import CaptionInputReceiver
            from realminute.fields import is_whole_number
        except Exception:
            self._caption_error = "caption-sdk-missing"
            log.warning("caption provider disabled: %s", self._caption_error)
            return
        try:
            raw_ledger = os.environ.get("REALMINUTE_CAPTION_LEDGER", "")
            if raw_ledger:
                ledger = Path(raw_ledger)
            else:
                ledger = Path.home() / ".local" / "state" / "realminute" / "caption-trial-20261114.json"
            raw_attempt = os.environ.get("REALMINUTE_CAPTION_ATTEMPT_SECONDS", "")
            attempt = int(raw_attempt) if raw_attempt else DEFAULT_ATTEMPT_AUDIO_SECONDS
            if not is_whole_number(attempt, 1, 240):
                raise ValueError("attempt")
            read_ledger(ledger)
            config = GoogleCaptionConfig(
                ledger_path=ledger,
                attempt_audio_seconds=attempt,
                quota_project=quota_project,
            )
            provider = GoogleCaptionProvider(config)
        except Exception:
            self._caption_error = "caption-budget-error"
            log.warning("caption provider disabled: %s", self._caption_error)
            return
        try:
            provider.warm(deadline=time.monotonic() + 5.0)
        except Exception:
            try:
                provider.shutdown(deadline=time.monotonic() + 1.0)
            except Exception:
                self._owned_caption_provider = provider
            self._caption_error = "caption-warm-failed"
            log.warning("caption provider disabled: %s", self._caption_error)
            return
        translator = self._open_owned_caption_translator()
        try:
            self.caption_input = CaptionInputReceiver(provider=provider, translator=translator)
        except Exception:
            if translator is not None:
                try:
                    translator.shutdown(deadline=time.monotonic() + 1.0)
                except Exception:
                    pass
            try:
                provider.shutdown(deadline=time.monotonic() + 1.0)
            except Exception:
                pass
            self._caption_error = "caption-budget-error"
            log.warning("caption provider disabled: %s", self._caption_error)
            return
        self._owned_caption_provider = provider
        self._owned_caption_translator = translator

    def _close_owned_captions(self, deadline: Optional[float] = None) -> None:
        if getattr(self, "_captions_closed", False):
            return
        if deadline is None:
            deadline = time.monotonic() + 1.0
        receiver = getattr(self, "caption_input", None)
        if receiver is not None:
            try:
                receiver.close_all()
            except Exception:
                pass
        provider = getattr(self, "_owned_caption_provider", None)
        provider_failed = False
        if provider is not None:
            try:
                provider.shutdown(deadline=deadline)
            except Exception:
                provider_failed = True
                self._caption_error = "caption-shutdown"
                log.warning("caption provider disabled: %s", self._caption_error)
        if receiver is not None:
            try:
                receiver.shutdown(deadline=deadline)
            except Exception:
                pass
        if not provider_failed:
            self._captions_closed = True

    def _close_owned_authoring_runner(self) -> None:
        runner = getattr(self, "_owned_authoring_runner", None)
        close = getattr(runner, "close", None)
        if not callable(close):
            return
        try:
            close()
        except Exception as exc:
            log.warning("owned authoring runner close failed: %s", exc)

    def shutdown(self) -> None:
        self._closing = True
        self._maintenance_stop.set()
        self._close_owned_captions()
        self.pretranscriber.close()
        try:
            self.job_runner.close(timeout=10.0)
        except Exception:
            pass
        self._close_owned_authoring_runner()
        for thread in (self._sweep_thread, self._audio_check_thread):
            if thread is not threading.current_thread():
                thread.join(timeout=10.0)

    def sweep_expired_trash(
        self, retention_days: int = TRASH_RETENTION_DAYS
    ) -> List[str]:
        """만료된 휴지통 항목을 영구 삭제하고 삭제한 폴더 이름을 반환한다.

        접근 제어를 쓰면 복원할 계정이 없는 녹음은 보존한다. 메타가 손상되고
        음성, 입력 자료, 회의록이 모두 없는 항목은 기존 보관 기한을 따른다.
        """
        purged: List[str] = []
        trash_dirs = [t for t in (self.recordings_dir / "_trash", self.recordings_dir / "_backups" / "_trash")
                      if t.is_dir()]
        now = datetime.datetime.now()
        try:
            retention = datetime.timedelta(days=int(retention_days))
        except (TypeError, ValueError):
            retention = datetime.timedelta(days=TRASH_RETENTION_DAYS)
        for d in sorted(d for t in trash_dirs for d in t.iterdir()):
            # 기한 확인부터 삭제까지 복원과 같은 잠금 안에서 한다. 복원이 옮겨
            # 간 폴더는 만료가 아니라 "지금은 없음"이므로 건너뛴다.
            with _TRASH_LOCK:
                if not d.is_dir() or _is_link(os.lstat(d)):
                    continue
                meta_path = d / "metadata.json"
                try:
                    meta = json.loads(read_session_text(meta_path, encoding="utf-8"))
                except OSError:
                    if access.enabled():
                        continue
                    meta = None
                except (ValueError, RecursionError):
                    meta = None
                if not isinstance(meta, dict):
                    meta = None
                deadline: Optional[datetime.datetime] = None
                if meta and meta.get("purge_after"):
                    try:
                        deadline = datetime.datetime.fromisoformat(meta["purge_after"])
                    except (ValueError, TypeError):
                        deadline = None
                if deadline is None:
                    # An interrupted restore left the original deadline here.
                    try:
                        side = json.loads(read_session_text(d / RESTORE_RETENTION_FILE, encoding="utf-8"))
                        deadline = datetime.datetime.fromisoformat(side["purge_after"])
                    except (OSError, ValueError, TypeError, KeyError):
                        deadline = None
                if deadline is None:
                    deleted_at = _trash_deletion_time(d)
                    if deleted_at is None:
                        continue
                    deadline = deleted_at + retention
                if now < deadline:
                    continue
                if access.enabled():
                    sid = _TRASH_DIR_TS_RE.sub("", d.name)
                    if sid == d.name or not _restore_target_missing(d.parent.parent / sid):
                        continue
                    if access.nobody_can_restore(self.recordings_dir, sid, meta, manager=self.session_manager) and (
                            meta is not None or not _empty_damaged_entry(d)):
                        continue
                started = {**(meta or {}), "purge_after": deadline.isoformat(), "purge_started": True}
                try:
                    search_scope.keep_purged(d, self.recordings_dir)
                    if started != meta:
                        with contextlib.suppress(OSError):
                            atomic_write_json(meta_path, started)
                    remove_folder(d, "metadata.json", lambda: self._forget_purged(d))
                    purged.append(d.name)
                except (OSError, ValueError) as e:
                    sys.stderr.write(f"[trash-sweep] 영구 삭제를 끝내지 못함, 다음 정리 때 다시 시도: {d.name} ({e})\n")
        return purged

    def purge_trashed(self, ids: set[str]) -> None:
        """Permanently delete the trash entries of these meetings and of the spare recordings made for them."""
        with _TRASH_LOCK:
            for trash in (self.recordings_dir / "_trash", self.recordings_dir / "_backups" / "_trash"):
                for d in sorted(trash.iterdir()) if trash.is_dir() else ():
                    if not d.is_dir() or _is_link(os.lstat(d)):
                        continue
                    try:
                        meta = json.loads(read_session_text(d / "metadata.json", encoding="utf-8"))
                    except (OSError, ValueError):
                        meta = {}
                    meta = meta if isinstance(meta, dict) else {}
                    if _TRASH_DIR_TS_RE.sub("", d.name) not in ids and meta.get("backup_of") not in ids:
                        continue
                    if meta:
                        atomic_write_json(d / "metadata.json", {**meta, "purge_started": True})
                    remove_folder(d, "metadata.json", lambda: self._forget_purged(d))

    def _forget_purged(self, trash_entry: Path) -> None:
        sid = _TRASH_DIR_TS_RE.sub("", trash_entry.name)
        self.cloud_erase_add(sid)
        self._unbind_purged_device_keys(trash_entry)
        access.forget(self.recordings_dir, [sid], removing=trash_entry)

    def _unbind_purged_device_keys(self, trash_entry: Path) -> None:
        """Remove device-recording bindings that named the purged meeting.

        The main trash holds session meetings; the backups trash never holds
        device bindings, so only the former is cleaned. Bindings whose file
        content still names the purged session are removed, including ones
        whose key was never saved into metadata.
        """
        try:
            if trash_entry.parent != self.recordings_dir / "_trash":
                return
            purged_sid = _TRASH_DIR_TS_RE.sub("", trash_entry.name)
        except Exception:
            return
        if not purged_sid:
            return
        keys_dir = self.recordings_dir / "_device_recording_keys"
        try:
            names = [p.name for p in keys_dir.iterdir() if p.is_file()]
        except OSError:
            names = []
        for name in names:
            try:
                if (keys_dir / name).read_text(encoding="utf-8").strip() != purged_sid:
                    continue
            except OSError:
                continue
            (keys_dir / name).unlink(missing_ok=True)

    def _cloud_erase_read(self) -> List[str]:
        """Only a missing file is an empty list: writing over one we could not read would drop requests."""
        try:
            text = (self.recordings_dir / CLOUD_ERASE_FILE).read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        items = json.loads(text)
        if not isinstance(items, list):
            raise ValueError("cloud erase list is not a list")
        return [s for s in items if isinstance(s, str)]

    def cloud_erase_add(self, session_id: str) -> None:
        with _TRASH_LOCK:
            pending = self._cloud_erase_read()
            if session_id not in pending:
                atomic_write_json(self.recordings_dir / CLOUD_ERASE_FILE, [*pending, session_id])

    def cloud_erase_pending(self) -> List[str]:
        with _TRASH_LOCK:
            return self._cloud_erase_read()

    def cloud_erase_ack(self, finished: List[str]) -> None:
        with _TRASH_LOCK:
            pending = self._cloud_erase_read()
            left = [s for s in pending if s not in set(finished)]
            if left != pending:
                atomic_write_json(self.recordings_dir / CLOUD_ERASE_FILE, left)

    def sweep_stalled(self) -> List[str]:
        """끊긴 녹음을 알린다(#626). 새로 끊긴 세션 id 목록.

        서버가 끝내지 않는다(아이폰처럼 몰아서 보내는 녹음이 잘리지 않게):
        목록·회의 화면이 실시간으로 바뀌도록 세션 변경을 알리고, 회의 대화에
        안내를 남긴다. 끝내기는 사람이 기존 '끝내기(stop-stalled)'로 한다.
        회복·종료는 latch만 풀고 방송으로 배지를 지운다(대화 도배 없음).
        """
        from .. import live as _live
        from .backups import refresh_meeting
        newly: List[str] = []
        try:
            ids = self.session_manager.list_sessions(ids_only=True)
        except Exception:
            return newly
        for sid in ids:
            if self._closing:
                break
            try:
                session = self.session_manager.get_session_for_write(sid)
            except SessionDamagedError:
                self._stalled_notified.discard(sid)
                continue
            if session is None:
                self._stalled_notified.discard(sid)
                continue
            for source in session.backup_sources:
                if source.get("status") != "recording":
                    continue
                try:
                    backup = self.backup_manager.get_session_for_write(source.get("session_id"))
                    if backup is not None:
                        refresh_meeting(backup, self.session_manager)
                except (LookupError, OSError):
                    continue
            if session.recording_finish_request_active():
                self._stalled_notified.discard(sid)
                continue
            try:
                stalled = bool(session.recording_stalled())
            except Exception:
                continue
            if stalled and session.status == "recording":
                try:
                    _live.HUB.session_changed(_live.summary_of(session))
                except Exception:
                    pass
                if sid in self._stalled_notified:
                    continue
                self._stalled_notified.add(sid)
                newly.append(sid)
                try:
                    silence = int(session._shown_silence_sec())
                except Exception:
                    silence = 0
                self._chat(
                    session, "system", "error",
                    f"녹음 업로드가 {max(silence, 0)}초째 끊겼습니다. "
                    "녹음은 그대로 두세요. 이어지면 자동으로 붙고, "
                    "버려진 녹음이면 회의 화면의 「녹음 마치기」로 끝내세요.")
                try:
                    self.broadcaster.broadcast("recording_status", {
                        "status": "recording",
                        "session_id": sid,
                        "recording_stalled": True,
                        "audio_silence_sec": silence,
                        "message": "녹음 업로드 끊김",
                    })
                except Exception:
                    pass
            else:
                if sid not in self._stalled_notified:
                    continue
                self._stalled_notified.discard(sid)
                try:
                    _live.HUB.session_changed(_live.summary_of(session))
                except Exception:
                    pass
                try:
                    self.broadcaster.broadcast("recording_status", {
                        "status": session.status,
                        "session_id": sid,
                        "recording_stalled": False,
                        "message": "녹음 업로드 회복",
                    })
                except Exception:
                    pass
        return newly

    def _sweep_loop(self) -> None:
        # ponytail: 30s tick drives the stall notifier; trash/empty/audio
        # sweeps stay on their slow cadence behind one timestamp each.
        manual_trash_purge = manual_trash_purge_enabled()
        last_slow = 0.0
        while not self._closing:
            try:
                if self._maintenance_stop.wait(30):
                    return
            except Exception:
                return
            if self._closing:
                return
            try:
                self.sweep_stalled()
            except Exception:
                pass
            now = time.monotonic()
            if now - last_slow < AWAITING_SWEEP_INTERVAL_SEC:
                continue
            last_slow = now
            if not manual_trash_purge:
                try:
                    self.sweep_expired_trash()
                except Exception:
                    pass
            try:
                self.session_manager.sweep_empty_preparing()
            except Exception:
                pass
            try:
                sweep_orphan_upload_temps(self.recordings_dir)
            except Exception:
                pass
            try:
                sweep_merge_workdirs(self.recordings_dir)
            except Exception:
                pass
            try:
                sweep_stale_memo_archives(self.recordings_dir)
            except Exception:
                pass
            try:
                sweep_superseded_archives(self.recordings_dir)
            except Exception:
                pass
            try:
                self.check_all_audio()
            except Exception:
                continue

    def _audio_check_first_pass(self) -> None:
        try:
            if self._maintenance_stop.wait(AUDIO_CHECK_START_DELAY_SEC):
                return
            if not self._closing:
                self.check_all_audio()
        except Exception:
            pass

    def check_all_audio(self) -> List[str]:
        """녹음이 끝난 회의마다 소리 검사를 한다(파일이 바뀐 것만). 무음으로 새로 판정된 세션 id 목록."""
        found: List[str] = []
        for sid in list(self.session_manager.sessions):
            if self._closing:
                break
            try:
                session = self.session_manager.get_session_for_write(sid)
            except SessionDamagedError:
                continue
            if session is not None and self.check_session_audio(session):
                found.append(sid)
        return found

    def check_session_audio(self, session: RecordingSession) -> bool:
        """음성 파일이 바뀌었으면 다시 재고 기록한다. 이번에 처음 무음으로 판정되면 대화창에 알리고 True."""
        if session.status in ("recording", "preparing", "deleted"):
            return False
        path = session.effective_audio_path()
        try:
            st = path.stat()
        except OSError:
            return False
        if st.st_size <= 0:
            return False
        old = getattr(session, "audio_check", {}) or {}
        if old.get("size") == st.st_size and old.get("mtime") == st.st_mtime:
            return False
        result = _transcriber().measure_audio_check(path)
        if result is None:
            return False
        # 녹음 공백(#554): 일시정지만 뺀 벽시계와 실제로 받은 음성의 차이. 벽시계는 기기가 마칠 때 남긴 end를 쓴다
        # (기기의 녹음 길이는 끊긴 시간을 이미 뺀다). 기기가 마치지 못한 회의는 서버가 잰 녹음 길이를 쓴다.
        # 잘라낸 사본이나 올린 파일은 견줄 수 없다.
        ends = [e for e in getattr(session, "mic_events", []) or [] if e.get("kind") == "end"]
        wall = float(ends[-1].get("sec") or 0) if ends else session.duration_seconds
        if result.get("received_sec") is not None and session.recording_source == "portal_recording" \
                and not session.trim_info.get("trimmed_file") and wall > 0:
            result["gap_sec"] = max(0, round(wall - result["received_sec"]))
        with session._lock:
            session.audio_check = dict(result, size=st.st_size, mtime=st.st_mtime,
                                       at=datetime.datetime.now().isoformat())
            session._save_metadata()
        newly = bool(result.get("silent")) and not old.get("silent")
        if newly:
            cause = describe_mic_cause(getattr(session, "mic_info", {}), getattr(session, "mic_events", []))
            self._chat(session, "system", "error", f"{SILENT_AUDIO_CHAT} {cause}".strip())
        self.broadcaster.broadcast("audio_check", {
            "session_id": session.session_id, "audio_check": session.audio_check})
        return newly

    def server_close(self) -> None:
        self._close_owned_captions()
        self._close_owned_authoring_runner()
