from __future__ import annotations

import hashlib
import logging
import secrets
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from dataclasses import field
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple, TypeVar

from realminute.caption_results import AcceptedPCM
from realminute.caption_results import Active
from realminute.caption_results import CaptionResults
from realminute.caption_results import Failed
from realminute.caption_results import Incarnation
from realminute.caption_results import ProviderBoundary
from realminute.caption_results import ProviderEvent
from realminute.caption_results import FAIL_REASONS
from realminute.caption_results import ProviderFailure
from realminute.caption_results import Refused
from realminute.caption_results import RunId
from realminute.caption_results import RunKey
from realminute.caption_results import Segment
from realminute.caption_results import SegmentId
from realminute.caption_results import SegmentRevision
from realminute.caption_results import Snapshot
from realminute.caption_results import SnapshotQuery
from realminute.caption_results import UnsupportedCaptionLanguage
from realminute.caption_results import viewer_revision
from realminute.caption_translate import TranslationJob
from realminute.caption_translate import TranslationJobKey
from realminute.caption_translate import TranslationOutcome
from realminute.caption_translate import normalize_target_language
from realminute.fields import is_whole_number

PCM_BODY_MAX = 48 * 1024
MIN_SAMPLE_RATE = 8000
MAX_SAMPLE_RATE = 96000
MAX_RUNS = 2
LEASE_SEC = 5.0
SEQ_MAX = 1000000
OFFSET_MAX = 2147483647
SOURCE_QUEUE_MAX = 4
CAPTION_WORKERS = 2
SWEEP_SEC = 0.25
PROVIDER_DEADLINE = 1.0
PROVIDER_CLOSE_DEADLINE = 0.25
SHUTDOWN_JOIN = 1.0
FED_SPAN_MAX = 64
SNAPSHOT_WAIT_SEC = 1.0
_View = TypeVar("_View")
_log = logging.getLogger(__name__)


class _Run:
    __slots__ = (
        "token", "session_id", "session", "revision", "principal",
        "sample_rate", "created_mono", "last_active_mono",
        "last_seq", "last_end", "frames", "samples", "sum_sq",
        "peak", "gaps", "skipped", "digest", "crossings", "last_value", "stream",
    )

    def __init__(self, token: str, session: Any, principal: str, sample_rate: int, revision: str) -> None:
        now = time.monotonic()
        self.token = token
        self.session_id = session.session_id
        self.session = session
        self.revision = revision
        self.principal = principal
        self.sample_rate = sample_rate
        self.created_mono = now
        self.last_active_mono = now
        self.last_seq: Optional[int] = None
        self.stream: object | None = None
        self.last_end = 0
        self.frames = 0
        self.samples = 0
        self.sum_sq = 0
        self.peak = 0
        self.gaps = 0
        self.skipped = 0
        self.digest = hashlib.sha256()
        self.crossings = 0
        self.last_value: Optional[int] = None


class _Cap:
    __slots__ = ("key", "results", "queue", "stream", "cancelled", "busy", "feeding",
                 "phase", "phase_deadline", "needs_open", "dead", "slot_held",
                 "fed", "fed_order", "ranges", "pause_ended_at", "sample_rate",
                 "close_retry_at", "calling")

    def __init__(self, key: RunKey, results: CaptionResults, pause_ended_at: Any, sample_rate: int) -> None:
        self.key = key
        self.results = results
        self.queue: Deque[AcceptedPCM] = deque()
        self.stream: Any = None
        self.cancelled = threading.Event()
        self.busy = False
        self.feeding = False
        self.phase: Optional[str] = None
        self.phase_deadline = 0.0
        self.needs_open = True
        self.dead = False
        self.slot_held = True
        self.fed: Dict[int, Tuple[int, int]] = {}
        self.fed_order: Deque[int] = deque()
        self.ranges: List[Tuple[int, int, int, int]] = []
        self.pause_ended_at = pause_ended_at
        self.sample_rate = sample_rate
        self.close_retry_at = 0.0
        self.calling = threading.Event()


def _refusal(session: Any, principal: str) -> Optional[str]:
    if session.metadata_damaged:
        return "caption-damaged"
    if getattr(session, "_retired", False) or not session.session_dir.is_dir():
        return "caption-retired"
    if session.status != "recording":
        return "caption-closed"
    if getattr(session, "backup_of", None):
        return "caption-backup"
    if not isinstance(session.owner, str) or not session.owner.strip():
        return "caption-unknown-owner"
    if session.owner != principal:
        return "caption-forbidden"
    return None


