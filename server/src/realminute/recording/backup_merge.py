"""Merge a meeting's backup recordings into one transcription input (#319).

The minutes read one audio built from the main recording and its
backups (#314). Per stretch the main recording is kept unless it is missing, silent or clearly weaker; then
the loudest backup is taken. Levels are plain dB per 10 ms, no model. The originals are only read.

Timeline. A source is placed on wall-clock time from what the server knows about it: chunk numbers (one
chunk is about a second of recording, and the numbers keep counting across recorder restarts and pauses),
the chunks that never arrived, and the pause intervals. The device start time has whole-second precision
and is taken at the start request, so every backup piece is shifted by a measured offset: its level
envelope is matched against the main within OFFSET_SEARCH_SEC. The output runs on the main recording's
time, so transcript times keep meaning what they did, and the main's pauses stay out (what a backup heard
then was off the record). A main device that lost time without losing chunk numbers (a phone that slept)
is not detected here.
"""
from __future__ import annotations

import bisect
import datetime
import hashlib
import json
import math
import shutil
import stat
import subprocess
from realminute import media_process
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..failure_cause import external_failure_sentence, public_error
from ..fileio import make_private_folder, open_session_write, session_output

SAMPLE_RATE = 16000
FRAME = 160  # samples per level frame: 10 ms
FRAMES_PER_SEC = SAMPLE_RATE // FRAME
STRETCH_SEC = 60.0
SILENCE_DB = -50.0
MARGIN_DB = 6.0
FLOOR_DB = -120.0
OFFSET_SEARCH_SEC = 3.0
MATCH_SEC = 20.0
MATCH_MIN_SEC = 5.0
MATCH_MIN_SCORE = 0.7
MATCH_MAX_PIECES = 50
MERGED_NAME = "audio.merged.wav"
WORKDIR_PREFIX = ".merge-"
MAX_STRETCH_RECORDS = 500
# How long the minutes wait for a backup after the main recording ended.
WAIT_SEC = 600.0
POLL_SEC = 2.0

Piece = Tuple[float, float, float]  # (start on the target time line, start in the source audio, length), seconds


def local_naive(value: Any) -> Optional[datetime.datetime]:
    """A timestamp as naive server-local time, the way pause intervals are kept."""
    if isinstance(value, datetime.datetime):
        moment = value
    else:
        try:
            moment = datetime.datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except ValueError:
            return None
    return moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment


def present_seqs(session: Any) -> List[int]:
    """Chunk numbers whose audio is in the session's decodable copy, in order."""
    done = int(getattr(session, "assembled_seq", 0) or 0)
    seqs = set(range(done))
    if getattr(session, "audio_gap_ack", None):
        seqs |= {int(k) for k in (getattr(session, "chunk_index", None) or {}) if int(k) >= done}
        seqs -= session.gap_fill_seqs()
    return sorted(seqs)


def source_of(session: Any, audio: Path, label: str) -> Dict[str, Any]:
    started = local_naive(getattr(session, "recording_started_at", None)) \
        or local_naive(getattr(session, "created_at", None)) or datetime.datetime.now()
    return {"label": label, "audio": Path(audio), "started_at": started,
            "pauses": [(a, b) for a, b in getattr(session, "pause_intervals", []) or []],
            "seqs": present_seqs(session)}


