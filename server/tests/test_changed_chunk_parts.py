import datetime
import itertools
import json
from urllib.parse import quote

import pytest

from meet_http import meet_http
from realminute.recording import RecordingServer, SessionManager
from realminute.recording import session as recording_session

A, B, C, D = (bytes([letter]) * 100 for letter in b"ABCD")
CHANGES = {
    "cut": lambda data: data[:37],
    "last byte": lambda data: data[:-1] + b"!",
    "empty": lambda data: b"",
}


@pytest.fixture
def meeting(tmp_path):
    server = RecordingServer("127.0.0.1", 0, tmp_path, bind=False)
    session = server.session_manager.create_session(title="조각 회의", project="데모")
    try:
        with meet_http(server) as call:
            def send(seq, data):
                return call("POST", f"/api/meetings/chunk?session_id={quote(session.session_id)}&seq={seq}", data)

            def stop(total, **extra):
                return call("POST", "/api/meetings/stop",
                            {"session_id": session.session_id, "chunk_total": total, **extra})

            yield session, send, stop
    finally:
        server.shutdown()


@pytest.mark.parametrize("change", CHANGES)
def test_a_part_changed_on_disk_blocks_the_stop_until_it_is_sent_again(meeting, change):
    session, send, stop = meeting
    for seq, data in ((0, A), (2, C), (3, D)):
        assert send(seq, data)[0] == 200
    part = session._chunk_part_path(2)
    part.write_bytes(CHANGES[change](C))

    assert send(1, B)[0] == 200
    status, body = stop(4)

    assert (status, body.get("block"), body.get("unassembled")) == (409, "chunk-unassembled", [2, 3])
    assert part.read_bytes() == CHANGES[change](C)
    assert session._chunk_part_path(3).read_bytes() == D
    assert session.audio_path.read_bytes() == A + B

    assert send(2, C)[0] == 200
    assert stop(4)[0] == 200
    assert session.audio_path.read_bytes() == A + B + C + D


@pytest.mark.parametrize("change", CHANGES)
def test_a_part_changed_after_an_automatic_stop_is_repaired_by_sending_it_again(meeting, change):
    session, send, stop = meeting
    for seq, data in ((0, A), (2, C)):
        assert send(seq, data)[0] == 200
    session._chunk_part_path(2).write_bytes(CHANGES[change](C))
    started = datetime.datetime.now() - datetime.timedelta(hours=5)
    session.created_at, session.recording_started_at = started, started.isoformat()
    assert send(1, B)[1].get("auto_stopped") is True
    assert session.chunk_gate()["unassembled"] == [2]

    assert send(2, C)[0] == 200
    assert session.chunk_gate()["ok"]
    assert session.audio_path.read_bytes() == A + B + C


@pytest.mark.parametrize("change", CHANGES)
def test_a_part_changed_before_a_restart_is_not_joined(tmp_path, change):
    session = SessionManager(base_dir=tmp_path).create_session(title="조각 회의", project="데모")
    for seq, data in ((0, A), (2, C)):
        session.append_chunk_checked(data, seq=seq)
    session._store_chunk_part(1, B)
    part = session._chunk_part_path(2)
    part.write_bytes(CHANGES[change](C))

    restarted = SessionManager(base_dir=tmp_path).get_session(session.session_id)

    assert restarted.chunk_gate()["unassembled"] == [2]
    assert part.read_bytes() == CHANGES[change](C)
    restarted.append_chunk_checked(C, seq=2)
    assert restarted.chunk_gate()["ok"]
    assert restarted.audio_path.read_bytes() == A + B + C


@pytest.mark.parametrize("change", CHANGES)
def test_a_part_changed_after_a_stop_with_accepted_gaps_can_be_sent_again(meeting, monkeypatch, change):
    session, send, stop = meeting
    monkeypatch.setattr(recording_session, "gap_audio_usable", lambda path: True)
    for seq, data in ((0, A), (2, C), (3, D)):
        assert send(seq, data)[0] == 200
    assert stop(4, allow_gaps=True, unrecoverable_chunks=[1])[0] == 200
    part = session._chunk_part_path(2)
    part.write_bytes(CHANGES[change](C))

    send(1, B)
    assert part.read_bytes() == CHANGES[change](C)
    assert session.chunk_gate()["unassembled"] == [2, 3]
    assert send(2, C)[0] == 200

    assert session.chunk_gate()["ok"]
    assert session.verify_effective_audio()["ok"]
    assert session.audio_path.read_bytes() == A + B + C + D


