"""Map internal job failure strings to a short user-facing cause and next action."""
from __future__ import annotations

import errno
import logging
import os
import re
import subprocess
import traceback
from typing import Optional

log = logging.getLogger(__name__)

DETAIL_MAX = 300

# (code, needles, cause, hint) -- first match wins, so order is significant.
_RULES = (
    ("cancelled", ("사용자 취소",),
     "회의록 작업을 취소했습니다.", "필요하면 다시 작성을 누르세요."),
    ("restart", ("서버 재시작",),
     "서버가 다시 켜지며 작업이 끊겼습니다.", "다시 작성을 누르세요."),
    ("timeout", ("시간 초과", "제한 시간", "timed out", "timeout"),
     "작성이 시간 안에 끝나지 않았습니다.", "다시 작성을 누르세요."),
    ("silent", ("소리가 없", "무음", "no speech", "발화 없음", "전사 내용이 비어", "전사록이 비어"),
     "녹음에 말소리가 없었습니다.", "녹음을 확인한 뒤 다시 올려 주세요."),
    ("audio_decode", ("디코드", "decode", "ffmpeg", "ffprobe", "길이 판독", "손상", "corrupt"),
     "녹음 파일을 읽지 못했습니다.", "파일을 다시 올려 주세요."),
    ("executor_missing", ("실행기 없음", "실행파일 없음", "실행기 사용 불가", "상주 실행기",
                          "이벤트 구독 실패", "세션 생성 실패"),
     "작성 도구를 찾지 못했습니다.", "운영자에게 알려 주세요."),
    ("output_truncated", ("출력 길이 초과", "출력 잘림", "step_finish", "최종 텍스트 메시지 없음"),
     "회의록이 끝까지 만들어지지 않았습니다.", "다시 작성을 누르세요."),
    ("quota", ("http 429", "status 429", "429 too many", "rate limit", "usage limit", "할당량", "사용 한도"),
     "사용 한도에 걸렸습니다.", "잠시 뒤 다시 작성을 누르세요."),
)
_SILENT = _RULES[3]
_TRANSCRIBE = ("transcribe", "음성을 글로 옮기지 못했습니다.",
               "다시 작성을 눌러도 같으면 운영자에게 알려 주세요.")
_UNKNOWN = ("unknown", "작업이 끝나지 못했습니다.", "다시 시도하고, 계속되면 운영자에게 자세히 알려 주세요.")

_SPEECH = re.compile(
    r"\[\d{2}:\d{2}:\d{2}[.,]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[.,]\d{3}\][^\r\n]*"
)
_QUOTED_PATH = re.compile(
    r"""(['"])(?:[A-Za-z]:[\\/]|\\\\|//|\.{1,2}[\\/]|/(?:Users|home|private|var|tmp|opt|mnt)/)[^'"\r\n]+\1"""
)
_UNC_PATH = re.compile(
    r"(?:\\\\[^\r\n'\":;,()<>|]+\\|//[^\r\n'\":;,()<>|]+/)"
    r"(?:[^\r\n'\":;,()<>|]+[\\/])*[^\s\r\n'\":;,()<>|]+"
)
_WIN_PATH = re.compile(
    r"[A-Za-z]:[\\/](?:[^\r\n'\":;,()<>|]+[\\/])*[^\s\r\n'\":;,()<>|]+"
)
_POSIX_USER_PATH = re.compile(
    r"/(?:Users|home|private|var|tmp|opt|mnt)/(?:[^\r\n'\":;,()<>|]+/)*[^\s\r\n'\":;,()<>|]+"
)
_WIN_REL_PATH = re.compile(
    r"(?:\.{1,2}\\[^\s\r\n'\":;,()<>|]+|\b[A-Za-z0-9_.-]+(?:\\[A-Za-z0-9_.-]+)+)"
)
_PATH = re.compile(r"(?:[A-Za-z]:\\|/)[^\s'\"),;]*[\\/][^\s'\"),;]*")
_SECRET = re.compile(
    r"(?i)(?:sk-|key-|ghp_|xox[a-z]-|bearer\s+)[A-Za-z0-9._\-]{8,}"
    r"|(?:api[_-]?key|token|secret|password|x-app-start)\s*[=:]\s*\S+"
    r"|\b[A-Za-z0-9+/_\-]{32,}={0,2}")
