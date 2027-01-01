import os

import pytest

from realminute.job import profile_for_audience
from realminute.recording import SessionManager


def _blank_app_prepare(mgr):
    return mgr.create_session(
        status="preparing", title="", author_model="spark",
        speech_language="ko", audience="internal",
        profile=profile_for_audience("internal"),
    )


@pytest.mark.parametrize("log_bytes", [b"\xff", b"\xe2\x82"])
def test_sweep_keeps_undecodable_collab_log_and_sweeps_next_empty_meeting(
    tmp_path, monkeypatch, log_bytes,
):
    mgr = SessionManager(base_dir=tmp_path / "recordings")
    unreadable = _blank_app_prepare(mgr)
    collab = unreadable.session_dir / "collab"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "memo.jsonl").write_bytes(log_bytes)
    metadata_before = unreadable.meta_path.read_bytes()
    empty = _blank_app_prepare(mgr)
    assert list(mgr.sessions) == [unreadable.session_id, empty.session_id]
    for path in empty.session_dir.rglob("*"):
        os.utime(path, (0, 0))
    monkeypatch.setattr("realminute.recording.manager.time.time", lambda: 7200.0)

    assert mgr.sweep_empty_preparing(idle_sec=3600) == [empty.session_id]
    assert mgr.get_session(unreadable.session_id) is unreadable
    assert mgr.get_session(empty.session_id) is None
    assert (collab / "memo.jsonl").read_bytes() == log_bytes
    assert unreadable.meta_path.read_bytes() == metadata_before
    assert mgr.sweep_empty_preparing(idle_sec=3600) == []

    reloaded = SessionManager(base_dir=mgr.base_dir)
    kept = reloaded.get_session(unreadable.session_id)
    assert kept is not None
    assert kept.status == "preparing"
    assert reloaded.get_session(empty.session_id) is None
    assert reloaded.sweep_empty_preparing(idle_sec=3600) == []
    assert (kept.session_dir / "collab" / "memo.jsonl").read_bytes() == log_bytes
    assert kept.meta_path.read_bytes() == metadata_before


@pytest.mark.parametrize("log_bytes", [b"\xff", b"\xe2\x82"])
def test_discard_returns_not_empty_for_undecodable_collab_log(tmp_path, log_bytes):
    mgr = SessionManager(base_dir=tmp_path / "recordings")
    session = _blank_app_prepare(mgr)
    collab = session.session_dir / "collab"
    collab.mkdir(parents=True, exist_ok=True)
    (collab / "memo.jsonl").write_bytes(log_bytes)
    metadata_before = session.meta_path.read_bytes()
    expected = {
        "ok": False,
        "block": "not-empty",
        "error": "다른 기기에서 사용 중이거나 작성한 회의는 자동으로 정리하지 않습니다.",
    }

    assert mgr.discard_untouched_preparing(session.session_id) == expected
    assert mgr.discard_untouched_preparing(session.session_id) == expected
    assert mgr.get_session(session.session_id) is session
    assert (collab / "memo.jsonl").read_bytes() == log_bytes
    assert session.meta_path.read_bytes() == metadata_before
    assert not (mgr.base_dir / "_trash").exists()

    reloaded = SessionManager(base_dir=mgr.base_dir)
    kept = reloaded.get_session(session.session_id)
    assert kept is not None
    assert kept.status == "preparing"
    assert reloaded.discard_untouched_preparing(session.session_id) == expected
    assert (kept.session_dir / "collab" / "memo.jsonl").read_bytes() == log_bytes
    assert kept.meta_path.read_bytes() == metadata_before
    assert not (mgr.base_dir / "_trash").exists()
