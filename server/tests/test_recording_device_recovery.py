from __future__ import annotations

import datetime
import hashlib
import http.client
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import pytest

import test_finish_recording as finish
from realminute import data_backup
from realminute.recording import device_recovery
from test_data_backup import KEY, everything, forms, mentions, restic  # noqa: F401
from test_recording_recovery_candidate import _decode, _prefix, _tone


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("MINUTES_PRETRANSCRIBE", "0")
    host = finish.FinishRecordingTest()
    host.setUp()
    try:
        yield host
    finally:
        host.doCleanups()


@pytest.fixture(scope="module")
def sound():
    first, tail = _tone(440), _tone(880)
    return _prefix(first), first, tail


def _prepare(app, sound, *, backup=False, received_tail=True):
    prefix, first, tail = sound
    main = app.backend.session_manager.get_session_for_write(app.sid)
    backup_id = app.start("Example backup", who=finish.BACKUP, backup_of=app.sid)
    secondary = app.backend.backup_manager.get_session_for_write(backup_id)
    selected, other = (secondary, main) if backup else (main, secondary)
    assert app.chunk(selected.session_id, 0, prefix, who=selected.owner)[0] == 200
    if received_tail:
        assert app.chunk(selected.session_id, 2, first[len(prefix):] + tail, who=selected.owner)[0] == 200
    assert app.chunk(other.session_id, 0, first, who=other.owner)[0] == 200
    assert selected.stop(reason="auto")["ok"]
    editor, reader = app.connect()
    app.receive(reader, "hello")
    admission = app.admission(editor, reader)
    status, data = app.remote(admission, sources=[other.session_id])
    assert status == 200, data
    marker = data["session"]["recording_finish_requested"]["at"]
    assert selected.acknowledge_recording_finish_hold(marker)
    status, data = app.request("stop", {
        "session_id": other.session_id, "chunk_total": 1, "recording_finish_at": marker,
        "recording_finish_unverified": True,
    }, who=other.owner)
    assert status == 200, data
    return main, selected, other, admission, marker


def _analyze(app, track, source, *, who=None, **evidence):
    return app.request("recovery/analyze?" + urlencode({
        "session_id": app.sid, "track_id": track.session_id, **evidence,
    }), source, who=track.owner if who is None else who)


def _confirmation(report, admission, **overrides):
    keys = ("track_id", "candidate_id", "state_version", "candidate_sha256", "server_prefix_sha256", "export_sha256")
    return {"session_id": report["meeting_id"], "confirm": True, "admission": admission,
            **{key: report[key] for key in keys}, **overrides}


