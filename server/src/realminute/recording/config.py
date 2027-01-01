"""Host settings and hooks, recording limits and the transcription engine choice."""
from __future__ import annotations

import importlib
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional

from .. import context as minutes_context
from ..speech_languages import normalize_meeting_language
from ..transcribe import format_seconds_to_time

REPO_ROOT = Path(os.environ.get("MINUTES_REPO_ROOT") or os.getcwd()).resolve()
TRANSCRIBE_SCRIPT = (os.environ.get("MINUTES_TRANSCRIBE_SCRIPT") or "").strip()
TRANSCRIBE_MODULE = (os.environ.get("MINUTES_TRANSCRIBE_MODULE") or "realminute.transcribe").strip()


def repo_root() -> Path:
    return Path(os.environ.get("MINUTES_REPO_ROOT") or os.getcwd()).resolve()


def manual_trash_purge_enabled() -> bool:
    return os.environ.get("MINUTES_MANUAL_TRASH_PURGE") == "1"


def transcribe_script() -> str:
    return (os.environ.get("MINUTES_TRANSCRIBE_SCRIPT") or "").strip()


def transcribe_module() -> str:
    return (os.environ.get("MINUTES_TRANSCRIBE_MODULE") or "realminute.transcribe").strip()


def refresh_host_settings() -> None:
    global REPO_ROOT, TRANSCRIBE_SCRIPT, TRANSCRIBE_MODULE
    REPO_ROOT = repo_root()
    TRANSCRIBE_SCRIPT = transcribe_script()
    TRANSCRIBE_MODULE = transcribe_module()


def _transcriber() -> Any:
    """전사 함수가 든 모듈. 호출 때마다 이름으로 찾는다(호스트가 감싼 모듈을 시험에서 바꿔 끼울 수 있게)."""
    return importlib.import_module(transcribe_module())


def transcribe_command() -> List[str]:
    """전사 하위 프로세스의 앞부분 인자(`… transcribe --audio …` 앞)."""
    script = transcribe_script()
    if script:
        return [sys.executable, str(Path(script).resolve())]
    return [sys.executable, "-m", "realminute.transcribe"]

# 작성 기록 내보내기(작성·검토 세션 기록을 판본 폴더에 남긴다). 호스트가 `set_trace_exporter`로 꽂는다.
export_opencode_session = None  # type: ignore[assignment]


_canonical_layer_root_hook: Optional[Callable[..., Path]] = None
_recordings_root_hook: Optional[Callable[[], Path]] = None


def set_host_paths(*, canonical_layer_root: Optional[Callable[..., Path]] = None,
                   recordings_root: Optional[Callable[[], Path]] = None) -> None:
    """정본 층(`raw`·`wiki`) 루트와 녹음 저장 루트를 호스트 구현으로 바꾼다."""
    global _canonical_layer_root_hook, _recordings_root_hook
    if canonical_layer_root is not None:
        _canonical_layer_root_hook = canonical_layer_root
    if recordings_root is not None:
        _recordings_root_hook = recordings_root


def set_trace_exporter(exporter: Optional[Callable[..., Dict[str, Any]]]) -> None:
    global export_opencode_session
    export_opencode_session = exporter


def add_server_start_hook(hook: Callable[[], None]) -> None:
    """Accept a host's registration. Nothing in this package calls the hook."""


def canonical_layer_root(layer: str, workspace_root: Optional[Path] = None, required: bool = False) -> Path:
    """정본 층 루트. 호스트가 없으면 RealMinute 데이터 폴더 아래 `library/<층>`."""
    root = repo_root() if workspace_root is None else Path(workspace_root)
    if _canonical_layer_root_hook is not None:
        return _canonical_layer_root_hook(layer, workspace_root=root, required=required)
    return minutes_context.default_data_home() / "library" / layer


log = logging.getLogger("realminute.recording")  # one logger for the whole package, as before the split

# Light playback rendition (YouTube-style): mono AAC-LC 64 kbps, faststart.
PLAYBACK_FORMAT = "m4a-aac-mono-64k-faststart-v1"
PLAYBACK_SMALL_AAC_BYTES = 20 * 1024 * 1024
PLAYBACK_SMALL_MP3_BYTES = 5 * 1024 * 1024
# One playback encode at a time, process-wide.
_PLAYBACK_BUILD_LOCK = threading.Lock()

# 전사 subprocess 기본 제한(초). 길이 판독 실패 시 이 값으로 둔다.
TRANSCRIBE_TIMEOUT_FLOOR_SEC = 600

