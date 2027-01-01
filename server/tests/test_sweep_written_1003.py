import json
import time
import uuid

from realminute.recording import SessionManager, _preparing_is_empty
from realminute.recording.inputs import store_optional_inputs


def _make_mgr(tmp_path):
    return SessionManager(base_dir=tmp_path / "recordings")


def test_free_memo_is_not_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing")
    store_optional_inputs(sess, "내일 회의에서 꼭 말할 것: 예산 300만원")
    assert sess.memo_raw_path.is_file()
    assert not _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == []
    assert mgr.get_session(sess.session_id) is not None


def test_free_memo_blocks_discard_fence(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing")
    store_optional_inputs(sess, "지우기 전에 쓴 메모")
    result = mgr.discard_untouched_preparing(sess.session_id)
    assert result.get("block") == "not-empty"
    assert mgr.get_session(sess.session_id) is not None


def test_meeting_date_is_not_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing")
    sess.meeting_date = "2026-11-10"
    sess._save_metadata()
    assert sess.meeting_date_source == "user"
    assert not _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == []
    assert mgr.get_session(sess.session_id) is not None


def test_server_defaulted_meeting_date_is_still_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing", meeting_date="2026-11-03")
    assert sess.meeting_date_source == ""
    assert _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == [sess.session_id]
    assert mgr.get_session(sess.session_id) is None


def test_user_meeting_date_survives_reload(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing")
    sess.meeting_date = "2026-11-10"
    sess._save_metadata()
    reloaded = SessionManager(base_dir=tmp_path / "recordings")
    kept = reloaded.get_session(sess.session_id)
    assert kept is not None
    assert (kept.meeting_date, kept.meeting_date_source) == ("2026-11-10", "user")
    assert reloaded.sweep_empty_preparing(idle_sec=0) == []
    assert reloaded.get_session(sess.session_id) is not None


def test_memo_info_edit_meeting_date_is_not_swept(tmp_path):
    from realminute.meeting_info import apply_info
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing")
    changed = apply_info(sess, {"meeting_date": "2026-11-10"})
    sess._save_metadata()
    assert changed
    assert sess.meeting_date_source == "user"
    assert not _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == []
    assert mgr.get_session(sess.session_id) is not None


def test_meeting_time_user_choice_is_not_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing")
    sess.meeting_time = "14:00~15:00"
    sess.meeting_time_source = "user"
    sess._save_metadata()
    assert not _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == []
    assert mgr.get_session(sess.session_id) is not None


def test_pre_recording_note_is_not_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing")
    sess.add_note(0.0, "시작 전에 적어둔 안건")
    assert not _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == []
    assert mgr.get_session(sess.session_id) is not None


def test_attachment_staging_residue_is_not_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing")
    sess.attachment_staging_dir.mkdir(parents=True, exist_ok=True)
    residue = sess.attachment_staging_dir / f".자료.pdf.{uuid.uuid4().hex}.part"
    residue.write_bytes(b"\x00" * 16)
    assert not _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == []
    assert mgr.get_session(sess.session_id) is not None


def test_truly_empty_preparing_is_still_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing")
    assert _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == [sess.session_id]
    assert mgr.get_session(sess.session_id) is None


def test_legacy_meeting_date_without_source_is_not_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing", meeting_date="2026-11-10")
    sess._save_metadata()
    meta = json.loads(sess.meta_path.read_text(encoding="utf-8"))
    meta.pop("meeting_date_source", None)
    sess.meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    reloaded = SessionManager(base_dir=tmp_path / "recordings")
    kept = reloaded.get_session(sess.session_id)
    assert kept is not None
    assert kept.meeting_date == "2026-11-10"
    assert kept.meeting_date_source == "user"
    assert not _preparing_is_empty(kept, time.time() + 7200, 3600)
    assert reloaded.sweep_empty_preparing(idle_sec=0) == []
    assert reloaded.get_session(sess.session_id) is not None