def _audio(app, track, *, who=finish.RECORDER, range_header="", **query):
    conn = http.client.HTTPConnection(*app.server.server_address, timeout=5)
    try:
        conn.request("GET", "/api/meetings/recovery/audio?" + urlencode({
            "session_id": app.sid, "track_id": track.session_id, **query,
        }), headers={"X-Test-User": who, "Range": range_header})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _reload(root, meeting_id, track_id):
    script = """
import hashlib, json, sys
from pathlib import Path
from realminute.recording import SessionManager, backups
root, meeting_id, track_id = sys.argv[1:]
main = SessionManager(Path(root))
secondary = backups.open_manager(Path(root), main)
meeting = main.get_session(meeting_id)
track = meeting if meeting_id == track_id else secondary.get_session(track_id)
print(json.dumps({
    'audio_sha': hashlib.sha256(track.audio_path.read_bytes()).hexdigest(),
    'bytes': track.bytes_written, 'chunks': track.chunk_index, 'assembled': track.assembled_seq,
    'pending': meeting.recording_finish_pending(), 'other_versions': meeting.backup_sources,
    'complete': track.recording_upload_complete(), 'client_finalized': track.client_finalized,
    'recovery': track.device_recovery,
}))
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    return json.loads(subprocess.check_output(
        [sys.executable, "-c", script, str(root), meeting_id, track_id],
        env=env, timeout=15,
    ))


@pytest.mark.parametrize("backup", [False, True])
def test_legacy_apply_preserves_other_track_and_reloads(app, sound, backup):
    prefix, first, tail = sound
    main, track, other, admission, marker = _prepare(app, sound, backup=backup)
    preserved = {
        "notes.txt": b"Synthetic memo\n",
        "inputs/attachments/example.md": b"Synthetic attachment\n",
        "inputs/participants.txt": b"Recorder\nReviewer\n",
        "meeting_input_bundle.md": b"Synthetic existing transcript\n",
        "minutes/example.md": b"Synthetic existing minutes\n",
    }
    for name, data in preserved.items():
        path = main.session_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    old_audio = track.audio_path
    old_assembly = track.assembly_journal_path.read_bytes()
    old_part = track._chunk_part_path(2).read_bytes()
    old_other = (other.audio_path, other.audio_path.read_bytes(), other.recording_finish_unverified)
    track.playback_dir.mkdir(exist_ok=True)
    old_playback = track.playback_dir / "audio.playback.m4a"
    old_playback.write_bytes(b"Synthetic prior playback")
    old_playback.with_name(old_playback.name + ".json").write_text(json.dumps(track._playback_key(old_audio)))
    assert track.playback_copy(old_audio) == old_playback
    merged = main.session_dir / "audio.merged.wav"
    merged.write_bytes(b"Synthetic prior merge")
    main.merge_info = {"merged_file": merged.name, "sources": [
        {"label": "main"}, {"label": (track if backup else other).session_id},
    ]}
    main._save_metadata()
    assert main.effective_audio_path(build=False) == merged
    code, report = _analyze(app, track, first + tail)
    assert code == 200, report
    assert (report["status"], report["finish_boundary"], report["capture_time"], report["can_apply"]) == (
        "verified", "server-received", "unknown", True,
    )
    assert report["approved_bytes"] == len(first + tail)
    assert _audio(app, track, candidate_id=report["candidate_id"], range_header="bytes=-20")[0] == 206
    request = _confirmation(report, admission)
    assert app.request("recovery/apply", request, who=finish.EDITOR)[0] == 403
    assert app.request("recovery/apply", {**request, "admission": "other"}, who=finish.RECORDER)[0] == 403
    assert app.request("recovery/apply", {**request, "candidate_sha256": "0" * 64},
                       who=finish.RECORDER)[1]["block"] == "confirmation-changed"
    with mock.patch.object(device_recovery, "gap_audio_usable", wraps=device_recovery.gap_audio_usable) as decode:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: app.request("recovery/apply", request, who=finish.RECORDER), range(2)))
        assert decode.call_count == 1
    assert sorted((status, result["already"]) for status, result in results) == [(200, False), (200, True)]
    status, audio = _audio(app, track, kind="saved")
    assert status == 200
    assert _sha(audio) == report["candidate_sha256"]
    tail_audio = _decode(track.audio_path, "-ss", "3.7")
    assert len(tail_audio) > 1600
    assert sum(a <= 0 < b for a, b in zip(tail_audio, tail_audio[1:])) * 8000 / len(tail_audio) == pytest.approx(
        880, abs=25,
    )
    assert old_audio.read_bytes() == prefix
    assert track.playback_copy(track.audio_path) is None
    assert old_playback.read_bytes() == b"Synthetic prior playback"
    assert main.effective_audio_path(build=False) == main.audio_path
    assert merged.read_bytes() == b"Synthetic prior merge"
    assert track._chunk_part_path(2).read_bytes() == old_part
    assert track.assembly_journal_path.read_bytes() == old_assembly
    assert (other.audio_path, other.audio_path.read_bytes(), other.recording_finish_unverified) == old_other
    assert all((main.session_dir / name).read_bytes() == data for name, data in preserved.items())
    assert track.recording_upload_complete() and not track.recording_finish_unverified
    assert not main.recording_finish_pending()
    assert not track.client_finalized
    assert list(app.backend.job_store.jobs_dir.glob("*.json")) == []
    assert app.chunk(track.session_id, 1, tail, who=track.owner,
                     recording_finish_at=marker, captured_before=marker)[1]["block"] == "finish-cutoff"
    assert app.request("stop", {
        "session_id": track.session_id, "recording_finish_at": marker, "chunk_total": 3,
    }, who=track.owner)[1]["block"] == "recording-recovered"
    restore = app.root.parent / ".recording-recovery" / app.root.name / report["candidate_id"] / "restore"
    manifest = json.loads((restore / "manifest.json").read_text())
    for unit, files in manifest.items():
        assert files == {str(p.relative_to(restore / unit)): _sha(p.read_bytes())
                         for p in (restore / unit).rglob("*") if p.is_file()}
    assert (restore / "track" / old_audio.name).read_bytes() == prefix
    restored = _reload(app.root, main.session_id, track.session_id)
    assert restored["audio_sha"] == report["candidate_sha256"]
    assert (restored["bytes"], restored["chunks"], restored["assembled"]) == (len(audio), {}, 0)
    assert restored["complete"] and not restored["pending"] and not restored["client_finalized"]
    assert restored["recovery"]["candidate_id"] == report["candidate_id"]
    if backup:
        assert restored["other_versions"][0]["upload_complete"]


def test_unknown_capture_is_exportable_and_stale_or_unrelated_apply_is_rejected(app, sound):
    _, first, tail = sound
    other_meeting = app.start("Another example meeting")
    main, track, backup, admission, marker = _prepare(app, sound, received_tail=False)
    export = first + tail
    after = (datetime.datetime.fromisoformat(marker) + datetime.timedelta(seconds=1)).isoformat()
    assert _analyze(app, track, export, who=finish.VIEWER)[0] == 403
    status, unknown = _analyze(app, track, export, finish_at=marker, captured_before=after, export_sha256=_sha(export))
    assert status == 200, unknown
    assert (unknown["status"], unknown["finish_boundary"], unknown["can_apply"]) == ("verified", "unconfirmed", False)
    assert unknown["approved_bytes"] == len(sound[0])
    assert _audio(app, track, kind="export", candidate_id=unknown["candidate_id"]) == (200, export)
    assert _audio(app, track, who=finish.VIEWER, kind="export", candidate_id=unknown["candidate_id"])[0] == 403
    unrelated = app.backend.session_manager.get_session(other_meeting)
    assert _audio(app, unrelated, session_id=other_meeting,
                  kind="export", candidate_id=unknown["candidate_id"])[0] == 404
    request = _confirmation(unknown, admission)
    assert app.request("recovery/apply", request, who=finish.RECORDER)[1]["block"] == "unconfirmed"
    code, data = _analyze(app, track, export, finish_at=marker, captured_before=marker, export_sha256=_sha(export))
    assert code == 200 and data["can_apply"] and data["finish_boundary"] == "device-bound"
    assert data["capture_time"] == "unknown"
    request = _confirmation(data, admission)
    assert app.request("recovery/apply", {**request, "track_id": backup.session_id},
                       who=finish.RECORDER)[1]["block"] == "wrong-track"
    assert app.request("recovery/apply", {**request, "session_id": other_meeting},
                       who=finish.RECORDER)[0] == 403
    status, payload = app.request("recovery/analyze?" + urlencode({
        "session_id": other_meeting, "track_id": other_meeting,
    }), export, who=finish.RECORDER)
    assert (status, payload["block"]) == (409, "recording-open")
    with track.audio_path.open("ab") as stream:
        stream.write(b"changed")
    assert app.request("recovery/apply", request, who=finish.RECORDER)[1]["block"] == "target-changed"
    assert main.recording_finish_pending()


def test_failed_publication_restores_old_file_and_retry_applies(app, sound):
    prefix, first, tail = sound
    main, track, _, admission, _ = _prepare(app, sound)
    status, report = _analyze(app, track, first + tail)
    assert status == 200 and report["can_apply"]
    original_meta = track.meta_path.read_bytes()
    path_before = track.audio_path
    save = track._save_metadata

    def fail_after_write(**kwargs):
        save(**kwargs)
        raise OSError("injected publication failure")

    request = _confirmation(report, admission)
    with mock.patch.object(track, "_save_metadata", side_effect=fail_after_write):
        assert app.request("recovery/apply", request, who=finish.RECORDER)[0] == 503
    assert track.meta_path.read_bytes() == original_meta
    assert track.audio_path == path_before and path_before.read_bytes() == prefix
    assert track.recording_finish_pending() and not track.device_recovery
    assert not (track.session_dir / device_recovery.RECOVERED_AUDIO_NAME).exists()
    state = _reload(app.root, main.session_id, track.session_id)
    assert state["audio_sha"] == _sha(prefix) and state["pending"]
    assert (state["chunks"]["2"]["sha"], state["assembled"]) == (_sha(first[len(prefix):] + tail), 1)
    assert app.request("recovery/apply", request, who=finish.RECORDER)[0] == 200


@pytest.mark.parametrize("committed", [False, True])
def test_process_exit_during_recovery_converges_on_restart(app, sound, committed):
    prefix, first, tail = sound
    main, track, _, admission, _ = _prepare(app, sound, backup=True)
    status, report = _analyze(app, track, first + tail)
    assert status == 200 and report["can_apply"]
    request = _confirmation(report, admission)
    script = """
