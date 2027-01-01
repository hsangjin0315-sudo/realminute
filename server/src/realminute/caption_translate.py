from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Deque
from typing import Dict
from typing import List
from typing import Literal
from typing import Optional
from typing import Protocol
from typing import Tuple

from realminute.fields import is_finite_number
from realminute.fields import is_whole_number
from realminute.fileio import atomic_write_text

SUPPORTED_TARGET_LANGUAGES = (
    "ko", "mn", "uz", "en", "ru", "kk", "ky", "tg", "zh", "ja",
    "vi", "th", "id", "lo", "km", "tr", "ar", "es", "fr", "de",
)

DEEPL_TARGET_CODES = {
    "ko": "KO",
    "en": "EN-US",
    "ru": "RU",
    "zh": "ZH-HANS",
    "ja": "JA",
    "id": "ID",
    "tr": "TR",
    "ar": "AR",
    "es": "ES",
    "fr": "FR",
    "de": "DE",
}

DEEPL_SOURCE_CODES = {
    "ko": "KO",
    "en": "EN",
    "ru": "RU",
    "zh": "ZH",
    "ja": "JA",
    "id": "ID",
    "tr": "TR",
    "ar": "AR",
    "es": "ES",
    "fr": "FR",
    "de": "DE",
}

GEMINI_TARGET_NAMES = {
    "ko": "Korean",
    "mn": "Mongolian",
    "uz": "Uzbek",
    "en": "English",
    "ru": "Russian",
    "kk": "Kazakh",
    "ky": "Kyrgyz",
    "tg": "Tajik",
    "zh": "Chinese",
    "ja": "Japanese",
    "vi": "Vietnamese",
    "th": "Thai",
    "id": "Indonesian",
    "lo": "Lao",
    "km": "Khmer",
    "tr": "Turkish",
    "ar": "Arabic",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
}

DEFAULT_GEMINI_TRANSLATE_MODEL = "gemini-3.5-flash-lite"

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"

_VERSION = 1

_MAX_BODY_BYTES = 64 * 1024

_LOCK_TIMEOUT_DEFAULT = 5.0

_SEEN_MAX = 4096

_LOCKS: Dict[str, threading.Lock] = {}

_LOCKS_GUARD = threading.Lock()


def normalize_target_language(code: object) -> Optional[str]:
    if isinstance(code, str) and code in GEMINI_TARGET_NAMES:
        return code
    return None


def resolve_source_lang(speech_language: str) -> Optional[str]:
    return DEEPL_SOURCE_CODES.get(speech_language)


def same_language(detected_source_lang: Optional[str], target_language: str) -> bool:
    if not isinstance(detected_source_lang, str):
        return False
    base = detected_source_lang.upper().split("-", 1)[0]
    return base == target_language.upper()


class TranslationBudgetError(Exception):
    pass


class TranslationBudgetExhaustedError(TranslationBudgetError):
    pass


@dataclass(frozen=True)
class TranslationLedgerView:
    cap_chars: int
    per_meeting_cap_chars: Optional[int]
    reserved_chars: int
    requests: int
    retries: int
    meetings: Dict[str, int] = field(default_factory=dict)


def _process_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def _lock_path(ledger_path: Path) -> Path:
    return ledger_path.with_name(ledger_path.name + ".lock")


