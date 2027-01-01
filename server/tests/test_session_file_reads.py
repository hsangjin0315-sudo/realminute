from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from realminute import fileio, job, purpose_backfill
from realminute.recording import inputs, transcript_publish
from realminute.recording.session import RecordingSession
from test_model_file_exposure import SECRET, codex_review, needs_codex, put, shell, world  # noqa: F401

PLANTS = ("file link", "folder link", "hard link")


def plant(kind: str, session_dir: Path, name: str, outside: Path, content: str) -> None:
    path = session_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    if kind == "folder link":
        folder = path.parent
        away = outside / "folder"
        shutil.move(str(folder), str(away))
        (away / path.name).write_text(content, encoding="utf-8")
        folder.symlink_to(away, target_is_directory=True)
        return
    source = put(outside / "planted", content)
    if kind == "file link":
        path.symlink_to(source)
    else:
        os.link(source, path)


def recording(world) -> RecordingSession:
    session_dir = world.root / "recordings" / "2026-12-02_0900"
    session = RecordingSession(session_id=session_dir.name, session_dir=session_dir, title="t", project="")
    put(session.bundle_path, "# bundle\n")
    put(session_dir / "transcription_bundle.json", json.dumps({"metadata": {}, "segments": []}))
    put(session.memo_raw_path, "합성 메모\n")
    return session


INPUT_FILES = {
    "inputs/memo_raw.txt": f"{SECRET}\n",
    "inputs/participants_raw.txt": f"{SECRET}\n",
    "inputs/speaker_mapping_raw.txt": f"spk_0 = {SECRET}\n",
    "inputs/memo_blocks.json": json.dumps([{"text": SECRET, "offset_ms": 0}]),
}


@pytest.mark.parametrize("kind", PLANTS)
@pytest.mark.parametrize("name", INPUT_FILES)
def test_input_bundle_does_not_take_files_that_lead_outside_the_session(world, kind, name):
    session = recording(world)
    plant(kind, session.session_dir, name, world.root / "server-private", INPUT_FILES[name])
    inputs.refresh_session_inputs_bundle(session)
    assert SECRET not in session.bundle_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("kind", ("file link", "hard link"))
def test_linked_bundle_is_not_copied_into_the_session(world, kind):
    session = recording(world)
    plant(kind, session.session_dir, session.bundle_path.name, world.root / "server-private", f"{SECRET}\n")
    inputs.refresh_session_inputs_bundle(session)
    path = session.bundle_path
    assert path.is_symlink() or path.stat().st_nlink > 1 or SECRET not in path.read_text(encoding="utf-8")


def test_memo_swapped_for_a_link_after_the_existence_check_is_not_read(world, monkeypatch):
    session = recording(world)
    verify = inputs._verified_or_rebuilt_bundle_base

    def swap(*args):
        session.memo_raw_path.unlink()
        session.memo_raw_path.symlink_to(world.secret)
        return verify(*args)

    monkeypatch.setattr(inputs, "_verified_or_rebuilt_bundle_base", swap)
    inputs.refresh_session_inputs_bundle(session)
    assert SECRET not in session.bundle_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("kind", PLANTS)
@pytest.mark.parametrize("name", ("minutes/v1/minutes.md", "notes.txt"))
def test_purpose_backfill_does_not_classify_files_that_lead_outside_the_session(world, kind, name):
    session_dir = world.root / "recordings" / "2026-12-03_0900"
    put(session_dir / "minutes" / "index.json",
        json.dumps({"current_version": 1, "versions": [{"version": 1}]}))
    put(session_dir / "minutes" / "v1" / "meta.json", json.dumps({"version": 1}))
    put(session_dir / "minutes" / "v1" / "minutes.md", "# 합성 회의록\n")
    put(session_dir / "notes.txt", "합성 메모\n")
    plant(kind, session_dir, name, world.root / "server-private", f"{SECRET}\n")
    seen = []
    try:
        purpose_backfill.backfill_session(session_dir, lambda text: seen.append(text) or "unknown", dry_run=True)
    except (OSError, ValueError):
        pass
    assert SECRET not in "".join(seen)


@pytest.fixture(params=("folder by folder", "check, open, check"))
def reader(request, monkeypatch):
    if request.param == "check, open, check":
        monkeypatch.setattr(fileio, "_WALK_BY_FD", False)
    return fileio.read_session_text


@pytest.mark.parametrize("kind", PLANTS)
def test_reader_takes_only_plain_files_of_the_session(world, reader, kind):
    session = recording(world)
    assert reader(session.memo_raw_path) == "합성 메모\n"
    plant(kind, session.session_dir, "inputs/memo_raw.txt", world.root / "server-private", SECRET)
    with pytest.raises(fileio.SessionFileRefused):
        reader(session.memo_raw_path)


def test_files_stay_readable_while_a_transcript_is_being_published(world, reader):
    session = recording(world)
    journal = transcript_publish.begin_publication(session.session_dir, "job1")
    assert session.bundle_path.stat().st_nlink == 2
    assert reader(session.bundle_path) == "# bundle\n"
    assert reader(journal / session.bundle_path.name) == "# bundle\n"
    os.link(session.bundle_path, world.root / "server-private" / "third-name")
    with pytest.raises(fileio.SessionFileRefused):
        reader(session.bundle_path)


@pytest.mark.parametrize("kind", ("file link", "hard link", "another session", "recorded trim path"))
def test_audio_of_another_meeting_is_not_transcribed(world, kind):
    session = recording(world)
    session.check_transcription_audio()
    other = put(world.root / "recordings" / "2026-11-30_0900" / "audio.webm", "other meeting")
    session.audio_path.unlink(missing_ok=True)
    if kind == "file link":
        session.audio_path.symlink_to(world.secret)
    elif kind == "hard link":
        os.link(other, session.audio_path)
    elif kind == "another session":
        session.audio_path.symlink_to(other)
    else:
        session.trim_info = {"trimmed_file": str(other)}
    with pytest.raises(fileio.SessionFileRefused):
        session.check_transcription_audio()


@needs_codex
def test_codex_review_runs_with_unlisted_instruction_files_above_the_session(world, monkeypatch):
    monkeypatch.setenv("MINUTES_CODEX_USER_CONFIG", "1")
    subprocess.run(["git", "init", "-q", str(world.repo)], check=True)
    put(world.repo / "AGENTS.md", "root\n")
    put(world.repo / "work" / "AGENTS.md", f"{SECRET}-instructions\n")
    put(world.repo / "work" / "recordings" / "AGENTS.override.md", f"{SECRET}-override\n")
    inside = world.repo / "work" / "recordings" / "s1"
    shutil.copytree(world.session, inside, ignore=shutil.ignore_patterns("minutes"))
    world.session, world.bundle = inside, inside / "transcription_bundle.json"
    codex_review(world, plan=shell("echo RAN-$((6*7))"))
    assert "RAN-42" in "".join(world.model.tool_results())
