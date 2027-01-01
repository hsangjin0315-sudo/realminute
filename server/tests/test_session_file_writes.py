from __future__ import annotations

import datetime
import io
import os
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from meet_http import meet_http
from realminute import fileio, job, transcribe
from realminute.recording import RecordingServer, audio, backup_merge
from realminute.recording.inputs import sweep_merge_workdirs
from realminute.recording.mcp_attempt import McpAuthoringAttempt
from realminute.recording.session import RecordingSession
from realminute.recording.transcribing import transcribe_log_path, write_transcribe_log
from realminute.web import MeetingsHandlerMixin

KEPT = "outside, kept as it was\n" * 50
LINKS = ("file link", "hard link")


@pytest.fixture
def outside(tmp_path) -> Path:
    folder = tmp_path / "outside"
    folder.mkdir()
    return folder


@pytest.fixture
def session(tmp_path) -> RecordingSession:
    session_dir = tmp_path / "recordings" / "2026-12-02_0900"
    return RecordingSession(session_id=session_dir.name, session_dir=session_dir, title="t", project="")


def plant_link_to_outside_file(kind: str, path: Path, outside: Path) -> Path:
    victim = outside / path.name
    victim.write_text(KEPT, encoding="utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    if kind == "file link":
        path.symlink_to(victim)
    else:
        os.link(victim, path)
    return victim


def link_folder(path: Path, outside: Path) -> Path:
    away = outside / path.name
    away.mkdir()
    if path.exists():
        path.rmdir()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(away, target_is_directory=True)
    return away


def attempt(action) -> None:
    try:
        action()
    except OSError:
        pass


def files_in(folder: Path) -> dict:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


APPENDS = {
    "note": ("notes.txt", lambda s: s.add_note(1.0, "user words")),
    "chat line": ("chat/messages.jsonl", lambda s: job.append_chat_message(s.session_dir, role="user", kind="answer", text="user words")),
    "audio bytes": ("audio.webm", lambda s: s.append_chunk_checked(b"\x1a\x45\xdf\xa3voice", seq=None)),
}


@pytest.mark.parametrize("kind", LINKS)
@pytest.mark.parametrize("name", APPENDS)
def test_appending_does_not_reach_a_file_outside_the_session(session, outside, kind, name):
    relative, action = APPENDS[name]
    victim = plant_link_to_outside_file(kind, session.session_dir / relative, outside)
    attempt(lambda: action(session))
    assert victim.read_bytes() == KEPT.encode()


def test_appending_does_not_follow_a_linked_folder(session, outside):
    away = link_folder(session.session_dir / "chat", outside)
    job.append_chat_message(session.session_dir, role="user", kind="answer", text="user words")
    assert files_in(away) == {}


REWRITES = {
    "memo": ("inputs", lambda s: s.save_memo_raw("user words")),
    "attachment": ("inputs", lambda s: s.save_attachment_stream("a.txt", _reader(b"user words"))),
    "chunk": ("chunks", lambda s: s.append_chunk_checked(b"\x1a\x45\xdf\xa3voice", seq=0)),
    "log": ("logs", lambda s: write_transcribe_log(s.session_dir, "j1", ["cmd"], 0, "out", "err")),
}


def _reader(data: bytes):
    pieces = [data, b""]
    return lambda size: pieces.pop(0)


@pytest.mark.parametrize("name", REWRITES)
def test_saving_does_not_follow_a_linked_folder(session, outside, name):
    folder, action = REWRITES[name]
    away = link_folder(session.session_dir / folder, outside)
    attempt(lambda: action(session))
    assert files_in(away) == {}


@pytest.mark.parametrize("kind", LINKS)
def test_replacing_a_planted_log_leaves_its_target_alone(session, outside, kind):
    victim = plant_link_to_outside_file(kind, transcribe_log_path(session.session_dir, "j1"), outside)
    write_transcribe_log(session.session_dir, "j1", ["cmd"], 0, "out", "err")
    assert victim.read_bytes() == KEPT.encode()
    path = transcribe_log_path(session.session_dir, "j1")
    assert not path.is_symlink() and "returncode=0" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("kind", LINKS)
def test_taking_a_session_lock_leaves_a_planted_target_alone(session, outside, kind):
    victim = plant_link_to_outside_file(kind, session.session_dir / "job.lock", outside)
    lock = job.SessionLock(session.session_dir / "job.lock")
    try:
        attempt(lock.acquire)
    finally:
        lock.release()
    assert victim.read_bytes() == KEPT.encode()


def test_dropping_old_checkpoints_does_not_empty_a_linked_folder(session, outside):
    away = link_folder(session.session_dir / transcribe.CHECKPOINT_DIRNAME, outside)
    (away / "unrelated.txt").write_text(KEPT, encoding="utf-8")
    transcribe._prepare_checkpoint_dir(session.session_dir / transcribe.CHECKPOINT_DIRNAME, "key")
    assert files_in(away) == {"unrelated.txt": KEPT.encode()}


@pytest.mark.parametrize("walk", (True, False))
def test_writer_creates_folders_and_keeps_appending(session, monkeypatch, walk):
    monkeypatch.setattr(fileio, "_WALK_BY_FD", walk and fileio._WALK_BY_FD)
    path = session.session_dir / "minutes" / "v1" / "trace" / "note.md"
    fileio.write_session_text(path, "one\n")
    with fileio.open_session_write(path, "a") as stream:
        stream.write("two\n")
    assert path.read_text(encoding="utf-8") == "one\ntwo\n"


def chunk(number: int) -> bytes:
    return b"\x1a\x45\xdf\xa3" + bytes([number]) * 60


@pytest.mark.parametrize("kind", LINKS)
@pytest.mark.parametrize("received", (0, 1))
def test_assembling_chunks_does_not_reach_a_file_outside_the_session(session, outside, kind, received):
    for seq in range(received):
        session.append_chunk_checked(chunk(seq), seq=seq)
    victim = plant_link_to_outside_file(kind, session.audio_path, outside)
    attempt(lambda: session.append_chunk_checked(chunk(received), seq=received))
    assert victim.read_bytes() == KEPT.encode()


def test_chunks_are_assembled_in_a_session_folder_the_operator_linked(tmp_path):
    away = tmp_path / "other-disk"
    away.mkdir()
    link = tmp_path / "recordings" / "2026-12-02_1000"
    link.parent.mkdir()
    link.symlink_to(away, target_is_directory=True)
    linked = RecordingSession(session_id=link.name, session_dir=link, title="t", project="")
    for seq in range(2):
        linked.append_chunk_checked(chunk(seq), seq=seq)
    assert (away / linked.audio_path.name).read_bytes() == chunk(0) + chunk(1)
    linked.check_transcription_audio()


def wave_file(path: Path, seconds: float) -> Path:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"\x00\x10" * int(16000 * seconds))
    return path


