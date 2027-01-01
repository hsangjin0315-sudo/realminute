"""녹음 중 선전사 일꾼 (2026-10-14).

회의록을 녹음이 끝난 뒤 몇 분 안에 내려고, 진행 중인 녹음에서 다 찬 14분 청크를 미리
받아 적어 둔다. 마치면 마지막 청크만 남는다. 저장소·열쇠의 설계 근거는
`transcribe.py`의 「녹음 중 선전사 저장소」 주석에 있다.

규칙
- 한 번에 하나: 서버 전체에서 한 청크씩(프로세스 안 스레드 잠금 + 파일 잠금).
- 실제 작업이 우선: 어느 세션이든 진행 중인 작업이 있으면 쉰다.
- 호출 수는 그대로: 최종 실행이 어차피 받아 적을 청크를 먼저 받을 뿐이다. 어휘·언어를
  바꾸면 그 청크는 최종 실행에서 다시 받아 적으므로 그 경우만 호출이 는다.
- 스위치: 환경변수 MINUTES_PRETRANSCRIBE (기본 켬, 0/false/off/no면 끔).
- 실패는 삼킨다. 선전사가 실패해도 최종 실행은 평소대로 전부 받아 적는다.
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from . import glossary_layers
from .access import unassigned_state
from .job import SessionLock

log = logging.getLogger(__name__)

PRETRANSCRIBE_ENV = "MINUTES_PRETRANSCRIBE"
POLL_INTERVAL_SEC = 30.0
# 청크 끝에서 이만큼 더 녹음이 쌓인 뒤에 받는다(최종 실행과 같은 바이트가 되도록 여유).
SAFETY_MARGIN_SEC = 15.0
# 녹음 시작 이 길이가 통째 무음이면 early_silence를 기록한다.
EARLY_SILENCE_HEAD_SEC = 120.0
EARLY_SILENCE_CHECK_AT_SEC = EARLY_SILENCE_HEAD_SEC + 15.0

_process_lock = threading.Lock()


def pretranscribe_enabled() -> bool:
    return (os.environ.get(PRETRANSCRIBE_ENV) or "1").strip().lower() not in ("0", "false", "off", "no", "")


class PretranscribeWorker:
    def __init__(self, session_manager: Any, job_store: Any, recordings_dir: Path,
                 transcriber: Callable[[], Any], engine_for: Callable[[str], str],
                 client_factory: Optional[Callable[[], Any]] = None,
                 poll_sec: float = POLL_INTERVAL_SEC,
                 may_send: Callable[[Any], bool] = lambda session: True):
        self.may_send = may_send
        self.session_manager = session_manager
        self.job_store = job_store
        self.recordings_dir = Path(recordings_dir)
        self._transcriber = transcriber
        self._engine_for = engine_for
        self._client_factory = client_factory
        self.poll_sec = poll_sec
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._next_index: Dict[str, int] = {}
        self._silence_checked: set = set()

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="pretranscribe", daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_sec):
            try:
                self.run_once()
            except Exception:
                log.warning("pretranscribe step failed", exc_info=True)

    def run_once(self) -> str:
        """한 걸음. 한 일을 짧은 말로 돌려준다(시험·로그용): idle/busy/silence/chunk/skip."""
        if not pretranscribe_enabled():
            return "off"
        if self.job_store.has_active():
            return "busy"
        if not _process_lock.acquire(blocking=False):
            return "busy"
        lock = SessionLock(self.recordings_dir / "_pretranscribe.lock")
        try:
            if not lock.acquire():
                return "busy"
            try:
                return self._step()
            finally:
                lock.release()
        finally:
            _process_lock.release()

    def _step(self) -> str:
        tr = self._transcriber()
        if not hasattr(tr, "pretranscribe_chunk"):
            return "off"  # 호스트가 감싼 전사 모듈이 선전사를 아직 모른다.
        if not getattr(tr, "PRETRANSCRIBE_COMPATIBLE", False):
            return "off"  # 호스트 전사 모듈이 선전사 계약을 선언하지 않았다.
        did = "idle"
        for sid in list(self.session_manager.sessions):
            if self._stop.is_set() or self.job_store.has_active():
                break
            try:
                session = self.session_manager.get_session_for_write(sid)
            except Exception:  # 손상 세션은 건드리지 않는다
                continue
            if session is None:
                continue
            if session.status != "recording" or getattr(session, "metadata_damaged", False) \
                    or getattr(session, "audio_damaged", None) or not session.audio_path.is_file() \
                    or unassigned_state(getattr(session, "handed_to", None)):
                continue
            if getattr(session, "audio_segments", None):
                # 재시작으로 머리말이 여럿인 파일은 이어 붙이기 전에는 읽을 수 없다. 마친 뒤 전사가 처리한다.
                continue
            if not self.may_send(session) or getattr(session, "upload_late", lambda: False)():
                continue
            elapsed = session.recording_elapsed_sec()
            if session.session_id not in self._silence_checked and elapsed >= EARLY_SILENCE_CHECK_AT_SEC:
                self._silence_checked.add(session.session_id)
                peak = tr.detect_max_volume_db(session.audio_path, head_sec=EARLY_SILENCE_HEAD_SEC)
                if peak is not None and peak <= tr.SILENT_AUDIO_MAX_DB:
                    with session._lock:
                        session.early_silence = True
                        session._save_metadata()
                    log.warning("early silence in %s", session.session_id)
                    did = "silence"
            # 앞 2분이 무음인 녹음은 받아 적지 않는다(무음 녹음이 지어낸 회의록이 된 사고).
            if getattr(session, "early_silence", False):
                continue
            engine = self._engine_for(getattr(session, "speech_language", "ko"))
            # 전사 엔진은 15분 이하를 단일 호출로 보내므로 그 안에서는 청크를 미리 받지 않는다.
            if engine == "transcribe" and elapsed < tr.CHUNK_THRESHOLD_SEC + SAFETY_MARGIN_SEC:
                continue
            index = self._next_index.get(session.session_id, 0)
            if elapsed < (index + 1) * tr.CHUNK_SECONDS + SAFETY_MARGIN_SEC:
                continue
            vocab = None
            languages = None
            if engine == "transcribe":
                vocab = tr.extract_custom_vocabulary(
                    project_hint=session.project, limit=1000,
                    layers=glossary_layers.scope_for(session.session_dir).read)
            else:
                languages = getattr(session, "speech_language", "ko").split("-")
            if self._client_factory:
                client = self._client_factory()
            else:
                from .fake_models import transcribe_client_if_fake
                client = transcribe_client_if_fake(tr.GeminiTranscribeClient)
            result = tr.pretranscribe_chunk(
                client, session.audio_path, index,
                session.session_dir / tr.PRETRANSCRIBE_DIRNAME,
                custom_vocabulary=vocab, model=tr.DEFAULT_MODEL, mode="diarized",
                engine=engine, languages=languages,
            )
            if result != "short":
                self._next_index[session.session_id] = index + 1
            return result
        return did