def _read_ledger(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TranslationBudgetError("ledger missing") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise TranslationBudgetError("ledger corrupt") from exc
    return data


def _check_schema(data: object) -> dict:
    if not isinstance(data, dict):
        raise TranslationBudgetError("ledger corrupt")
    try:
        version = data["version"]
        cap = data["cap_chars"]
        per_meeting = data["per_meeting_cap_chars"]
        reserved = data["reserved_chars"]
        requests = data["requests"]
        retries = data["retries"]
        meetings = data["meetings"]
    except KeyError as exc:
        raise TranslationBudgetError("ledger corrupt") from exc
    if version != _VERSION:
        raise TranslationBudgetError("ledger corrupt")
    if not is_whole_number(cap, 1):
        raise TranslationBudgetError("ledger corrupt")
    if per_meeting is not None and not is_whole_number(per_meeting, 1):
        raise TranslationBudgetError("ledger corrupt")
    if not is_whole_number(reserved, 0):
        raise TranslationBudgetError("ledger corrupt")
    if not is_whole_number(requests, 0):
        raise TranslationBudgetError("ledger corrupt")
    if not is_whole_number(retries, 0):
        raise TranslationBudgetError("ledger corrupt")
    if not isinstance(meetings, dict):
        raise TranslationBudgetError("ledger corrupt")
    for session_id, count in meetings.items():
        if not isinstance(session_id, str) or not session_id:
            raise TranslationBudgetError("ledger corrupt")
        if not is_whole_number(count, 0):
            raise TranslationBudgetError("ledger corrupt")
    return data


def _initial_ledger(cap_chars: int, per_meeting_cap_chars: Optional[int]) -> dict:
    return {
        "version": _VERSION,
        "cap_chars": cap_chars,
        "per_meeting_cap_chars": per_meeting_cap_chars,
        "reserved_chars": 0,
        "requests": 0,
        "retries": 0,
        "meetings": {},
    }


def _view(data: dict) -> TranslationLedgerView:
    return TranslationLedgerView(
        cap_chars=int(data["cap_chars"]),
        per_meeting_cap_chars=(
            None if data["per_meeting_cap_chars"] is None else int(data["per_meeting_cap_chars"])
        ),
        reserved_chars=int(data["reserved_chars"]),
        requests=int(data["requests"]),
        retries=int(data["retries"]),
        meetings={str(key): int(value) for key, value in dict(data["meetings"]).items()},
    )


def initialize_translation_ledger(
    path: str | Path,
    *,
    cap_chars: int,
    per_meeting_cap_chars: Optional[int] = None,
) -> TranslationLedgerView:
    if not is_whole_number(cap_chars, 1):
        raise TranslationBudgetError("cap range")
    if per_meeting_cap_chars is not None and not is_whole_number(per_meeting_cap_chars, 1):
        raise TranslationBudgetError("cap range")
    ledger_path = Path(path)
    if ledger_path.is_symlink():
        raise TranslationBudgetError("ledger symlink")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with _process_lock(ledger_path):
        if ledger_path.exists():
            return _view(_check_schema(_read_ledger(ledger_path)))
        data = _initial_ledger(cap_chars, per_meeting_cap_chars)
        payload = json.dumps(data, sort_keys=True) + "\n"
        atomic_write_text(ledger_path, payload, fsync_dir=True, refuse_symlink=True)
        return _view(data)


def read_translation_ledger(path: str | Path) -> TranslationLedgerView:
    ledger_path = Path(path)
    if ledger_path.is_symlink():
        raise TranslationBudgetError("ledger symlink")
    with _process_lock(ledger_path):
        return _view(_check_schema(_read_ledger(ledger_path)))


class TranslationBudget:
    def __init__(self, ledger_path: str | Path) -> None:
        path = Path(ledger_path)
        if not str(path):
            raise TranslationBudgetError("ledger path")
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    @contextmanager
    def _locked_ledger(self, deadline: float | None):
        import fcntl

        if deadline is None:
            deadline = time.monotonic() + _LOCK_TIMEOUT_DEFAULT
        ledger_path = self._path
        if ledger_path.is_symlink():
            raise TranslationBudgetError("ledger symlink")
        with _process_lock(ledger_path):
            lock_file = _lock_path(ledger_path)
            lock_file.parent.mkdir(parents=True, exist_ok=True)
            if lock_file.is_symlink():
                raise TranslationBudgetError("ledger symlink")
            raw_fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                while True:
                    try:
                        fcntl.flock(raw_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TranslationBudgetError("ledger busy")
                        time.sleep(0.01)
                yield _check_schema(_read_ledger(ledger_path))
            finally:
                os.close(raw_fd)

    def _write_ledger(self, data: dict) -> None:
        payload = json.dumps(data, sort_keys=True) + "\n"
        atomic_write_text(self._path, payload, fsync_dir=True, refuse_symlink=True)

    def reserve(
        self,
        session_id: str,
        chars: int,
        *,
        retry: bool = False,
        deadline: float | None = None,
    ) -> int:
        if not isinstance(session_id, str) or not session_id:
            raise TranslationBudgetError("session range")
        if not is_whole_number(chars, 1):
            raise TranslationBudgetError("chars range")
        if retry is not True and retry is not False:
            raise TranslationBudgetError("retry range")
        if deadline is not None and not is_finite_number(deadline):
            raise TranslationBudgetError("deadline range")
        with self._locked_ledger(deadline) as data:
            if data["reserved_chars"] + chars > data["cap_chars"]:
                raise TranslationBudgetExhaustedError("budget exhausted")
            per_meeting = data["per_meeting_cap_chars"]
            meetings = data["meetings"]
            held = meetings.get(session_id, 0)
            if per_meeting is not None and held + chars > per_meeting:
                raise TranslationBudgetExhaustedError("budget exhausted")
            data["reserved_chars"] += chars
            data["requests"] += 1
            if retry:
                data["retries"] += 1
            meetings[session_id] = held + chars
            self._write_ledger(data)
        return chars


class TranslationTransientError(Exception):
    def __init__(self, reason: str, retry_after: Optional[float] = None, *, retryable: bool = True) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after
        self.retryable = retryable


class TranslationPermanentError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class TranslationResponse:
    text: str
    detected_source_lang: Optional[str]
    billed_chars: int


class TranslationProvider(Protocol):
    name: str

    def translate(
        self,
        text: str,
        target_language: str,
        *,
        source_lang: Optional[str] = None,
        timeout: float = 1.5,
    ) -> TranslationResponse:
        ...


def _retry_after(headers: Any) -> Optional[float]:
    try:
        raw = headers.get("Retry-After") if headers is not None else None
    except Exception:
        return None
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if not is_finite_number(value) or value < 0:
        return None
    return value


def _http_error(exc: urllib.error.HTTPError) -> Exception:
    code = exc.code
    if code == 429:
        return TranslationTransientError("rate-limited", _retry_after(getattr(exc, "headers", None)))
    if code in (401, 403):
        return TranslationPermanentError("auth-failed")
    if code == 456:
        return TranslationPermanentError("quota-exhausted")
    if is_whole_number(code, 500, 599):
        return TranslationTransientError("server-error")
    if is_whole_number(code, 400, 499):
        return TranslationPermanentError("request-failed")
    return TranslationTransientError("server-error")


def _parse_translation(body: Any, text: str) -> TranslationResponse:
    if not isinstance(body, dict):
        raise TranslationPermanentError("invalid-response")
    items = body.get("translations")
    if not isinstance(items, list) or not items:
        raise TranslationPermanentError("invalid-response")
    first = items[0]
    if not isinstance(first, dict):
        raise TranslationPermanentError("invalid-response")
    out = first.get("text")
    if not isinstance(out, str) or not out:
        raise TranslationPermanentError("invalid-response")
    detected = first.get("detected_source_language")
    if not isinstance(detected, str) or not detected:
        detected = None
    billed = first.get("billed_characters")
    if not is_whole_number(billed, 0):
        billed = len(text)
    return TranslationResponse(text=out, detected_source_lang=detected, billed_chars=billed)


class DeepLTextClient:
    name = "deepl"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api-free.deepl.com",
        opener: Any = None,
    ) -> None:
        if not isinstance(api_key, str) or not api_key:
            raise ValueError("api_key")
        if not isinstance(base_url, str) or not base_url:
            raise ValueError("base_url")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._opener = opener

    def __repr__(self) -> str:
        return "DeepLTextClient(base_url=" + self._base_url + ")"

    def _send(self, request: urllib.request.Request, timeout: float) -> Any:
        opener = self._opener
        if opener is None:
            return urllib.request.urlopen(request, timeout=timeout)
        direct = getattr(opener, "open", None)
        if callable(direct):
            return direct(request, timeout=timeout)
        return opener(request, timeout=timeout)

    def _request(self, path: str, payload: Optional[dict], timeout: float) -> Any:
        url = self._base_url + path
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
        request.add_header("Authorization", "DeepL-Auth-Key " + self._api_key)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            response = self._send(request, timeout)
        except urllib.error.HTTPError as exc:
            raise _http_error(exc)
        except (TimeoutError, socket.timeout) as exc:
            raise TranslationTransientError("timeout") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise TranslationTransientError("timeout") from exc
            raise TranslationTransientError("network") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise TranslationTransientError("network") from exc
        with response:
            raw = response.read(_MAX_BODY_BYTES + 1)
        if len(raw) > _MAX_BODY_BYTES:
            raise TranslationPermanentError("invalid-response")
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise TranslationPermanentError("invalid-response") from exc

    def translate(
        self,
        text: str,
        target_language: str,
        *,
        source_lang: Optional[str] = None,
        timeout: float = 1.5,
    ) -> TranslationResponse:
        target = normalize_target_language(target_language)
        if target is None or target not in DEEPL_TARGET_CODES:
            raise TranslationPermanentError("unsupported-target")
        if not isinstance(text, str) or not text:
            raise TranslationPermanentError("invalid-request")
        if not is_finite_number(timeout) or timeout <= 0:
            raise TranslationPermanentError("invalid-request")
        payload: Dict[str, Any] = {"text": [text], "target_lang": DEEPL_TARGET_CODES[target]}
        if isinstance(source_lang, str) and source_lang:
            payload["source_lang"] = source_lang
        body = self._request("/v2/translate", payload, timeout)
        return _parse_translation(body, text)

    def list_languages(self, *, timeout: float = 5.0) -> List[Dict[str, Any]]:
        if not is_finite_number(timeout) or timeout <= 0:
            raise TranslationPermanentError("invalid-request")
        request = urllib.request.Request(
            self._base_url + "/v3/languages?resource=translate_text",
            method="GET",
        )
        request.add_header("Authorization", "DeepL-Auth-Key " + self._api_key)
        try:
            response = self._send(request, timeout)
        except urllib.error.HTTPError as exc:
            raise _http_error(exc)
        except (TimeoutError, socket.timeout) as exc:
            raise TranslationTransientError("timeout") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise TranslationTransientError("timeout") from exc
            raise TranslationTransientError("network") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise TranslationTransientError("network") from exc
        with response:
            raw = response.read(_MAX_BODY_BYTES + 1)
        if len(raw) > _MAX_BODY_BYTES:
            raise TranslationPermanentError("invalid-response")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise TranslationPermanentError("invalid-response") from exc
        if not isinstance(body, list):
            raise TranslationPermanentError("invalid-response")
        return [item for item in body if isinstance(item, dict)]


def _parse_gemini_translation(body: Any, text: str) -> TranslationResponse:
    if not isinstance(body, dict):
        raise TranslationPermanentError("invalid-response")
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise TranslationPermanentError("invalid-response")
    first = candidates[0]
    if not isinstance(first, dict):
        raise TranslationPermanentError("invalid-response")
    if first.get("finishReason") != "STOP":
        raise TranslationTransientError("invalid-response", retryable=False)
    content = first.get("content")
    if not isinstance(content, dict):
        raise TranslationPermanentError("invalid-response")
    parts = content.get("parts")
    if not isinstance(parts, list) or not parts:
        raise TranslationPermanentError("invalid-response")
    chunks = [part.get("text") for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str)]
    out = "".join(chunks).strip()
    if not out:
        raise TranslationPermanentError("invalid-response")
    return TranslationResponse(text=out, detected_source_lang=None, billed_chars=len(text))


