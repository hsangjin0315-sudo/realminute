from __future__ import annotations

import hashlib
import json
import mmap
import os
import shutil
import stat
import tempfile
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO

from ..fileio import atomic_write_bytes, atomic_write_text
from .audio import gap_audio_usable
from .recovery_candidate import analyze_recovery_candidate
from .session import RECOVERED_AUDIO_NAME, RecordingSession

COPY_BYTES = 1024 * 1024


class RecoveryConflict(Exception):
    def __init__(self, block: str):
        super().__init__(block)
        self.block = block


def _sha(path: Path) -> str:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("recovery requires regular files")
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _raise_walk_error(error: OSError) -> None:
    raise error


def _files(root: Path) -> dict[str, str]:
    if root.is_symlink() or not root.is_dir():
        raise OSError("invalid recovery source directory")
    files = {}
    for folder, directories, names in os.walk(root, onerror=_raise_walk_error):
        directory = Path(folder)
        if any((directory / name).is_symlink() for name in directories):
            raise OSError("recovery source contains a directory link")
        for name in names:
            path = directory / name
            files[str(path.relative_to(root))] = _sha(path)
    return files


def _write_json(path: Path, data: dict) -> None:
    atomic_write_text(path, json.dumps(data, sort_keys=True), fsync_dir=True, refuse_symlink=True)