@dataclass
class CaptionInputReceiver:
    runs: Dict[str, _Run] = field(default_factory=dict)
    provider: Any = field(default=None)
    translator: Any = field(default=None)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _closed: bool = field(default=False, init=False)
    _caps: Dict[str, _Cap] = field(default_factory=dict, init=False)
    _snap_held: set = field(default_factory=set, init=False)
    _inflight: int = field(default=0, init=False)
    _shutdown_deadline: Optional[float] = field(default=None, init=False)

    def __post_init__(self) -> None:
        self._threads: List[threading.Thread] = []
        self._wake = threading.Event()
        self._updates = threading.Condition(self._lock)
        if self.provider is None:
            return
        for index in range(CAPTION_WORKERS):
            worker = threading.Thread(
                target=self._worker_loop, name="caption-worker-%d" % index, daemon=True
            )
            self._threads.append(worker)
            worker.start()
        sweep = threading.Thread(target=self._sweep_loop, name="caption-sweep", daemon=True)
        self._threads.append(sweep)
        sweep.start()

    def _settle_locked(self, token: str, cap: _Cap) -> None:
        if cap.busy or cap.stream is not None:
            return
        if cap.dead or cap.results.failed or self.runs.get(token) is None:
            if cap.slot_held:
                cap.slot_held = False
                self._inflight -= 1
        if self.runs.get(token) is None and cap.stream is None and not cap.slot_held:
            self._caps.pop(token, None)

    def _settle_call_locked(self, token: str, cap: _Cap) -> None:
        cap.busy = False
        cap.feeding = False
        cap.phase = None
        cap.calling.clear()
        self._settle_locked(token, cap)
        self._updates.notify_all()

    def _retire_locked(self, cap: _Cap) -> None:
        cap.dead = True
        self._updates.notify_all()

    def _drop_locked(self, token: str) -> None:
        self.runs.pop(token, None)
        cap = self._caps.get(token)
        if cap is None:
            self._snap_held.discard(token)
            return
        self._retire_locked(cap)
        cap.cancelled.set()
        cap.queue.clear()
        self._snap_held.discard(token)
        self._settle_locked(token, cap)

    def _expire_locked(self, now: float, purge_dead: bool = False) -> None:
        for token, run in list(self.runs.items()):
            if now - run.last_active_mono > LEASE_SEC:
                self._drop_locked(token)
            elif purge_dead:
                with run.session._lock:
                    if _refusal(run.session, run.principal) or run.session.note_revision != run.revision:
                        self._drop_locked(token)

    def _fence_locked(self, run: _Run, cap: _Cap, now: float) -> bool:
        if self._closed:
            return False
        if run.session is None:
            return False
        if now - run.last_active_mono > LEASE_SEC:
            return False
        with run.session._lock:
            if _refusal(run.session, run.principal):
                return False
            if run.session.note_revision != run.revision:
                return False
            if run.session.owner != run.principal:
                return False
            if run.session.paused_since is not None:
                return False
            if run.session.pause_ended_at != cap.pause_ended_at:
                return False
        return True

    def _close_deadline_locked(self, now: float) -> float:
        deadline = now + PROVIDER_CLOSE_DEADLINE
        if self._shutdown_deadline is not None:
            if self._shutdown_deadline <= now:
                return now
            deadline = min(deadline, self._shutdown_deadline)
        return deadline

    def _record_handoff_locked(self, cap: _Cap, frame: AcceptedPCM) -> None:
        cap.fed[frame.seq] = (frame.sample_offset, frame.sample_offset + len(frame.pcm) // 2)
        cap.fed_order.append(frame.seq)
        while len(cap.fed_order) > FED_SPAN_MAX:
            cap.fed.pop(cap.fed_order.popleft(), None)
        end = frame.sample_offset + len(frame.pcm) // 2
        if cap.ranges:
            first, last, start, stop = cap.ranges[-1]
            if frame.seq == last + 1 and frame.sample_offset == stop:
                cap.ranges[-1] = (first, frame.seq, start, end)
            else:
                cap.ranges.append((frame.seq, frame.seq, frame.sample_offset, end))
        else:
            cap.ranges.append((frame.seq, frame.seq, frame.sample_offset, end))
        while len(cap.ranges) > FED_SPAN_MAX:
            cap.ranges.pop(0)

    def _span_covered_locked(self, cap: _Cap, segment: Segment) -> bool:
        for first, last, start, stop in cap.ranges:
            if first <= segment.first_seq and segment.last_seq <= last \
                    and start <= segment.start_sample and segment.end_sample <= stop:
                return True
        return False

    def open(self, session: Any, principal: str, sample_rate: Any,
             *, relay_resume_id: Optional[str] = None, note_revision: Optional[str] = None) -> Tuple[bool, Dict[str, Any]]:
        if not isinstance(principal, str) or not principal.strip():
            return False, {"ok": False, "block": "caption-forbidden"}
        if not is_whole_number(sample_rate, MIN_SAMPLE_RATE, MAX_SAMPLE_RATE):
            return False, {"ok": False, "block": "caption-bad-rate"}
        with self._lock:
            if self._closed:
                return False, {"ok": False, "block": "caption-closed"}
            self._expire_locked(time.monotonic(), purge_dead=True)
            with session._lock:
                block = _refusal(session, principal)
                if block:
                    return False, {"ok": False, "block": block}
                if note_revision is not None and session.note_revision != note_revision:
                    return False, {"ok": False, "block": "caption-stale-run"}
                if relay_resume_id is not None:
                    if session.recording_relay != "cloud":
                        return False, {"ok": False, "block": "caption-bad-relay-resume"}
                    if session.paused_since is not None or session.relay_resume_id != relay_resume_id:
                        return False, {"ok": False, "block": "caption-resume-pending"}
                if any(run.session_id == session.session_id for run in self.runs.values()):
                    return False, {"ok": False, "block": "caption-run-exists"}
                if self.provider is not None:
                    if self._inflight >= MAX_RUNS:
                        return False, {"ok": False, "block": "caption-busy"}
                elif len(self.runs) >= MAX_RUNS:
                    return False, {"ok": False, "block": "caption-busy"}
                token = secrets.token_hex(16)
                run_revision = session.note_revision
                self.runs[token] = _Run(token, session, principal, sample_rate, run_revision)
                if self.provider is None:
                    return True, {"ok": True, "run": token, "sample_rate": sample_rate, "note_revision": run_revision}
                key = RunKey(
                    session_id=session.session_id,
                    incarnation=Incarnation(secrets.token_hex(16)),
                    run=RunId(token),
                    speech_language=getattr(session, "speech_language", "ko"),
                )
                self._caps[token] = _Cap(key, CaptionResults(key, sample_rate, wake=self._updates.notify_all),
                                         session.pause_ended_at, sample_rate)
                self._inflight += 1
                self._updates.notify_all()
        self._wake.set()
        return True, {"ok": True, "run": token, "sample_rate": sample_rate, "note_revision": run_revision}

    def set_translation(self, session: Any, principal: str, run: str,
                        target_language: Optional[str]) -> Tuple[bool, Dict[str, Any]]:
        if target_language is not None:
            if normalize_target_language(target_language) is None:
                return False, {"ok": False, "block": "caption-bad-language"}
        if target_language is not None and self.translator is None:
            return False, {"ok": False, "block": "caption-translation-disabled"}
        if not isinstance(principal, str) or not principal.strip():
            return False, {"ok": False, "block": "caption-forbidden"}
        if not isinstance(run, str) or not run:
            return False, {"ok": False, "block": "caption-stale-run"}
        translator = self.translator
        with self._lock:
            if self._closed:
                return False, {"ok": False, "block": "caption-disabled"}
            current = self.runs.get(run)
            cap = self._caps.get(run)
            if current is None or cap is None:
                return False, {"ok": False, "block": "caption-stale-run"}
            if current.principal != principal:
                return False, {"ok": False, "block": "caption-forbidden"}
            if current.session is not session or current.session_id != session.session_id:
                return False, {"ok": False, "block": "caption-stale-run"}
            if time.monotonic() - current.last_active_mono > LEASE_SEC:
                return False, {"ok": False, "block": "caption-stale-run"}
            if cap.dead or cap.results.failed:
                return False, {"ok": False, "block": "caption-stale-run"}
            with session._lock:
                if _refusal(session, current.principal):
                    self._retire_locked(cap)
                    return False, {"ok": False, "block": "caption-stale-run"}
                if session.note_revision != current.revision:
                    self._retire_locked(cap)
                    return False, {"ok": False, "block": "caption-stale-run"}
                if session.owner != current.principal:
                    self._retire_locked(cap)
                    return False, {"ok": False, "block": "caption-forbidden"}
                if session.paused_since is not None:
                    self._retire_locked(cap)
                    return False, {"ok": False, "block": "caption-stale-run"}
                if session.pause_ended_at != cap.pause_ended_at:
                    self._retire_locked(cap)
                    return False, {"ok": False, "block": "caption-stale-run"}
                state = cap.results.set_translation(target_language)
                self._updates.notify_all()
        if translator is not None:
            try:
                translator.cancel_run(run, before_generation=state.generation)
            except Exception:
                pass
        return True, {"ok": True, "translation": {"status": state.status,
                                                 "target_language": state.target_language,
                                                 "reason": state.reason}}

    def bind_stream(self, session: Any, principal: str, token: str, stream: object) -> Dict[str, Any]:
        with self._lock:
            self._expire_locked(time.monotonic())
            run = self.runs.get(token)
            if run is None:
                return {"block": "caption-unknown-run"}
            if run.principal != principal or run.session is not session:
                return {"block": "caption-stale-run"}
            with session._lock:
                block = _refusal(session, principal)
                if block:
                    return {"block": block}
                if session.note_revision != run.revision:
                    return {"block": "caption-stale-run"}
                run.stream = stream
                self._updates.notify_all()
                return {"sample_rate": run.sample_rate, "last_seq": run.last_seq}

    def _stream_can_accept_locked(self, token: str, stream: object) -> bool:
        run = self.runs.get(token)
        cap = self._caps.get(token)
        return (run is None or run.stream is not stream or cap is None or cap.dead
                or cap.results.failed or len(cap.queue) < SOURCE_QUEUE_MAX)

    def accept(self, session: Any, principal: str, token: Any, seq: Any,
                sample_offset: Any, sample_rate: Any, pcm: Any, *, stream: object | None = None) -> Tuple[bool, Dict[str, Any]]:
        if not isinstance(principal, str) or not principal.strip():
            return False, {"ok": False, "block": "caption-forbidden"}
        if not isinstance(token, str) or not token:
            return False, {"ok": False, "block": "caption-unknown-run"}
        if not is_whole_number(seq, 0, SEQ_MAX):
            return False, {"ok": False, "block": "caption-bad-seq"}
        if not is_whole_number(sample_offset, 0, OFFSET_MAX):
            return False, {"ok": False, "block": "caption-bad-offset"}
        if not is_whole_number(sample_rate, MIN_SAMPLE_RATE, MAX_SAMPLE_RATE):
            return False, {"ok": False, "block": "caption-bad-rate"}
        if not isinstance(pcm, (bytes, bytearray)) or len(pcm) == 0:
            return False, {"ok": False, "block": "caption-empty-pcm"}
        if len(pcm) > PCM_BODY_MAX:
            return False, {"ok": False, "block": "caption-oversize"}
        if len(pcm) % 2 != 0:
            return False, {"ok": False, "block": "caption-odd-pcm"}
        count = len(pcm) // 2
        values = struct.unpack("<%dh" % count, pcm)
        total = sum(value * value for value in values)
        peak = max(abs(value) for value in values)
        crossings = sum((a < 0) != (b < 0) for a, b in zip(values, values[1:]))
        frame = bytes(pcm)
        appended = False
        gap_log: Optional[Tuple[int, int, int]] = None
        with self._lock:
            if stream is not None and not self._updates.wait_for(
                    lambda: self._stream_can_accept_locked(token, stream), timeout=PROVIDER_DEADLINE):
                return False, {"ok": False, "block": "caption-stream-pressure"}
            self._expire_locked(time.monotonic())
            run = self.runs.get(token)
            if run is None:
                return False, {"ok": False, "block": "caption-unknown-run"}
            if run.principal != principal or run.session is not session:
                return False, {"ok": False, "block": "caption-stale-run"}
            if stream is not None and run.stream is not stream:
                return False, {"ok": False, "block": "caption-stale-run"}
            if sample_rate != run.sample_rate:
                return False, {"ok": False, "block": "caption-rate-changed"}
            with session._lock:
                block = _refusal(session, principal)
                if block:
                    return False, {"ok": False, "block": block}
                if session.note_revision != run.revision:
                    return False, {"ok": False, "block": "caption-stale-run"}
                if run.last_seq is not None and seq <= run.last_seq:
                    return False, {"ok": False, "block": "caption-seq-reuse"}
                if sample_offset < run.last_end:
                    return False, {"ok": False, "block": "caption-offset-reuse"}
                prev_end = run.last_end
                gap = sample_offset > prev_end
                if gap:
                    run.gaps += 1
                    run.skipped += sample_offset - prev_end
                elif run.last_value is not None:
                    crossings += (run.last_value < 0) != (values[0] < 0)
                run.last_value = values[-1]
                run.crossings += crossings
                run.last_seq = seq
                run.last_end = sample_offset + count
                run.last_active_mono = time.monotonic()
                run.frames += 1
                run.samples += count
                run.sum_sq += total
                run.peak = max(run.peak, peak)
                run.digest.update(pcm)
                reply = {"ok": True, "seq": seq, "samples": count,
                         "gap": gap, "frames": run.frames, "total_samples": run.samples,
                         "gaps": run.gaps, "skipped_samples": run.skipped}
                if self.provider is not None:
                    cap = self._caps.get(token)
                    if cap is not None and not cap.results.failed and not cap.dead:
                        if gap:
                            gap_log = (prev_end, sample_offset - prev_end, cap.results.note_gap())
                        if len(cap.queue) >= SOURCE_QUEUE_MAX:
                            cap.results.fail("input-pressure")
                            cap.results.drop_pending()
                            cap.queue.clear()
                        else:
                            cap.queue.append(
                                AcceptedPCM(
                                    key=cap.key,
                                    seq=seq,
                                    sample_offset=sample_offset,
                                    sample_rate=sample_rate,
                                    pcm=frame,
                                )
                            )
                            appended = True
        if gap_log is not None:
            _log.warning(
                "caption input gap run=%s source=offset-gap seq=%d offset=%d expected=%d skipped=%d input_gaps=%d",
                token[:8], seq, sample_offset, gap_log[0], gap_log[1], gap_log[2],
            )
        if appended:
            self._wake.set()
        return True, reply

    def _take(self, token: str) -> Optional[AcceptedPCM]:
        with self._lock:
            run = self.runs.get(token)
            cap = self._caps.get(token)
            if run is None or cap is None:
                return None
            if cap.stream is None or cap.feeding or cap.busy:
                return None
            if cap.results.failed or cap.dead:
                return None
            if not cap.queue:
                return None
            if not self._fence_locked(run, cap, time.monotonic()):
                self._retire_locked(cap)
                cap.queue.clear()
                self._settle_locked(token, cap)
                return None
            frame = cap.queue.popleft()
            self._updates.notify_all()
            self._record_handoff_locked(cap, frame)
            cap.feeding = True
            return frame

    def _claim(self) -> Optional[Tuple[str, str, _Cap, Any]]:
        with self._lock:
            now = time.monotonic()
            for token, cap in list(self._caps.items()):
                if cap.busy:
                    continue
                run = self.runs.get(token)
                if run is not None and not cap.dead and not cap.results.failed \
                        and self._fence_locked(run, cap, time.monotonic()):
                    now = time.monotonic()
                    if cap.needs_open:
                        cap.busy = True
                        cap.phase = "open"
                        cap.phase_deadline = now + PROVIDER_DEADLINE
                        cap.calling.set()
                        return ("open", token, cap, None)
                    if cap.stream is not None and not cap.feeding and cap.queue:
                        frame = cap.queue.popleft()
                        self._updates.notify_all()
                        self._record_handoff_locked(cap, frame)
                        cap.busy = True
                        cap.feeding = True
                        cap.phase = "feed"
                        cap.phase_deadline = now + PROVIDER_DEADLINE
                        cap.calling.set()
                        return ("feed", token, cap, frame)
                    continue
                if run is not None and not cap.dead and not cap.results.failed:
                    self._retire_locked(cap)
                cap.queue.clear()
                if cap.stream is not None:
                    if now < cap.close_retry_at:
                        self._settle_locked(token, cap)
                        continue
                    cap.busy = True
                    cap.phase = "close"
                    cap.phase_deadline = self._close_deadline_locked(time.monotonic())
                    return ("close", token, cap, cap.stream)
                self._settle_locked(token, cap)
            return None

    def _drained_locked(self) -> bool:
        for token, cap in self._caps.items():
            if cap.busy or cap.stream is not None:
                return False
            if cap.needs_open and self.runs.get(token) is not None:
                return False
        return True

    def _do_open(self, token: str, cap: _Cap) -> None:
        key = cap.key

        def emit(segment: Segment) -> bool:
            return self._publish(key, segment)

        def notify(event: ProviderEvent) -> bool:
            return self._provider_event(key, event)

        stream: Any = None
        failure: Optional[str] = None
        try:
            stream = self.provider.open(
                key,
                cap.sample_rate,
                emit,
                notify=notify,
                deadline=cap.phase_deadline,
                cancelled=cap.cancelled,
            )
        except TimeoutError:
            failure = "provider-timeout"
        except UnsupportedCaptionLanguage:
            failure = "unsupported-language"
        except Exception:
            failure = "provider-failed"
        cap.calling.clear()
        with self._lock:
            cap.needs_open = False
            run = self.runs.get(token)
            if run is not None and self._caps.get(token) is cap \
                    and not cap.dead and not cap.results.failed:
                fence_ok = self._fence_locked(run, cap, time.monotonic())
            else:
                fence_ok = False
            if failure is not None:
                cap.results.fail(failure)
            if stream is not None:
                cap.stream = stream
            if not fence_ok and not cap.results.failed:
                self._retire_locked(cap)
            self._settle_call_locked(token, cap)

    def _do_feed(self, token: str, cap: _Cap, frame: AcceptedPCM) -> None:
        stream = cap.stream
        failure: Optional[str] = None
        try:
            stream.feed(frame, deadline=cap.phase_deadline)
        except TimeoutError:
            failure = "provider-timeout"
        except Exception:
            failure = "provider-failed"
        cap.calling.clear()
        with self._lock:
            if failure is not None and not cap.results.failed:
                cap.results.fail(failure)
            self._settle_call_locked(token, cap)

    def _do_close(self, token: str, cap: _Cap, stream: Any) -> None:
        confirmed = False
        try:
            stream.close(deadline=cap.phase_deadline)
            confirmed = True
        except Exception:
            confirmed = False
        with self._lock:
            if confirmed:
                if cap.stream is stream:
                    cap.stream = None
                cap.close_retry_at = 0.0
            else:
                cap.close_retry_at = time.monotonic() + 0.25
            self._settle_call_locked(token, cap)

    def _publish(self, key: RunKey, segment: Segment) -> bool:
        changed = False
        job: Optional[TranslationJob] = None
        translator = self.translator
        with self._lock:
            run = self.runs.get(key.run)
            cap = self._caps.get(key.run)
            if run is None or cap is None:
                return False
            if cap.key != key:
                return False
            if cap.results.failed or cap.dead:
                return False
            with run.session._lock:
                if _refusal(run.session, run.principal):
                    self._retire_locked(cap)
                    changed = True
                    result = False
                elif run.session.note_revision != run.revision:
                    self._retire_locked(cap)
                    changed = True
                    result = False
                elif run.session.owner != run.principal:
                    self._retire_locked(cap)
                    changed = True
                    result = False
                elif run.session.paused_since is not None:
                    self._retire_locked(cap)
                    changed = True
                    result = False
                elif run.session.pause_ended_at != cap.pause_ended_at:
                    self._retire_locked(cap)
                    changed = True
                    result = False
                elif segment.kind == "final" and cap.results.has_final(segment):
                    result = False
                elif not self._span_covered_locked(cap, segment):
                    cap.results.fail("invalid-result")
                    changed = True
                    result = False
                else:
                    result = cap.results.apply(segment)
                    if not result:
                        changed = True
                    elif segment.kind == "final" and translator is not None:
                        tstate = cap.results.translation_state
                        if tstate.status in ("active", "degraded") and tstate.target_language:
                            if cap.results.mark_translation_pending(
                                segment.id, segment.revision,
                                tstate.target_language, tstate.generation,
                            ):
                                job = TranslationJob(
                                    key=TranslationJobKey(
                                        incarnation=str(key.incarnation),
                                        run=str(key.run),
                                        segment_id=int(segment.id),
                                        segment_revision=int(segment.revision),
                                        target_language=str(tstate.target_language),
                                        generation=int(tstate.generation),
                                    ),
                                    session_id=key.session_id,
                                    speech_language=key.speech_language,
                                    text=segment.text,
                                    enqueued_mono=time.monotonic(),
                                )
        if changed:
            self._wake.set()
        if job is not None and translator is not None:
            try:
                translator.submit(job, self._on_translation_outcome)
            except Exception:
                pass
        return result

    def _on_translation_outcome(self, outcome: TranslationOutcome) -> None:
        changed = False
        with self._lock:
            if self._closed:
                return
            run = self.runs.get(outcome.key.run)
            cap = self._caps.get(outcome.key.run)
            if run is None or cap is None:
                return
            if cap.dead or cap.results.failed:
                return
            if str(cap.key.incarnation) != outcome.key.incarnation:
                return
            with run.session._lock:
                if _refusal(run.session, run.principal):
                    self._retire_locked(cap)
                    return
                if run.session.note_revision != run.revision:
                    self._retire_locked(cap)
                    return
                if run.session.owner != run.principal:
                    self._retire_locked(cap)
                    return
                if run.session.paused_since is not None:
                    self._retire_locked(cap)
                    return
                if run.session.pause_ended_at != cap.pause_ended_at:
                    self._retire_locked(cap)
                    return
                changed = cap.results.apply_translation(
                    SegmentId(outcome.key.segment_id),
                    SegmentRevision(outcome.key.segment_revision),
                    outcome.key.target_language,
                    outcome.key.generation,
                    status=outcome.status,
                    text=outcome.text,
                    reason=outcome.reason,
                    run_status=outcome.run_status,
                    run_reason=outcome.run_reason,
                )
            if changed:
                self._updates.notify_all()

    def _provider_event(self, key: RunKey, event: ProviderEvent) -> bool:
        changed = False
        boundary_gaps: Optional[int] = None
        with self._lock:
            if self._closed:
                return False
            run = self.runs.get(key.run)
            cap = self._caps.get(key.run)
            if run is None or cap is None:
                return False
            if cap.key != key:
                return False
            if cap.results.failed or cap.dead:
                return False
            now = time.monotonic()
            if now - run.last_active_mono > LEASE_SEC:
                self._retire_locked(cap)
                return False
            with run.session._lock:
                if _refusal(run.session, run.principal):
                    self._retire_locked(cap)
                    result = False
                elif run.session.note_revision != run.revision:
                    self._retire_locked(cap)
                    result = False
                elif run.session.owner != run.principal:
                    self._retire_locked(cap)
                    result = False
                elif run.session.paused_since is not None:
                    self._retire_locked(cap)
                    result = False
                elif run.session.pause_ended_at != cap.pause_ended_at:
                    self._retire_locked(cap)
                    result = False
                elif isinstance(event, ProviderFailure):
                    reason = event.reason if event.reason in FAIL_REASONS else "provider-failed"
                    cap.results.fail(reason)
                    cap.results.drop_pending()
                    cap.queue.clear()
                    cap.cancelled.set()
                    changed = True
                    result = True
                elif isinstance(event, ProviderBoundary):
                    if cap.results.failed or cap.dead:
                        result = False
                    else:
                        if cap.results.snapshot(
                            SnapshotQuery(run=key.run, cursor=None)
                        ).partial is not None:
                            cap.results.drop_pending()
                            changed = True
                        if event.count_loss:
                            boundary_gaps = cap.results.note_gap()
                            changed = True
                        result = True
                else:
                    result = False
        if boundary_gaps is not None:
            _log.warning(
                "caption input gap run=%s source=provider-boundary input_gaps=%d",
                key.run[:8], boundary_gaps,
            )
        if changed:
            self._wake.set()
        return result

    def _worker_loop(self) -> None:
        while True:
            self._wake.wait(0.2)
            with self._lock:
                if self._closed and self._drained_locked():
                    return
            self._wake.clear()
            job = self._claim()
            if job is None:
                continue
            kind, token, cap, item = job
            try:
                if kind == "open":
                    self._do_open(token, cap)
                elif kind == "feed":
                    self._do_feed(token, cap, item)
                else:
                    self._do_close(token, cap, item)
            finally:
                self._wake.set()

    def _sweep_once(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._expire_locked(now, purge_dead=True)
            for token, cap in list(self._caps.items()):
                if cap.busy:
                    if cap.calling.is_set() and now > cap.phase_deadline:
                        if not cap.results.failed:
                            cap.results.fail("provider-timeout")
                    continue
                run = self.runs.get(token)
                if run is None:
                    cap.queue.clear()
                    self._settle_locked(token, cap)
                    continue
                if cap.dead or cap.results.failed:
                    if cap.stream is None:
                        self._settle_locked(token, cap)
                    continue
                if not self._fence_locked(run, cap, now):
                    self._retire_locked(cap)
                    cap.queue.clear()
                    self._settle_locked(token, cap)
        self._wake.set()

    def _sweep_loop(self) -> None:
        while not self._closed:
            self._wake.wait(SWEEP_SEC)
            if self._closed:
                return
            try:
                self._sweep_once()
            except Exception:
                pass

    def _await_snapshot(self, read: Callable[[], _View], unchanged: Callable[[_View], bool]) -> _View:
        deadline = time.monotonic() + SNAPSHOT_WAIT_SEC
        while True:
            view = read()
            remaining = deadline - time.monotonic()
            if self._closed or remaining <= 0 or not unchanged(view):
                return view
            self._updates.wait(remaining)

    def snapshot(self, session: Any, principal: str, query: SnapshotQuery,
                 *, wait: bool = False) -> Snapshot | Refused:
        if not isinstance(principal, str) or not principal.strip():
            return Refused(reason="forbidden")
        if self.provider is None:
            return Refused(reason="disabled")
        with self._lock:
            if not wait:
                return self._snapshot_locked(session, principal, query)
            cursor = query.cursor if query.cursor is not None else 0
            return self._await_snapshot(
                lambda: self._snapshot_locked(session, principal, query),
                lambda view: isinstance(view, Snapshot) and isinstance(view.state, Active) and view.cursor == cursor,
            )

    def _snapshot_locked(self, session: Any, principal: str, query: SnapshotQuery) -> Snapshot | Refused:
        if self._closed:
            return Refused(reason="disabled")
        run = self.runs.get(query.run)
        cap = self._caps.get(query.run)
        if run is None or cap is None:
            return Refused(reason="stale-run", retryable=True)
        if run.principal != principal:
            return Refused(reason="forbidden")
        if run.session is not session or run.session_id != session.session_id:
            return Refused(reason="stale-run")
        if time.monotonic() - run.last_active_mono > LEASE_SEC:
            return Refused(reason="stale-run", retryable=True)
        if cap.dead:
            return Refused(reason="stale-run")
        with session._lock:
            if (_refusal(session, run.principal)
                    or session.note_revision != run.revision
                    or session.paused_since is not None
                    or session.pause_ended_at != cap.pause_ended_at):
                self._retire_locked(cap)
                return Refused(reason="stale-run")
            return cap.results.snapshot(query)

    def viewer_snapshot(self, session: Any, *, after: str | None = None) -> Optional[Snapshot]:
        with self._lock:
            if after is None:
                return self._viewer_snapshot_locked(session)
            return self._await_snapshot(
                lambda: self._viewer_snapshot_locked(session),
                lambda view: viewer_revision(view) == after,
            )

    def _viewer_snapshot_locked(self, session: Any) -> Optional[Snapshot]:
        if self._closed:
            return None
        for token, run in self.runs.items():
            if run.session is not session:
                continue
            cap = self._caps.get(token)
            if cap is None or cap.dead or cap.results.failed:
                return None
            with session._lock:
                if (_refusal(session, run.principal)
                        or session.note_revision != run.revision
                        or session.paused_since is not None
                        or session.pause_ended_at != cap.pause_ended_at
                        or (session.recording_relay == "cloud" and (session.relay_progress or {}).get("sealed"))
                        or time.monotonic() - run.last_active_mono > LEASE_SEC):
                    return None
                return cap.results.snapshot(SnapshotQuery(run=token, cursor=None))
        return None

    def snapshot_slot_acquire(self, run: str) -> bool:
        with self._lock:
            if run in self._snap_held:
                return False
            self._snap_held.add(run)
            return True

    def snapshot_slot_release(self, run: str) -> None:
        with self._lock:
            self._snap_held.discard(run)

    def measure(self, token: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            run = self.runs.get(token)
            if run is None:
                return None
            return {
                "frames": run.frames,
                "samples": run.samples,
                "sum_sq": run.sum_sq,
                "peak": run.peak,
                "zero_crossings": run.crossings,
                "gaps": run.gaps,
                "skipped_samples": run.skipped,
                "last_seq": run.last_seq,
                "last_end": run.last_end,
                "sample_rate": run.sample_rate,
                "digest": run.digest.copy().hexdigest(),
            }

    def run_tokens(self) -> List[str]:
        with self._lock:
            self._expire_locked(time.monotonic())
            return sorted(self.runs.keys())

    def close(self, token: Any, principal: str, session_id: str) -> bool:
        if not isinstance(token, str) or not token:
            return False
        translator = self.translator
        with self._lock:
            run = self.runs.get(token)
            if run is None:
                return False
            if run.principal != principal or run.session_id != session_id:
                return False
            self._drop_locked(token)
        self._wake.set()
        if translator is not None:
            try:
                translator.cancel_run(token)
            except Exception:
                pass
        return True

    def close_all(self) -> int:
        translator = self.translator
        with self._lock:
            count = len(self.runs)
            tokens = list(self.runs.keys())
            for token in tokens:
                self._drop_locked(token)
        self._wake.set()
        if translator is not None:
            for token in tokens:
                try:
                    translator.cancel_run(token)
                except Exception:
                    pass
        return count

    def shutdown(self, *, deadline: Optional[float] = None) -> None:
        translator = self.translator
        with self._lock:
            self._closed = True
            self._updates.notify_all()
            if deadline is None:
                deadline = time.monotonic() + SHUTDOWN_JOIN
            self._shutdown_deadline = deadline
            tokens = list(self.runs.keys())
            for token in tokens:
                self._drop_locked(token)
            self._wake.set()
        for thread in self._threads:
            if thread is threading.current_thread():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
        if translator is not None:
            for token in tokens:
                try:
                    translator.cancel_run(token)
                except Exception:
                    pass
            try:
                translator.shutdown(deadline=deadline)
            except Exception:
                pass
