"""Issue #475: stop warns only with device-bound evidence that none of the stopper's chunks were accepted.

Session-wide contention alone must never accuse the stopping device: the
winner stopping a contended session gets plain success, and a stop without
the stopper's own receipts carries no device-specific warning. The evidence
travels in the stop request, so the check stays complete past 500 chunks.
"""
import hashlib

import pytest

from realminute.recording.audio import clean_stopper_chunks
from realminute.recording.session import OWN_AUDIO_UNUSED_MESSAGE, RecordingSession


def _payload(byte, n=64):
    return bytes((byte,)) * n


def _receipts(chunks):
    return {seq: {"sha": hashlib.sha256(data).hexdigest(), "len": len(data)}
            for seq, data in chunks.items()}


def _stopper(total, chunks):
    return {"total": total, "conflicted": _receipts(chunks)}


def _contended(tmp_path, name, total):
    """Winner A chunk accepted, loser B chunk rejected, for every seq."""
    session = RecordingSession(name, tmp_path / name, "t", "p")
    for seq in range(total):
        session.append_chunk_checked(_payload(ord("A")), seq=seq)
    for seq in range(total):
        res = session.append_chunk_checked(_payload(ord("B")), seq=seq)
        assert res.get("conflict") is True
    session.set_expected_chunks(total, None, "client")
    return session


def test_loser_stop_warns_with_own_receipts(tmp_path):
    session = _contended(tmp_path, "s475loser", 10)
    loser = {seq: _payload(ord("B")) for seq in range(10)}
    gate = session.stop(check_chunks=True, stopper_chunks=_stopper(10, loser))
    assert gate.get("ok") is True
    assert gate.get("own_audio_unused") is True
    assert OWN_AUDIO_UNUSED_MESSAGE in str(gate.get("warning") or "")


def test_winner_stop_has_no_warning(tmp_path):
    session = _contended(tmp_path, "s475winner", 10)
    gate = session.stop(check_chunks=True, stopper_chunks={"total": 10, "conflicted": {}})
    assert gate.get("ok") is True
    assert not gate.get("own_audio_unused")
    assert "쓰이지 않았습니다" not in str(gate.get("warning") or "")


def test_contention_alone_never_warns(tmp_path):
    session = _contended(tmp_path, "s475bare", 10)
    gate = session.stop(check_chunks=True)
    assert gate.get("ok") is True
    assert not gate.get("own_audio_unused")
    assert "쓰이지 않았습니다" not in str(gate.get("warning") or "")


def test_matching_receipt_is_not_a_conflict(tmp_path):
    session = RecordingSession("s475match", tmp_path / "s475match", "t", "p")
    for seq in range(3):
        session.append_chunk_checked(_payload(ord("A")), seq=seq)
    session.set_expected_chunks(3, None, "client")
    own = {seq: _payload(ord("A")) for seq in range(3)}
    gate = session.stop(check_chunks=True, stopper_chunks=_stopper(3, own))
    assert gate.get("ok") is True
    assert not gate.get("own_audio_unused")


def test_partial_conflicts_do_not_warn(tmp_path):
    session = RecordingSession("s475part", tmp_path / "s475part", "t", "p")
    for seq in range(5, 10):
        session.append_chunk_checked(_payload(ord("B")), seq=seq)
    for seq in range(10):
        session.append_chunk_checked(_payload(ord("A")), seq=seq)
    session.set_expected_chunks(10, None, "client")
    conflicts = {seq: _payload(ord("A")) for seq in range(5, 10)}
    gate = session.stop(check_chunks=True, stopper_chunks=_stopper(10, conflicts))
    assert gate.get("ok") is True
    assert not gate.get("own_audio_unused")


def test_warning_scales_beyond_500_chunks(tmp_path):
    total = 501
    session = _contended(tmp_path, "s475bigloser", total)
    loser = {seq: _payload(ord("B")) for seq in range(total)}
    assert len(loser) == total
    gate = session.stop(check_chunks=True, stopper_chunks=_stopper(total, loser))
    assert gate.get("ok") is True
    assert gate.get("own_audio_unused") is True
    assert OWN_AUDIO_UNUSED_MESSAGE in str(gate.get("warning") or "")


def test_winner_silent_beyond_500_chunks(tmp_path):
    total = 501
    session = _contended(tmp_path, "s475bigwinner", total)
    gate = session.stop(check_chunks=True, stopper_chunks={"total": total, "conflicted": {}})
    assert gate.get("ok") is True
    assert not gate.get("own_audio_unused")


def test_clean_stopper_chunks_absent_is_empty():
    assert clean_stopper_chunks({}) == {}
    assert clean_stopper_chunks({"session_id": "x"}) == {}


def test_clean_stopper_chunks_accepts_receipts():
    body = {"own_chunk_total": 2,
            "own_conflicted_chunks": [
                {"seq": 0, "sha": hashlib.sha256(b"a").hexdigest(), "len": 1},
                1,
            ]}
    cleaned = clean_stopper_chunks(body)
    assert cleaned["total"] == 2
    assert cleaned["conflicted"][0]["sha"] == hashlib.sha256(b"a").hexdigest()
    assert cleaned["conflicted"][1] == {}


@pytest.mark.parametrize("body", [
    {"own_chunk_total": True, "own_conflicted_chunks": []},
    {"own_chunk_total": -1, "own_conflicted_chunks": []},
    {"own_chunk_total": 100001, "own_conflicted_chunks": []},
    {"own_chunk_total": 1, "own_conflicted_chunks": {}},
    {"own_chunk_total": 1, "own_conflicted_chunks": [True]},
    {"own_chunk_total": 1, "own_conflicted_chunks": ["0"]},
    {"own_chunk_total": 1, "own_conflicted_chunks": [-1]},
    {"own_chunk_total": 1, "own_conflicted_chunks": [{"sha": "ab"}]},
    {"own_chunk_total": 1, "own_conflicted_chunks": [{"seq": 0, "sha": "zz"}]},
    {"own_chunk_total": 1, "own_conflicted_chunks": [{"seq": 0, "len": -1}]},
])
def test_clean_stopper_chunks_rejects_malformed(body):
    with pytest.raises(ValueError):
        clean_stopper_chunks(body)
