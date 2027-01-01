from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from realminute import media_process
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Literal

from .audio import EBML_MAGIC, MAX_AUDIO_SEGMENTS, WEBM_CLUSTER_ID, copy_audio_segment, gap_audio_usable

if TYPE_CHECKING:
    from .session import RecordingSession


_EBML = int.from_bytes(EBML_MAGIC, "big")
_SEGMENT = 0x18538067
_CLUSTER = int.from_bytes(WEBM_CLUSTER_ID, "big")
_GLOBAL_ELEMENTS = {0xEC, 0xBF}
_SEGMENT_CHILDREN = {
    0x114D9B74, 0x1549A966, 0x1654AE6B, _CLUSTER,
    0x1C53BB6B, 0x1941A469, 0x1043A770, 0x1254C367,
}
_CLUSTER_CHILDREN = {0xE7, 0xA7, 0xAB, 0xA3, 0xA0, 0x5854, 0xAF} | _GLOBAL_ELEMENTS
_AUDIO_BLOCKS = {0xA3, 0xA0}
_MIB = 1024 * 1024


@dataclass(frozen=True)
class RecoverySegment:
    export_offset: int
    media_start_seconds: float
    media_duration_seconds: float
    packet_count: int


@dataclass(frozen=True)
class RecoveryAnalysis:
    meeting_id: str
    track_id: str
    status: Literal["verified", "mismatch", "inconclusive", "invalid", "no-extension"]
    reason: str
    export_bytes: int = 0
    export_sha256: str = ""
    server_prefix_bytes: int = 0
    server_prefix_sha256: str = ""
    segments: tuple[RecoverySegment, ...] = ()
    candidate_path: Path | None = None
    candidate_sha256: str = ""
    packet_sha256: str = ""
    media_duration_seconds: float = 0.0
    capture_time: Literal["unknown"] = "unknown"


@dataclass(frozen=True)
class _Document:
    start: int
    stop: int
    first_block_end: int
    last_block_end: int


@dataclass(frozen=True)
class _Audio:
    codec: tuple[str, ...]
    duration: float
    packets: int


class _InvalidWebM(ValueError):
    pass


class _UnsupportedWebM(ValueError):
    pass


def _vint(src: BinaryIO, max_width: int, *, element_id: bool = False) -> int:
    first = src.read(1)
    width = 9 - first[0].bit_length() if first else 9
    if width > max_width:
        raise _InvalidWebM
    rest = src.read(width - 1)
    if len(rest) != width - 1:
        raise _InvalidWebM
    value = int.from_bytes(first + rest, "big")
    return value if element_id else value ^ (1 << (7 * width))


def _element(src: BinaryIO, limit: int) -> tuple[int, int | None]:
    kind = _vint(src, 4, element_id=True)
    size_at = src.tell()
    size = _vint(src, 8)
    start = src.tell()
    if start > limit:
        raise _InvalidWebM
    if size == (1 << (7 * (start - size_at))) - 1:
        return kind, None
    end = start + size
    if end > limit:
        raise _InvalidWebM
    return kind, end


def _webm_header(src: BinaryIO, limit: int) -> None:
    kind, end = _element(src, limit)
    if kind != _EBML:
        raise _UnsupportedWebM
    if end is None:
        raise _InvalidWebM
    webm = False
    while src.tell() < end:
        field, stop = _element(src, end)
        if stop is None:
            raise _InvalidWebM
        if field == 0x4282:
            webm = stop - src.tell() == 4 and src.read(4) == b"webm"
        src.seek(stop)
    if not webm:
        raise _UnsupportedWebM


def _cluster(src: BinaryIO, end: int | None, limit: int) -> tuple[int, int]:
    first_block = last_block = 0
    boundary = limit if end is None else end
    while src.tell() < boundary:
        position = src.tell()
        kind, stop = _element(src, boundary)
        if end is None and (kind in _SEGMENT_CHILDREN or kind == _EBML):
            src.seek(position)
            break
        if stop is None or kind not in _CLUSTER_CHILDREN:
            raise _InvalidWebM
        if kind in _AUDIO_BLOCKS:
            first_block = first_block or stop
            last_block = stop
        src.seek(stop)
    return first_block, last_block