class GeminiTextClient:
    name = "gemini"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_GEMINI_TRANSLATE_MODEL,
        base_url: str = DEFAULT_GEMINI_BASE_URL,
        opener: Any = None,
    ) -> None:
        if not isinstance(api_key, str) or not api_key:
            raise ValueError("api_key")
        if not isinstance(model, str) or not model:
            raise ValueError("model")
        if not isinstance(base_url, str) or not base_url:
            raise ValueError("base_url")
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._opener = opener

    def __repr__(self) -> str:
        return "GeminiTextClient(model=" + self._model + ", base_url=" + self._base_url + ")"

    def _send(self, request: urllib.request.Request, timeout: float) -> Any:
        opener = self._opener
        if opener is None:
            return urllib.request.urlopen(request, timeout=timeout)
        direct = getattr(opener, "open", None)
        if callable(direct):
            return direct(request, timeout=timeout)
        return opener(request, timeout=timeout)

    def translate(
        self,
        text: str,
        target_language: str,
        *,
        source_lang: Optional[str] = None,
        timeout: float = 1.5,
    ) -> TranslationResponse:
        target = normalize_target_language(target_language)
        if target is None:
            raise TranslationPermanentError("unsupported-target")
        if not isinstance(text, str) or not text:
            raise TranslationPermanentError("invalid-request")
        if not is_finite_number(timeout) or timeout <= 0:
            raise TranslationPermanentError("invalid-request")
        target_name = GEMINI_TARGET_NAMES[target]
        instruction = (
            f"Translate the live meeting caption into {target_name}. "
            "Output only the translated text with no quotes, explanations, or extra formatting. "
            "Preserve numbers, dates, times, names, and negations accurately. "
            f"If the text is already in {target_name}, output it unchanged."
        )
        payload: Dict[str, Any] = {
            "store": False,
            "systemInstruction": {"parts": [{"text": instruction}]},
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"maxOutputTokens": 1024},
        }
        url = f"{self._base_url}/v1beta/models/{self._model}:generateContent"
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
        )
        request.add_header("x-goog-api-key", self._api_key)
        request.add_header("Content-Type", "application/json")
        try:
            response = self._send(request, timeout)
        except urllib.error.HTTPError as exc:
            raise _http_error(exc)
        except (TimeoutError, socket.timeout) as exc:
            raise TranslationTransientError("timeout") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise TranslationTransientError("timeout") from exc
            raise TranslationTransientError("network") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise TranslationTransientError("network") from exc
        with response:
            raw = response.read(_MAX_BODY_BYTES + 1)
        if len(raw) > _MAX_BODY_BYTES:
            raise TranslationPermanentError("invalid-response")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise TranslationPermanentError("invalid-response") from exc
        return _parse_gemini_translation(body, text)


