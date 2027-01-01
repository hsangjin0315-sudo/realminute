"""Microphone evidence, recording issues, audio segments and gaps, and how they are described."""
from __future__ import annotations

import base64
import functools
import math
import re
import shutil
import subprocess
from realminute import media_process
from pathlib import Path
from typing import Any
from typing import BinaryIO
from typing import Dict
from typing import List
from typing import NamedTuple
from typing import Optional
from typing import Tuple
from ..fields import is_whole_number
from .config import CHUNK_SEQ_HARD_MAX, log, transcribe_engine_for
from ..fileio import open_session_file, open_session_write, require_session_folders, session_output

# 녹음 기기가 알려 준 마이크 상태. 무음 녹음의 원인을 뒤에서 찾을 근거다.
# hidden: 녹음 중 화면이 꺼졌던 초(gap_sec). end: 마칠 때 일시정지만 뺀 벽시계 초(sec). 둘 다 공백 판정은 아니다.
# 공백은 서버가 end와 받은 음성을 견줘 잰다(audio_check.gap_sec, #554).
MIC_EVENT_KINDS = ("zero", "quiet", "muted", "ended", "sound", "restarted", "suspended", "lost", "hidden", "end")
_GAP_EVENT_KINDS = ("suspended", "hidden")
_MIC_SETTING_KEYS = {"sample_rate": int, "channel_count": int, "echo_cancellation": bool,
                     "noise_suppression": bool, "auto_gain_control": bool}


def clean_mic_info(value: Any) -> Dict[str, Any]:
    """녹음 시작 때 기기가 보낸 마이크 정보에서 아는 칸만 짧게 남긴다. 형식이 틀리면 빈 dict."""
    if not isinstance(value, dict):
        return {}
    out: Dict[str, Any] = {}
    label = value.get("label")
    if isinstance(label, str):
        out["label"] = label.strip()[:120]
    count = value.get("device_count")
    if isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 50:
        out["device_count"] = count
    for key in ("muted", "picked"):
        if isinstance(value.get(key), bool):
            out[key] = value[key]
    state = value.get("ready_state")
    if state in ("live", "ended"):
        out["ready_state"] = state
    settings = value.get("settings")
    if isinstance(settings, dict):
        kept = {k: settings[k] for k, t in _MIC_SETTING_KEYS.items()
                if isinstance(settings.get(k), t) and (t is bool or not isinstance(settings.get(k), bool))}
        if kept:
            out["settings"] = kept
    return out


