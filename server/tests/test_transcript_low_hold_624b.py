#!/usr/bin/env python3
"""Issue 624 follow-up: unchanged empty retry must not reach authoring;
usable partial transcripts must not hit the duplicate failure."""
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import realminute.recording.server as server_mod
import realminute.recording.inputs as inputs_mod
from realminute import recording
from realminute.job import build_prompt_text, build_review_prompt_text

os.environ.setdefault("MINUTES_PRETRANSCRIBE", "0")


@pytest.fixture
def server624b(tmp_path):
    with patch.object(recording.RecordingServer, "_audio_check_first_pass"), \
            patch.object(recording.RecordingServer, "_sweep_loop"), \
            patch.object(recording, "pretranscribe_enabled", return_value=False):
        server = recording.RecordingServer("127.0.0.1", 0, tmp_path, bind=False)
    try:
        yield server
    finally:
        server.shutdown()


def _empty_session(server):
    sess = server.session_manager.create_session(
        title="Synthetic low b", recording_source="upload")
    (sess.session_dir / "transcription_bundle.json").write_text(
        json.dumps({"segments": [], "metadata": {}}), encoding="utf-8")
    return sess


def _stub_low():
    return SimpleNamespace(
        transcript_density=lambda segs, path, dur: {
            "low": True, "reasons": [], "windows": [],
            "per_min": 0.0, "active_min": 0.0},
    )