# 장시간 녹음 보호(2026-09-18): 종료를 깜빡하면 파일이 길어져 뒷부분에
# 잡음이 쌓이고 전사 비용·품질이 나빠진다. 경고 후 자동 종료한다.
# 통상 회의 1~2시간 기준: 2시간에 경고, 4시간에 자동 종료.
RECORDING_WARN_SEC = 2 * 3600
RECORDING_AUTO_STOP_SEC = 4 * 3600
# 끊긴 녹음(2026-10-13): 녹음 화면은 1초마다 조각을 보내므로, 이만큼 아무 조각도
# 오지 않으면 녹음 기기와 연결이 끊긴 것으로 보고 화면에 알린다. 이때부터는
# 녹음한 사람이 아니어도 녹음을 끝낼 수 있다(늦게 오는 조각은 이어 받는다).
RECORDING_STALL_SEC = 120
# 클라우드 녹음: 가져오기가 이 시간 안에 클라우드 상태를 알려 왔을 때만 그 값을 믿는다(주기 15초의 4배).
RELAY_FRESH_SEC = 60
# 일시정지(2026-10-18): 녹음 기기가 일시정지를 알려 오면 조각이 오지 않아도 끊김으로 보지 않는다.
# 다만 정지한 채 버려진 녹음을 다른 사람이 끝낼 수 있도록, 이만큼 넘게 멈춰 있으면 다시 끊김으로 본다.
RECORDING_PAUSE_MAX_SEC = 4 * 3600
RECORDING_FINISH_REQUEST_STALL_SEC = 3600

# 끝부분 잘라내기 제안 조건: 파일 꼬리 무음이 이 이상 이어지면
# "여기서부터 잘라내겠느냐"고 제안한다 (잡음이 계속되면 제안 없음).
TRIM_TAIL_SILENCE_SUGGEST_SEC = 60.0
TRIM_SILENCE_NOISE_DB = -35.0
TRIM_SILENCE_MIN_DUR_SEC = 2.0

# 조각 번호 상한(2026-10-11): 거대 seq가 missing 범위 전체 스캔(range(top+1))을
# 세션 락 안에서 돌려 같은 세션의 다른 청크까지 멈추게 했다. 자동 종료 상한
# 4시간·1초 1조각 ≈ 14400번이 정상 최대치이며 마침 경로의 chunk_total도
# 100000을 넘지 못하므로, 그 밖의 번호는 저장 없이 즉시 거절한다.
CHUNK_SEQ_HARD_MAX = 100000
# 현재 수신 최댓값 기준 허용 점프. 순서 역전·재전송은 이 안에 들어간다.
CHUNK_SEQ_MAX_GAP = 10000
# Bound ingestion snapshots to a fixed, small index. Larger sessions retain
# each part as receipt evidence and write only the constant-size assembly
# journal; lifecycle saves and recovery still flush the full metadata (#88).
RECEIPT_FULL_SAVE_LIMIT = 200


class _SessionLock:
    """Reentrant session lock with a Lock-style held-state probe (#299).

    `_save_metadata` takes the session lock for its snapshot while some
    lifecycle callers already hold it, so the lock must be reentrant
    (`threading.RLock` is a factory, not a type, so this wraps one instead);
    health checks still probe it with `locked()` as before.
    """

    def __init__(self) -> None:
        self._rlock = threading.RLock()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return self._rlock.acquire(blocking, timeout)

    def release(self) -> None:
        self._rlock.release()

    def locked(self) -> bool:
        if self._rlock._is_owned():
            return True
        if self._rlock.acquire(blocking=False):
            self._rlock.release()
            return False
        return True

    def __enter__(self) -> "_SessionLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> bool:
        self.release()
        return False



# 조립 기록보다 오디오가 짧아 되살릴 수 없을 때의 안내문 (#96). 조각 업로드
# 거절·마침 경고·전사 경고가 같은 문장을 쓴다.
AUDIO_DAMAGED_ERROR = "녹음 파일 일부가 손상되었습니다. 기존 음성까지만 저장됩니다."


def recording_limits() -> Dict[str, Any]:
    """녹음 길이 제한(초)을 화면·API에 알린다."""
    return {
        "warn_sec": RECORDING_WARN_SEC,
        "warn_formatted": format_seconds_to_time(RECORDING_WARN_SEC),
        "auto_stop_sec": RECORDING_AUTO_STOP_SEC,
        "auto_stop_formatted": format_seconds_to_time(RECORDING_AUTO_STOP_SEC),
    }


def transcribe_engine_args(language: str) -> List[str]:
    """Use the existing Korean path; transcribe other selections verbatim via LLM."""
    language = normalize_meeting_language(language)
    if language != "ko":
        return ["--engine", "llm", "--languages", language.replace("-", ",")]
    return []


def transcribe_engine_for(language: str) -> str:
    return "transcribe" if normalize_meeting_language(language) == "ko" else "llm"


def resolve_default_recordings_dir() -> Path:
    """운영 기본 저장 경로: 호스트 녹음 루트(`set_host_paths`), 없으면 `MINUTES_RECORDINGS_DIR`,
    그것도 없으면 RealMinute 데이터 폴더의 `recordings`.

    녹음 음성·세션 상태·작업 큐는 사람이 직접 열 일이 없는 엔진 운영 데이터라
    사용자 작업 폴더 `work/`에 두지 않는다.
    해석에 실패하면 예외로 끝낸다. 워크트리 경로로 조용히 대체하지
    않는다(대체 저장은 세션 유실·이중 관리로 이어진다).
    """
    if _recordings_root_hook is not None:
        return _recordings_root_hook()
    raw = (os.environ.get("MINUTES_RECORDINGS_DIR") or "").strip()
    root = Path(raw) if raw else minutes_context.default_data_home() / "recordings"
    root.mkdir(parents=True, exist_ok=True)
    return root