ProviderFactory = Callable[[str, Optional[str], Optional[str]], TranslationProvider]


def _deepl_provider(
    api_key: str,
    base_url: Optional[str],
    model: Optional[str],
) -> TranslationProvider:
    if base_url is None:
        base_url = "https://api-free.deepl.com" if api_key.endswith(":fx") else "https://api.deepl.com"
    return DeepLTextClient(api_key, base_url=base_url)


def _gemini_provider(
    api_key: str,
    base_url: Optional[str],
    model: Optional[str],
) -> TranslationProvider:
    return GeminiTextClient(
        api_key,
        model=model or DEFAULT_GEMINI_TRANSLATE_MODEL,
        base_url=base_url or DEFAULT_GEMINI_BASE_URL,
    )


_PROVIDER_FACTORIES: Dict[str, ProviderFactory] = {
    "deepl": _deepl_provider,
    "gemini": _gemini_provider,
}


def translation_provider_names() -> Tuple[str, ...]:
    return tuple(_PROVIDER_FACTORIES)


def create_translation_provider(
    name: str,
    api_key: str,
    *,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
) -> TranslationProvider:
    factory = _PROVIDER_FACTORIES.get(name) if isinstance(name, str) else None
    if factory is None:
        raise ValueError("provider")
    if not isinstance(api_key, str) or not api_key:
        raise ValueError("api_key")
    return factory(api_key, base_url, model)