def source_fingerprint(sources: Sequence[Dict[str, Any]], end_sec: Optional[float] = None) -> Optional[str]:
    """Deterministic SHA-256 digest of merge inputs, or None if a source file is unavailable."""
    entries: List[Dict[str, Any]] = []
    for source in sources:
        audio = source.get("audio")
        if not audio:
            return None
        try:
            resolved = Path(audio).resolve()
            st = resolved.stat()
            if not stat.S_ISREG(st.st_mode):
                return None
            with resolved.open("rb"):
                pass
        except (OSError, TypeError, ValueError):
            return None
        pauses = [
            [item.isoformat() if isinstance(item, datetime.datetime) else str(item) for item in pair]
            for pair in (source.get("pauses") or ())
        ]
        entries.append({
            "label": str(source.get("label") or ""),
            "path": str(resolved),
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "seqs": [int(s) for s in (source.get("seqs") or ())],
            "pauses": pauses,
        })
    payload = {
        "sources": entries,
        "end_sec": float(end_sec) if end_sec is not None else None,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def recording_runs(seqs: Sequence[int], duration: float) -> List[Piece]:
    """(recording time, source time, length) runs of a decodable copy.

    Missing chunks may or may not come out as padded time, so the reading whose chunk length is nearer one
    second wins. Without chunk numbers the file is one run."""
    if duration <= 0:
        return []
    if not seqs:
        return [(0.0, 0.0, duration)]
    kept, padded = duration / len(seqs), duration / (seqs[-1] + 1)
    if abs(padded - 1.0) <= abs(kept - 1.0):
        return [(0.0, 0.0, duration)]
    runs: List[Piece] = []
    at = 0
    first = prev = seqs[0]
    for seq in list(seqs[1:]) + [-1]:
        if seq == prev + 1:
            prev = seq
            continue
        count = prev - first + 1
        runs.append((first * kept, at * kept, count * kept))
        at += count
        first = prev = seq
    return runs


def _split(pieces: Sequence[Piece], cuts: Sequence[float]) -> List[Piece]:
    out: List[Piece] = []
    for start, src, length in pieces:
        edges = [start] + sorted(c for c in cuts if start < c < start + length) + [start + length]
        for a, b in zip(edges, edges[1:]):
            if b - a > 1e-6:
                out.append((a, src + (a - start), b - a))
    return out


def to_wall(runs: Sequence[Piece], started: datetime.datetime,
            pauses: Sequence[Tuple[datetime.datetime, datetime.datetime]]) -> List[Piece]:
    """Recording-time runs to seconds of wall time since `started`: each pause pushes what follows."""
    marks: List[Tuple[float, float]] = []
    paused = 0.0
    for a, b in pauses:
        length = (b - a).total_seconds()
        if length > 0:
            marks.append((max(0.0, (a - started).total_seconds() - paused), length))
            paused += length
    return [(start + sum(length for at, length in marks if at <= start + 1e-6), src, size)
            for start, src, size in _split(runs, [at for at, _ in marks])]


def to_main_time(pieces: Sequence[Piece], main_pauses: Sequence[Tuple[float, float]]) -> List[Piece]:
    """Wall seconds since the main start to the main's recording time; parts inside a main pause drop."""
    out: List[Piece] = []
    for start, src, size in _split(pieces, [edge for pause in main_pauses for edge in pause]):
        mid = start + size / 2
        if any(a <= mid < b for a, b in main_pauses):
            continue
        out.append((start - sum(b - a for a, b in main_pauses if b <= mid), src, size))
    return out


def _decode(audio: Path, raw: Path) -> float:
    with session_output(raw) as produced:
        proc = media_process.run(
            ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(audio), "-vn", "-ac", "1",
             "-ar", str(SAMPLE_RATE), "-f", "s16le", str(produced)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
    if proc.returncode != 0 or not raw.is_file():
        raise ValueError(f"cannot decode {audio.name}: {external_failure_sentence((proc.stderr or b'').decode(errors='replace'))}")
    return raw.stat().st_size / 2 / SAMPLE_RATE


def _levels(raw: Path) -> List[float]:
    """RMS level in dB of every 10 ms of a mono s16le file."""
    key = "lavfi.astats.Overall.RMS_level"
    proc = media_process.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
         "-i", str(raw), "-af",
         f"asetnsamples=n={FRAME}:p=0,astats=metadata=1:reset=1:measure_perchannel=none"
         f":measure_overall=RMS_level,ametadata=mode=print:key={key}:file=-",
         "-f", "null", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=1800)
    if proc.returncode != 0:
        raise ValueError(f"cannot measure levels: {external_failure_sentence(proc.stderr)}")
    levels: List[float] = []
    for line in proc.stdout.splitlines():
        if line.startswith(key + "="):
            try:
                value = float(line.split("=", 1)[1])
            except ValueError:
                value = FLOOR_DB
            levels.append(value if math.isfinite(value) else FLOOR_DB)
    return levels


def _level(levels: Sequence[float], src_a: float, src_b: float) -> float:
    """Mean energy of [src_a, src_b) in dB."""
    i = max(0, int(src_a * FRAMES_PER_SEC))
    j = max(i + 1, int(math.ceil(src_b * FRAMES_PER_SEC)))
    part = levels[i:j] or levels[-1:] or [FLOOR_DB]
    energy = sum(10 ** (lv / 10) for lv in part) / len(part)
    return round(10 * math.log10(energy), 1) if energy > 0 else FLOOR_DB


def _on_line(pieces: Sequence[Piece], levels: Sequence[float], frames: int) -> List[Optional[float]]:
    """A source's levels laid on the target time line; None where it has no audio."""
    line: List[Optional[float]] = [None] * frames
    for start, src, size in pieces:
        a, s = int(round(start * FRAMES_PER_SEC)), int(round(src * FRAMES_PER_SEC))
        for k in range(int(size * FRAMES_PER_SEC)):
            if 0 <= a + k < frames and s + k < len(levels):
                line[a + k] = levels[s + k]
    return line


def measure_offset(main_line: Sequence[Optional[float]], levels: Sequence[float], piece: Piece) -> Optional[float]:
    """Seconds to add to a backup piece's start so its level envelope best matches the main, or None."""
    start, src, size = piece
    n = int(min(size, MATCH_SEC) * FRAMES_PER_SEC)
    base, s0 = int(round(start * FRAMES_PER_SEC)), int(round(src * FRAMES_PER_SEC))
    b = [max(lv, -80.0) for lv in levels[s0:s0 + n]]
    if len(b) < MATCH_MIN_SEC * FRAMES_PER_SEC:
        return None
    def score(shift: int) -> Optional[float]:
        pairs = [(main_line[base + shift + k], b[k]) for k in range(len(b))
                 if 0 <= base + shift + k < len(main_line) and main_line[base + shift + k] is not None]
        if len(pairs) < MATCH_MIN_SEC * FRAMES_PER_SEC:
            return None
        xs = [max(float(x), -80.0) for x, _ in pairs]
        ys = [y for _, y in pairs]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        sxx = sum((x - mx) ** 2 for x in xs)
        syy = sum((y - my) ** 2 for y in ys)
        return sxy / math.sqrt(sxx * syy) if sxx > 0 and syy > 0 else None

    def best_of(shifts: Sequence[int]) -> Optional[Tuple[float, int]]:
        scored = [(s, shift) for shift in shifts for s in [score(shift)] if s is not None]
        return max(scored, default=None)

    search, step = int(OFFSET_SEARCH_SEC * FRAMES_PER_SEC), 5
    coarse = best_of(range(-search, search + 1, step))
    if coarse is None:
        return None
    best = best_of(range(coarse[1] - step, coarse[1] + step + 1))
    if best is None or best[0] < MATCH_MIN_SCORE:
        return None
    return best[1] / FRAMES_PER_SEC


def choose(main_level: Optional[float], backup_levels: Sequence[Tuple[int, Optional[float]]]) -> Tuple[int, str]:
    """(source number, reason) for one stretch. 0 is the main recording."""
    heard = [(n, lv) for n, lv in backup_levels if lv is not None and lv >= SILENCE_DB]
    best = max(heard, key=lambda item: item[1], default=None)
    if main_level is not None and main_level >= SILENCE_DB:
        if best is None or main_level + MARGIN_DB >= best[1]:
            return 0, "main"
        return best[0], "backup-stronger"
    if best is not None:
        return best[0], "main-missing" if main_level is None else "main-silent"
    if main_level is not None:
        return 0, "all-silent"
    covered = next((n for n, lv in backup_levels if lv is not None), None)
    return (covered, "all-silent") if covered is not None else (0, "gap")


def _reap_stale_workdirs(parent: Path) -> int:
    removed = 0
    try:
        children = list(Path(parent).iterdir())
    except OSError:
        return 0
    for child in children:
        if not child.name.startswith(WORKDIR_PREFIX):
            continue
        try:
            if child.is_symlink():
                continue
            if child.is_dir():
                shutil.rmtree(child)
            elif child.is_file():
                child.unlink()
            else:
                continue
        except OSError:
            continue
        removed += 1
    return removed


def merge(sources: Sequence[Dict[str, Any]], out_path: Path, *, end_sec: Optional[float] = None) -> Dict[str, Any]:
    """Write the merged audio of sources[0] (the main) and its backups to out_path; return the record.

    The main recording's start time and pauses stay the reference time line even when its audio
    cannot be read: an unreadable source then contributes no samples and the output is built from
    the remaining usable sources on that time line. Each source is judged on its own, so one
    damaged source cannot disable the intact ones; the originals are only read. The record names
    every source that supplied audio (stretches) and lists the skipped ones (skipped). Raises
    ValueError when no backup is usable; the caller then keeps the main audio alone."""
    _reap_stale_workdirs(out_path.parent)
    if len(sources) < 2:
        raise ValueError("merging needs the main recording and a backup")
    input_fingerprint = source_fingerprint(sources, end_sec)
    main_start = sources[0]["started_at"]
    main_pauses = [((a - main_start).total_seconds(), (b - main_start).total_seconds())
                   for a, b in sources[0]["pauses"]]
    tmp = make_private_folder(out_path, ".ax-merge-")
    try:
        raws: List[Optional[Path]] = [None] * len(sources)
        levels: List[List[float]] = [[] for _ in sources]
        pieces: List[List[Piece]] = [[] for _ in sources]
        durations = [0.0] * len(sources)
        skipped: List[Dict[str, Any]] = []
        walls: List[Optional[List[Piece]]] = []
        for n, source in enumerate(sources):
            raw = tmp / f"{n}.raw"
            try:
                duration = _decode(source["audio"], raw)
                if duration <= 0:
                    raise ValueError(f"{source['label']}: no audio")
                heard = _levels(raw)
            except ValueError as exc:
                skipped.append({"label": source["label"], "reason": "undecodable",
                                "error": public_error(exc)})
                walls.append(None if n == 0 else [])
                continue
            raws[n] = raw
            levels[n] = heard
            durations[n] = duration
            runs = recording_runs(source["seqs"], duration)
            if n == 0:
                placed = runs
                if end_sec is not None:
                    placed = [(s, src, min(size, end_sec - src)) for s, src, size in runs if src < end_sec]
                walls.append(None)
            else:
                lead = (source["started_at"] - main_start).total_seconds()
                wall = [(s + lead, src, size) for s, src, size in to_wall(runs, source["started_at"], source["pauses"])]
                walls.append(wall)
                placed = to_main_time(wall, main_pauses)
            pieces[n] = sorted(placed)
        if not any(raws[n] is not None for n in range(1, len(sources))):
            raise ValueError("no usable backup audio")

        offsets: List[List[float]] = [[] for _ in sources]
        total = max([s + size for group in pieces for s, _, size in group] or [0.0])
        if end_sec is not None:
            if raws[0] is not None:
                total = max((s + size for s, _, size in pieces[0]), default=0.0)
            elif total > end_sec:
                total = end_sec
        if total <= 0:
            raise ValueError("no usable backup audio")
        main_line = _on_line(pieces[0], levels[0], int(total * FRAMES_PER_SEC) + 1)
        for n in range(1, len(sources)):
            last = 0.0
            measured: List[float] = []
            for k, piece in enumerate(pieces[n]):
                found = measure_offset(main_line, levels[n], piece) if k < MATCH_MAX_PIECES else None
                last = found if found is not None else last
                measured.append(last)
            offsets[n] = measured
            wall = walls[n] or []
            edges = [edge for pause in main_pauses for edge in pause]
            corrected_wall: List[Piece] = []
            cursor = 0
            carry = 0.0
            for wstart, wsrc, wlen in wall:
                for sstart, ssrc, slen in _split([(wstart, wsrc, wlen)], edges):
                    mid = sstart + slen / 2
                    if not any(a <= mid < b for a, b in main_pauses):
                        carry = measured[cursor] if cursor < len(measured) else carry
                        cursor += 1
                    corrected_wall.append((sstart + carry, ssrc, slen))
            pieces[n] = sorted((max(0.0, s), src + max(0.0, -s), size - max(0.0, -s))
                               for s, src, size in to_main_time(corrected_wall, main_pauses) if s + size > 0)

        edges = {0.0, total}
        edges.update(k * STRETCH_SEC for k in range(1, int(total // STRETCH_SEC) + 1))
        for group in pieces:
            for s, _, size in group:
                edges.update(e for e in (s, s + size) if 0 < e < total)
        ordered = sorted(edges)
        starts = [[s for s, _, _ in group] for group in pieces]

        def covering(n: int, t: float) -> Optional[Piece]:
            i = bisect.bisect_right(starts[n], t) - 1
            if i >= 0:
                piece = pieces[n][i]
                if piece[0] <= t < piece[0] + piece[2]:
                    return piece
            return None

        handles = [open(raw, "rb") if raw is not None else None for raw in raws]
        stretches: List[Dict[str, Any]] = []
        try:
            with open_session_write(out_path, "wb") as sink, wave.open(sink, "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(SAMPLE_RATE)
                written = 0
                for a, b in zip(ordered, ordered[1:]):
                    mid = (a + b) / 2
                    found = [covering(n, mid) for n in range(len(sources))]
                    lv = [_level(levels[n], p[1] + a - p[0], p[1] + b - p[0]) if p else None
                          for n, p in enumerate(found)]
                    pick, reason = choose(lv[0], list(enumerate(lv))[1:])
                    width = int(round(b * SAMPLE_RATE)) - written
                    data = b""
                    piece = found[pick]
                    handle = handles[pick]
                    if piece is not None and handle is not None:
                        handle.seek(int(round((piece[1] + a - piece[0]) * SAMPLE_RATE)) * 2)
                        data = handle.read(width * 2)
                    out.writeframes(data + b"\0" * (width * 2 - len(data)))
                    written += width
                    label = sources[pick]["label"]
                    if stretches and stretches[-1]["source"] == label and stretches[-1]["reason"] == reason:
                        stretches[-1]["end_sec"] = round(b, 3)
                    else:
                        stretches.append({"start_sec": round(a, 3), "end_sec": round(b, 3),
                                          "source": label, "reason": reason})
        finally:
            for handle in handles:
                if handle is not None:
                    handle.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {
        "merged_file": out_path.name,
        "input_fingerprint": input_fingerprint,
        "duration_sec": round(total, 3),
        "sources": [{"label": s["label"], "duration_sec": round(durations[n], 3),
                     "offset_sec": round(sorted(offsets[n])[len(offsets[n]) // 2], 3) if offsets[n] else 0.0}
                    for n, s in enumerate(sources)],
        "skipped": skipped,
        "stretches": stretches[:MAX_STRETCH_RECORDS],
        "stretches_truncated": len(stretches) > MAX_STRETCH_RECORDS,
        "created_at": datetime.datetime.now().isoformat(),
    }