def test_a_resend_does_not_bring_back_a_deleted_meeting(tmp_path):
    manager = SessionManager(base_dir=tmp_path)
    session = manager.create_session(title="조각 회의", project="데모")
    session.append_chunk_checked(A, seq=0)
    session.append_chunk_checked(C, seq=2)
    manager.delete_session(session.session_id)
    assert not session.session_dir.exists()

    session.restore_chunk_part(2, C)

    assert not session.session_dir.exists()


def test_a_resend_of_an_intact_part_needs_no_disk_space(tmp_path, monkeypatch):
    session = SessionManager(base_dir=tmp_path).create_session(title="조각 회의", project="데모")
    session.append_chunk_checked(A, seq=0)
    session.append_chunk_checked(C, seq=2)

    def full(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(recording_session, "write_session_bytes", full)
    assert session.append_chunk_checked(C, seq=2)["dedup"]


def test_an_empty_part_without_a_receipt_is_asked_for_again(tmp_path):
    session = SessionManager(base_dir=tmp_path).create_session(title="조각 회의", project="데모")
    session.append_chunk_checked(A, seq=0)
    session.append_chunk_checked(C, seq=2)
    session._store_chunk_part(1, b"")

    restarted = SessionManager(base_dir=tmp_path).get_session(session.session_id)

    assert restarted.chunk_gate()["missing"] == [1]
    result = restarted.append_chunk_checked(B, seq=1)
    assert not result["conflict"]
    assert restarted.audio_path.read_bytes() == A + B + C


def test_shortened_audio_is_not_rebuilt_from_a_changed_part(tmp_path):
    session = SessionManager(base_dir=tmp_path).create_session(title="조각 회의", project="데모")
    for seq, data in enumerate((A, B, C)):
        session.append_chunk_checked(data, seq=seq)
    session._store_chunk_part(1, CHANGES["last byte"](B))
    session._store_chunk_part(2, C)
    session.audio_path.write_bytes(A)

    assert session.chunk_gate()["damaged"]
    session._save_metadata()

    assert session.audio_path.read_bytes() == A
    assert session._chunk_part_path(1).read_bytes() == CHANGES["last byte"](B)
    assert session._chunk_part_path(2).read_bytes() == C


def test_receipts_from_older_recordings_still_finish(tmp_path):
    session = SessionManager(base_dir=tmp_path).create_session(title="조각 회의", project="데모")
    session.append_chunk_checked(A, seq=0)
    session.append_chunk_checked(C, seq=2)
    session._store_chunk_part(1, B)
    meta = json.loads(session.meta_path.read_text(encoding="utf-8"))
    del meta["chunk_index"]["2"]["sha"]
    session.meta_path.write_text(json.dumps(meta), encoding="utf-8")

    restarted = SessionManager(base_dir=tmp_path).get_session(session.session_id)

    assert restarted.chunk_gate()["ok"]
    assert restarted.audio_path.read_bytes() == A + B + C


def test_no_order_of_changes_restarts_and_resends_loses_a_chunk(tmp_path):
    chunks = (A, B, C)
    for case, (order, change, target, restart) in enumerate(itertools.product(
            itertools.permutations(range(3)), CHANGES, range(3), (False, True))):
        base = tmp_path / str(case)
        session = SessionManager(base_dir=base).create_session(title="조각 회의", project="데모")
        for seq in order:
            session.append_chunk_checked(chunks[seq], seq=seq)
            part = session._chunk_part_path(target)
            if part.is_file():
                part.write_bytes(CHANGES[change](chunks[target]))
            if restart:
                session = SessionManager(base_dir=base).get_session(session.session_id)
        whole = session.audio_path.is_file() and session.audio_path.read_bytes() == A + B + C
        gate = session.chunk_gate()
        assert gate["ok"] == whole, (order, change, target, restart)
        assert all(session._chunk_part_path(seq).is_file() for seq in gate["unassembled"])
        for seq in gate["unassembled"]:
            session.append_chunk_checked(chunks[seq], seq=seq)
        assert session.chunk_gate()["ok"], (order, change, target, restart)
        assert session.audio_path.read_bytes() == A + B + C, (order, change, target, restart)
