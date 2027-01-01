"""Issue #381: preparing meetings with explicit choices are not empty.

A preparing meeting carrying the user's explicit model/language/audience
choices (what POST /api/meetings/start {prepare:true, ...} stores from the
new-meeting form) must not be swept as empty. Same for an explicit doc
profile and a speaker mapping.
"""
import time

from realminute.recording import SessionManager, _preparing_is_empty


def _make_mgr(tmp_path):
    return SessionManager(base_dir=tmp_path / "recordings")


def test_prepared_model_language_audience_is_not_empty(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing", title="", author_model="opus",
                              speech_language="ko-en", audience="global")
    assert sess.author_model == "opus"
    assert sess.speech_language == "ko-en"
    assert sess.audience == "global"
    assert not _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == []
    assert mgr.get_session(sess.session_id) is not None


def test_each_explicit_choice_is_not_empty(tmp_path):
    mgr = _make_mgr(tmp_path)
    cases = [
        {"author_model": "opus"},
        {"speech_language": "ko-en"},
        {"audience": "internal"},
        {"profile": {"usage": "외부제출형", "style": "국제", "output": "렌더형"}},
    ]
    for extra in cases:
        sess = mgr.create_session(status="preparing", title="", **extra)
        assert not _preparing_is_empty(sess, time.time() + 7200, 3600), extra


def test_speaker_mapping_is_not_empty(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing", title="",
                              speech_language="ko-en")
    # A language choice alone already keeps the meeting; the mapping is an
    # independent signal, so check it on a default-language session too.
    plain = mgr.create_session(status="preparing", title="")
    plain.speaker_mapping_path.parent.mkdir(parents=True, exist_ok=True)
    plain.speaker_mapping_path.write_text("spk_1=김철수\n", encoding="utf-8")
    assert not _preparing_is_empty(plain, time.time() + 7200, 3600)
    assert sess.speech_language == "ko-en"


def test_blank_preparing_is_still_swept(tmp_path):
    mgr = _make_mgr(tmp_path)
    sess = mgr.create_session(status="preparing", title="")
    assert _preparing_is_empty(sess, time.time() + 7200, 3600)
    assert mgr.sweep_empty_preparing(idle_sec=0) == [sess.session_id]
    assert mgr.get_session(sess.session_id) is None
