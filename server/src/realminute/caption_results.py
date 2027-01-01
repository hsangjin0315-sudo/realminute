from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Callable, Dict, List, Literal, NewType, Optional, Protocol, Tuple, Union

from realminute.caption_translate import normalize_target_language
from realminute.fields import is_whole_number

RunId = NewType("RunId", str)
Incarnation = NewType("Incarnation", str)
SegmentId = NewType("SegmentId", int)
SegmentRevision = NewType("SegmentRevision", int)
Cursor = NewType("Cursor", int)

CURSOR_MAX = 2 ** 53 - 1
SEGMENT_TEXT_MAX = 2048
SNAPSHOT_TEXT_MAX = 8192
MAX_FINALS = 3
SEQ_MAX = 1000000
OFFSET_MAX = 2147483647
MIN_SAMPLE_RATE = 8000
MAX_SAMPLE_RATE = 96000

FAIL_REASONS = (
    "input-pressure",
    "provider-timeout",
    "provider-failed",
    "invalid-result",
    "result-limit",
    "budget-exhausted",
    "unsupported-language",
)

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunKey:
    session_id: str
    incarnation: Incarnation
    run: RunId
    speech_language: str = "ko"


@dataclass(frozen=True)
class AcceptedPCM:
    key: RunKey
    seq: int
    sample_offset: int
    sample_rate: int
    pcm: bytes


@dataclass(frozen=True)
class Segment:
    id: SegmentId
    revision: SegmentRevision
    kind: Literal["partial", "final"]
    text: str
    first_seq: int
    last_seq: int
    start_sample: int
    end_sample: int


@dataclass(frozen=True)
class Active:
    input_gaps: int


@dataclass(frozen=True)
class Failed:
    reason: str
    input_gaps: int


@dataclass(frozen=True)
class SnapshotQuery:
    run: RunId
    cursor: Optional[Cursor]


@dataclass(frozen=True)
class SegmentTranslation:
    target_language: str
    status: Literal["pending", "translated", "unavailable"]
    text: Optional[str] = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class TranslationRunState:
    status: Literal["off", "active", "degraded", "halted"] = "off"
    target_language: Optional[str] = None
    generation: int = 0
    reason: Optional[str] = None


@dataclass(frozen=True)
class Snapshot:
    key: RunKey
    sample_rate: int
    cursor: Cursor
    reset: bool
    evicted_through: Cursor
    state: object
    finals: Tuple[Segment, ...]
    partial: Optional[Segment]
    translation: TranslationRunState = TranslationRunState()
    translations: Tuple[Tuple[SegmentId, SegmentRevision, SegmentTranslation], ...] = ()