@dataclass(frozen=True)
class TranslationJobKey:
    incarnation: str
    run: str
    segment_id: int
    segment_revision: int
    target_language: str
    generation: int


@dataclass(frozen=True)
class TranslationJob:
    key: TranslationJobKey
    session_id: str
    speech_language: str
    text: str
    enqueued_mono: float


@dataclass(frozen=True)
class TranslationOutcome:
    key: TranslationJobKey
    status: Literal["translated", "unavailable"]
    text: Optional[str] = None
    reason: Optional[str] = None
    run_status: Optional[Literal["active", "degraded", "halted"]] = None
    run_reason: Optional[str] = None
    latency_ms: float = 0.0
    billed_chars: int = 0


class CaptionTranslator:
    def __init__(
        self,
        client: TranslationProvider,
        *,
        budget: Optional[TranslationBudget] = None,
        queue_max: int = 4,
        job_deadline_sec: float = 1.8,
        retry_backoff_sec: float = 0.15,
        max_retries: int = 1,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        if client is None:
            raise ValueError("client")
        if budget is not None and not isinstance(budget, TranslationBudget):
            raise ValueError("budget")
        if not is_whole_number(queue_max, 1):
            raise ValueError("queue_max")
        if not is_finite_number(job_deadline_sec) or job_deadline_sec <= 0:
            raise ValueError("job_deadline_sec")
        if not is_finite_number(retry_backoff_sec) or retry_backoff_sec < 0:
            raise ValueError("retry_backoff_sec")
        if not is_whole_number(max_retries, 0):
            raise ValueError("max_retries")
        if clock is not None and not callable(clock):
            raise ValueError("clock")
        self._client = client
        self._budget = budget
        self._queue_max = queue_max
        self._job_deadline_sec = job_deadline_sec
        self._retry_backoff_sec = retry_backoff_sec
        self._max_retries = max_retries
        self._clock = clock if clock is not None else time.monotonic
        self._guard = threading.Lock()
        self._wake = threading.Condition(self._guard)
        self._stop_event = threading.Event()
        self._pending: Deque[Tuple[TranslationJob, Callable[[TranslationOutcome], None]]] = deque()
        self._seen: Dict[TranslationJobKey, None] = {}
        self._halted: Dict[str, str] = {}
        self._cancelled: set = set()
        self._min_generation: Dict[str, int] = {}
        self._calls = 0
        self._retries = 0
        self._billed = 0
        self._dropped = 0
        self._stopped = False
        self._thread = threading.Thread(target=self._serve, name="caption-translate", daemon=True)
        self._thread.start()

    def submit(
        self,
        job: TranslationJob,
        on_result: Callable[[TranslationOutcome], None],
    ) -> bool:
        if not isinstance(job, TranslationJob) or not callable(on_result):
            raise ValueError("job")
        overflow: Optional[Tuple[TranslationJob, Callable[[TranslationOutcome], None]]] = None
        halted_reason: Optional[str] = None
        with self._guard:
            if self._stopped:
                return False
            run = job.key.run
            halted_reason = self._halted.get(run)
            if halted_reason is not None:
                pass
            elif run in self._cancelled:
                return False
            elif job.key in self._seen:
                return True
            else:
                count = 0
                for pending_job, _ in self._pending:
                    if pending_job.key.run == run:
                        count += 1
                if count >= self._queue_max:
                    for index, (pending_job, _) in enumerate(self._pending):
                        if pending_job.key.run == run:
                            overflow = self._pending[index]
                            del self._pending[index]
                            self._dropped += 1
                            break
                self._pending.append((job, on_result))
                self._seen[job.key] = None
                while len(self._seen) > _SEEN_MAX:
                    self._seen.pop(next(iter(self._seen)))
                self._wake.notify()
        if halted_reason is not None:
            self._emit(
                on_result,
                TranslationOutcome(
                    key=job.key,
                    status="unavailable",
                    reason=halted_reason,
                    run_status="halted",
                    run_reason=halted_reason,
                    latency_ms=0.0,
                    billed_chars=0,
                ),
            )
            return False
        if overflow is not None:
            old_job, old_cb = overflow
            self._emit(
                old_cb,
                TranslationOutcome(
                    key=old_job.key,
                    status="unavailable",
                    reason="queue-overflow",
                    run_status="degraded",
                    run_reason="queue-overflow",
                    latency_ms=0.0,
                    billed_chars=0,
                ),
            )
        return True

    def cancel_run(self, run: str, *, before_generation: Optional[int] = None) -> None:
        if not isinstance(run, str) or not run:
            raise ValueError("run")
        with self._guard:
            if before_generation is None:
                self._cancelled.add(run)
                kept: Deque[Tuple[TranslationJob, Callable[[TranslationOutcome], None]]] = deque()
                for item in self._pending:
                    if item[0].key.run != run:
                        kept.append(item)
                self._pending = kept
                for key in [key for key in self._seen if key.run == run]:
                    del self._seen[key]
                self._min_generation.pop(run, None)
            else:
                if not is_whole_number(before_generation, 0):
                    raise ValueError("generation")
                current = self._min_generation.get(run, 0)
                if before_generation > current:
                    self._min_generation[run] = before_generation
                kept = deque()
                for item in self._pending:
                    if item[0].key.run == run and item[0].key.generation < before_generation:
                        continue
                    kept.append(item)
                self._pending = kept
            self._wake.notify_all()

    def metrics(self) -> Dict[str, int]:
        with self._guard:
            return {
                "calls": self._calls,
                "retries": self._retries,
                "billed_chars": self._billed,
                "dropped": self._dropped,
                "halted_runs": len(self._halted),
            }

    def shutdown(self, deadline: Optional[float] = None) -> None:
        with self._guard:
            self._stopped = True
            self._stop_event.set()
            self._wake.notify_all()
        if deadline is None:
            self._thread.join()
        else:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                self._thread.join(timeout=remaining)

    def _mark_halted(self, run: str, reason: str) -> None:
        with self._guard:
            if run not in self._halted:
                self._halted[run] = reason

    @staticmethod
    def _emit(
        on_result: Callable[[TranslationOutcome], None],
        outcome: TranslationOutcome,
    ) -> None:
        try:
            on_result(outcome)
        except Exception:
            pass

    def _serve(self) -> None:
        while True:
            with self._guard:
                while not self._pending and not self._stopped:
                    self._wake.wait()
                if self._stopped and not self._pending:
                    return
                job, on_result = self._pending.popleft()
            self._process(job, on_result)

    def _process(
        self,
        job: TranslationJob,
        on_result: Callable[[TranslationOutcome], None],
    ) -> None:
        start = self._clock()
        run = job.key.run
        if not isinstance(job.text, str) or not job.text:
            self._emit(
                on_result,
                TranslationOutcome(
                    key=job.key,
                    status="unavailable",
                    reason="invalid-request",
                    run_status="degraded",
                    run_reason="invalid-request",
                    latency_ms=(self._clock() - start) * 1000.0,
                    billed_chars=0,
                ),
            )
            return
        chars = len(job.text)
        source = resolve_source_lang(job.speech_language)
        attempts = 0
        while True:
            attempts += 1
            now = self._clock()
            remaining = job.enqueued_mono + self._job_deadline_sec - now
            with self._guard:
                stopped = self._stopped
                cancelled = run in self._cancelled
                floor = self._min_generation.get(run, 0)
                halt_reason = self._halted.get(run)
            if stopped or cancelled or job.key.generation < floor:
                return
            if halt_reason is not None:
                self._emit(
                    on_result,
                    TranslationOutcome(
                        key=job.key,
                        status="unavailable",
                        reason=halt_reason,
                        run_status="halted",
                        run_reason=halt_reason,
                        latency_ms=(self._clock() - start) * 1000.0,
                        billed_chars=0,
                    ),
                )
                return
            if remaining <= 0:
                self._emit(
                    on_result,
                    TranslationOutcome(
                        key=job.key,
                        status="unavailable",
                        reason="deadline-exceeded",
                        run_status="degraded",
                        run_reason="deadline-exceeded",
                        latency_ms=(self._clock() - start) * 1000.0,
                        billed_chars=0,
                    ),
                )
                return
            if self._budget is not None and chars > 0:
                try:
                    self._budget.reserve(job.session_id, chars, retry=(attempts > 1))
                except TranslationBudgetExhaustedError:
                    self._mark_halted(run, "budget-exhausted")
                    self._emit(
                        on_result,
                        TranslationOutcome(
                            key=job.key,
                            status="unavailable",
                            reason="budget-exhausted",
                            run_status="halted",
                            run_reason="budget-exhausted",
                            latency_ms=(self._clock() - start) * 1000.0,
                            billed_chars=0,
                        ),
                    )
                    return
                except TranslationBudgetError:
                    self._emit(
                        on_result,
                        TranslationOutcome(
                            key=job.key,
                            status="unavailable",
                            reason="budget-error",
                            run_status="degraded",
                            run_reason="budget-error",
                            latency_ms=(self._clock() - start) * 1000.0,
                            billed_chars=0,
                        ),
                    )
                    return
            with self._guard:
                self._calls += 1
            timeout = remaining if remaining < 10.0 else 10.0
            if timeout < 0.05:
                timeout = 0.05
            try:
                response = self._client.translate(
                    job.text,
                    job.key.target_language,
                    source_lang=source,
                    timeout=timeout,
                )
            except TranslationTransientError as exc:
                left = job.enqueued_mono + self._job_deadline_sec - self._clock()
                pause = self._retry_backoff_sec
                if (
                    exc.retry_after is not None
                    and is_finite_number(exc.retry_after)
                    and exc.retry_after >= 0
                ):
                    pause = exc.retry_after
                if exc.retryable and attempts <= self._max_retries and left > pause + 0.1:
                    capped = pause if pause < left - 0.1 else left - 0.1
                    with self._guard:
                        self._retries += 1
                    if self._stop_event.wait(timeout=capped):
                        return
                    continue
                self._emit(
                    on_result,
                    TranslationOutcome(
                        key=job.key,
                        status="unavailable",
                        reason=exc.reason,
                        run_status="degraded",
                        run_reason=exc.reason,
                        latency_ms=(self._clock() - start) * 1000.0,
                        billed_chars=0,
                    ),
                )
                return
            except TranslationPermanentError as exc:
                self._mark_halted(run, exc.reason)
                self._emit(
                    on_result,
                    TranslationOutcome(
                        key=job.key,
                        status="unavailable",
                        reason=exc.reason,
                        run_status="halted",
                        run_reason=exc.reason,
                        latency_ms=(self._clock() - start) * 1000.0,
                        billed_chars=0,
                    ),
                )
                return
            except Exception:
                self._emit(
                    on_result,
                    TranslationOutcome(
                        key=job.key,
                        status="unavailable",
                        reason="internal-error",
                        run_status="degraded",
                        run_reason="internal-error",
                        latency_ms=(self._clock() - start) * 1000.0,
                        billed_chars=0,
                    ),
                )
                return
            with self._guard:
                self._billed += response.billed_chars
            self._emit(
                on_result,
                TranslationOutcome(
                    key=job.key,
                    status="translated",
                    text=response.text,
                    run_status="active",
                    latency_ms=(self._clock() - start) * 1000.0,
                    billed_chars=response.billed_chars,
                ),
            )
            return