def _documents(src: BinaryIO, size: int) -> list[_Document]:
    documents = []
    while src.tell() < size:
        if len(documents) >= MAX_AUDIO_SEGMENTS:
            raise _UnsupportedWebM
        start = src.tell()
        _webm_header(src, size)
        kind, end = _element(src, size)
        if kind != _SEGMENT:
            raise _InvalidWebM
        limit = size if end is None else end
        first_block_end = last_block_end = 0
        while src.tell() < limit:
            position = src.tell()
            kind, stop = _element(src, limit)
            if kind == _EBML and end is None:
                src.seek(position)
                break
            if kind == _CLUSTER:
                first, last = _cluster(src, stop, limit)
                first_block_end = first_block_end or first
                last_block_end = last or last_block_end
            elif kind in _SEGMENT_CHILDREN | _GLOBAL_ELEMENTS and stop is not None:
                src.seek(stop)
            else:
                raise _InvalidWebM
        if not first_block_end:
            raise _InvalidWebM
        documents.append(_Document(start, src.tell(), first_block_end, last_block_end))
    if not documents:
        raise _InvalidWebM
    return documents


def _probe(path: Path, packet_digest) -> _Audio:
    entries = (
        "packet=pts_time,duration_time,data_hash:"
        "stream=codec_type,codec_name,channels,extradata_hash,time_base:"
        "stream_disposition=:stream_tags=:packet_side_data="
    )
    with tempfile.TemporaryFile(mode="w+t") as output:
        proc = media_process.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "matroska",
             "-show_packets", "-show_streams", "-show_data_hash", "sha256",
             "-show_entries", entries, "-of", "compact", str(path)],
            stdout=output, stderr=subprocess.PIPE, timeout=900,
        )
        if proc.returncode or proc.stderr:
            raise _InvalidWebM
        output.seek(0)
        streams = []
        count = 0
        first = last = last_duration = 0.0
        try:
            for line in output:
                section, *fields = line.rstrip().split("|")
                values = dict(field.split("=", 1) for field in fields if field)
                if section == "packet":
                    pts = float(values["pts_time"])
                    duration = float(values["duration_time"])
                    if not duration > 0 or (count and not pts > last):
                        raise _InvalidWebM
                    if not count:
                        first = pts
                    last, last_duration = pts, duration
                    packet_digest.update(bytes.fromhex(values["data_hash"].removeprefix("SHA256:")))
                    count += 1
                elif section == "stream":
                    streams.append(values)
        except (KeyError, ValueError) as exc:
            raise _InvalidWebM from exc
    if len(streams) != 1 or streams[0].get("codec_type") != "audio":
        raise _UnsupportedWebM
    stream = streams[0]
    if stream.get("codec_name") != "opus" or not stream.get("extradata_hash"):
        raise _UnsupportedWebM
    if not count:
        raise _InvalidWebM
    codec = tuple(stream[key] for key in ("codec_name", "channels", "extradata_hash", "time_base"))
    return _Audio(codec, last - first + last_duration, count)


