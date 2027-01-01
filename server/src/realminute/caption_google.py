from __future__ import annotations

import asyncio
import concurrent.futures
import datetime
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from realminute.caption_budget import BudgetError
from realminute.caption_budget import BudgetExhaustedError
from realminute.caption_budget import TrialBudget
from realminute.caption_results import AcceptedPCM
from realminute.caption_results import ProviderBoundary
from realminute.caption_results import ProviderFailure
from realminute.caption_results import RunKey
from realminute.caption_results import Segment
from realminute.caption_results import SegmentId
from realminute.caption_results import SegmentRevision
from realminute.caption_results import UnsupportedCaptionLanguage
from realminute.fields import is_whole_number

API_ENDPOINT = "speech.googleapis.com"
LANGUAGE_LOCALES = {
    "ko": "ko-KR", "mn": "mn-MN", "uz": "uz-UZ",
    "en": "en-US", "ru": "ru-RU", "kk": "kk-KZ",
    "zh": "cmn-Hans-CN", "ja": "ja-JP", "vi": "vi-VN",
    "th": "th-TH", "id": "id-ID", "lo": "lo-LA", "km": "km-KH",
    "tr": "tr-TR", "ar": "ar-SA", "es": "es-ES", "fr": "fr-FR",
    "de": "de-DE",
}
DEFAULT_MODEL_LANGUAGES = {"mn", "uz", "kk", "zh", "lo"}
MAX_LANGUAGES = 4
ADC_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
GRPC_CHANNEL_OPTIONS = (
    ("grpc.max_send_message_length", -1),
    ("grpc.max_receive_message_length", -1),
    ("grpc.enable_retries", 0),
)
GOOGLE_MIN_RATE = 8000
GOOGLE_MAX_RATE = 48000
REQUEST_BYTES_MAX = 20000
SPAN_MAX = 8192
FINAL_HISTORY = 3
DEFAULT_ATTEMPT_AUDIO_SECONDS = 240
ROLL_AUDIO_SEC = 240.0
ROLL_WALL_SEC = 240.0
PCM_IDLE_SEC = 5.0
LATE_SEC = 1.0
SETTLE_SEC = 0.25
LATE_ROLLS_MAX = 3
LATE_RECOVER_SEC = 10.0
RPC_TIMEOUT = 245.0
DRAIN_SEC = 0.5
ADAPTER_QUEUE_MAX = 4
ADAPTER_BYTES_MAX = 192 * 1024
PROVIDER_RUNS_MAX = 2
WARM_DEADLINE_DEFAULT = 5.0
TOKEN_MARGIN_SEC = 600.0
TOKEN_REFRESH_TIMEOUT = 10.0
RETIRED_CLIENT_GRACE = 2 * RPC_TIMEOUT

FAIL_INPUT_PRESSURE = "input-pressure"
FAIL_PROVIDER = "provider-failed"
FAIL_INVALID = "invalid-result"
FAIL_LIMIT = "result-limit"
FAIL_BUDGET = "budget-exhausted"

_log = logging.getLogger(__name__)


def _recognition_settings(speech_language: str) -> Dict[str, Any]:
    codes = speech_language.split("-")
    if len(codes) > MAX_LANGUAGES or any(code not in LANGUAGE_LOCALES for code in codes):
        raise UnsupportedCaptionLanguage
    primary, *alternatives = (LANGUAGE_LOCALES[code] for code in codes)
    model = "default" if codes[0] in DEFAULT_MODEL_LANGUAGES else "latest_long"
    if alternatives:
        model = "command_and_search"
    return {"language_code": primary, "alternative_language_codes": alternatives, "model": model}


def chunk_bytes_for(sample_rate: int) -> int:
    size = min(REQUEST_BYTES_MAX, 2 * sample_rate // 10)
    if size < 2:
        size = 2
    if size % 2:
        size -= 1
    return size


def split_frame(pcm: bytes, size: int) -> List[bytes]:
    out: List[bytes] = []
    for at in range(0, len(pcm), size):
        piece = pcm[at:at + size]
        if len(piece) % 2:
            piece = piece[:-1]
        if piece:
            out.append(piece)
    return out


def _speech_module() -> Any:
    try:
        from google.cloud import speech_v1
    except Exception:
        return None
    return speech_v1


class _LocalRequest:
    __slots__ = ("streaming_config", "audio_content")

    def __init__(self, streaming_config: Any = None, audio_content: bytes = b"") -> None:
        self.streaming_config = streaming_config
        self.audio_content = audio_content


@dataclass
class GoogleCaptionConfig:
    ledger_path: Path
    quota_project: str
    attempt_audio_seconds: int = DEFAULT_ATTEMPT_AUDIO_SECONDS
    client_factory: Any = field(default=None, repr=False)
    clock: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.quota_project, str) or not self.quota_project.strip():
            raise ValueError("quota_project")
        if not is_whole_number(self.attempt_audio_seconds, 1, 240):
            raise ValueError("attempt_audio_seconds")
        self.ledger_path = Path(self.ledger_path)


class _Run:
    __slots__ = (
        "key", "sample_rate", "emit", "notify", "cancelled", "queue",
        "queue_bytes", "lock", "generation", "source_base",
        "sent_samples", "wall_start", "final_end", "spans", "next_id",
        "rev", "finals", "seen", "closed", "failed", "unsupported",
        "emit_cancelled", "done", "rpc_task", "next_seq", "next_offset",
        "notified_failure", "carry", "connect_task", "active_call",
        "cancel_called_for", "cancel_task", "async_wake",
        "arrival_at", "arrival_end", "arrival_lag", "lag_floor", "late_rolls", "late_loss",
    )

    def __init__(self, key: RunKey, sample_rate: int, emit: Any, notify: Any, cancelled: Any) -> None:
        self.key = key
        self.sample_rate = sample_rate
        self.emit = emit
        self.notify = notify
        self.cancelled = cancelled
        self.queue: Deque[Tuple[AcceptedPCM, float]] = deque()
        self.queue_bytes = 0
        self.lock = threading.Lock()
        self.generation = 0
        self.source_base = 0
        self.sent_samples = 0
        self.wall_start = 0.0
        self.final_end = 0
        self.spans: List[Tuple[int, int, int]] = []
        self.next_id = 1
        self.rev = 0
        self.finals: List[Tuple[int, int, int, str]] = []
        self.seen: set = set()
        self.closed = False
        self.failed = False
        self.unsupported = False
        self.emit_cancelled = False
        self.done = threading.Event()
        self.rpc_task: Any = None
        self.next_seq: Optional[int] = None
        self.next_offset: Optional[int] = None
        self.notified_failure = False
        self.carry: Optional[AcceptedPCM] = None
        self.connect_task: Any = None
        self.active_call: Any = None
        self.cancel_called_for: Any = None
        self.cancel_task: Any = None
        self.async_wake: Any = None
        self.arrival_at = 0.0
        self.arrival_end: Optional[int] = None
        self.arrival_lag = 0.0
        self.lag_floor = 0.0
        self.late_rolls = 0
        self.late_loss = False

    def note_arrival(self, frame: AcceptedPCM, arrived: float) -> float:
        samples = len(frame.pcm) // 2
        lag = 0.0
        if self.arrival_end == frame.sample_offset:
            lag = max(0.0, self.arrival_lag + arrived - self.arrival_at - samples / self.sample_rate)
        self.arrival_at = arrived
        self.arrival_end = frame.sample_offset + samples
        self.arrival_lag = lag
        return lag