def clean_mic_events(value: Any) -> List[Dict[str, Any]]:
    """녹음 중 마이크 경고 기록 [{sec, kind}] (최대 30개). 형식이 틀린 항목은 버린다."""
    if not isinstance(value, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in value[:30]:
        if not isinstance(item, dict) or item.get("kind") not in MIC_EVENT_KINDS:
            continue
        sec = item.get("sec")
        if isinstance(sec, bool) or not isinstance(sec, (int, float)) or not 0 <= sec <= 86400:
            continue
        event: Dict[str, Any] = {"sec": round(float(sec), 1), "kind": item["kind"]}
        if item["kind"] in _GAP_EVENT_KINDS:
            gap = item.get("gap_sec")
            if not isinstance(gap, bool) and isinstance(gap, (int, float)) \
                    and math.isfinite(gap) and 0 <= gap <= 86400:
                event["gap_sec"] = round(float(gap), 1)
        out.append(event)
    return out


_MIC_EVENT_TEXT = {
    "zero": "마이크에서 소리가 0으로 들어왔습니다(음소거 키·입력 볼륨·마이크 스위치)",
    "quiet": "마이크로 소리가 거의 들어오지 않았습니다",
    "muted": "윈도우나 다른 프로그램이 마이크를 막았습니다",
    "ended": "마이크 연결이 끊겼습니다",
    "restarted": "마이크가 끊겼다가 다시 연결됐습니다(끊긴 동안은 녹음되지 않음)",
    "suspended": "녹음 기기가 잠들어 그동안 녹음되지 않았습니다",
    "lost": "마이크를 다시 연결하지 못해 녹음이 멈췄습니다",
}


def clean_gap_evidence(body: Any) -> Dict[str, Any]:
    """마침 요청에 함께 온 빠진 조각 근거. 형식이 틀린 값은 버린다.

    send_failures: 기기가 보내다 실패한 조각 번호. device_offline: 녹음 중
    네트워크가 끊겼다는 기기 보고. tab_closed: 녹음 중 탭이 닫혔다는 보고
    (창 복구 마침). 마이크·트랙 중단은 mic_events(ended)로 이미 안다.
    """
    if not isinstance(body, dict):
        return {}
    evidence: Dict[str, Any] = {}
    failures = clean_seq_list(body.get("send_failures"), CHUNK_SEQ_HARD_MAX)
    if failures:
        evidence["send_failures"] = failures
    if body.get("device_offline") is True:
        evidence["device_offline"] = True
    if body.get("tab_closed") is True:
        evidence["tab_closed"] = True
    return evidence


def clean_stopper_chunks(body: Any) -> Dict[str, Any]:
    """마침 요청에 함께 온 멈춘 기기 자신의 조각 근거(#475).

    own_chunk_total: 이 기기가 만든 조각 수. own_conflicted_chunks: 그 중
    409 chunk-conflict로 거절된 조각의 영수증 [{seq, sha?, len?}](또는 번호
    만). sha/len이 함께 오면 서버 보관 영수증과 견줘 어긋남을 확인한다.
    형식이 틀리면 ValueError. 근거가 없으면 빈 dict.
    """
    if not isinstance(body, dict):
        return {}
    if body.get("own_chunk_total") is None and body.get("own_conflicted_chunks") is None:
        return {}
    total = body.get("own_chunk_total")
    if not is_whole_number(total, high=CHUNK_SEQ_HARD_MAX):
        raise ValueError("own_chunk_total must be a chunk number")
    raw = body.get("own_conflicted_chunks")
    if raw is None:
        raw = []
    if not isinstance(raw, list) or len(raw) > CHUNK_SEQ_HARD_MAX:
        raise ValueError("own_conflicted_chunks must be a list of chunk receipts")
    conflicted: Dict[int, Dict[str, Any]] = {}
    for item in raw:
        if isinstance(item, bool):
            raise ValueError("own_conflicted_chunks must be a list of chunk receipts")
        if isinstance(item, int):
            seq = item
            entry: Dict[str, Any] = {}
        elif isinstance(item, dict):
            seq = item.get("seq")
            if isinstance(seq, bool) or not isinstance(seq, int):
                raise ValueError("own_conflicted_chunks must be a list of chunk receipts")
            entry = {}
            sha = item.get("sha", None)
            if sha is not None:
                if not isinstance(sha, str):
                    raise ValueError("own_conflicted_chunks must be a list of chunk receipts")
                norm = sha.strip().lower()
                if norm != "" and (len(norm) != 64 or any(c not in "0123456789abcdef" for c in norm)):
                    raise ValueError("own_conflicted_chunks must be a list of chunk receipts")
                entry["sha"] = norm
            length = item.get("len", None)
            if length is not None:
                if isinstance(length, bool) or not isinstance(length, int) or length < 0:
                    raise ValueError("own_conflicted_chunks must be a list of chunk receipts")
                entry["len"] = length
        else:
            raise ValueError("own_conflicted_chunks must be a list of chunk receipts")
        if seq < 0 or seq > CHUNK_SEQ_HARD_MAX:
            raise ValueError("own_conflicted_chunks must be a list of chunk receipts")
        conflicted[seq] = entry
    return {"total": total, "conflicted": conflicted}


def unrecoverable_chunk_seqs(body: Dict[str, Any]) -> List[int]:
    """Only an explicit device inventory report can authorize missing audio."""
    raw = body.get("unrecoverable_chunks", [])
    if not isinstance(raw, list) or len(raw) > CHUNK_SEQ_HARD_MAX or any(
            isinstance(n, bool) or not isinstance(n, int)
            or n < 0 or n > CHUNK_SEQ_HARD_MAX for n in raw):
        raise ValueError("unrecoverable_chunks must be a list of chunk numbers")
    if "unrecoverable_bitmap" in body:
        # Bit n (least significant first) represents seq n. Bound before
        # decoding; large/fragmented reports must fit the 64 KB portal body.
        encoded = body["unrecoverable_bitmap"]
        if raw or not isinstance(encoded, str) or not encoded or len(encoded) > 16668:
            raise ValueError("invalid unrecoverable bitmap")
        try:
            bits = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise ValueError("invalid unrecoverable bitmap") from None
        if len(bits) > (CHUNK_SEQ_HARD_MAX + 7) // 8:
            raise ValueError("unrecoverable bitmap exceeds chunk bound")
        return [i * 8 + bit for i, byte in enumerate(bits) for bit in range(8) if byte & (1 << bit)]
    return sorted(set(raw))


def confirmed_damaged_seqs(body: Dict[str, Any]) -> List[int]:
    ranges = body.get("confirmed_damaged_ranges", [])
    if not isinstance(ranges, list):
        raise ValueError("confirmed_damaged_ranges must be a list of chunk ranges")
    seqs: List[int] = []
    end = 0
    for item in ranges:
        if not isinstance(item, list) or len(item) != 2 \
                or not is_whole_number(item[0], end, CHUNK_SEQ_HARD_MAX) \
                or not is_whole_number(item[1], item[0] + 1, CHUNK_SEQ_HARD_MAX + 1):
            raise ValueError("confirmed_damaged_ranges must be ordered half-open chunk ranges")
        seqs.extend(range(item[0], item[1]))
        end = item[1]
    return seqs


def describe_mic_cause(mic_info: Dict[str, Any], mic_events: List[Dict[str, Any]]) -> str:
    """녹음 기기가 남긴 마이크 정보로 원인 단서 한두 문장. 남긴 것이 없으면 빈 문자열."""
    parts: List[str] = []
    label = (mic_info or {}).get("label") or ""
    if label:
        parts.append(f"녹음 장치: {label}.")
    first = next((e for e in mic_events or [] if e.get("kind") in _MIC_EVENT_TEXT), None)
    if (mic_info or {}).get("muted"):
        parts.append("녹음을 시작할 때 이미 마이크가 막혀 있었습니다.")
    elif first:
        sec = int(first.get("sec") or 0)
        when = f"{sec // 60}분 {sec % 60}초" if sec >= 60 else f"{sec}초"
        parts.append(f"녹음 {when} 무렵 {_MIC_EVENT_TEXT[first['kind']]}.")
    others = (mic_info or {}).get("device_count")
    if isinstance(others, int) and others > 1:
        parts.append(f"이 PC에는 다른 마이크가 {others - 1}개 더 있었습니다.")
    return " ".join(parts)


def describe_low_transcript(check: Dict[str, Any]) -> str:
    """분량 미달 안내 한 문단(대화창·복구 안내 공용)."""
    if "no_speech" in (check.get("reasons") or []):
        return ("녹음에서 들을 말을 찾지 못했습니다. 녹음에 말소리가 거의 잡히지 않았는데 전사된 글이 있어 회의록 작성을 멈췄습니다. "
                "들리지 않는 내용을 지어냈을 수 있습니다. 전사가 실제 대화인지 확인한 뒤 그대로 작성하세요.")
    if "empty" in (check.get("reasons") or []):
        return ("녹음에서 들을 말을 찾지 못했습니다. 전사된 내용이 없어 회의록 작성을 멈췄습니다. "
                "녹음한 PC의 마이크 음소거·입력 장치·마이크 권한을 확인하거나, 메모가 있으면 메모만으로 작성하세요.")
    parts = [f"녹음에서 들을 말을 찾지 못했습니다. 전사된 분량이 적어 회의록 작성을 멈췄습니다 — 말소리 1분당 {check.get('per_min')}자"
             f"(전체 기준 150자/분, 구간 기준 60자/분)."]
    low = [w for w in check.get("windows") or [] if w.get("low")]
    if low:
        spans = ", ".join(f"{int(w['start_sec'] // 60)}~{int(w['end_sec'] // 60)}분" for w in low[:4])
        parts.append(f"특히 {spans} 구간이 거의 비어 있습니다.")
    if transcribe_engine_for(check.get("speech_language", "ko")) == "llm":
        parts.append("내용이 빠졌는지 확인한 뒤 그대로 작성하거나 다시 전사하세요.")
    else:
        parts.append("다른 언어가 섞인 회의라면 대화 언어를 선택해 다시 전사하고, "
                     "말이 실제로 적었던 회의라면 그대로 작성하세요.")
    return " ".join(parts)


# 녹음 문제 기록(2026-10-14, #219): 회의가 끝까지 가도 무엇이 잘못됐는지 화면·
# 회의록에 남는다. `recording_issues: [{kind, label, detail, ranges, fallback,
# outcome, at}]` — metadata.json에 저장하고 세션 조회·목록에 그대로 돌려준다.
RECORDING_ISSUE_KINDS = frozenset({
    "audio_gap", "language_mismatch", "noisy_audio",
    "quiet_audio", "transcript_low", "long_silence",
})
TRANSCRIPT_ISSUE_KINDS = frozenset({
    "language_mismatch", "noisy_audio",
    "quiet_audio", "transcript_low", "long_silence",
})
RECORDING_ISSUE_OUTCOMES = frozenset({"fixed", "partial", "unresolved"})
RECORDING_ISSUES_MAX = 20


def clean_recording_issues(value: Any) -> List[Dict[str, Any]]:
    """세션에 남길 녹음 문제 기록. 형식이 틀린 항목은 버린다."""
    if not isinstance(value, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in value[:RECORDING_ISSUES_MAX]:
        if not isinstance(item, dict):
            continue
        if item.get("kind") not in RECORDING_ISSUE_KINDS:
            continue
        if item.get("outcome") not in RECORDING_ISSUE_OUTCOMES:
            continue
        label = item.get("label")
        detail = item.get("detail")
        if not isinstance(label, str) or not label.strip():
            continue
        if not isinstance(detail, str) or not detail.strip():
            continue
        ranges = item.get("ranges")
        if not isinstance(ranges, list) or not all(
                isinstance(r, list) and len(r) == 2
                and all(isinstance(t, str) for t in r) for r in ranges):
            continue
        fallback = item.get("fallback")
        at = item.get("at")
        out.append({
            "kind": item["kind"],
            "label": label.strip()[:80],
            "detail": detail.strip()[:500],
            "ranges": [[t for t in r] for r in ranges[:20]],
            "fallback": fallback.strip()[:300] if isinstance(fallback, str) else "",
            "outcome": item["outcome"],
            "at": at if isinstance(at, str) and at else "",
        })
    return out


CHUNK_SECONDS = 1.0


def chunk_seq_ranges(seqs: List[int]) -> List[List[int]]:
    """Complete half-open ranges; unlike the legacy missing list, never capped."""
    ranges: List[List[int]] = []
    for seq in sorted(set(seqs)):
        if ranges and ranges[-1][1] == seq:
            ranges[-1][1] = seq + 1
        else:
            ranges.append([seq, seq + 1])
    return ranges


def _clean_audio_segments(value: Any) -> List[Dict[str, int]]:
    out: List[Dict[str, int]] = []
    for item in (value or [])[:MAX_AUDIO_SEGMENTS] if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        seq, offset = item.get("seq"), item.get("offset")
        if isinstance(seq, int) and isinstance(offset, int) \
                and not isinstance(seq, bool) and not isinstance(offset, bool) \
                and seq > 0 and offset > 0:
            out.append({"seq": seq, "offset": offset})
    return out


def gap_audio_usable(path: Path, *, strict: bool = False, seek_sec: Optional[float] = None) -> bool:
    """Require real audio frames, including container/codec initialization."""
    try:
        cmd = ["ffmpeg", "-v", "error", "-nostats"]
        if strict:
            cmd += ["-nostdin", "-xerror", "-protocol_whitelist", "file", "-f", "matroska"]
        if seek_sec is not None:
            cmd += ["-ss", str(seek_sec)]
        proc = media_process.run(
            [*cmd, "-i", str(path), "-map", "0:a:0", "-progress", "pipe:1", "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=900)
        return (proc.returncode == 0 and (not strict or not proc.stderr)
                and bool(re.search(r"(?m)^out_time_us=[1-9][0-9]*$", proc.stdout)))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


# 녹음 재시작(마이크가 끊겨 MediaRecorder를 다시 띄움)이면 그 뒤 첫 조각은
# 새 EBML 머리말로 시작하고 시각이 0부터 다시 센다. 단순 이어붙이기로는 두 번째
# 머리말에서 디코더가 멈추거나 시각이 겹치므로, 조립 때 조각 경계에서만 기록한다.
EBML_MAGIC = b"\x1a\x45\xdf\xa3"
WEBM_CLUSTER_ID = b"\x1f\x43\xb6\x75"


@functools.lru_cache(maxsize=1)
def webm_opus_header() -> bytes:
    out = media_process.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "0.1",
         "-c:a", "libopus", "-f", "webm", "-live", "1", "pipe:1"],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60).stdout
    return out[:out.index(WEBM_CLUSTER_ID)]
MAX_AUDIO_SEGMENTS = 200


def copy_audio_segment(src: BinaryIO, dest: BinaryIO, start: int, stop: int) -> None:
    src.seek(start)
    remaining = stop - start
    while remaining > 0:
        piece = src.read(min(1024 * 1024, remaining))
        if not piece:
            raise OSError("incomplete audio segment")
        dest.write(piece)
        remaining -= len(piece)


def join_audio_segments(src: Path, offsets: List[int], dest: Path) -> bool:
    """src를 offsets(바이트 위치)에서 잘라 ffmpeg concat 필터로 한 Opus/WebM에 잇는다.

    디코드 뒤 이어 붙이므로 시각이 이어진다. 원본은 건드리지 않는다. 실패하면 False.
    """
    cuts = sorted({int(o) for o in offsets if int(o) > 0})
    try:
        size = src.stat().st_size
    except OSError:
        return False
    cuts = [c for c in cuts if c < size]
    if not cuts:
        return False
    bounds = [0, *cuts, size]
    work = dest.parent / (dest.name + ".work")
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        require_session_folders(work / "part", create=False)
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        parts: List[Path] = []
        with open_session_file(src) as fh:
            for i in range(len(bounds) - 1):
                part = work / f"seg{i:04d}{src.suffix or '.webm'}"
                with open_session_write(part, "wb") as out:
                    copy_audio_segment(fh, out, bounds[i], bounds[i + 1])
                parts.append(part)
        cmd = ["ffmpeg", "-y", "-v", "error", "-nostats"]
        for part in parts:
            cmd += ["-i", str(part)]
        labels = "".join(f"[{i}:a:0]" for i in range(len(parts)))
        cmd += ["-filter_complex", f"{labels}concat=n={len(parts)}:v=0:a=1[o]",
                "-map", "[o]", "-c:a", "libopus", "-b:a", "48k", "-f", "webm"]
        with session_output(tmp) as produced:
            proc = media_process.run([*cmd, str(produced)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, timeout=1800)
        if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size <= 0:
            log.warning("audio segment join failed for %s: %s", src,
                        (proc.stderr or "").strip()[-300:])
            return False
        tmp.replace(dest)
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        log.warning("audio segment join failed for %s", src, exc_info=True)
        return False
    finally:
        shutil.rmtree(work, ignore_errors=True)
        tmp.unlink(missing_ok=True)


class GapAudioUnusable(ValueError):
    """Surviving receipts could not produce decodable audio."""

    safe_to_show = True


def clean_seq_list(value: Any, cap: int = 500) -> List[int]:
    """조각 번호 목록(기기 보고·서버 거절 기록 공용). 정수가 아닌 항목은 버린다."""
    if not isinstance(value, list):
        return []
    out: List[int] = []
    for item in value[:cap]:
        if isinstance(item, bool):
            continue
        if isinstance(item, int) and 0 <= item <= CHUNK_SEQ_HARD_MAX:
            out.append(item)
        elif isinstance(item, str) and item.isdigit() and int(item) <= CHUNK_SEQ_HARD_MAX:
            out.append(int(item))
    return sorted(set(out))


def _format_range_time(seconds: float) -> str:
    """녹음 시간 구간 표기. 화면·회의록에서 쓰는 HH:MM:SS 고정 형식이다."""
    tot = max(0, int(round(seconds)))
    return f"{tot // 3600:02d}:{(tot % 3600) // 60:02d}:{tot % 60:02d}"


def missing_time_ranges(missing: List[int]) -> List[List[str]]:
    """빠진 조각 번호를 녹음 시간 구간 `[["HH:MM:SS", "HH:MM:SS"]]` 으로 묶는다."""
    ranges: List[List[str]] = []
    for seq in sorted(set(int(n) for n in missing)):
        if seq < 0:
            continue
        start = float(seq) * CHUNK_SECONDS
        end = float(seq + 1) * CHUNK_SECONDS
        if ranges and ranges[-1][1] == _format_range_time(start):
            ranges[-1][1] = _format_range_time(end)
        else:
            ranges.append([_format_range_time(start), _format_range_time(end)])
    return ranges


GAP_LIMIT_SECONDS = 60


def format_gap_seconds(seconds: int) -> str:
    hours, rest = divmod(max(0, int(seconds)), 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{hours}시간" if hours else "", f"{minutes}분" if minutes else "",
             f"{secs}초" if secs or not (hours or minutes) else ""]
    return " ".join(p for p in parts if p)


class GapSpan(NamedTuple):
    front: int
    middle: Tuple[int, ...]
    back: int
    whole: bool

    @property
    def seconds(self) -> int:
        return self.front + sum(self.middle) + self.back

    @property
    def over_limit(self) -> bool:
        return self.seconds > GAP_LIMIT_SECONDS

    @property
    def label(self) -> str:
        return f"녹음 {format_gap_seconds(self.seconds)} 빠짐" if self.over_limit else "녹음 일부 빠짐"

    @property
    def limit_notice(self) -> str:
        if not self.over_limit:
            return ""
        return (f"녹음되지 않은 구간이 {format_gap_seconds(GAP_LIMIT_SECONDS)} 기준을 넘습니다"
                f"(합계 {format_gap_seconds(self.seconds)}).")

    @property
    def text(self) -> str:
        if self.whole:
            return f"녹음되지 않은 구간: 전체 {format_gap_seconds(self.seconds)}"
        parts = []
        if self.front:
            parts.append(f"앞 {format_gap_seconds(self.front)}")
        if len(self.middle) == 1:
            parts.append(f"중간 1곳 {format_gap_seconds(self.middle[0])}")
        elif self.middle:
            parts.append(f"중간 {len(self.middle)}곳 합계 {format_gap_seconds(sum(self.middle))}")
        if self.back:
            parts.append(f"뒤 {format_gap_seconds(self.back)}")
        return "녹음되지 않은 구간: " + ", ".join(parts)


def audio_gap_span(missing: List[int], total_chunks: int) -> GapSpan:
    runs = chunk_seq_ranges([int(n) for n in missing if int(n) >= 0])
    if not runs:
        return GapSpan(0, (), 0, False)
    total = max(int(total_chunks or 0), runs[-1][1])
    seconds = [int(round((end - start) * CHUNK_SECONDS)) for start, end in runs]
    if runs[0] == [0, total]:
        return GapSpan(seconds[0], (), 0, True)
    front = seconds.pop(0) if runs[0][0] == 0 else 0
    back = seconds.pop() if seconds and runs[-1][1] == total else 0
    return GapSpan(front, tuple(seconds), back, False)


DAMAGED_PART_CAUSE = "서버가 받은 이 구간의 음성이 손상됐고 녹음한 기기에도 원본이 없어 빠진 채로 작성합니다."


def audio_gap_cause(missing: List[int], evidence: Dict[str, Any],
                    mic_events: Optional[List[Dict[str, Any]]] = None,
                    rejected: Optional[List[int]] = None) -> Tuple[str, str, str]:
    """빠진 조각의 (원인 키, 라벨, 한 문장 설명). 증거가 없으면 원인 미상.

    evidence: 기기가 마침에 함께 보낸 {send_failures, device_offline,
    tab_closed}. mic_events의 ended는 트랙 중단, rejected는 서버가 거절한 번호다.
    """
    evidence = evidence if isinstance(evidence, dict) else {}
    missing_set = {int(n) for n in missing if int(n) >= 0}
    try:
        failed = {int(n) for n in (evidence.get("send_failures") or [])
                  if int(n) >= 0}
    except (TypeError, ValueError):
        failed = set()
    if missing_set and missing_set <= failed:
        return ("network", "녹음 일부 빠짐 · 네트워크 끊김",
                "네트워크가 끊겨 이 구간의 음성이 서버에 도착하지 않아 빠진 채로 작성합니다.")
    if evidence.get("device_offline") is True:
        return ("network", "녹음 일부 빠짐 · 네트워크 끊김",
                "녹음 중 네트워크가 끊겨 이 구간의 음성이 서버에 도착하지 않아 빠진 채로 작성합니다.")
    if evidence.get("tab_closed") is True:
        return ("device", "녹음 일부 빠짐 · 녹음 기기 문제",
                "녹음 중 탭이 닫혀 이 구간의 음성이 서버에 도착하지 않아 빠진 채로 작성합니다.")
    kinds = {str(e.get("kind")) for e in (mic_events or []) if isinstance(e, dict)}
    if kinds & {"ended", "restarted", "suspended", "lost"}:
        return ("device", "녹음 일부 빠짐 · 녹음 기기 문제",
                "녹음 기기의 마이크 연결이 끊겨 이 구간의 음성이 비어 빠진 채로 작성합니다.")
    rej = {int(n) for n in (rejected or []) if int(n) >= 0}
    if missing_set and missing_set & rej:
        return ("server", "녹음 일부 빠짐 · 서버 수신 실패",
                "서버가 이 구간의 음성을 받지 않아 빠진 채로 작성합니다.")
    return ("unknown", "녹음 일부 빠짐 · 원인 미상",
            "원인을 알 수 없으나 이 구간의 음성이 서버에 도착하지 않아 빠진 채로 작성합니다.")


def recording_state_lines(issues: Any) -> List[str]:
    lines: List[str] = []
    for item in clean_recording_issues(issues):
        span = ", ".join(f"{a}–{b}" for a, b in item["ranges"])
        line = f"- {item['label']}. {item['detail']}"
        if span:
            line += f" (빠진 구간: {span})"
        if item["fallback"]:
            line += f" [{item['fallback']}]"
        lines.append(line)
    return lines


def _issue_fingerprint(issue: Dict[str, Any]) -> Tuple[Any, ...]:
    return (
        issue.get("kind"),
        tuple(tuple(r) for r in (issue.get("ranges") or [])),
        issue.get("label"), issue.get("detail"),
        issue.get("fallback"), issue.get("outcome"),
    )


def apply_transcript_audio_issues(session: Any, bundle_metadata: Any) -> List[Dict[str, Any]]:
    """Copy audio issue records from transcript bundle metadata to the session.

    Transcription runs in another process; bundle metadata is the handoff.
    Matching kind/ranges are deduplicated or updated across the stored list.
    Return records newly added or changed by this import.
    """
    meta = bundle_metadata if isinstance(bundle_metadata, dict) else {}
    raw = meta.get("recording_issues")
    if not isinstance(raw, list):
        return []
    issues = clean_recording_issues(raw)
    if len(issues) != len(raw):
        return []
    wanted = {_issue_fingerprint(issue) for issue in issues
              if issue["kind"] in TRANSCRIPT_ISSUE_KINDS}
    stored = list(getattr(session, "recording_issues", []) or [])
    stale = [item for item in stored
             if isinstance(item, dict) and item.get("kind") in TRANSCRIPT_ISSUE_KINDS
             and _issue_fingerprint(item) not in wanted]
    if stale:
        session.recording_issues = [item for item in stored if item not in stale]
        try:
            session._save_metadata()
        except Exception:
            pass
    added: List[Dict[str, Any]] = []
    for issue in issues:
        before = list(getattr(session, "recording_issues", []) or [])
        record = session.add_recording_issue(
            issue["kind"], label=issue["label"], detail=issue["detail"],
            ranges=[tuple(r) for r in issue["ranges"]],
            fallback=issue["fallback"], outcome=issue["outcome"])
        if record is not None and record not in before:
            added.append(record)
    return added