_EXTERNAL_CAUSE_SENTENCES = (
    (r"\b(?:http|status) 429\b|\b429 too many", "사용 한도(quota)에 걸렸습니다 (HTTP 429)"),
    (r"usage limit|rate limit|quota|할당량|사용 한도", "사용 한도(quota)에 걸렸습니다"),
    (r"not logged in|(?:log ?|sign )in again|refresh token|token has expired|/login\b|unauthorized|invalid api key|authenticat|\b401\b|인증", "로그인 인증이 필요합니다"),
    (r"\b(?:http|status) 503\b|service unavailable", "서비스가 응답하지 않습니다 (HTTP 503)"),
    (r"timed out|timeout|시간 초과|제한 시간", "제한 시간을 넘겼습니다"),
)
_APP_WRITTEN_TRANSCRIBE_ERROR = re.compile(
    r"전사 실패: (?:"
    r"녹음 파일에 소리가 전혀 없습니다\(녹음한 PC의 마이크가 소리를 받지 못했습니다\)"
    r"(?:\. 메모·참석자·참고 파일이 하나도 없어 메모만으로도 쓸 내용이 없습니다)?"
    r"|녹음 \d+분~\d+분 구간에서 음성 인식이 같은 말을 되풀이하며 끝나지 않았습니다\(같은 구간을 세 번 시도함\)"
    r"|음성 인식이 같은 말을 되풀이하며 끝나지 않았습니다\(세 번 시도함\)"
    r"|음성 인식 서비스의 사용 한도를 넘었습니다"
    r"|음성 인식 응답이 중간에 끊겨 전사록으로 읽지 못했습니다"
    r"|음성 인식 서비스가 (?:일시 오류를 냈습니다|요청을 거부했습니다)\(HTTP \d{3}\)"
    r"|음성 인식 서비스에 연결하지 못했습니다"
    r"|녹음 파일을 전사용으로 나누지 못했습니다"
    r"|자동 전사 프로그램이 오류로 멈췄습니다)")
_OS_ERRORS = {
    errno.ENOENT: "필요한 파일을 찾지 못했습니다",
    errno.EACCES: "파일을 읽거나 쓸 권한이 없습니다",
    errno.EPERM: "파일을 읽거나 쓸 권한이 없습니다",
    errno.ENOSPC: "저장 공간이 부족합니다",
}
_SERVICE_REPLY = re.compile(r"(\(HTTP \d{3}) — 서비스 응답: .*\)", re.S)


def _is_app_written_rejected(raw: str) -> bool:
    """Only a clean app-written rejection may name the service refusal."""
    return bool(_APP_WRITTEN_TRANSCRIBE_ERROR.fullmatch(_SERVICE_REPLY.sub(r"\1)", raw)))


def safe_to_show(exc: BaseException) -> BaseException:
    exc.safe_to_show = True
    return exc


def _external_cause(text: str) -> Optional[str]:
    return next((shown for pattern, shown in _EXTERNAL_CAUSE_SENTENCES if re.search(pattern, text, re.I)), None)


def external_failure_sentence(raw: object, fallback: str = "외부 프로그램 오류") -> str:
    text = str(raw or "")
    shown = _external_cause(text) or fallback
    if text:
        log.warning("external failure: %s (%d characters withheld)", shown, len(text), stacklevel=2)
    return shown


def public_error(exc: BaseException) -> str:
    if getattr(exc, "safe_to_show", False):
        return str(exc)
    raised = traceback.extract_tb(exc.__traceback__)[-1:]
    log.warning("error text withheld: %s at %s", type(exc).__name__,
                f"{os.path.basename(raised[0].filename)}:{raised[0].lineno}" if raised else "-", stacklevel=2)
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"제한 시간({exc.timeout:g}초)을 넘겼습니다"
    if isinstance(exc, subprocess.CalledProcessError):
        return f"외부 프로그램 오류 (종료 코드 {exc.returncode})"
    if isinstance(exc, TimeoutError):
        return "제한 시간을 넘겼습니다"
    if isinstance(exc, OSError) and exc.errno:
        return f"{_OS_ERRORS.get(exc.errno, '파일이나 연결을 처리하지 못했습니다')} (오류 번호 {exc.errno})"
    return _external_cause(str(exc)) or "서버 내부 오류"


def sanitize_detail(text: object, limit: int = DETAIL_MAX) -> str:
    """Collapse whitespace, mask speech lines, secrets, and paths, then truncate."""
    s = " ".join(str(text or "").split())
    s = _SPEECH.sub("[speech redacted]", s)
    s = _SECRET.sub("[redacted]", s)
    s = _QUOTED_PATH.sub(r"\1[path]\1", s)
    s = _UNC_PATH.sub("[path]", s)
    s = _WIN_PATH.sub("[path]", s)
    s = _POSIX_USER_PATH.sub("[path]", s)
    s = _WIN_REL_PATH.sub("[path]", s)
    s = _PATH.sub("[path]", s)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def stored_error_for_reply(record: dict, failure_kind: Optional[str] = None) -> str:
    raw = str(record.get("error") or "")
    if not raw or record.get("safe_error"):
        return raw
    without_service_reply = _SERVICE_REPLY.sub(r"\1)", raw)
    if _APP_WRITTEN_TRANSCRIBE_ERROR.fullmatch(without_service_reply):
        return without_service_reply
    known = classify_failure(raw, failure_kind)
    cause = (known["code"] == "unknown" and _external_cause(raw)) or known["cause"].rstrip(".")
    return f"전사 실패: {cause}" if "전사 실패" in raw else cause