def _sync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _copy(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise OSError("recovery requires regular files")
        with dest.open("xb") as out:
            shutil.copyfileobj(src, out, COPY_BYTES)
            out.flush()
            os.fsync(out.fileno())


def _scope(meeting: RecordingSession, track: RecordingSession) -> None:
    if track.finish_meeting() is not meeting:
        raise RecoveryConflict("wrong-track")
    if meeting._retired or track._retired or not meeting.session_dir.is_dir() or not track.session_dir.is_dir():
        raise RecoveryConflict("target-changed")
    if (meeting.status != "completed" or track.status != "completed"
            or any(source.get("status") == "recording" for source in meeting.backup_sources)):
        raise RecoveryConflict("recording-open")
    if not meeting.recording_finish_requested:
        raise RecoveryConflict("finish-required")


def _version(meeting: RecordingSession, track: RecordingSession) -> str:
    journal = track.assembly_journal_path
    if journal.exists() and track._read_assembly_journal() != (track.assembled_seq, track.assembled_bytes):
        raise RecoveryConflict("assembly-changed")
    state = (
        meeting.session_id, track.session_id, meeting.recording_finish_requested["at"],
        _sha(track.meta_path), _sha(track.audio_path),
        _files(journal.parent) if journal.parent.exists() or journal.parent.is_symlink() else {},
        track.chunk_index, track.assembled_seq, track.assembled_bytes,
        track.bytes_written, track.chunks_received, track.chunk_mode,
    )
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def _receipt_coverage(track: RecordingSession, source: Path, prefix_size: int) -> tuple[bool, bool]:
    if track.chunk_mode != "chunked":
        return True, False
    parts = {int(path.stem): path for path in track.chunk_parts_dir.glob("*.part")
             if path.stem.isdecimal()}
    receipts = {int(seq): record for seq, record in track.chunk_index.items() if seq.isdecimal()}
    if any(seq >= track.assembled_seq and seq not in parts for seq in receipts):
        return False, False
    end = prefix_size
    contiguous = True
    with source.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as exported:
        for seq, part in sorted(parts.items()):
            receipt = receipts.get(seq)
            with os.fdopen(os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as chunk:
                if not stat.S_ISREG(os.fstat(chunk.fileno()).st_mode):
                    return False, False
                data = chunk.read()
            if not data or receipt and (receipt.get("len") != len(data)
                                        or receipt.get("sha") != hashlib.sha256(data).hexdigest()):
                return False, False
            if seq < track.assembled_seq:
                if receipt is None:
                    return False, False
                continue
            start = exported.find(data, end)
            if start < 0:
                return False, False
            contiguous = contiguous and receipt is not None and start == end
            end = start + len(data)
        return True, contiguous and end == len(exported)


def recovery_root(recordings: Path, *, create: bool = False) -> Path:
    recordings = recordings.resolve()
    parent = recordings.parent / ".recording-recovery"
    root = parent / recordings.name
    for folder in (parent, root):
        if create:
            folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink() or folder.exists() and not folder.is_dir():
            raise OSError("invalid recovery directory")
        if create:
            _sync_dir(folder.parent)
    return root


def stage_candidate(
    root: Path, meeting: RecordingSession, track: RecordingSession, body: BinaryIO,
    length: int, *, finish_at: str = "", captured_before: str = "", export_sha256: str = "",
) -> dict:
    with track._lock, meeting._lock:
        _scope(meeting, track)
        if track.device_recovery:
            raise RecoveryConflict("already-recovered")
        version = _version(meeting, track)
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        work = Path(scratch)
        original = work / "export.webm"
        with original.open("w+b") as stream:
            remaining = length
            while remaining:
                block = body.read(min(COPY_BYTES, remaining))
                if not block:
                    raise RecoveryConflict("body-incomplete")
                stream.write(block)
                remaining -= len(block)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            result = analyze_recovery_candidate(track, stream, work, meeting_id=meeting.session_id)
        report = asdict(result)
        report.pop("candidate_path")
        report.update(state_version=version, can_apply=False, approved_bytes=0)
        with track._lock, meeting._lock:
            _scope(meeting, track)
            if version != _version(meeting, track):
                raise RecoveryConflict("target-changed")
            if result.status != "verified" or result.candidate_path is None:
                return report
            matches, fully_received = _receipt_coverage(track, original, result.server_prefix_bytes)
            bounded_capture = result.export_sha256 == export_sha256 and track._finish_accepts_chunk(
                meeting.recording_finish_requested, finish_at, captured_before)
            allowed = matches and (fully_received or bounded_capture)
            report.update(
                candidate_id=uuid.uuid4().hex,
                can_apply=allowed,
                approved_bytes=result.export_bytes if allowed else result.server_prefix_bytes,
                finish_boundary=("server-received" if fully_received and matches else
                                 "device-bound" if allowed else "unconfirmed" if matches else "receipt-mismatch"),
            )
        result.candidate_path.rename(work / "audio.webm")
        with (work / "audio.webm").open("rb") as audio:
            os.fsync(audio.fileno())
        _write_json(work / "candidate.json", report)
        work.rename(root / report["candidate_id"])
        _sync_dir(root)
        return report


def read_candidate(root: Path, candidate_id: str, meeting: RecordingSession, track: RecordingSession) -> dict:
    folder = root / candidate_id
    try:
        if folder.is_symlink():
            raise FileNotFoundError
        report = json.loads((folder / "candidate.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RecoveryConflict("candidate-missing") from None
    if report["meeting_id"] != meeting.session_id or report["track_id"] != track.session_id:
        raise RecoveryConflict("wrong-track")
    return report


def _snapshot(folder: Path, meeting: RecordingSession, track: RecordingSession) -> Path:
    dest = folder / "restore"
    sessions = {"track": track.session_dir}
    if track is not meeting:
        sessions["meeting"] = meeting.session_dir
    manifest = {name: _files(source) for name, source in sessions.items()}
    if dest.exists():
        saved = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
        if saved != manifest or any(_files(dest / name) != hashes for name, hashes in manifest.items()):
            raise RecoveryConflict("restore-point-changed")
        return dest
    with tempfile.TemporaryDirectory(dir=folder) as scratch:
        work = Path(scratch)
        for name, source in sessions.items():
            for relative in manifest[name]:
                _copy(source / relative, work / name / relative)
            if _files(work / name) != manifest[name] or _files(source) != manifest[name]:
                raise RecoveryConflict("target-changed")
        for directory, _, _ in os.walk(work, topdown=False):
            _sync_dir(Path(directory))
        _write_json(work / "manifest.json", manifest)
        work.rename(dest)
        _sync_dir(folder)
    return dest


def apply_candidate(root: Path, meeting: RecordingSession, track: RecordingSession, confirmation: dict) -> dict:
    candidate_id = confirmation["candidate_id"]
    with track._playback_lock, track._lock, meeting._lock:
        _scope(meeting, track)
        report = read_candidate(root, candidate_id, meeting, track)
        if any(confirmation.get(key) != report[key] for key in (
            "state_version", "candidate_sha256", "server_prefix_sha256", "export_sha256",
        )):
            raise RecoveryConflict("confirmation-changed")
        folder = root / candidate_id
        work = track.session_dir / f".recovery-{candidate_id}"
        if work.is_symlink() or (work.exists() and not work.is_dir()):
            raise RecoveryConflict("recovery-file-exists")
        if work.is_dir() and (folder / "restore" / "manifest.json").is_file():
            shutil.rmtree(work)
        if track.device_recovery.get("candidate_id") == candidate_id:
            return {**track.device_recovery, "already": True}
        if track.device_recovery or _version(meeting, track) != report["state_version"]:
            raise RecoveryConflict("target-changed")
        if not report["can_apply"]:
            raise RecoveryConflict(report["finish_boundary"])
        source = folder / "audio.webm"
        if _sha(source) != report["candidate_sha256"]:
            raise RecoveryConflict("candidate-changed")
        published = track.session_dir / RECOVERED_AUDIO_NAME
        if (folder / "restore").is_dir() and published.is_file() and not published.is_symlink() \
                and _sha(published) == report["candidate_sha256"]:
            published.unlink()
        if published.exists() or published.is_symlink():
            raise RecoveryConflict("recovery-file-exists")
        snapshot = _snapshot(folder, meeting, track)
        original = (snapshot / "track" / "metadata.json").read_bytes()
        work.mkdir(mode=0o700)
        try:
            copied = work / RECOVERED_AUDIO_NAME
            _copy(source, copied)
            copied.replace(published)
            _sync_dir(track.session_dir)
            if _sha(published) != report["candidate_sha256"] or not gap_audio_usable(
                published, strict=True, seek_sec=max(0.0, report["media_duration_seconds"] - 0.5),
            ):
                raise RecoveryConflict("verification-failed")
            if _version(meeting, track) != report["state_version"]:
                raise RecoveryConflict("target-changed")
            record = {key: report[key] for key in (
                "candidate_id", "meeting_id", "track_id", "state_version", "candidate_sha256",
                "server_prefix_sha256", "export_sha256", "finish_boundary",
            )}
            record.update(verification="sha256-and-tail-decode", finish_at=meeting.recording_finish_requested["at"])
            changes = dict(
                device_recovery=record,
                audio_path=published,
                bytes_written=published.stat().st_size,
                duration_seconds=report["media_duration_seconds"],
                chunk_mode="single",
                assembled_seq=0,
                assembled_bytes=0,
                chunks_received=0,
                chunk_index={},
                _max_chunk_seq=-1,
                _receipts_unsaved=False,
                _metadata_unsaved=False,
                expected_chunks=None,
                expected_source="",
                pending_expected_chunks=None,
                audio_damaged="",
                audio_segments=[],
                audio_gap_ack={},
                trim_info={},
                merge_info={},
                audio_check={},
                recording_finish_unverified=False,
            )
            previous = {key: getattr(track, key) for key in changes}
            saved_epoch = track._published_save_epoch
            for key, value in changes.items():
                setattr(track, key, value)
            try:
                track._save_metadata(notify=False, recovery_work=work)
                if track._published_save_epoch == saved_epoch:
                    raise OSError("device recovery was not published")
            except Exception:
                for key, value in previous.items():
                    setattr(track, key, value)
                if track.meta_path.read_bytes() != original:
                    try:
                        atomic_write_bytes(track.meta_path, original, fsync_dir=True,
                                           refuse_symlink=True, temporary_dir=work)
                    except OSError:
                        track.metadata_damaged = "복구 전 회의 정보를 다시 저장하지 못했습니다."
                        raise
                raise
        except Exception:
            if track.meta_path.read_bytes() == original:
                published.unlink(missing_ok=True)
            raise
        finally:
            shutil.rmtree(work)
        return {**record, "already": False}