import json, os, sys
from pathlib import Path
from realminute.recording import SessionManager, backups, device_recovery
root_arg, request, committed = sys.argv[1:]
root, request = Path(root_arg), json.loads(request)
main = SessionManager(root)
meeting = main.get_session(request['session_id'])
track = backups.open_manager(root, main).get_session(request['track_id'])
save = track._save_metadata
def interrupt(**kwargs):
    if committed == 'True':
        save(**kwargs)
    else:
        (kwargs['recovery_work'] / 'metadata.json.interrupted.tmp').write_bytes(b'incomplete')
    os._exit(77)
track._save_metadata = interrupt
device_recovery.apply_candidate(device_recovery.recovery_root(root), meeting, track, request)
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    child = subprocess.run([sys.executable, "-c", script, str(app.root), json.dumps(request), str(committed)],
                           env=env, timeout=15)
    assert child.returncode == 77
    state = _reload(app.root, main.session_id, track.session_id)
    assert state["pending"] is not committed
    assert state["complete"] is committed
    assert state["audio_sha"] == (report["candidate_sha256"] if committed else _sha(prefix))
    if not committed:
        assert app.request("recovery/apply", request, who=finish.RECORDER)[0] == 200
        saved = _reload(app.root, main.session_id, track.session_id)
        assert saved["complete"] and not saved["pending"]
        assert saved["audio_sha"] == report["candidate_sha256"]