def classify_failure(error: Optional[object], failure_kind: Optional[str] = None) -> dict:
    """Return {code, cause, hint, detail} for an internal error string."""
    raw = str(error or "")
    low = raw.lower()
    code, cause, hint = _UNKNOWN
    for rcode, needles, rcause, rhint in _RULES:
        if any(n.lower() in low for n in needles):
            code, cause, hint = rcode, rcause, rhint
            break
    else:
        if "전사 실패" in raw:
            if failure_kind == "rejected" and _is_app_written_rejected(raw):
                code, cause, hint = ("transcribe", "음성 인식 서비스가 요청을 거부했습니다.",
                                     "회의 제목과 날짜를 운영자에게 알려 주세요.")
            else:
                code, cause, hint = (_SILENT[0], _SILENT[2], _SILENT[3]) if failure_kind == "silent" else _TRANSCRIBE
    return {"code": code, "cause": cause, "hint": hint, "detail": cause}


def failure_fields(error: Optional[object], failure_kind: Optional[str] = None, safe_detail: str = "") -> dict:
    """Additive JSON fields for meeting/job payloads."""
    c = classify_failure(error, failure_kind)
    fields: dict = {"fail_code": c["code"], "fail_cause": c["cause"],
                    "fail_hint": c["hint"], "fail_detail": (safe_detail or c["detail"])[:DETAIL_MAX]}
    if c["code"] == "transcribe" and failure_kind == "rejected" \
            and _is_app_written_rejected(str(error or "")):
        fields["fail_transcription_rejected"] = True
    return fields


_TAG = re.compile(r"</?[a-zA-Z][^>]*>")
_INTERNAL_MARKER = re.compile(
    r"(?i)</?[a-z][^>\s]*|stdout|stderr|returncode|종료\s*코드|step_finish|\bquota\b|"
    r"\bhttp\s*\d{3}\b|\bstatus=\d+|\btraceback\b|\b[a-z]+error\b|\bexception\b|"
    r"스킬 산출 파일|작업 식별자|자세히에서 기술|(?:^|\W)[/\\]\S|[/\\][^\s/\\]+[/\\]|[a-z]:\\|"
    r"\bminutes/v\d+|\b[a-z][a-z0-9_.-]*\.(?:py|log|md|json)\b|"
    r"\b(?:opencode|python|ffmpeg|ffprobe)\b|\b[a-z][a-z0-9_.-]*\.(?:timeout|rejected|failed)\b|"
    r"\b[a-z_]+\s+(?:running|completed|error)\b|\b[a-z]{2,}\s+[a-z]{2,}\b"
)
_TOOL_STEP = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s+(running|completed|error)\s*$", re.I)
_CLEAN_PREFIXES = ("회의록 작성에 실패했습니다: ", "검토 실패, 작성본 유지: ", "전사 실패: ")


def user_facing_error(text: object, failure_kind: Optional[str] = None) -> str:
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    if _APP_WRITTEN_TRANSCRIBE_ERROR.fullmatch(raw):
        return raw
    for prefix in _CLEAN_PREFIXES:
        if raw.startswith(prefix):
            rest = user_facing_error(raw[len(prefix):], failure_kind)
            return f"{prefix}{rest}" if rest else raw
    raw = re.sub(r"작성 도구 오류\([a-zA-Z0-9._-]+\): ", "", raw)
    cleaned = " ".join(_TAG.sub(" ", raw).split())
    if not _INTERNAL_MARKER.search(cleaned) and re.search(r"[가-힣]", cleaned):
        return cleaned
    known = classify_failure(raw, failure_kind)
    code, cause, hint = known["code"], known["cause"], known["hint"]
    if code == "unknown":
        if re.search(r"\b(?:http\s*)?503\b|응답하지|unavailable", raw, re.I):
            cause, hint = "서버가 응답하지 않습니다.", "잠시 뒤 다시 시도해 주세요."
        elif re.search(r"\b401\b|인증|로그인|not logged in|log ?in again|unauthorized|invalid api key", raw, re.I):
            cause, hint = "로그인 인증이 필요합니다.", "다시 로그인한 뒤 시도해 주세요."
        elif re.search(r"종료\s*코드|외부 프로그램", raw, re.I):
            cause, hint = "외부 프로그램에서 오류가 났습니다.", "잠시 뒤 다시 시도해 주세요."
        elif "검토" in raw:
            cause, hint = "검토를 마치지 못했습니다.", "다시 시도해 주세요."
    if "검토" in raw and (code == "unknown" or "검토 실패" in raw or "검토 실행" in raw or "검토본" in raw):
        return f"{cause} {hint} 작성본은 그대로 보존돼 있습니다."
    return f"{cause} {hint}"


def user_facing_progress(text: object) -> str:
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    tool = _TOOL_STEP.fullmatch(raw)
    if tool:
        return {
            "running": "회의록을 작성하는 중입니다.",
            "completed": "작성 단계를 마쳤습니다.",
            "error": "작성 단계에서 멈췄습니다. 다시 시도해 주세요.",
        }[tool.group(2).lower()]
    cleaned = " ".join(_TAG.sub(" ", raw).split())
    if not cleaned or not re.search(r"[가-힣]", cleaned) or _INTERNAL_MARKER.search(cleaned):
        return "회의록을 작성하는 중입니다."
    return cleaned[:79].rstrip() + "…" if len(cleaned) > 80 else cleaned