def fake_ffmpeg(monkeypatch, module) -> None:
    def run(cmd, **kwargs):
        if cmd[-1] != "-":
            Path(cmd[-1]).write_bytes(b"\x00\x10" * 16000)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(module.subprocess, "run", run)


@pytest.mark.parametrize("kind", LINKS)
def test_merging_backup_audio_replaces_a_planted_link(session, outside, monkeypatch, kind):
    fake_ffmpeg(monkeypatch, backup_merge)
    started = datetime.datetime(2026, 12, 2, 10, 0)
    sources = [{"label": label, "audio": wave_file(session.session_dir / f"{label}.wav", 1.0),
                "started_at": started, "pauses": [], "seqs": []} for label in ("main", "backup")]
    target = session.session_dir / backup_merge.MERGED_NAME
    victim = plant_link_to_outside_file(kind, target, outside)
    backup_merge.merge(sources, target)
    assert victim.read_bytes() == KEPT.encode()
    assert not target.is_symlink() and target.read_bytes().startswith(b"RIFF")


@pytest.mark.parametrize("kind", LINKS)
def test_cleaned_audio_copy_replaces_a_planted_link(session, outside, monkeypatch, kind):
    fake_ffmpeg(monkeypatch, transcribe)
    monkeypatch.setattr(transcribe, "build_cleanup_filter", lambda quality: "anull")
    source = wave_file(session.session_dir / "audio.wav", 0.1)
    target = session.session_dir / "audio.cleaned.m4a"
    victim = plant_link_to_outside_file(kind, target, outside)
    assert transcribe.make_cleaned_audio_copy(source, target) == target
    assert victim.read_bytes() == KEPT.encode() and not target.is_symlink()


def test_saves_of_the_same_file_at_once_all_succeed(session):
    path = session.session_dir / "minutes" / "v1" / "note.md"
    failures = []

    def save():
        for _ in range(200):
            try:
                fileio.write_session_text(path, "saved\n")
                with fileio.open_session_write(path, "wb") as stream:
                    stream.write(b"saved\n")
            except OSError as error:
                failures.append(error)

    threads = [threading.Thread(target=save) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failures


@pytest.mark.parametrize("kind", ("file link", "hard link", "another session"))
def test_meeting_audio_does_not_serve_audio_from_outside_the_session(tmp_path, outside, kind):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "served", bind=False)
    try:
        session = server.session_manager.create_session(title="served", mime_type="audio/webm")
        if kind == "another session":
            other = server.session_manager.create_session(title="other", mime_type="audio/webm")
            other.audio_path.write_text(KEPT, encoding="utf-8")
            session.audio_path.unlink(missing_ok=True)
            session.audio_path.symlink_to(other.audio_path)
        else:
            plant_link_to_outside_file(kind, session.audio_path, outside)
        with meet_http(server) as call:
            status, served = call("GET", f"/api/meetings/audio?session_id={session.session_id}")
        assert status != 200 and KEPT.encode() not in (served if isinstance(served, bytes) else repr(served).encode())
    finally:
        server.shutdown()


@pytest.mark.parametrize("temporary", [None, "/tmp"])
def test_programs_write_beside_the_meeting_folder_not_in_shared_temp(session, monkeypatch, temporary):
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", temporary)
    target = session.session_dir / "audio.cleaned.m4a"
    with fileio.session_output(target) as produced:
        assert produced.parent.parent == session.session_dir.parent
        assert produced.parent.name.startswith(".ax-output-")
        produced.write_bytes(b"made")
    assert target.read_bytes() == b"made"
    assert not produced.parent.exists()


