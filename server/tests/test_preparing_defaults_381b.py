"""Issue #381 follow-up: untouched new-meeting defaults still sweep.

The new-meeting form always sends audience="internal" (draft.ts) and the
server derives the internal doc profile from it (web.py
_meet_audience_profile). That effective default must still count as empty so
idle cleanup and discard_untouched_preparing keep working, while a real
explicit choice (another audience, or a profile that is not the audience's
derived one) keeps the meeting.
"""
import time

from realminute.job import profile_for_audience
from realminute.recording import SessionManager, _preparing_is_empty


def _make_mgr(tmp_path):
    return SessionManager(base_dir=tmp_path / "recordings")


def _blank_app_prepare(mgr, **overrides):
    """What POST /api/meetings/start {prepare:true} stores for an untouched form."""
    kwargs = {
        "status": "preparing",
        "title": "",
        "author_model": "spark",
        "speech_language": "ko",
        "audience": "internal",
        "profile": profile_for_audience("internal"),
    }
    kwargs.update(overrides)
    return mgr.create_session(**kwargs)


def test_untouched_app_default_is_still_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = _blank_app_prepare(mgr)
    assert sess.audience == "internal"
    assert dict(sess.doc_profile) == profile_for_audience("internal")
    assert _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == [sess.session_id]
    assert mgr.get_session(sess.session_id) is None


def test_untouched_app_default_is_discardable(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = _blank_app_prepare(mgr)
    result = mgr.discard_untouched_preparing(sess.session_id)
    assert result.get("ok") is True
    assert mgr.get_session(sess.session_id) is None


def test_explicit_audience_choice_is_not_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = _blank_app_prepare(
        mgr, author_model="opus", speech_language="ko-en",
        audience="global", profile=profile_for_audience("global"),
    )
    assert not _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == []
    assert mgr.get_session(sess.session_id) is not None
    result = mgr.discard_untouched_preparing(sess.session_id)
    assert result.get("block") == "not-empty"


def test_internal_audience_with_custom_profile_is_not_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = _blank_app_prepare(mgr, profile=profile_for_audience("global"))
    assert not _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == []
    assert mgr.get_session(sess.session_id) is not None
