"""Running and classifying the transcription subprocess: failures, logs, timeouts, cancellation."""
from __future__ import annotations

import datetime
import os
import re
import signal
import subprocess
from realminute import media_process
import time
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple
from .config import TRANSCRIBE_TIMEOUT_FLOOR_SEC, _transcriber
from ..fileio import write_session_text

# 다시 작성으로 풀릴 수 있는 전사 실패 종류. 나머지는 같은 입력으로 다시 돌려도 같은 결과라 운영자 몫이다.
TRANSCRIBE_RETRYABLE_KINDS = frozenset({"transient", "quota"})


def classify_transcribe_failure(output: str, chunk_seconds: float = 480.0) -> Tuple[str, str]:
    """전사 하위 프로세스 출력에서 (실패 종류, 사람이 읽을 한 문장)을 뽑는다.

    종류: loop(같은 말 반복으로 끝나지 않음) · quota(사용 한도) · broken(응답이 끊김) ·
    transient(서비스 일시 오류·연결 실패) · rejected(서비스가 요청을 거부) · split(음성 분할 실패) · unknown.
    잡 기록·대화창·복구 안내가 이 문장을 그대로 보여 준다. 종료코드만 남기면
    화면이 원인을 몰라 "다시 작성하세요"로 잘못 안내했다(2026-10-02 시험 회의).
    """
    # 「[청크 전사] … 재시도」 줄은 기다렸다 다시 보낸 기록이지 멈춘 원인이 아니다. 이 줄의 429를
    # 원인으로 읽어, 400으로 멈춘 작업을 「사용 한도」로 안내했다(2026-10-13). 멈춘 오류로
    # 원인을 못 정할 때만 재시도 기록을 단서로 쓴다.
    lines = str(output or "").splitlines()
    kind, said = _classify_stop(
        "\n".join(line for line in lines if not line.lstrip().startswith("[청크 전사]")), chunk_seconds)
    terminal = any(re.match(r"^[\w.]+(?:Error|Exception|TimeoutExpired):", line)
                   or line.startswith("Traceback") for line in lines)
    if kind == "unknown" and not terminal:
        kind, said = _classify_stop(str(output or ""), chunk_seconds)
    return kind, said