def test_a_permanently_deleted_meeting_leaves_no_recovered_audio_or_text(app, sound, restic, tmp_path):
    prefix, first, tail = sound
    main, track, spare, admission, _ = _prepare(app, sound)
    (main.session_dir / "minutes").mkdir(exist_ok=True)
    (main.session_dir / "minutes" / "x.md").write_text("synthetic minutes body")
    status, report = _analyze(app, track, first + tail)
    assert status == 200 and report["can_apply"], report
    assert app.request("recovery/apply", _confirmation(report, admission), who=finish.RECORDER)[0] == 200
    another = device_recovery.recovery_root(app.root) / "another-candidate"
    another.mkdir()
    (another / "candidate.json").write_text(json.dumps({"meeting_id": "kept", "track_id": "kept"}))
    data, dest = app.root.parent, tmp_path / "backup"
    data_backup.configure(data, dest, key=KEY, restic=restic)
    assert data_backup.run(data, key=KEY, restic=restic).complete
    assert app.backend.session_manager.delete_session(main.session_id, retention_days=-1)["ok"]
    assert app.backend.backup_manager.delete_session(spare.session_id, retention_days=-1)["ok"]
    app.backend.sweep_expired_trash()

    gone = [*forms(main.session_id), "synthetic minutes body"]

    def left(found):
        return mentions(found, *gone) + [path for path, body in found
                                         if body and _sha(body) == report["candidate_sha256"] or body == prefix]

    def live():
        return [(p.relative_to(data).as_posix(), p.read_bytes()) for p in data.rglob("*")
                if p.is_file() and p.name != "_cloud_erase.json"]

    assert left(live()) == []
    data_backup.purge(data, main.session_id, key=KEY, restic=restic)
    after = [item for item in everything(restic, dest, "/.recording-recovery") + everything(restic, dest)
             if not item[0].endswith("/_cloud_erase.json")]
    assert left(after) == []
    assert any(path.endswith("another-candidate/candidate.json") for path, _ in after)
    assert (another / "candidate.json").exists()


def test_purge_removes_a_candidate_that_only_the_backup_still_has(app, sound, restic, tmp_path):
    data, dest = app.root.parent, tmp_path / "backup"
    folder = device_recovery.recovery_root(app.root, create=True) / "old-candidate"
    folder.mkdir()
    (folder / "candidate.json").write_text(json.dumps({"meeting_id": "gone", "track_id": "gone"}))
    (folder / "audio.webm").write_bytes(b"synthetic recovered audio")
    data_backup.configure(data, dest, key=KEY, restic=restic)
    assert data_backup.run(data, key=KEY, restic=restic).complete
    (folder / "audio.webm").unlink()
    (folder / "candidate.json").unlink()
    folder.rmdir()
    data_backup.purge(data, "gone", key=KEY, restic=restic)
    assert mentions(everything(restic, dest, "/.recording-recovery"), "old-candidate") == []