def test_transcriber_work_folders_are_beside_the_meeting_folder(session, monkeypatch):
    seen = []

    def encode(source, start, seconds, out):
        seen.append(out.parent.parent)
        out.write_bytes(b"audio")
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(transcribe, "_encode_chunk", encode)
    chunks = transcribe.split_audio_chunks(session.audio_path, chunk_seconds=10.0, known_duration_sec=5.0)
    assert seen == [session.session_dir.parent]
    assert chunks[0]["path"].parent.name.startswith(".ax-transcribe-chunks-")


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_a_link_swapped_in_as_program_output_is_not_copied_in(session, outside, kind):
    secret = outside / "secret"
    secret.write_text(KEPT)
    target = session.session_dir / "audio.cleaned.m4a"
    with pytest.raises(fileio.SessionFileRefused):
        with fileio.session_output(target) as produced:
            if kind == "symlink":
                produced.symlink_to(secret)
            else:
                os.link(secret, produced)
    assert not target.exists()
    assert secret.read_text() == KEPT


def test_the_sweep_removes_only_old_work_folders_beside_the_meetings(session):
    base = session.session_dir.parent
    old, live = base / ".ax-transcribe-chunks-old", base / ".ax-output-live"
    old.mkdir(parents=True)
    live.mkdir()
    (old / "chunk_00.m4a").write_bytes(b"audio")
    past = time.time() - 25 * 3600
    os.utime(old, (past, past))
    assert sweep_merge_workdirs(base, max_age_sec=0) == 1
    assert not old.exists() and live.exists()


def test_work_folders_never_fall_back_to_shared_temp(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(tempfile, "tempdir", "/tmp")
    real = tempfile.mkdtemp

    def beside_is_read_only(*args, **kwargs):
        if kwargs.get("dir") == tmp_path:
            raise PermissionError("read only")
        return real(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", beside_is_read_only)
    made = fileio.make_private_folder(tmp_path / "meeting" / "audio.wav", ".ax-clean-audio-")
    assert made.parent == tmp_path / "home" / ".local" / "state" / "realminute" / "work"


SECRET = b"\x11\x22" * 16000


@pytest.fixture
def secret(outside) -> Path:
    path = outside / "server-secret"
    path.write_bytes(SECRET)
    return path


def test_merging_does_not_read_a_link_swapped_into_the_meeting_folder(session, secret, monkeypatch):
    started = datetime.datetime(2026, 12, 2, 10, 0)
    sources = [{"label": label, "audio": wave_file(session.session_dir / f"{label}.wav", 1.0),
                "started_at": started, "pauses": [], "seqs": []} for label in ("main", "backup")]
    measure = backup_merge._levels

    def measure_then_swap(raw):
        levels = measure(raw)
        for decoded in session.session_dir.rglob("*.raw"):
            decoded.unlink()
            decoded.symlink_to(secret)
        return levels

    monkeypatch.setattr(backup_merge, "_levels", measure_then_swap)
    target = session.session_dir / backup_merge.MERGED_NAME
    backup_merge.merge(sources, target)
    assert SECRET[:64] not in target.read_bytes()


def test_the_authoring_workspace_is_not_in_shared_temp(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    recordings = tmp_path / "recordings"
    shared.mkdir()
    recordings.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(shared))
    root = McpAuthoringAttempt.workspace_root(recordings)
    assert root.parent == recordings.resolve()
    assert root.name.startswith(".") and not root.name.startswith(".ax-")


def test_gap_audio_does_not_copy_through_a_link(session, secret):
    session.audio_path.unlink(missing_ok=True)
    session.audio_path.symlink_to(secret)
    session.assembled_bytes = len(SECRET)
    with pytest.raises(fileio.SessionFileRefused):
        session._refresh_gap_audio()
    assert not session.gap_audio_path.exists()
    assert session.audio_sha256() == ""


def test_joining_segments_does_not_copy_through_a_link(session, secret, monkeypatch):
    session.audio_path.unlink(missing_ok=True)
    session.audio_path.symlink_to(secret)
    joined = session.session_dir / "derived" / "audio.joined.webm"
    seen = []

    def run(cmd, **kwargs):
        seen.extend(part.read_bytes() for part in session.session_dir.rglob("seg*"))
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert not audio.join_audio_segments(session.audio_path, [100], joined)
    assert not any(SECRET[:64] in part for part in seen)


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_audio_is_not_served_through_a_link(session, secret, kind):
    session.audio_path.unlink(missing_ok=True)
    if kind == "symlink":
        session.audio_path.symlink_to(secret)
    else:
        os.link(secret, session.audio_path)
    replies = []
    handler = SimpleNamespace(_write_json=lambda status, body: replies.append(status),
                              _meet_write_bytes=lambda status, mime, data, headers: replies.append(data))
    MeetingsHandlerMixin._meet_send_file_range(
        handler, session.audio_path, "audio/webm", 200, 0, 63, {}, missing="gone")
    assert replies == [404]