def test_unchanged_empty_retry_never_reaches_authoring(server624b, monkeypatch):
    server = server624b
    sess = _empty_session(server)
    monkeypatch.setattr(server_mod, "_transcriber", lambda: _stub_low())
    server.job_store.create("j-624b-1", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-624b-1", sess) is True
    server._reset_stage_for_new_minutes_job(sess)
    assert sess.review_stage == "idle"
    server.job_store.create("j-624b-2", sess.session_id, "minutes", {"dry_run": False})
    with patch.object(server_mod, "refresh_session_inputs_bundle", return_value=False), \
            patch.object(server_mod, "session_inputs_bundle_is_complete", return_value=True), \
            patch.object(server_mod, "trigger_meeting_pipeline_integration",
                         side_effect=AssertionError("authoring must not run")) as author:
        server._run_minutes_authoring_phase(
            "j-624b-2", sess, dry_run=False, profile=None,
            meeting_date=None, output="synthetic", transcript_reused=True,
            memo_only_used=False, mode="live")
        author.assert_not_called()
    assert (server.job_store.load("j-624b-2") or {}).get("stage") == "failed"
    assert sess.review_stage == "failed"


def test_usable_partial_transcript_reuse_with_changed_memo(server624b, monkeypatch):
    server = server624b
    sess = server.session_manager.create_session(
        title="Synthetic usable low", recording_source="upload")
    segments = [{"text": "usable content " * 20, "start": 0.0, "end": 60.0}]
    (sess.session_dir / "transcription_bundle.json").write_text(
        json.dumps({"segments": segments, "metadata": {}}), encoding="utf-8")
    monkeypatch.setattr(server_mod, "_transcriber", lambda: _stub_low())
    server.job_store.create("j-624b-u1", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-624b-u1", sess) is False
    assert (getattr(sess, "transcript_check", {}) or {}).get("usable") is True
    # Memo changes; the verified transcript itself is unchanged.
    sess.memo_raw_path.parent.mkdir(parents=True, exist_ok=True)
    sess.memo_raw_path.write_text("changed memo", encoding="utf-8")
    sess._save_metadata()
    server._reset_stage_for_new_minutes_job(sess)
    server.job_store.create("j-624b-u2", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-624b-u2", sess) is False
    assert (server.job_store.load("j-624b-u2") or {}).get("stage") != "failed"
    assert sess.review_stage != "failed"
    assert (getattr(sess, "transcript_check", {}) or {}).get("usable") is True


@pytest.mark.parametrize("silent", [False, True])
def test_memo_only_job_passes_actual_reason_to_authoring(server624b, monkeypatch, silent):
    server = server624b
    sess = _empty_session(server)
    sess.audio_path.write_bytes(b"synthetic-audio-624")
    sess.bundle_path.write_text("# Synthetic unusable transcript\n", encoding="utf-8")
    sess.save_memo_raw("Synthetic decision: review the draft tomorrow.")
    sess.audio_check = {"silent": silent, "peak_db": -95.0 if silent else -12.0, "spans": []}
    sess.review_stage = "transcript_low"
    sess.transcript_check = {"low": True, "usable": False}
    sess._save_metadata()
    monkeypatch.setattr(server, "check_session_audio", lambda session: session.audio_check)
    monkeypatch.setattr(server.job_runner, "handoff_to_lane", lambda *args: False)
    calls = []

    def capture_authoring(**kwargs):
        session = kwargs["session"]
        profile = {"usage": "기록형", "style": "미확인", "output": "미확인"}
        meta = {"title": "Synthetic memo meeting"}
        calls.append({
            "bundle": session.bundle_path.read_text(encoding="utf-8"),
            "metadata": json.loads((session.session_dir / "transcription_bundle.json")
                                   .read_text(encoding="utf-8"))["metadata"],
            "output": kwargs["transcription_output"],
            "prompts": [
                build_prompt_text(profile, meta, session_dir=session.session_dir,
                                  bundle_path=session.bundle_path),
                build_review_prompt_text(profile, meta, 1, 2, session_dir=session.session_dir),
            ],
        })
        return {"review_stage": "review_pending"}

    monkeypatch.setattr(server_mod, "trigger_meeting_pipeline_integration", capture_authoring)
    with patch.object(server_mod, "_run_cancellable",
                      side_effect=AssertionError("memo-only must not transcribe")) as transcribe:
        server.job_store.create("j-624b-memo", sess.session_id, "minutes", {"memo_only": True})
        server.run_minutes_job("j-624b-memo", sess.session_id, False, None, None, memo_only=True)
        transcribe.assert_not_called()

    done = server.job_store.load("j-624b-memo")
    assert done["stage"] == "review_pending", done
    assert done["result"]["memo_only_used"] is True
    assert len(calls) == 1
    captured = calls[0]
    reason = "silent_audio" if silent else "transcript_low"
    assert captured["metadata"] == {"memo_only": True, "reason": reason}
    reloaded = recording.SessionManager(base_dir=server.recordings_dir).get_session(sess.session_id)
    assert reloaded.last_transcript_receipt["reason"] == reason
    assert reloaded.audio_check["silent"] is silent
    assert "Synthetic decision: review the draft tomorrow." in captured["bundle"]
    for text in [captured["bundle"], *captured["prompts"]]:
        assert "메모에 없는 발언·결정·수치·이름" in text
        if silent:
            assert "녹음 없음 — 메모 기반 작성" in text
            assert "소리가 없어" in text
        else:
            assert "전사 없음 — 메모 기반 작성" in text
            assert "사용할 수 있는 전사 내용" in text
            assert "소리가 없어" not in text
            assert "마이크가 소리를 받지 못" not in text
            assert "녹음 없음" not in text
    if not silent:
        assert "소리가 없어" not in captured["output"]
        assert "사용할 수 있는 전사 내용" in captured["output"]


def test_non_silent_memo_bundle_retry_and_reload_preserve_reason_and_originals(server624b):
    server = server624b
    sess = _empty_session(server)
    sess.bundle_path.write_text("# Synthetic previous bundle\n", encoding="utf-8")
    sess.save_memo_raw("Synthetic memo remains intact.")
    transcript = sess.session_dir / "transcription_bundle.json"
    originals = {path.name: path.read_bytes() for path in (transcript, sess.bundle_path)}
    archive = inputs_mod.prepare_memo_only_bundle(sess, reason="transcript_low")
    memo_bytes = sess.memo_raw_path.read_bytes()
    metadata_bytes = transcript.read_bytes()
    # A torn Markdown base is rebuilt from its reason-bearing JSON sidecar.
    sess.bundle_path.write_text("# Interrupted memo bundle\n", encoding="utf-8")
    torn_bytes = sess.bundle_path.read_bytes()
    with patch.object(inputs_mod, "atomic_write_bytes", side_effect=OSError("synthetic disk failure")):
        assert inputs_mod.refresh_session_inputs_bundle(sess) is False
    assert sess.bundle_path.read_bytes() == torn_bytes
    assert transcript.read_bytes() == metadata_bytes
    assert sess.memo_raw_path.read_bytes() == memo_bytes
    assert archive is not None
    for name, original in originals.items():
        assert (archive / name).read_bytes() == original

    reloaded = recording.SessionManager(base_dir=server.recordings_dir).get_session(sess.session_id)
    assert inputs_mod.refresh_session_inputs_bundle(reloaded) is True
    repaired = reloaded.bundle_path.read_bytes()
    assert inputs_mod.session_inputs_bundle_is_complete(reloaded) is True
    assert reloaded.memo_raw_path.read_bytes() == memo_bytes
    assert transcript.read_bytes() == metadata_bytes
    assert "전사 없음 — 메모 기반 작성" in repaired.decode("utf-8")
    assert "소리가 없어" not in repaired.decode("utf-8")
    assert "마이크가 소리를 받지 못" not in repaired.decode("utf-8")
    assert "Synthetic memo remains intact." in repaired.decode("utf-8")
    again = recording.SessionManager(base_dir=server.recordings_dir).get_session(sess.session_id)
    assert inputs_mod.refresh_session_inputs_bundle(again) is True
    assert again.bundle_path.read_bytes() == repaired
    assert transcript.read_bytes() == metadata_bytes
    for name, original in originals.items():
        assert (archive / name).read_bytes() == original


@pytest.mark.parametrize("reason", [None, "", "unknown"])
def test_memo_only_without_a_silence_reason_does_not_infer_silence(server624b, reason):
    sess = _empty_session(server624b)
    meta = {"memo_only": True}
    if reason is not None:
        meta["reason"] = reason
    (sess.session_dir / "transcription_bundle.json").write_text(
        json.dumps({"metadata": meta, "segments": []}), encoding="utf-8")
    sess.bundle_path.write_text(inputs_mod.MEMO_ONLY_BUNDLE, encoding="utf-8")
    assert inputs_mod.refresh_session_inputs_bundle(sess) is True
    prompt = build_prompt_text({}, {"title": "Synthetic memo"}, session_dir=sess.session_dir,
                               bundle_path=sess.bundle_path)
    for text in (sess.bundle_path.read_text(encoding="utf-8"), prompt):
        assert "전사 없음 — 메모 기반 작성" in text
        assert "소리가 없어" not in text
        assert "마이크가 소리를 받지 못" not in text
    review_prompt = build_review_prompt_text(
        {}, {"title": "Synthetic memo"}, 1, 2, session_dir=sess.session_dir)
    assert "전사 없음 — 메모 기반 작성" in review_prompt
    assert "사용할 수 있는 전사 내용" in review_prompt
    assert "소리가 없어" not in review_prompt
    assert "마이크가 소리를 받지 못" not in review_prompt
    assert "녹음 없음" not in review_prompt
    for text in (prompt, review_prompt):
        assert "메모에 없는 발언·결정·수치·이름은 만들지 않는다" in text


@pytest.mark.parametrize("with_session_dir", [False, True])
def test_review_input_guidance_preserves_versions_and_clauses(tmp_path, with_session_dir):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    weekly = inputs / "weekly_plan.md"
    weekly.write_text("# Synthetic weekly plan\n", encoding="utf-8")
    (tmp_path / "transcription_bundle.json").write_text(
        json.dumps({"metadata": {"memo_only": True, "reason": "transcript_low"},
                    "segments": []}), encoding="utf-8")
    prompt = build_review_prompt_text(
        {"usage": "기록형", "style": "미확인", "output": "미확인"},
        {"title": "Synthetic memo", "title_source": "explicit",
         "confirmed_answers": [{"question": "Synthetic question", "answer": "Synthetic answer"}],
         "user_requests": ["Synthetic structure request"]},
        3, 4, external_name="v3-e.md",
        session_dir=tmp_path if with_session_dir else None, extra_inputs=(weekly,))
    sdir = str(tmp_path.resolve()) if with_session_dir else "{session_dir}"
    assert f"{sdir}/minutes/v3/minutes.md를 읽고" in prompt
    assert f"{sdir}/minutes/v4/minutes.md에 써라" in prompt
    assert f"{sdir}/minutes/v3/v3-e.md도 같은 기준으로 고쳐" in prompt
    assert f"{sdir}/minutes/v4/v4-e.md에 써라" in prompt
    assert f"작성본 파일({sdir}/minutes/v3/)은 수정하지 마라" in prompt
    assert "문서 프로필 기록형/미확인/미확인은 바꾸지 마라" in prompt
    assert "A부터 I까지 순서대로 원문과 대조" in prompt
    assert "I0 사실표" in prompt
    assert "서로 다른 키워드 질의 2종 이상" in prompt
    assert "- Synthetic question: Synthetic answer" in prompt
    assert "다시 (확인 필요)로 돌리지 마라" in prompt
    assert "- Synthetic structure request" in prompt
    assert "검토로 되돌리지 마라" in prompt
    assert "주간계획 문서:" in prompt
    assert str(weekly.resolve()) in prompt
    if with_session_dir:
        assert "입력 파일:\n" in prompt
        assert f"- 전사 원본(JSON, 화자·시각 포함): {tmp_path.resolve()}/transcription_bundle.json" in prompt
        assert f"- 추가 첨부: {weekly.resolve()}" in prompt
        assert "전사 없음 — 메모 기반 작성" in prompt
        assert "메모에 없는 발언·결정·수치·이름은 만들지 않는다" in prompt
    else:
        assert "입력 파일:\n" not in prompt
        assert "메모 기반 작성" not in prompt


def test_real_empty_short_density_still_holds_authoring(server624b, monkeypatch):
    from realminute.transcribe import transcript_density
    server = server624b
    sess = _empty_session(server)
    with patch("realminute.transcribe.detect_silence_intervals", return_value=[]):
        real_short = transcript_density([], "synthetic.m4a", 120.0)
    assert real_short["low"] is False
    monkeypatch.setattr(server_mod, "_transcriber", lambda: SimpleNamespace(
        transcript_density=lambda segs, path, dur: real_short))
    server.job_store.create("j-1630-empty-short", sess.session_id, "minutes", {"dry_run": False})
    assert server._hold_for_low_transcript("j-1630-empty-short", sess) is True
    check = getattr(sess, "transcript_check", {}) or {}
    assert check.get("low") is True
    assert "empty" in (check.get("reasons") or [])
    assert sess.review_stage == "transcript_low"