def _classify_stop(text: str, chunk_seconds: float) -> Tuple[str, str]:
    if "녹음 파일에 소리가 없습니다" in text:
        return "silent", "녹음 파일에 소리가 전혀 없습니다(녹음한 PC의 마이크가 소리를 받지 못했습니다)"
    m = re.search(r"청크 (\d+) 전사 미완료 종료", text)
    if m:
        idx = int(m.group(1))
        a, b = int(idx * chunk_seconds // 60), int((idx + 1) * chunk_seconds // 60)
        return "loop", (f"녹음 {a}분~{b}분 구간에서 음성 인식이 같은 말을 되풀이하며 끝나지 않았습니다"
                        "(같은 구간을 세 번 시도함)")
    if "단일 호출 전사 미완료 종료" in text:
        return "loop", "음성 인식이 같은 말을 되풀이하며 끝나지 않았습니다(세 번 시도함)"
    if re.search(r"(?m)^(?:RuntimeError:\s*)?HTTP 429\b|^\[청크 전사\] 429\b", text):
        return "quota", "음성 인식 서비스의 사용 한도를 넘었습니다"
    # 응답이 깨진 것은 재시도 없이 바로 멈춘 경우다. "세 번 시도함"으로 안내하면 사실과 다르다(2026-10-07).
    if "전사 응답 JSON이 잘려" in text:
        return "broken", "음성 인식 응답이 중간에 끊겨 전사록으로 읽지 못했습니다"
    m = re.search(r"(?m)^(?:RuntimeError:\s*)?API 호출 실패 \((\d{3})", text)
    if m:
        code = int(m.group(1))
        if code == 429:
            return "quota", "음성 인식 서비스의 사용 한도를 넘었습니다"
        if code >= 500:
            return "transient", f"음성 인식 서비스가 일시 오류를 냈습니다(HTTP {code})"
        return "rejected", f"음성 인식 서비스가 요청을 거부했습니다(HTTP {code})"
    if re.search(r"(?m)^(?:RuntimeError:\s*)?(?:네트워크 오류|(?:[\w.]+\.)?(?:URLError|TimeoutError|TimeoutExpired|Connection\w*Error|RemoteDisconnected):)|^\[청크 전사\] 네트워크 오류", text):
        return "transient", "음성 인식 서비스에 연결하지 못했습니다"
    if "오디오 분할 실패" in text or "한 청크도 만들지 못했습니다" in text:
        return "split", "녹음 파일을 전사용으로 나누지 못했습니다"
    return "unknown", "자동 전사 프로그램이 오류로 멈췄습니다"


def describe_transcribe_failure(output: str, chunk_seconds: float = 480.0) -> str:
    """전사 실패 원인 한 문장(`classify_transcribe_failure`의 두 번째 값)."""
    return classify_transcribe_failure(output, chunk_seconds)[1]


def transcribe_failure_next_step(kind: str) -> str:
    """실패 종류별 다음 행동 한 문장. 대화창과 호스트 화면의 복구 안내가 같은 문장을 쓴다."""
    if kind == "transient":
        return "잠시 뒤 「다시 작성」을 누르면 처음부터 다시 전사합니다. 계속 실패하면 운영자에게 알려 주세요."
    if kind == "quota":
        return "사용 한도가 풀린 뒤(보통 몇 분~하루) 「다시 작성」을 누르면 다시 전사합니다."
    if kind == "silent":
        return ("다시 작성해도 같은 결과라 전사를 보내지 않았습니다. 메모가 있으면 「메모만으로 작성」으로 "
                "회의록을 만들 수 있습니다. 녹음한 PC의 마이크 음소거, 입력 장치, 윈도우 마이크 권한을 확인하세요.")
    if kind == "rejected":
        return "서비스가 이 요청을 받지 않는 동안은 다시 작성해도 같은 오류가 나므로 운영자 확인이 필요합니다."
    return "같은 녹음으로 다시 작성해도 같은 결과일 가능성이 커 운영자가 전사 기록을 확인해야 합니다."


_SECRET_QUERY = re.compile(r"((?:key|api_key|access_token|token)=)[^&\s'\"]+", re.IGNORECASE)


def transcribe_log_path(session_dir: Path, job_id: str) -> Path:
    return Path(session_dir) / "logs" / f"transcribe_{job_id}.log"


def write_transcribe_log(session_dir: Path, job_id: str, cmd: List[str], returncode: Any,
                         stdout: str, stderr: str) -> Optional[Path]:
    """전사 하위 프로세스의 출력 전체를 회의 폴더 `logs/`에 남긴다.

    작업 기록은 출력 끝 2,000자만 남겨, 앞쪽에 찍힌 원인(어느 청크에서 어떤 응답이 왔는지)이
    잘렸다(2026-10-07). 주소에 붙은 인증키 모양 문자열은 가린다. 쓰기 실패는 작업을 막지 않는다.
    """
    target = transcribe_log_path(session_dir, job_id)
    body = "\n".join([
        f"# {datetime.datetime.now().isoformat()} returncode={returncode}",
        "# cmd: " + " ".join(str(x) for x in cmd),
        "## stdout", stdout or "",
        "## stderr", stderr or "",
    ])
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_session_text(target, _SECRET_QUERY.sub(r"\1<redacted>", body), encoding="utf-8")
    except OSError:
        return None
    return target


def transcribe_timeout_for(audio_path, fallback_duration_sec: Optional[float] = None) -> int:
    """전사 subprocess 제한시간을 오디오 길이에 연동한다.

    고정 600초로는 10분 초과 오디오가 강제 종료된다.
    480초 분할·순차 호출 구조라 전체 소요가 길이에 비례하므로
    길이×4+600초로 두되 기존 600초를 하한으로 유지한다.

    포털 녹음 webm은 헤더에 길이가 없으면 판독이 None이 된다. 길이는 헤더 →
    세션 기록 → 디코딩 스캔 순으로 확정한다. 세션 기록을 먼저 보는 것은 공짜이기
    때문이고, 디코딩 스캔은 둘 다 없을 때만 쓴다.
    """
    duration: Optional[float] = None
    try:
        get_audio_duration_sec = _transcriber().get_audio_duration_sec
        duration = get_audio_duration_sec(audio_path)
    except Exception:
        duration = None
    if not duration or duration <= 0:
        try:
            duration = float(fallback_duration_sec or 0)
        except (TypeError, ValueError):
            duration = 0.0
    if not duration or duration <= 0:
        try:
            measure_audio_duration_sec = _transcriber().measure_audio_duration_sec
            duration = measure_audio_duration_sec(audio_path)
        except Exception:
            duration = None
    if not duration or duration <= 0:
        return TRANSCRIBE_TIMEOUT_FLOOR_SEC
    return int(max(TRANSCRIBE_TIMEOUT_FLOOR_SEC, duration * 4 + 600))


# 전사 진행 정체 감시(#306): 진행 사이드카가 이 시간(초) 동안 변하지 않으면
# 전사 subprocess를 끊고 실패로 닫는다. 0이면 끈다. 전체 제한시간은 따로 유지한다.
TRANSCRIBE_STALL_ENV = "MINUTES_TRANSCRIBE_STALL_SEC"
TRANSCRIBE_STALL_DEFAULT_SEC = 20 * 60


def transcribe_stall_seconds() -> int:
    raw = os.environ.get(TRANSCRIBE_STALL_ENV, "").strip()
    if not raw:
        return TRANSCRIBE_STALL_DEFAULT_SEC
    try:
        return max(0, int(float(raw)))
    except ValueError:
        return TRANSCRIBE_STALL_DEFAULT_SEC


class TranscribeCancelled(Exception):
    """사용자 취소로 전사 subprocess를 끊었다."""

    safe_to_show = True


class TranscribeStalled(RuntimeError):
    """전사 진행이 멈춰 subprocess를 끊었다."""

    safe_to_show = True


def _killpg(proc: "subprocess.Popen", sig: int) -> None:
    if not isinstance(proc.pid, int) or proc.pid <= 1:
        return  # 잘못된 pid로 자기 그룹·전체에 신호를 보내지 않는다
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    except AttributeError:  # killpg 없는 플랫폼
        try:
            proc.kill() if sig == getattr(signal, "SIGKILL", sig) else proc.terminate()
        except OSError:
            pass


def _terminate_process_tree(proc: "subprocess.Popen", grace: float = 5.0) -> Tuple[str, str]:
    """TERM → 유예 → KILL. 자체 프로세스 그룹이라 자식 프로세스도 함께 끝난다."""
    _killpg(proc, signal.SIGTERM)
    out = err = ""
    try:
        out, err = proc.communicate(timeout=grace)
    except subprocess.TimeoutExpired:
        _killpg(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
        try:
            out, err = proc.communicate(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
    # 우두머리가 TERM에 먼저 죽어도 남은 자식은 그룹째 정리한다.
    _killpg(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
    return out or "", err or ""


def _progress_signature(path: Optional[Path]) -> Optional[Tuple[int, int]]:
    if path is None:
        return None
    try:
        st = Path(path).stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _run_cancellable(
    cmd: List[str],
    *,
    timeout: float,
    env: Optional[Dict[str, str]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    progress_path: Optional[Path] = None,
    stall_sec: float = 0,
    poll: float = 1.0,
    grace: float = 5.0,
) -> "subprocess.CompletedProcess[str]":
    """`subprocess.run`처럼 실행하되 취소·정체 때 프로세스 그룹을 끊는다 (#306).

    - 취소: `should_cancel()`이 참이면 끊고 `TranscribeCancelled`.
    - 정체: 진행 사이드카가 한 번 생긴 뒤 `stall_sec` 동안 변하지 않으면 `TranscribeStalled`.
      사이드카가 없는 실행(짧은 오디오·dry-run)은 전체 제한시간만 적용한다.
    - 전체 제한시간 초과: `subprocess.TimeoutExpired`(기존 동작).
    """
    if not hasattr(subprocess, "Popen"):
        # 일부 호스트 시험은 이 모듈의 `subprocess`를 `run`만 있는 대역으로 바꾼다.
        # 그 대역을 그대로 쓰게 해 실제 전사가 돌지 않게 한다.
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=timeout, env=env)
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        start_new_session=True,
    )
    start = time.monotonic()
    last_sig: Optional[Tuple[int, int]] = None
    last_change = start
    while True:
        try:
            out, err = proc.communicate(timeout=poll)
        except subprocess.TimeoutExpired:
            pass
        except BaseException:
            _killpg(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
            raise
        else:
            return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
        now = time.monotonic()
        if should_cancel is not None and should_cancel():
            _terminate_process_tree(proc, grace)
            raise TranscribeCancelled("사용자 취소 — 전사 프로세스를 중단했습니다.")
        if now - start >= timeout:
            out, err = _terminate_process_tree(proc, grace)
            raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)
        if stall_sec and stall_sec > 0:
            sig = _progress_signature(progress_path)
            if sig is not None:
                if sig != last_sig:
                    last_sig = sig
                    last_change = now
                elif now - last_change >= stall_sec:
                    _terminate_process_tree(proc, grace)
                    minutes = max(1, int(stall_sec // 60))
                    raise TranscribeStalled(
                        f"전사 진행이 {minutes}분 넘게 멈춰 중단했습니다. 다시 시도하세요. "
                        f"Transcription made no progress for {minutes} minutes and was stopped. Please retry."
                    )


def get_audio_creation_time(audio_path) -> Optional[str]:
    """ffprobe으로 음성 파일 내부 생성 시각을 읽는다. 실패하면 None.

    `format_tags=creation_time` 또는 첫 스트림 `creation_time` 중 먼저
    나오는 값을 ISO 문자열 그대로 돌려준다. 업로드 세션의 녹음 시각
    근거용이며, 판독 실패는 업로드 실패가 아니다. 호출 방식은
    전사 모듈의 `get_audio_duration_sec`과 같다(subprocess 리스트
    인자, timeout 60초).
    """
    try:
        proc = media_process.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format_tags=creation_time:stream_tags=creation_time",
             "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        for line in (proc.stdout or "").splitlines():
            value = line.strip()
            if value:
                return parse_file_modified_at(value) or value
    except Exception:
        return None
    return None


def normalize_time_zone(value: Any) -> Optional[str]:
    """IANA 시간대 이름 검증(2026-09-21). 유효하면 그 이름, 아니면 None.

    화면이 현재 위치에서 자동 감지한 값(예: Asia/Ulaanbaatar)이 온다. 회의일과
    녹음 시작 시각은 이 시간대 기준으로 적힌다.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 64 or not re.match(r"^[A-Za-z0-9_+\-/]+$", text):
        return None
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(text)
    except Exception:
        return None
    return text


def parse_file_modified_at(value: Any, time_zone: Optional[str] = None) -> Optional[str]:
    """업로드 쿼리 `file_modified_at`·시작 `recording_started_at` 검증.
    ISO면 정규화 문자열, 아니면 None.

    브라우저 `File.lastModified` 기반(`new Date(...).toISOString()`)이라
    `Z` 접미사를 허용한다. 파싱 실패분은 버린다(무시가 규격).
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    # 브라우저·ffprobe 시각은 UTC(Z)로 온다. 에이전트가 9시간 어긋난 시각을
    # 회의 시각으로 읽지 않도록 회의 시간대(없으면 서버 현지, 오프셋 포함)로
    # 바꿔 저장한다.
    if parsed.tzinfo is not None:
        tz_name = normalize_time_zone(time_zone)
        if tz_name:
            from zoneinfo import ZoneInfo
            parsed = parsed.astimezone(ZoneInfo(tz_name))
        else:
            parsed = parsed.astimezone()
    return parsed.isoformat(timespec="seconds")