def _server_prefix(track: RecordingSession, export: BinaryIO) -> tuple[int, str, bool]:
    digest = hashlib.sha256()
    matches = True
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with track._lock, os.fdopen(os.open(track.audio_path, flags), "rb") as server:
        info = os.fstat(server.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError("server audio is not a regular file")
        length = track.assembled_bytes if track.chunk_mode == "chunked" else info.st_size
        remaining = length
        while remaining > 0:
            block = server.read(min(_MIB, remaining))
            if not block:
                raise OSError("server audio prefix is incomplete")
            if matches:
                matches = export.read(len(block)) == block
            digest.update(block)
            remaining -= len(block)
        end = os.fstat(server.fileno())
        if (end.st_size, end.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
            raise OSError("server audio changed during analysis")
    return length, digest.hexdigest(), matches


def _remux(work: Path, segments: list[RecoverySegment]) -> Path:
    manifest = work / "input.ffconcat"
    with manifest.open("x", encoding="ascii") as out:
        for index, segment in enumerate(segments):
            out.write(f"file part{index}.webm\nduration {segment.media_duration_seconds:.6f}\n")
    candidate = work / "candidate.webm"
    proc = media_process.run(
        ["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-protocol_whitelist", "file",
         "-format_whitelist", "concat,matroska,webm", "-safe", "1", "-f", "concat", "-i", str(manifest),
         "-map", "0:a:0", "-c", "copy", "-f", "webm", str(candidate)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900,
    )
    if proc.returncode or proc.stderr:
        raise _InvalidWebM
    return candidate


def analyze_recovery_candidate(
    track: RecordingSession, device_export: BinaryIO, staging_dir: Path, *, meeting_id: str,
) -> RecoveryAnalysis:
    """Analyze an authorized server track and a bounded, open device export.

    The caller owns the private staging directory and the returned candidate.
    Media offsets are relative to playback. They convey no capture time.
    """
    result = RecoveryAnalysis(meeting_id, track.session_id, "inconclusive", "track-unavailable")
    if (track.backup_of or track.session_id) != meeting_id:
        return replace(result, status="mismatch", reason="track-outside-meeting")
    if track.status != "completed":
        return replace(result, reason="track-not-completed")
    root = staging_dir.resolve()
    recordings = track.session_dir.parent.parent if track.backup_of else track.session_dir.parent
    if root.is_relative_to(recordings.resolve()):
        raise ValueError("candidate staging must be outside the recording directories")
    with tempfile.TemporaryDirectory(dir=root, prefix="recovery-") as scratch:
        work = Path(scratch)
        export_digest = hashlib.sha256()
        with (work / "export.webm").open("w+b") as export:
            while block := device_export.read(_MIB):
                export.write(block)
                export_digest.update(block)
            result = replace(result, export_bytes=export.tell(), export_sha256=export_digest.hexdigest())
            export.seek(0)
            try:
                prefix_bytes, prefix_sha, matches = _server_prefix(track, export)
            except OSError:
                return result
            result = replace(result, server_prefix_bytes=prefix_bytes, server_prefix_sha256=prefix_sha)
            if not prefix_bytes:
                return replace(result, reason="empty-server-prefix")
            if not matches:
                return replace(result, status="mismatch", reason="server-prefix-differs")
            export.seek(0)
            try:
                documents = _documents(export, result.export_bytes)
                if documents[0].first_block_end > prefix_bytes:
                    return replace(result, reason="server-prefix-without-audio")
                if prefix_bytes >= documents[-1].last_block_end:
                    return replace(result, status="no-extension", reason="no-new-audio-blocks")
                segments = []
                source_digest = hashlib.sha256()
                codec = None
                duration = 0.0
                for index, doc in enumerate(documents):
                    part = work / f"part{index}.webm"
                    if len(documents) == 1:
                        os.link(export.name, part)
                    else:
                        with part.open("xb") as out:
                            copy_audio_segment(export, out, doc.start, doc.stop)
                    audio = _probe(part, source_digest)
                    if codec is not None and codec != audio.codec:
                        raise _UnsupportedWebM
                    codec = audio.codec
                    segments.append(RecoverySegment(doc.start, duration, audio.duration, audio.packets))
                    duration += audio.duration
                candidate = _remux(work, segments)
                final_digest = hashlib.sha256()
                final = _probe(candidate, final_digest)
                if (source_digest.digest() != final_digest.digest()
                        or final.packets != sum(segment.packet_count for segment in segments)
                        or abs(final.duration - duration) > 0.002 * len(segments)):
                    return replace(result, status="invalid", reason="candidate-packets-changed")
                if not gap_audio_usable(candidate, strict=True) or not gap_audio_usable(
                    candidate, strict=True, seek_sec=max(0.0, final.duration - 0.5),
                ):
                    return replace(result, status="invalid", reason="candidate-decode-failed")
            except _UnsupportedWebM:
                return replace(result, reason="unsupported-webm")
            except _InvalidWebM:
                return replace(result, status="invalid", reason="invalid-webm")
            except (OSError, subprocess.SubprocessError):
                return replace(result, reason="candidate-analysis-unavailable")
        with candidate.open("rb") as source:
            candidate_sha = hashlib.file_digest(source, "sha256").hexdigest()
        published = root / f"{work.name}.webm"
        os.link(candidate, published)
        return replace(
            result, status="verified", reason="server-prefix-match", segments=tuple(segments),
            candidate_path=published, candidate_sha256=candidate_sha, packet_sha256=final_digest.hexdigest(),
            media_duration_seconds=final.duration,
        )