def viewer_revision(snapshot: Snapshot | None) -> str:
    if snapshot is None or (not snapshot.finals and snapshot.partial is None and snapshot.state == Active(0)):
        return "none"
    return hashlib.sha256(f"{snapshot.key.incarnation}.{snapshot.cursor}".encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Refused:
    reason: str
    retryable: bool = False


@dataclass(frozen=True)
class ProviderFailure:
    reason: str


@dataclass(frozen=True)
class ProviderBoundary:
    count_loss: bool


ProviderEvent = Union[ProviderFailure, ProviderBoundary]


class UnsupportedCaptionLanguage(ValueError):
    pass


class CaptionStream(Protocol):
    def feed(self, frame: AcceptedPCM, *, deadline: float) -> None:
        ...

    def close(self, *, deadline: float) -> None:
        ...


def _valid_text(text: object) -> bool:
    if not isinstance(text, str):
        return False
    if not text or not text.strip():
        return False
    if len(text) > SEGMENT_TEXT_MAX:
        return False
    for char in text:
        code = ord(char)
        if code < 32 and char not in ("\t", "\n"):
            return False
        if code == 127:
            return False
    return True


def _valid_span(segment: Segment) -> bool:
    if segment.kind not in ("partial", "final"):
        return False
    if not is_whole_number(segment.id, 1, CURSOR_MAX):
        return False
    if not is_whole_number(segment.revision, 1, CURSOR_MAX):
        return False
    if not is_whole_number(segment.first_seq, 0, SEQ_MAX):
        return False
    if not is_whole_number(segment.last_seq, 0, SEQ_MAX):
        return False
    if segment.first_seq > segment.last_seq:
        return False
    if not is_whole_number(segment.start_sample, 0, OFFSET_MAX):
        return False
    if not is_whole_number(segment.end_sample, 0, OFFSET_MAX):
        return False
    if segment.start_sample >= segment.end_sample:
        return False
    return _valid_text(segment.text)


class CaptionResults:
    def __init__(self, key: RunKey, sample_rate: int, *, wake: Callable[[], None] | None = None) -> None:
        if not isinstance(key.session_id, str) or not key.session_id:
            raise ValueError("key")
        if not isinstance(key.incarnation, str) or not key.incarnation:
            raise ValueError("key")
        if not isinstance(key.run, str) or not key.run:
            raise ValueError("key")
        if not is_whole_number(sample_rate, MIN_SAMPLE_RATE, MAX_SAMPLE_RATE):
            raise ValueError("sample_rate")
        self._key = RunKey(
            session_id=key.session_id,
            incarnation=Incarnation(str(key.incarnation)),
            run=RunId(str(key.run)),
            speech_language=key.speech_language,
        )
        self._sample_rate = sample_rate
        self._cursor = 0
        self._evicted_through = 0
        self._finals: List[Tuple[Segment, int]] = []
        self._partial: Optional[Segment] = None
        self._next_id = 1
        self._through = 0
        self._gaps = 0
        self._state: object = Active(input_gaps=0)
        self._wake = wake
        self._translation_state = TranslationRunState()
        self._translations: Dict[Tuple[SegmentId, SegmentRevision], SegmentTranslation] = {}

    @property
    def failed(self) -> bool:
        return isinstance(self._state, Failed)

    @property
    def translation_state(self) -> TranslationRunState:
        return self._translation_state

    def set_translation(self, target_language: Optional[str]) -> TranslationRunState:
        if target_language is None:
            state = TranslationRunState(
                status="off",
                target_language=None,
                generation=self._translation_state.generation + 1,
                reason=None,
            )
        elif normalize_target_language(target_language) is not None:
            state = TranslationRunState(
                status="active",
                target_language=target_language,
                generation=self._translation_state.generation + 1,
                reason=None,
            )
        else:
            raise ValueError("target_language")
        self._translations.clear()
        self._translation_state = state
        self._bump()
        return self._translation_state

    def mark_translation_pending(
        self,
        seg_id: SegmentId,
        seg_rev: SegmentRevision,
        target_language: str,
        generation: int,
    ) -> bool:
        current = self._translation_state
        if current.status not in ("active", "degraded"):
            return False
        if current.target_language != target_language or current.generation != generation:
            return False
        found = False
        for known, _at in self._finals:
            if known.id == seg_id and known.revision == seg_rev:
                found = True
                break
        if not found:
            return False
        self._translations[(seg_id, seg_rev)] = SegmentTranslation(
            target_language=target_language,
            status="pending",
        )
        return True

    def apply_translation(
        self,
        seg_id: SegmentId,
        seg_rev: SegmentRevision,
        target_language: str,
        generation: int,
        *,
        status: Literal["translated", "unavailable"],
        text: Optional[str] = None,
        reason: Optional[str] = None,
        run_status: Optional[Literal["active", "degraded", "halted"]] = None,
        run_reason: Optional[str] = None,
    ) -> bool:
        current = self._translation_state
        if current.generation != generation or current.target_language != target_language:
            return False
        next_state: Optional[TranslationRunState] = None
        if run_status == "halted":
            if current.status != "halted":
                next_state = TranslationRunState(
                    status="halted",
                    target_language=current.target_language,
                    generation=current.generation,
                    reason=run_reason,
                )
        elif run_status == "degraded":
            if current.status != "halted" and current.status != "degraded":
                next_state = TranslationRunState(
                    status="degraded",
                    target_language=current.target_language,
                    generation=current.generation,
                    reason=run_reason,
                )
            elif current.status == "degraded" and run_reason != current.reason:
                next_state = TranslationRunState(
                    status="degraded",
                    target_language=current.target_language,
                    generation=current.generation,
                    reason=run_reason,
                )
        elif run_status == "active":
            if current.status == "degraded":
                next_state = TranslationRunState(
                    status="active",
                    target_language=current.target_language,
                    generation=current.generation,
                    reason=None,
                )
        present = False
        for known, _at in self._finals:
            if known.id == seg_id and known.revision == seg_rev:
                present = True
                break
        if not present:
            if next_state is not None and next_state.status == "halted":
                self._translation_state = next_state
                self._bump()
                return True
            return False
        if next_state is not None:
            self._translation_state = next_state
        if status == "translated":
            if not _valid_text(text):
                status = "unavailable"
                text = None
                if reason is None:
                    reason = "invalid-response"
        if status == "translated":
            entry = SegmentTranslation(
                target_language=target_language,
                status=status,
                text=text,
                reason=reason,
            )
        else:
            entry = SegmentTranslation(
                target_language=target_language,
                status="unavailable",
                text=None,
                reason=reason,
            )
        self._translations[(seg_id, seg_rev)] = entry
        self._bump()
        return True

    def _bump(self) -> bool:
        if self._wake is not None:
            self._wake()
        if self._cursor >= CURSOR_MAX:
            self._enter_failed("result-limit")
            return False
        self._cursor += 1
        return True

    def _fail(self, reason: str) -> None:
        if isinstance(self._state, Failed):
            self._state = Failed(reason=str(self._state.reason), input_gaps=self._gaps)
            return
        if reason not in FAIL_REASONS:
            reason = "provider-failed"
        self._enter_failed(reason)
        self._bump()

    def _enter_failed(self, reason: str) -> None:
        if not isinstance(self._state, Failed):
            _log.warning("caption run failed run=%s reason=%s input_gaps=%d",
                         self._key.run[:8], reason, self._gaps)
        self._state = Failed(reason=reason, input_gaps=self._gaps)

    def fail(self, reason: str) -> None:
        self._fail(reason)

    def note_gap(self) -> int:
        self._gaps += 1
        if isinstance(self._state, Failed):
            self._state = Failed(reason=str(self._state.reason), input_gaps=self._gaps)
        else:
            self._state = Active(input_gaps=self._gaps)
        self._bump()
        return self._gaps

    def drop_pending(self) -> None:
        if self._partial is not None:
            self._partial = None
            self._bump()

    def has_final(self, segment: Segment) -> bool:
        for known, _at in self._finals:
            if segment == known:
                return True
        return False

    def apply(self, segment: Segment) -> bool:
        if isinstance(self._state, Failed):
            return False
        if not _valid_span(segment):
            self._fail("invalid-result")
            return False
        if self._cursor >= CURSOR_MAX:
            self._fail("result-limit")
            return False
        if segment.kind == "partial":
            return self._apply_partial(segment)
        return self._apply_final(segment)

    def _apply_partial(self, segment: Segment) -> bool:
        if segment.id != self._next_id:
            self._fail("invalid-result")
            return False
        current = self._partial
        if current is not None and current.id == segment.id:
            if segment.revision < current.revision:
                self._fail("invalid-result")
                return False
            if segment.revision == current.revision:
                if segment == current:
                    return False
                self._fail("invalid-result")
                return False
        retained = len(segment.text)
        for known, _at in self._finals:
            retained += len(known.text)
        if retained > SNAPSHOT_TEXT_MAX:
            self._fail("result-limit")
            return False
        self._partial = segment
        self._bump()
        return True

    def _apply_final(self, segment: Segment) -> bool:
        for known, _at in self._finals:
            if known.id == segment.id:
                if segment == known:
                    return False
                self._fail("invalid-result")
                return False
        if segment.id != self._next_id:
            self._fail("invalid-result")
            return False
        current = self._partial
        if current is not None and current.id == segment.id:
            if segment.revision < current.revision:
                self._fail("invalid-result")
                return False
        kept = [known for known, _at in self._finals]
        kept.append(segment)
        while len(kept) > MAX_FINALS:
            kept.pop(0)
        retained = 0
        for known in kept:
            retained += len(known.text)
        if current is not None and current.id != segment.id:
            retained += len(current.text)
        if retained > SNAPSHOT_TEXT_MAX:
            self._fail("result-limit")
            return False
        self._bump()
        self._finals.append((segment, self._cursor))
        while len(self._finals) > MAX_FINALS:
            _old, at = self._finals.pop(0)
            self._translations.pop((_old.id, _old.revision), None)
            if at > self._evicted_through:
                self._evicted_through = at
        self._through = segment.id
        self._next_id = segment.id + 1
        if current is not None and current.id == segment.id:
            self._partial = None
        return True

    def snapshot(self, query: SnapshotQuery) -> Snapshot:
        cursor = query.cursor
        if cursor is None:
            reset = True
        elif cursor > self._cursor:
            reset = True
        elif cursor < self._evicted_through:
            reset = True
        else:
            reset = False
        if isinstance(self._state, Failed):
            state: object = Failed(
                reason=str(self._state.reason), input_gaps=self._state.input_gaps
            )
        else:
            state = Active(input_gaps=self._gaps)
        finals = tuple(segment for segment, _at in self._finals)
        by_id = {(segment.id, segment.revision) for segment in finals}
        translations = tuple(
            (seg_id, seg_rev, entry)
            for (seg_id, seg_rev), entry in self._translations.items()
            if (seg_id, seg_rev) in by_id
        )
        return Snapshot(
            key=RunKey(
                session_id=self._key.session_id,
                incarnation=self._key.incarnation,
                run=self._key.run,
                speech_language=self._key.speech_language,
            ),
            sample_rate=self._sample_rate,
            cursor=Cursor(self._cursor),
            reset=reset,
            evicted_through=Cursor(self._evicted_through),
            state=state,
            finals=finals,
            partial=self._partial,
            translation=self._translation_state,
            translations=translations,
        )


def snapshot_payload(view: Snapshot) -> Dict[str, object]:
    if isinstance(view.state, Failed):
        state: Dict[str, object] = {
            "status": "failed",
            "reason": str(view.state.reason),
            "input_gaps": view.state.input_gaps,
        }
    else:
        gaps = 0
        raw = getattr(view.state, "input_gaps", 0)
        if isinstance(raw, int):
            gaps = raw
        state = {"status": "active", "input_gaps": gaps}

    def encode(segment: Segment) -> Dict[str, object]:
        return {
            "id": segment.id,
            "revision": segment.revision,
            "kind": segment.kind,
            "text": segment.text,
            "first_seq": segment.first_seq,
            "last_seq": segment.last_seq,
            "start_sample": segment.start_sample,
            "end_sample": segment.end_sample,
        }

    partial = view.partial
    base: Dict[str, object] = {
        "session_id": view.key.session_id,
        "run": view.key.run,
        "sample_rate": view.sample_rate,
        "cursor": view.cursor,
        "reset": view.reset,
        "evicted_through": view.evicted_through,
        "state": state,
        "finals": [encode(segment) for segment in view.finals],
        "partial": encode(partial) if partial is not None else None,
    }
    translation = getattr(view, "translation", None)
    if translation is None or getattr(translation, "status", "off") == "off":
        return base
    entries = {}
    for item in getattr(view, "translations", ()):
        try:
            seg_id, seg_rev, entry = item
        except (TypeError, ValueError):
            continue
        entries[(seg_id, seg_rev)] = entry
    finals = base["finals"]
    if isinstance(finals, list):
        for index, segment in enumerate(view.finals):
            entry = entries.get((segment.id, segment.revision))
            if entry is None:
                continue
            encoded = finals[index]
            if isinstance(encoded, dict):
                encoded["translation"] = {
                    "status": entry.status,
                    "text": entry.text,
                    "reason": entry.reason,
                }
    base["translation"] = {
        "status": translation.status,
        "target_language": translation.target_language,
        "reason": translation.reason,
    }
    return base