class GoogleCaptionStream:
    def __init__(self, provider: "GoogleCaptionProvider", run_id: str) -> None:
        self._provider = provider
        self._run_id = run_id

    def feed(self, frame: AcceptedPCM, *, deadline: float) -> None:
        self._provider._feed(self._run_id, frame, deadline)

    def close(self, *, deadline: float) -> None:
        self._provider._close_stream(self._run_id, deadline)


class GoogleCaptionProvider:
    def __init__(self, config: GoogleCaptionConfig) -> None:
        if not isinstance(config, GoogleCaptionConfig):
            raise ValueError("config")
        self._config = config
        self._budget = TrialBudget(config.ledger_path)
        self._clock = config.clock if config.clock is not None else time.monotonic
        self._guard = threading.Lock()
        self._runs: Dict[str, _Run] = {}
        self._shut = False
        self._diag: Dict[str, int] = {}
        self._loop = asyncio.new_event_loop()
        self._acct = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self._thread = threading.Thread(target=self._pump, name="caption-google-loop", daemon=True)
        self._client: Any = None
        self._credentials: Any = None
        self._auth_warmed = False
        self._client_closed = False
        self._client_close_future: Any = None
        self._close_task: Any = None
        self._token_lock = asyncio.Lock()
        self._thread.start()

    def _pump(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _note(self, code: str) -> None:
        with self._guard:
            self._diag[code] = self._diag.get(code, 0) + 1
        _log.debug("caption-google %s", code)

    def _note_rpc_exc(self, where: str, exc: BaseException) -> None:
        try:
            name = type(exc).__name__ or "error"
        except Exception:
            name = "error"
        code: Optional[int] = None
        try:
            raw = getattr(exc, "code", None)
            if callable(raw):
                raw = raw()
            value = getattr(raw, "value", raw)
            if isinstance(value, bool):
                pass
            elif isinstance(value, int):
                code = value
            elif isinstance(value, (tuple, list)) and value and isinstance(value[0], int):
                code = value[0]
        except Exception:
            code = None
        try:
            detail = getattr(exc, "message", None) or str(exc)
            detail = " ".join(str(detail).split())[:160]
        except Exception:
            detail = ""
        self._note("rpc-" + where)
        _log.warning("caption-google rpc-%s type=%s%s detail=%s", where, name[:64],
                     (" code=%d" % code) if code is not None else "", detail)

    def diagnostics(self) -> Dict[str, int]:
        with self._guard:
            return dict(self._diag)

    def _run_of(self, run_id: str) -> Optional[_Run]:
        with self._guard:
            return self._runs.get(run_id)

    def _wake_run(self, run: _Run) -> None:
        if run.async_wake is not None:
            run.async_wake.set()

    def _finish_run(self, run: _Run) -> None:
        with self._guard:
            self._runs.pop(run.key.run, None)
        with run.lock:
            run.done.set()

    def _start_run(self, run: _Run) -> None:
        if run.async_wake is None:
            run.async_wake = asyncio.Event()
        if run.unsupported:
            self._notify_failure(run, FAIL_PROVIDER)
            self._finish_run(run)
            return
        with run.lock:
            ended = run.closed or run.failed or run.emit_cancelled
            if not ended:
                try:
                    ended = bool(run.cancelled.is_set())
                except Exception:
                    ended = False
        if ended:
            self._finish_run(run)
            return
        task = self._loop.create_task(self._supervise(run))
        with run.lock:
            run.rpc_task = task
        task.add_done_callback(lambda _: self._finish_run(run))

    def _start_call_cancel(self, run: _Run, call: Any) -> Optional[asyncio.Future]:
        if call is None:
            return None
        with run.lock:
            if run.cancel_called_for is call:
                return run.cancel_task
            run.cancel_called_for = call
            run.cancel_task = None
        cancel = getattr(call, "cancel", None)
        if not callable(cancel):
            return None
        try:
            result = cancel()
        except Exception:
            return None
        if asyncio.isfuture(result) or asyncio.iscoroutine(result):
            task = asyncio.ensure_future(result, loop=self._loop)
            with run.lock:
                run.cancel_task = task
            return task
        return None

    async def _cancel_connect_if_needed(self, run: _Run) -> None:
        await asyncio.sleep(0.005)
        with run.lock:
            connect_task = run.connect_task
            call = run.active_call
        if connect_task is not None and not connect_task.done():
            connect_task.cancel()
        if call is not None:
            self._start_call_cancel(run, call)

    def _cancel_run(self, run: _Run) -> None:
        self._wake_run(run)
        with run.lock:
            connect_task = run.connect_task
            call = run.active_call
        if call is not None:
            self._start_call_cancel(run, call)
        elif connect_task is not None and not connect_task.done():
            self._loop.create_task(self._cancel_connect_if_needed(run))

    def open(self, key: RunKey, sample_rate: int, emit: Callable[[Segment], bool],
             *, notify: Callable[[object], bool], deadline: float,
             cancelled: Any) -> GoogleCaptionStream:
        _recognition_settings(key.speech_language)
        with self._guard:
            if self._shut:
                raise RuntimeError("shut")
            if key.run in self._runs:
                raise RuntimeError("run exists")
            if len(self._runs) >= PROVIDER_RUNS_MAX:
                raise RuntimeError("busy")
            run = _Run(key, sample_rate, emit, notify, cancelled)
            if not is_whole_number(sample_rate, GOOGLE_MIN_RATE, GOOGLE_MAX_RATE):
                run.unsupported = True
            self._runs[key.run] = run
        if run.unsupported:
            self._note("unsupported-rate")
        try:
            self._loop.call_soon_threadsafe(self._start_run, run)
        except RuntimeError as exc:
            with self._guard:
                self._runs.pop(key.run, None)
            raise exc
        return GoogleCaptionStream(self, key.run)

    def _feed(self, run_id: str, frame: AcceptedPCM, deadline: float) -> None:
        run = self._run_of(run_id)
        if run is None:
            raise RuntimeError("unknown run")
        if run.unsupported:
            raise RuntimeError("unsupported rate")
        arrived = time.monotonic()
        while True:
            with run.lock:
                if run.closed or run.failed or run.emit_cancelled:
                    raise RuntimeError("run ended")
                try:
                    dead = bool(run.cancelled.is_set())
                except Exception:
                    dead = False
                if dead:
                    raise RuntimeError("cancelled")
                if len(run.queue) < ADAPTER_QUEUE_MAX and run.queue_bytes < ADAPTER_BYTES_MAX:
                    run.queue.append((frame, run.note_arrival(frame, arrived)))
                    run.queue_bytes += len(frame.pcm)
                    queued = True
                else:
                    queued = False
            if queued:
                break
            if time.monotonic() > deadline:
                raise TimeoutError("adapter pressure")
            time.sleep(0.005)
        try:
            self._loop.call_soon_threadsafe(self._wake_run, run)
        except RuntimeError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError("feed deadline")

    def _close_stream(self, run_id: str, deadline: float) -> None:
        run = self._run_of(run_id)
        if run is None:
            return
        with run.lock:
            run.closed = True
            run.queue.clear()
            run.queue_bytes = 0
            run.carry = None
        try:
            self._loop.call_soon_threadsafe(self._cancel_run, run)
        except RuntimeError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if not run.done.is_set():
                raise TimeoutError("close pending")
            with self._guard:
                self._runs.pop(run_id, None)
            return
        if not run.done.wait(timeout=remaining):
            raise TimeoutError("close pending")
        with self._guard:
            self._runs.pop(run_id, None)

    def _notify_failure(self, run: _Run, reason: str) -> bool:
        with run.lock:
            if run.notified_failure or run.emit_cancelled:
                return False
            run.notified_failure = True
            notify = run.notify
        self._note("fail-" + reason)
        try:
            return bool(notify(ProviderFailure(reason=reason)))
        except Exception:
            return False
        finally:
            with run.lock:
                run.failed = True
                run.queue.clear()
                run.queue_bytes = 0
                run.carry = None
            try:
                self._loop.call_soon_threadsafe(self._wake_run, run)
            except RuntimeError:
                pass

    def _notify_boundary(self, run: _Run, count_loss: bool) -> bool:
        with run.lock:
            notify = run.notify
        self._note("boundary")
        try:
            return bool(notify(ProviderBoundary(count_loss=count_loss)))
        except Exception:
            return False

    def _emit_checked(self, run: _Run, segment: Segment) -> bool:
        key = (segment.id, segment.revision, segment.text)
        with run.lock:
            if segment.id == run.next_id and key in run.seen and segment.kind == "partial":
                return True
            run.seen.add(key)
            while len(run.seen) > 64:
                run.seen.pop()
            if run.closed or run.failed or run.emit_cancelled:
                return False
            try:
                dead = bool(run.cancelled.is_set())
            except Exception:
                dead = False
            if dead:
                return False
            emit = run.emit
            generation = run.generation
            expect = run.key
        if generation != run.generation or expect != run.key:
            return False
        try:
            ok = bool(emit(segment))
        except Exception:
            return False
        if not ok:
            with run.lock:
                run.emit_cancelled = True
            try:
                self._loop.call_soon_threadsafe(self._wake_run, run)
            except RuntimeError:
                pass
            return False
        return True

    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        factory = self._config.client_factory
        if factory is not None:
            self._client = factory()
            self._client_closed = False
            return self._client
        if self._credentials is None:
            from google.auth import default as adc_default

            credentials, _ = adc_default(
                scopes=[ADC_SCOPE], quota_project_id=self._config.quota_project
            )
            self._credentials = credentials
        self._client = self._build_client(self._credentials)
        self._client_closed = False
        return self._client

    def _token_stale(self) -> bool:
        credentials = self._credentials
        if self._config.client_factory is not None or credentials is None:
            return False
        if not getattr(credentials, "token", None):
            return True
        expiry = getattr(credentials, "expiry", None)
        if expiry is None:
            return False
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        return (expiry - now).total_seconds() < TOKEN_MARGIN_SEC

    def _refresh_token(self) -> None:
        from google.auth.transport.requests import Request

        request = Request()
        try:
            self._credentials.refresh(request)
        finally:
            session = getattr(request, "session", None)
            if session is not None:
                session.close()

    async def _fresh_client(self) -> Any:
        async with self._token_lock:
            if self._token_stale():
                await asyncio.wait_for(asyncio.to_thread(self._refresh_token), timeout=TOKEN_REFRESH_TIMEOUT)
                retired, self._client = self._client, None
                if retired is not None:
                    self._loop.call_later(
                        RETIRED_CLIENT_GRACE,
                        lambda: self._loop.create_task(self._close_retired(retired)))
            return self._ensure_client()

    async def _close_retired(self, client: Any) -> None:
        try:
            closer = self._client_closer(client)
            if closer is not None:
                result = closer()
                if asyncio.iscoroutine(result) or asyncio.isfuture(result):
                    await result
        except Exception:
            pass

    async def _init_client_async(self) -> Any:
        return self._ensure_client()

    def _client_credentials(self, client: Any) -> Any:
        if self._credentials is not None:
            return self._credentials
        inner = getattr(client, "_client", None)
        transport = (
            getattr(inner, "_transport", None)
            or getattr(client, "_transport", None)
            or getattr(client, "transport", None)
        )
        return (
            getattr(client, "credentials", None)
            or getattr(client, "_credentials", None)
            or getattr(transport, "credentials", None)
            or getattr(transport, "_credentials", None)
        )

    def _warm_credentials_step(self, credentials: Any, deadline: float) -> Any:
        if credentials is None:
            return None
        if deadline - time.monotonic() <= 0:
            raise TimeoutError("warm deadline")
        session = None
        try:
            from google.auth.transport.requests import Request

            raw_request = Request()
            session = getattr(raw_request, "session", None)

            def request(*args: Any, **kwargs: Any) -> Any:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("warm deadline")
                cur = kwargs.get("timeout")
                use_timeout = rem if cur is None else min(float(cur), rem)
                kwargs["timeout"] = max(0.05, use_timeout)
                return raw_request(*args, **kwargs)
        except Exception:
            def request(*args: Any, **kwargs: Any) -> Any:
                if deadline - time.monotonic() <= 0:
                    raise TimeoutError("warm deadline")
                return None

        headers: Dict[str, str] = {}
        before_request = getattr(credentials, "before_request", None)
        refresh = getattr(credentials, "refresh", None)
        try:
            if callable(before_request):
                res = before_request(
                    request, "StreamingRecognize", "https://" + API_ENDPOINT, headers
                )
            elif callable(refresh):
                if not bool(getattr(credentials, "valid", False)):
                    res = refresh(request)
                else:
                    res = None
            else:
                res = None
        except Exception:
            headers.clear()
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass
            raise
        if asyncio.iscoroutine(res) or asyncio.isfuture(res):
            async def _await_cred() -> None:
                try:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError("warm deadline")
                    await asyncio.wait_for(res, timeout=rem)
                    if deadline - time.monotonic() <= 0:
                        raise TimeoutError("warm deadline")
                    if hasattr(credentials, "valid") and not bool(getattr(credentials, "valid")):
                        raise RuntimeError("warm-auth")
                finally:
                    headers.clear()
                    if session is not None:
                        try:
                            session.close()
                        except Exception:
                            pass

            return _await_cred()
        headers.clear()
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        if deadline - time.monotonic() <= 0:
            raise TimeoutError("warm deadline")
        if hasattr(credentials, "valid") and not bool(getattr(credentials, "valid")):
            raise RuntimeError("warm-auth")
        return None

    async def _warm_async(self, deadline: float, cred_coro: Any = None) -> None:
        with self._guard:
            if self._shut:
                raise RuntimeError("shut")
        if cred_coro is not None:
            await cred_coro
        if self._config.client_factory is None:
            if self._client is not None and not self._auth_warmed:
                try:
                    await self._close_client(self._client)
                except Exception:
                    pass
                self._client = None
            self._auth_warmed = True
        else:
            self._auth_warmed = True
        client = self._ensure_client()
        inner = getattr(client, "_client", None)
        transport = (
            getattr(inner, "_transport", None)
            or getattr(client, "_transport", None)
            or getattr(client, "transport", None)
        )
        channel = (
            getattr(transport, "grpc_channel", None)
            or getattr(transport, "_grpc_channel", None)
            or getattr(client, "grpc_channel", None)
            or getattr(client, "_grpc_channel", None)
            or getattr(client, "channel", None)
        )
        seen: set = set()
        for target in (client, transport, channel):
            if target is None or id(target) in seen:
                continue
            seen.add(id(target))
            for attr in ("warm", "channel_ready"):
                fn = getattr(target, attr, None)
                if not callable(fn):
                    continue
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("warm deadline")
                res = fn()
                if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                    await asyncio.wait_for(res, timeout=rem)
                if deadline - time.monotonic() <= 0:
                    raise TimeoutError("warm deadline")

    def warm(self, deadline: Optional[float] = None) -> None:
        if deadline is None:
            deadline = time.monotonic() + WARM_DEADLINE_DEFAULT
        if not isinstance(deadline, (int, float)):
            raise ValueError("deadline")
        with self._guard:
            if self._shut:
                raise RuntimeError("shut")
        if deadline - time.monotonic() <= 0 or not self._thread.is_alive():
            self._note("warm-timeout")
            raise TimeoutError("warm deadline")
        if self._config.client_factory is None and _speech_module() is None:
            self._note("sdk-missing")
            raise RuntimeError("sdk-missing")
        init_future: Any = None
        future: Any = None
        cred_coro: Any = None
        try:
            self._request_config(16000)
            if self._config.client_factory is None:
                if self._credentials is None:
                    from google.auth import default as adc_default

                    credentials, _ = adc_default(
                        scopes=[ADC_SCOPE], quota_project_id=self._config.quota_project
                    )
                    self._credentials = credentials
                cred_coro = self._warm_credentials_step(self._credentials, deadline)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("warm deadline")
                init_future = asyncio.run_coroutine_threadsafe(
                    self._init_client_async(), self._loop
                )
                client = init_future.result(timeout=remaining)
                creds = self._client_credentials(client)
                if creds is not None:
                    cred_coro = self._warm_credentials_step(creds, deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if cred_coro is not None and hasattr(cred_coro, "close"):
                    cred_coro.close()
                raise TimeoutError("warm deadline")
            future = asyncio.run_coroutine_threadsafe(
                self._warm_async(deadline, cred_coro), self._loop
            )
            future.result(timeout=remaining)
        except (TimeoutError, asyncio.TimeoutError, concurrent.futures.TimeoutError):
            for pending in (init_future, future):
                if pending is not None and not pending.done():
                    try:
                        self._loop.call_soon_threadsafe(pending.cancel)
                    except RuntimeError:
                        pass
            self._note("warm-timeout")
            raise TimeoutError("warm deadline") from None
        except Exception:
            for pending in (init_future, future):
                if pending is not None and not pending.done():
                    try:
                        self._loop.call_soon_threadsafe(pending.cancel)
                    except RuntimeError:
                        pass
            self._note("warm-failed")
            raise RuntimeError("warm failed") from None

    def _build_client(self, credentials: Any) -> Any:
        from google.cloud import speech_v1
        from google.cloud.speech_v1.services.speech.transports.grpc_asyncio import (
            SpeechGrpcAsyncIOTransport,
        )

        channel = SpeechGrpcAsyncIOTransport.create_channel(
            API_ENDPOINT,
            credentials=credentials,
            quota_project_id=self._config.quota_project,
            options=list(GRPC_CHANNEL_OPTIONS),
        )
        transport = SpeechGrpcAsyncIOTransport(
            host=API_ENDPOINT,
            quota_project_id=self._config.quota_project,
            channel=channel,
        )
        return speech_v1.SpeechAsyncClient(transport=transport)

    async def _supervise(self, run: _Run) -> None:
        while await self._wait_for_pcm(run):
            with run.lock:
                run.generation += 1
                generation = run.generation
                run.sent_samples = 0
                run.spans = []
                run.wall_start = self._clock()
                if run.source_base == 0 and run.next_offset is not None:
                    run.source_base = run.next_offset
            if await self._run_rpc(run, generation, self._config.attempt_audio_seconds) != "roll":
                return

    async def _run_rpc(self, run: _Run, generation: int, attempt: int) -> str:
        pending = self._loop.run_in_executor(self._acct, self._budget.reserve, attempt)
        reservation = None
        try:
            try:
                reservation = await asyncio.shield(pending)
            except asyncio.CancelledError:
                try:
                    reservation = await pending
                except Exception as exc:
                    self._note_rpc_exc("reserve", exc)
                raise
            except BudgetExhaustedError:
                self._notify_failure(run, FAIL_BUDGET)
                self._note("budget-refused")
                return "failed"
            except BudgetError:
                self._notify_failure(run, FAIL_PROVIDER)
                self._note("budget-refused")
                return "failed"
            except Exception as exc:
                self._note_rpc_exc("reserve", exc)
                self._notify_failure(run, FAIL_PROVIDER)
                return "failed"
            with run.lock:
                if run.closed or run.failed or run.emit_cancelled or run.cancelled.is_set():
                    return "closed"
            return await self._stream_rpc(run, generation, attempt)
        finally:
            if reservation is not None:
                with run.lock:
                    sent_seconds = (run.sent_samples + run.sample_rate - 1) // run.sample_rate
                settlement = self._loop.run_in_executor(
                    self._acct, self._budget.settle, reservation, sent_seconds,
                )
                try:
                    try:
                        await asyncio.shield(settlement)
                    except asyncio.CancelledError:
                        await settlement
                        raise
                except Exception as exc:
                    self._note_rpc_exc("settle", exc)

    async def _stream_rpc(self, run: _Run, generation: int, attempt: int) -> str:
        try:
            client = await self._fresh_client()
        except Exception:
            self._note("client-unavailable")
            self._notify_failure(run, FAIL_PROVIDER)
            return "failed"
        outcome: Dict[str, Any] = {"state": "ok"}
        rpc_finished = asyncio.Event()

        async def requests():
            try:
                config = self._request_config(run.sample_rate, run.key.speech_language)
            except Exception:
                outcome["state"] = "config-error"
                return
            yield config
            chunk_size = chunk_bytes_for(run.sample_rate)
            audio_limit = int(min(ROLL_AUDIO_SEC, float(attempt)) * run.sample_rate)
            due: Optional[float] = None
            while True:
                with run.lock:
                    closed = run.closed
                    failed = run.failed
                    cancelled_flag = run.emit_cancelled
                    try:
                        dead = bool(run.cancelled.is_set())
                    except Exception:
                        dead = False
                if rpc_finished.is_set() or closed or failed or cancelled_flag or dead:
                    return
                frame, gap = await self._next_frame(run, rpc_finished)
                if frame is None:
                    return
                if gap == "skipped":
                    self._count_late_loss(run)
                    gap = None
                if gap == "late":
                    outcome["state"] = self._late_roll(run, outcome)
                    return
                if gap is not None:
                    outcome["state"] = "gap:" + gap
                    return
                if generation != run.generation:
                    with run.lock:
                        self._carry_from(run, frame, 0)
                    return
                if due is None:
                    due = self._clock()
                pieces = split_frame(frame.pcm, chunk_size)
                base = frame.sample_offset
                at = 0
                for piece in pieces:
                    samples = len(piece) // 2
                    with run.lock:
                        stale = (rpc_finished.is_set() or generation != run.generation or run.failed
                                 or run.closed or run.emit_cancelled)
                        remaining = audio_limit - run.sent_samples
                        if not stale and remaining <= 0:
                            self._carry_from(run, frame, at)
                            outcome["state"] = "roll"
                            return
                    if stale:
                        return
                    now = self._clock()
                    if now - (due + min(samples, remaining) / run.sample_rate) > LATE_SEC:
                        with run.lock:
                            backlog = self._drop_to_newest_locked(run)
                        if backlog:
                            outcome["state"] = self._late_roll(run, outcome)
                            return
                        due = now
                    while due > now:
                        with run.lock:
                            if (rpc_finished.is_set() or generation != run.generation
                                    or run.failed or run.closed or run.emit_cancelled):
                                return
                        if run.async_wake is None:
                            run.async_wake = asyncio.Event()
                        run.async_wake.clear()
                        with run.lock:
                            if (rpc_finished.is_set() or generation != run.generation
                                    or run.failed or run.closed or run.emit_cancelled):
                                return
                        now = self._clock()
                        if due <= now:
                            break
                        try:
                            await asyncio.wait_for(run.async_wake.wait(), timeout=due - now)
                        except asyncio.TimeoutError:
                            break
                        except asyncio.CancelledError:
                            raise
                        now = self._clock()
                    with run.lock:
                        stale = (rpc_finished.is_set() or generation != run.generation or run.failed
                                 or run.closed or run.emit_cancelled)
                        take = samples
                        if not stale:
                            remaining = audio_limit - run.sent_samples
                            if remaining <= 0:
                                self._carry_from(run, frame, at)
                                outcome["state"] = "roll"
                                return
                            if take > remaining:
                                take = remaining
                            if not self._register_span(run, frame.seq, base + at, base + at + take):
                                self._carry_from(run, frame, at)
                                outcome["state"] = "roll"
                                return
                            run.sent_samples += take
                            sent = run.sent_samples
                            if sent >= LATE_RECOVER_SEC * run.sample_rate:
                                run.late_rolls = 0
                                run.late_loss = False
                    if stale:
                        return
                    prefix = piece if take == samples else piece[:take * 2]
                    due += take / run.sample_rate
                    wall = self._clock() - run.wall_start
                    limit = min(ROLL_AUDIO_SEC, float(self._config.attempt_audio_seconds))
                    if take < samples or sent / run.sample_rate >= limit or wall >= min(ROLL_WALL_SEC, float(self._config.attempt_audio_seconds)):
                        yield self._request_audio(prefix)
                        with run.lock:
                            self._carry_from(run, frame, at + take)
                        outcome["state"] = "roll"
                        return
                    at += take
                    yield self._request_audio(prefix)

        connect_task = self._loop.create_task(
            client.streaming_recognize(requests=requests(), retry=None, timeout=RPC_TIMEOUT)
        )
        with run.lock:
            run.connect_task = connect_task
            abort_connect = run.closed or run.failed or run.emit_cancelled
            if not abort_connect:
                try:
                    abort_connect = bool(run.cancelled.is_set())
                except Exception:
                    abort_connect = False
        if abort_connect:
            connect_task.cancel()
        try:
            call = await connect_task
        except asyncio.CancelledError:
            with run.lock:
                closed = run.closed or run.emit_cancelled
                if not closed:
                    try:
                        closed = bool(run.cancelled.is_set())
                    except Exception:
                        closed = False
            rpc_finished.set()
            if closed:
                return "closed"
            return "failed"
        except Exception as exc:
            rpc_finished.set()
            self._note_rpc_exc("connect", exc)
            self._notify_failure(run, FAIL_PROVIDER)
            return "failed"
        finally:
            with run.lock:
                if run.connect_task is connect_task:
                    run.connect_task = None
        with run.lock:
            run.active_call = call
            abort_call = run.closed or run.failed or run.emit_cancelled
            if not abort_call:
                try:
                    abort_call = bool(run.cancelled.is_set())
                except Exception:
                    abort_call = False
        if abort_call:
            self._start_call_cancel(run, call)
        exhausted = False
        try:
            async for response in call:
                with run.lock:
                    if generation != run.generation or run.failed or run.closed or run.emit_cancelled:
                        break
                    try:
                        dead = bool(run.cancelled.is_set())
                    except Exception:
                        dead = False
                    if dead:
                        break
                action = self._map_response(run, generation, response)
                if action == "failed":
                    return "failed"
                if action == "roll":
                    outcome["state"] = "roll"
                    break
            else:
                exhausted = True
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(self._drain(call), timeout=DRAIN_SEC)
            except Exception:
                pass
            with run.lock:
                closed = run.closed
            if closed and outcome.get("state") != "roll":
                return "closed"
            return "failed"
        except Exception as exc:
            self._note_rpc_exc("iter", exc)
            self._notify_failure(run, FAIL_PROVIDER)
            return "failed"
        finally:
            rpc_finished.set()
            with run.lock:
                if run.active_call is call:
                    run.active_call = None
            cancel_task = self._start_call_cancel(run, call)
            if cancel_task is not None:
                try:
                    await cancel_task
                except Exception:
                    pass
        state = outcome.get("state", "ok")
        if state == "config-error":
            self._note("sdk-missing")
            self._notify_failure(run, FAIL_PROVIDER)
            return "failed"
        if state == "pressure":
            self._notify_failure(run, FAIL_INPUT_PRESSURE)
            return "failed"
        if isinstance(state, str) and state.startswith("gap:"):
            kind = state.split(":", 1)[1]
            if not exhausted:
                try:
                    await asyncio.wait_for(self._drain(call), timeout=DRAIN_SEC)
                except Exception:
                    pass
            with run.lock:
                has_partial = self._has_partial(run)
                if run.carry is not None:
                    run.source_base = run.carry.sample_offset
                elif run.next_offset is not None:
                    run.source_base = run.next_offset
            self._notify_boundary(run, count_loss=(kind == "seq" or bool(outcome.get("count_loss"))))
            with run.lock:
                if run.closed or run.failed or run.emit_cancelled:
                    return "closed"
            return "roll"
        if state == "roll":
            if not exhausted:
                try:
                    await asyncio.wait_for(self._drain(call), timeout=DRAIN_SEC)
                except Exception:
                    pass
            with run.lock:
                has_partial = self._has_partial(run)
                if run.carry is not None:
                    run.source_base = run.carry.sample_offset
                elif run.next_offset is not None:
                    run.source_base = run.next_offset
            self._notify_boundary(run, count_loss=bool(has_partial))
            with run.lock:
                if run.closed or run.failed or run.emit_cancelled:
                    return "closed"
            return "roll"
        with run.lock:
            closed = run.closed
            failed = run.failed
        if closed and not failed:
            return "closed"
        if failed:
            return "failed"
        with run.lock:
            if run.carry is not None or run.queue:
                return "roll"
            return "closed"

    async def _wait_for_pcm(self, run: _Run, rpc_finished: asyncio.Event | None = None) -> bool:
        idle_at = time.monotonic() + PCM_IDLE_SEC
        wake = run.async_wake
        while rpc_finished is None or not rpc_finished.is_set():
            wake.clear()
            with run.lock:
                if run.closed or run.failed or run.emit_cancelled or run.cancelled.is_set():
                    return False
                if run.carry is not None or run.queue:
                    return True
                remaining = idle_at - time.monotonic()
                if remaining <= 0:
                    run.closed = True
                    return False
            try:
                await asyncio.wait_for(wake.wait(), timeout=min(remaining, 0.05))
            except asyncio.TimeoutError:
                pass

        return False

    async def _next_frame(self, run: _Run, rpc_finished: asyncio.Event) -> tuple:
        if not await self._wait_for_pcm(run, rpc_finished):
            return None, None
        with run.lock:
            if run.carry is not None:
                frame = run.carry
                run.carry = None
                return frame, None
        skipped = False
        late_after = LATE_SEC + chunk_bytes_for(run.sample_rate) // 2 / run.sample_rate
        while True:
            with run.lock:
                if not run.queue:
                    return None, None
                lag = run.queue[0][1]
                run.lag_floor = min(run.lag_floor, lag)
                if lag - run.lag_floor <= late_after:
                    break
                if self._caught_up_locked(run, lag):
                    stale, _ = run.queue.popleft()
                    run.queue_bytes -= len(stale.pcm)
                    skipped = True
                    continue
            settled = await self._settle(run, lag, rpc_finished)
            if settled is None:
                return None, None
            if not settled:
                with run.lock:
                    run.lag_floor = lag
        with run.lock:
            frame, _ = run.queue.popleft()
            run.queue_bytes -= len(frame.pcm)
            gap = None
            if run.next_seq is None:
                run.source_base = frame.sample_offset
                run.final_end = frame.sample_offset
            elif skipped and run.sent_samples == 0:
                run.source_base = frame.sample_offset
            elif skipped:
                gap = "late"
            elif frame.sample_offset != run.next_offset:
                gap = "sample"
            elif frame.seq != run.next_seq:
                gap = "seq"
            run.next_seq = frame.seq + 1
            run.next_offset = frame.sample_offset + len(frame.pcm) // 2
            if gap is not None:
                run.carry = frame
            elif skipped:
                gap = "skipped"
            return frame, gap

    @staticmethod
    def _caught_up_locked(run: _Run, lag: float) -> bool:
        return any(newer < lag - SETTLE_SEC for _, newer in list(run.queue)[1:])

    async def _settle(self, run: _Run, lag: float, rpc_finished: asyncio.Event) -> Optional[bool]:
        until = time.monotonic() + SETTLE_SEC
        wake = run.async_wake
        while not rpc_finished.is_set():
            wake.clear()
            with run.lock:
                if run.closed or run.failed or run.emit_cancelled or not run.queue:
                    return None
                if self._caught_up_locked(run, lag):
                    return True
            remaining = until - time.monotonic()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(wake.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass
        return None

    def _drop_to_newest_locked(self, run: _Run) -> bool:
        if not run.queue:
            return False
        newest = run.queue.pop()
        run.queue.clear()
        run.queue.append(newest)
        run.queue_bytes = len(newest[0].pcm)
        run.next_seq = newest[0].seq
        run.next_offset = newest[0].sample_offset
        return True

    def _count_late_loss(self, run: _Run) -> None:
        with run.lock:
            first = not run.late_loss
            run.late_loss = True
        if first:
            self._notify_boundary(run, count_loss=True)

    def _late_roll(self, run: _Run, outcome: Dict[str, Any]) -> str:
        with run.lock:
            run.late_rolls += 1
            if run.late_rolls > LATE_ROLLS_MAX:
                return "pressure"
            outcome["count_loss"] = not run.late_loss
            run.late_loss = True
        return "gap:late"

    async def _drain(self, call: Any) -> None:
        try:
            async for _ in call:
                pass
        except Exception:
            pass

    def _register_span(self, run: _Run, seq: int, start: int, end: int) -> bool:
        if len(run.spans) >= SPAN_MAX:
            return False
        run.spans.append((seq, start, end))
        return True

    def _carry_from(self, run: _Run, frame: AcceptedPCM, consumed: int) -> None:
        total = len(frame.pcm) // 2
        if consumed < 0:
            consumed = 0
        if consumed >= total:
            run.carry = None
            return
        run.carry = AcceptedPCM(
            key=frame.key,
            seq=frame.seq,
            sample_offset=frame.sample_offset + consumed,
            sample_rate=frame.sample_rate,
            pcm=frame.pcm[consumed * 2:],
        )

    def _has_partial(self, run: _Run) -> bool:
        return run.rev > 0

    def _request_config(self, sample_rate: int, speech_language: str = "ko") -> Any:
        settings = _recognition_settings(speech_language)
        module = _speech_module()
        if module is not None:
            recognition = module.RecognitionConfig(
                encoding=module.RecognitionConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=sample_rate,
                use_enhanced=False,
                max_alternatives=1,
                enable_automatic_punctuation=True,
                **settings,
            )
            streaming = module.StreamingRecognitionConfig(
                config=recognition, interim_results=True, single_utterance=False
            )
            return module.StreamingRecognizeRequest(streaming_config=streaming)
        return _LocalRequest(
            streaming_config=SimpleNamespace(
                config=SimpleNamespace(
                    encoding="LINEAR16",
                    sample_rate_hertz=sample_rate,
                    use_enhanced=False,
                    max_alternatives=1,
                    enable_automatic_punctuation=True,
                    **settings,
                ),
                interim_results=True,
                single_utterance=False,
            )
        )

    def _request_audio(self, piece: bytes) -> Any:
        module = _speech_module()
        if module is not None:
            return module.StreamingRecognizeRequest(audio_content=piece)
        return _LocalRequest(audio_content=bytes(piece))

    def _nanos(self, value: Any) -> int:
        if isinstance(value, datetime.timedelta):
            return ((value.days * 86400 + value.seconds) * 1_000_000_000
                    + value.microseconds * 1000)
        seconds = getattr(value, "seconds", 0) or 0
        nanos = getattr(value, "nanos", 0) or 0
        try:
            seconds = int(seconds)
        except Exception:
            seconds = 0
        try:
            nanos = int(nanos)
        except Exception:
            nanos = 0
        return seconds * 1_000_000_000 + nanos

    def _map_response(self, run: _Run, generation: int, response: Any) -> str:
        try:
            results = list(getattr(response, "results", []) or [])
        except Exception:
            self._notify_failure(run, FAIL_INVALID)
            return "failed"
        if not results:
            return "ok"
        finals: List[Tuple[Any, int, str]] = []
        interims: List[Tuple[str, Any]] = []
        for item in results:
            try:
                alternatives = list(getattr(item, "alternatives", []) or [])
            except Exception:
                self._notify_failure(run, FAIL_INVALID)
                return "failed"
            if not alternatives:
                continue
            first = alternatives[0]
            text = getattr(first, "transcript", "")
            if not isinstance(text, str) or not text.strip():
                continue
            is_final = bool(getattr(item, "is_final", False))
            end = getattr(item, "result_end_time", None)
            if end is None:
                end = getattr(item, "result_end_offset", None)
            if is_final:
                finals.append((item, end, text))
            else:
                interims.append((text, end))
        for item, end, text in finals:
            code = self._apply_final(run, generation, item, end, text)
            if code != "ok":
                return code
        if interims:
            code = self._apply_interim(run, generation, interims)
            if code != "ok":
                return code
        return "ok"

    def _span_lookup(self, run: _Run, start: int, end: int) -> Optional[Tuple[int, int]]:
        first_seq: Optional[int] = None
        last_seq: Optional[int] = None
        for seq, span_start, span_end in run.spans:
            if span_start <= start < span_end and first_seq is None:
                first_seq = seq
            if span_start <= end - 1 < span_end:
                last_seq = seq
        if first_seq is None or last_seq is None:
            return None
        return first_seq, last_seq

    def _apply_final(self, run: _Run, generation: int, item: Any, end: Any, text: str) -> str:
        if len(text) > 2048:
            self._notify_failure(run, FAIL_LIMIT)
            return "failed"
        with run.lock:
            ended = run.closed or run.failed or run.emit_cancelled
            try:
                dead = bool(run.cancelled.is_set())
            except Exception:
                dead = False
            ended = ended or dead
        if ended:
            return "cancelled"
        rate = run.sample_rate
        if end is None:
            self._notify_failure(run, FAIL_INVALID)
            return "failed"
        try:
            total_nanos = self._nanos(end)
        except Exception:
            self._notify_failure(run, FAIL_INVALID)
            return "failed"
        local_end = (total_nanos * rate) // 1_000_000_000
        with run.lock:
            sent = run.sent_samples
            base = run.source_base
            final_mark = run.final_end
            next_id = run.next_id
            rev = run.rev
            history = list(run.finals)
        if local_end <= 0 or local_end > sent + 1:
            self._notify_failure(run, FAIL_INVALID)
            return "failed"
        if local_end > sent:
            local_end = sent
        source_end = base + local_end
        source_start = base + (final_mark - base if final_mark >= base else 0)
        for _, known_end, _, known_text in history:
            if known_end == source_end and known_text == text:
                return "ok"
            if known_end == source_end:
                self._notify_failure(run, FAIL_INVALID)
                return "failed"
        if source_end <= source_start:
            self._notify_failure(run, FAIL_INVALID)
            return "failed"
        if source_end <= final_mark:
            self._notify_failure(run, FAIL_INVALID)
            return "failed"
        found = self._span_lookup(run, source_start, source_end)
        if found is None:
            self._notify_failure(run, FAIL_INVALID)
            return "failed"
        first_seq, last_seq = found
        revision = rev + 1 if rev else 1
        segment = Segment(
            id=SegmentId(next_id), revision=SegmentRevision(revision),
            kind="final", text=text,
            first_seq=first_seq, last_seq=last_seq,
            start_sample=source_start, end_sample=source_end,
        )
        ok = self._emit_checked(run, segment)
        if not ok:
            with run.lock:
                cancelled = run.emit_cancelled
            if cancelled:
                return "cancelled"
            return "failed"
        with run.lock:
            if generation != run.generation:
                return "roll"
            run.finals.append((next_id, source_end, generation, text))
            while len(run.finals) > FINAL_HISTORY:
                run.finals.pop(0)
            run.next_id = next_id + 1
            run.rev = 0
            if source_end > run.final_end:
                run.final_end = source_end
        return "ok"

    def _apply_interim(self, run: _Run, generation: int, interims: List[Tuple[str, Any]]) -> str:
        combined = "".join(text for text, _ in interims)
        if not combined.strip():
            return "ok"
        if len(combined) > 2048:
            self._notify_failure(run, FAIL_LIMIT)
            return "failed"
        with run.lock:
            ended = run.closed or run.failed or run.emit_cancelled
            try:
                dead = bool(run.cancelled.is_set())
            except Exception:
                dead = False
            ended = ended or dead
        if ended:
            return "cancelled"
        rate = run.sample_rate
        with run.lock:
            next_id = run.next_id
            rev = run.rev + 1
            base = run.source_base
            final_mark = run.final_end
            sent = run.sent_samples
        source_start = base + (final_mark - base if final_mark >= base else 0)
        local: Optional[int] = None
        for _, end in interims:
            if end is None:
                self._notify_failure(run, FAIL_INVALID)
                return "failed"
            try:
                total_nanos = self._nanos(end)
            except Exception:
                self._notify_failure(run, FAIL_INVALID)
                return "failed"
            samples = (total_nanos * rate) // 1_000_000_000
            if samples <= 0 or samples > sent + 1:
                self._notify_failure(run, FAIL_INVALID)
                return "failed"
            if samples > sent:
                samples = sent
            if base + samples <= source_start or base + samples <= final_mark:
                self._notify_failure(run, FAIL_INVALID)
                return "failed"
            local = samples if local is None else max(local, samples)
        if local is None:
            self._notify_failure(run, FAIL_INVALID)
            return "failed"
        source_end = base + local
        found = self._span_lookup(run, source_start, source_end)
        if found is None:
            self._notify_failure(run, FAIL_INVALID)
            return "failed"
        first_seq, last_seq = found
        segment = Segment(
            id=SegmentId(next_id), revision=SegmentRevision(rev),
            kind="partial", text=combined,
            first_seq=first_seq, last_seq=last_seq,
            start_sample=source_start, end_sample=source_end,
        )
        ok = self._emit_checked(run, segment)
        if not ok:
            with run.lock:
                cancelled = run.emit_cancelled
            if cancelled:
                return "cancelled"
            return "failed"
        with run.lock:
            if generation == run.generation and next_id == run.next_id:
                run.rev = rev
        return "ok"

    def shutdown(self, *, deadline: float) -> None:
        with self._guard:
            self._shut = True
            current = list(self._runs.values())
            for run in current:
                with run.lock:
                    run.closed = True
        try:
            self._loop.call_soon_threadsafe(self._cancel_all)
        except RuntimeError:
            pass
        incomplete: List[str] = []
        for run in current:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if not run.done.is_set():
                    incomplete.append("run-pending")
                continue
            if not run.done.wait(timeout=remaining):
                incomplete.append("run-pending")
        try:
            client = self._client
            if client is not None and not self._client_closed:
                if "run-pending" in incomplete:
                    incomplete.append("transport-close")
                else:
                    if self._client_close_future is None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not self._thread.is_alive():
                            incomplete.append("transport-close")
                        else:
                            self._client_close_future = asyncio.run_coroutine_threadsafe(
                                self._close_client(client), self._loop
                            )
                    if self._client_close_future is not None:
                        remaining = max(0.0, deadline - time.monotonic())
                        try:
                            self._client_close_future.result(timeout=remaining)
                            self._client_closed = True
                            self._client_close_future = None
                        except concurrent.futures.TimeoutError:
                            incomplete.append("transport-close")
                        except Exception:
                            self._client_close_future = None
                            incomplete.append("transport-close")
        except Exception:
            incomplete.append("transport-close")
        if "run-pending" not in incomplete and "transport-close" not in incomplete:
            try:
                self._loop.call_soon_threadsafe(self._loop.stop)
            except RuntimeError:
                pass
            if self._thread.is_alive():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    incomplete.append("loop-thread")
                else:
                    self._thread.join(timeout=remaining)
                    if self._thread.is_alive():
                        incomplete.append("loop-thread")
            if not self._thread.is_alive() and not self._loop.is_closed():
                try:
                    self._loop.close()
                except Exception:
                    pass
        if "run-pending" not in incomplete:
            self._acct.shutdown(wait=False, cancel_futures=True)
        while "run-pending" not in incomplete:
            try:
                alive = [item for item in list(self._acct._threads) if item.is_alive()]
            except Exception:
                alive = []
            if not alive:
                break
            if time.monotonic() >= deadline:
                incomplete.append("accounting")
                break
            time.sleep(0.01)
        if incomplete:
            self._note("shutdown-incomplete")
            raise TimeoutError("caption-shutdown")

    def _cancel_all(self) -> None:
        for run in list(self._runs.values()):
            self._cancel_run(run)
        current = asyncio.current_task(loop=self._loop)
        for task in list(asyncio.all_tasks(self._loop)):
            if task is not current and task is not self._close_task and not task.cancelling():
                task.cancel()

    @staticmethod
    def _client_closer(client: Any) -> Any:
        inner = getattr(client, "_client", None)
        transport = getattr(inner, "_transport", None)
        if transport is not None:
            candidate = getattr(transport, "close", None)
            if callable(candidate):
                return candidate
        candidate = getattr(client, "close", None)
        return candidate if callable(candidate) else None

    async def _close_client(self, client: Any) -> None:
        self._close_task = asyncio.current_task(loop=self._loop)
        try:
            target = self._client_closer(client)
            if target is None:
                return
            result = target()
            if asyncio.iscoroutine(result) or asyncio.isfuture(result):
                await result
        finally:
            self._close_task = None

    def __del__(self) -> None:
        try:
            self._acct.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
