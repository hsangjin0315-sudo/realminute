import hashlib
import json
from unittest import mock

import pytest

from realminute import recording, web
from realminute.job import SingleJobRunner
from reference_consent_fixture import reference_consent_given

DEAD_PID = 2 ** 30


def _quiet_server(recordings_dir, **kwargs):
    with mock.patch.object(recording.RecordingServer, "_audio_check_first_pass"), \
            mock.patch.object(recording.RecordingServer, "_sweep_loop"), \
            mock.patch.object(recording, "pretranscribe_enabled", return_value=False):
        return recording.RecordingServer(
            "127.0.0.1", 0, recordings_dir, bind=False, **kwargs)


def _write_reviewed_version(session_dir, vnum=1, reviewed=True):
    from test_ingest_stall_660 import _write_version
    _write_version(session_dir, vnum)
    if not reviewed:
        index_path = session_dir / "minutes" / "index.json"
        meta_path = session_dir / "minutes" / f"v{vnum}" / "meta.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        for ver in index.get("versions") or []:
            if isinstance(ver, dict) and ver.get("version") == vnum:
                ver.pop("trace", None)
        index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta.pop("trace", None)
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


def _seed_idle_session_with_version(server, title, reviewed=True):
    session = server.session_manager.create_session(title=title)
    _write_reviewed_version(session.session_dir, reviewed=reviewed)
    session.status = "completed"
    session.chunk_mode = "single"
    session.duration_seconds = 60.0
    session.transcribe_status = "completed"
    session.review_stage = "idle"
    session.minutes_current_version = 1
    session._save_metadata()
    return session


def _seed_revise_queued(server):
    session = _seed_idle_session_with_version(server, "Synthetic 768 revise queued")
    server.job_store.create("job_768_revise_q", session.session_id, "minutes",
                            {"kind": "revise", "request_text": "결정사항 추가",
                             "base_version": 1, "reuse_transcript": True, "mode": "live"})
    server.job_store.update("job_768_revise_q", stage="queued", owner_pid=DEAD_PID)
    return session.session_id


def _seed_review_only_running(server):
    session = _seed_idle_session_with_version(
        server, "Synthetic 768 review running", reviewed=False)
    source_path = session.session_dir / "minutes" / "v1" / "minutes.md"
    source_path.write_bytes(source_path.read_bytes().replace(b"\r\n", b"\n"))
    source_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()
    server.job_store.create("job_768_review_r", session.session_id, "minutes",
                            {"kind": "review_only", "base_version": 1,
                             "source_sha": source_sha, "reuse_transcript": True, "mode": "live"})
    server.job_store.update("job_768_review_r", stage="running", owner_pid=DEAD_PID,
                            claimed_by=DEAD_PID, attempts=1)
    return session.session_id


def _seed_freelane_queued(server):
    session = _seed_idle_session_with_version(server, "Synthetic 768 freelane queued")
    server.job_store.create("job_768_free_q", session.session_id, "minutes",
                            {"reuse_transcript": True, "mode": "live",
                             "transcription_free": True})
    server.job_store.update("job_768_free_q", stage="queued", owner_pid=DEAD_PID)
    return session.session_id


def _seed_two_version_review_case(server):
    session = server.session_manager.create_session(title="Synthetic 768 two version")
    for vnum in (1, 2):
        source = ("# weekly\n\n## decisions\n- ship it\n\nversion %d\n" % vnum).encode("utf-8")
        vdir = session.session_dir / "minutes" / ("v%d" % vnum)
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "minutes.md").write_bytes(source)
        digest = hashlib.sha256(source).hexdigest()
        meta = {"version": vnum, "sha256": digest, "stage": "review_pending",
                "validation_errors": [], "needs_confirmation": [],
                "files": [{"name": "minutes.md", "kind": "main", "sha256": digest}]}
        if vnum == 1:
            meta["trace"] = {"review": {"of_version": 1}}
        else:
            meta["trace"] = {}
        (vdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False),
                                        encoding="utf-8")
    versions = [json.loads((session.session_dir / "minutes" / ("v%d" % vnum)
                            / "meta.json").read_text(encoding="utf-8")) for vnum in (1, 2)]
    (session.session_dir / "minutes" / "index.json").write_text(
        json.dumps({"current_version": 2, "versions": versions},
                   ensure_ascii=False), encoding="utf-8")
    session.status = "completed"
    session.chunk_mode = "single"
    session.duration_seconds = 60.0
    session.transcribe_status = "completed"
    session.review_stage = "idle"
    session.minutes_current_version = 2
    session._save_metadata()
    source_path = session.session_dir / "minutes" / "v2" / "minutes.md"
    source_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()
    server.job_store.create("job_768_two_rev", session.session_id, "minutes",
                            {"kind": "review_only", "base_version": 2,
                             "source_sha": source_sha, "reuse_transcript": True, "mode": "live"})
    server.job_store.update("job_768_two_rev", stage="queued", owner_pid=DEAD_PID)
    return session.session_id


def _restart_over_same_dir(recordings_dir, calls):
    def fake_submit(self, session_id, phase, request, fn_factory, on_accept=None,
                    initial=None):
        calls.append({"session_id": session_id, "phase": phase,
                      "request": dict(request or {}),
                      "initial": dict(initial or {})})
        record = {"job_id": "auto_768_stub", "session_id": session_id,
                  "phase": phase, "stage": "queued"}
        return record, True

    with mock.patch.object(SingleJobRunner, "submit", fake_submit):
        return _quiet_server(recordings_dir)


def _get(server, sid, path, **query):
    handler = web.MeetingsHandlerMixin()
    handler.command = "GET"
    handler._meet_backend_or_503 = lambda: server
    responses = []
    handler._write_json = lambda status, body: responses.append((int(status), body))
    params = {"session_id": [sid], **{key: [str(value)] for key, value in query.items()}}
    with mock.patch.object(web, "_ensure_host"):
        assert handler._route_meetings_get(path, params, None)
    assert len(responses) == 1
    return responses[0]


@pytest.fixture
def restarted_768(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    sid_revise = _seed_revise_queued(server)
    sid_review = _seed_review_only_running(server)
    sid_free = _seed_freelane_queued(server)
    server.shutdown()
    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        yield restarted, sid_revise, sid_review, sid_free, calls
    finally:
        restarted.shutdown()


@pytest.mark.parametrize("sid_index,job_id", [(1, "job_768_revise_q"), (2, "job_768_review_r")])
def test_interrupted_author_job_marks_session_unclear(restarted_768, sid_index, job_id):
    restarted, sid_revise, sid_review, _, _ = restarted_768
    sid = sid_revise if sid_index == 1 else sid_review
    record = restarted.job_store.load(job_id)
    assert record["stage"] == "unclear_retry_needed"
    session = restarted.session_manager.get_session(sid)
    assert session.review_stage == "unclear_retry_needed"
    assert session.to_dict()["status_bucket"] == "failed"


def test_interrupted_author_job_lists_as_failed(restarted_768):
    restarted, sid_revise, _, _, _ = restarted_768
    status, detail = _get(restarted, sid_revise, "/api/meetings/session", id=sid_revise)
    assert status == 200
    assert detail["session"]["status_bucket"] == "failed"

    status, active = _get(restarted, sid_revise, "/api/meetings/sessions", status="active")
    assert status == 200
    assert sid_revise not in [r["session_id"] for r in active["sessions"]]

    status, failed = _get(restarted, sid_revise, "/api/meetings/sessions", status="failed")
    assert status == 200
    rows = [r for r in failed["sessions"] if r["session_id"] == sid_revise]
    assert len(rows) == 1
    assert rows[0]["status_bucket"] == "failed"


def test_interrupted_author_job_recovery_is_user_retryable(restarted_768):
    restarted, sid_revise, sid_review, _, _ = restarted_768
    with mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                            return_value=None):
        status, data = _get(restarted, sid_revise, "/api/meetings/recovery/status",
                            version="current")
    assert status == 200
    assert data["phase"] == "minutes_failed"
    assert data["reason_code"] == "author_interrupted"
    assert data["recoverability"] == "user"
    assert data["action"] == "revise"
    assert data["action"] != "ops"
    assert data["job_id"] == "job_768_revise_q"

    with mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                            return_value=None):
        status, data = _get(restarted, sid_review, "/api/meetings/recovery/status",
                            version="current")
    assert status == 200
    assert data["recoverability"] == "user"
    assert data["action"] == "review_resume"
    assert data["job_id"] == "job_768_review_r"


def test_interrupted_freelane_job_is_not_auto_rerun(restarted_768):
    restarted, _, _, sid_free, calls = restarted_768
    assert calls == []
    record = restarted.job_store.load("job_768_free_q")
    assert record["stage"] == "unclear_retry_needed"
    session = restarted.session_manager.get_session(sid_free)
    assert session.review_stage == "unclear_retry_needed"


def test_interrupted_author_job_manual_retry_accepted(restarted_768):
    restarted, sid_revise, sid_review, _, _ = restarted_768
    res = restarted.submit_revise_job(sid_revise, "결정사항 추가", 1)
    assert res["ok"] is True
    res = restarted.submit_review_only_job(sid_review, 1)
    assert res["ok"] is True


def test_interrupted_review_only_rejects_wrong_source_sha(tmp_path):
    recordings = tmp_path / "recordings"
    server = _quiet_server(recordings)
    try:
        sid = _seed_review_only_running(server)
        job_id = "job_768_review_r"
        request = server.job_store.load(job_id)["request"]
        server.job_store.update(job_id, request={**request, "source_sha": "x"})
    finally:
        server.shutdown()

    with mock.patch.object(recording.RecordingServer, "run_review_only_job") as review:
        restarted = _quiet_server(recordings)
        try:
            with mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                                    return_value=None):
                status, data = _get(restarted, sid, "/api/meetings/recovery/status",
                                    version="current")
            assert status == 200
            assert data["action"] == "select_version"
            assert data["reason_code"] == "version_changed"

            with mock.patch.object(restarted.job_runner, "submit",
                                    wraps=restarted.job_runner.submit) as submit:
                res = restarted.submit_review_only_job(sid, 1)
                assert res["ok"] is False
                assert res["status"] == 409
                submit.assert_not_called()
        finally:
            restarted.shutdown()
        review.assert_not_called()


def test_queued_review_rejects_replaced_requester(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    try:
        session = _seed_idle_session_with_version(server, "Synthetic review", reviewed=False)
        sid = session.session_id
        with mock.patch.object(server.job_runner, "submit",
                               return_value=({"job_id": "queued", "stage": "queued"}, True)) as submit:
            assert server.submit_review_only_job(sid, 1, requester={"id": "first"})["ok"]
        request, factory = submit.call_args.args[2:4]
        server.job_store.create("queued", sid, "minutes", dict(request, requested_by={"id": "second"}))
        with mock.patch("realminute.recording.server.runner_for") as runner:
            factory("queued")()
        runner.assert_not_called()
        assert server.job_store.load("queued")["stage"] == "failed"
        assert session.minutes_current_version == 1
    finally:
        server.shutdown()


def test_freelane_queued_with_unclear_transcribe_is_not_auto_rerun(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    session = _seed_idle_session_with_version(server, "Synthetic 768 freelane unclear")
    session.transcribe_status = "unclear_retry_needed"
    session._save_metadata()
    sid = session.session_id
    server.job_store.create("job_768_free_u", sid, "minutes",
                            {"reuse_transcript": True, "mode": "live",
                             "transcription_free": True})
    server.job_store.update("job_768_free_u", stage="queued", owner_pid=DEAD_PID)
    server.shutdown()

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        record = restarted.job_store.load("job_768_free_u")
        assert record["stage"] == "unclear_retry_needed"
        assert restarted.session_manager.get_session(sid).review_stage == "idle"
    finally:
        restarted.shutdown()


def test_repeated_startup_keeps_interrupted_author_marking(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_revise_queued(server)
    server.shutdown()

    calls = []
    first = _restart_over_same_dir(tmp_path / "recordings", calls)
    first.shutdown()
    assert calls == []

    calls2 = []
    second = _restart_over_same_dir(tmp_path / "recordings", calls2)
    try:
        assert calls2 == []
        record = second.job_store.load("job_768_revise_q")
        assert record["stage"] == "unclear_retry_needed"
        assert [s.get("stage") for s in record.get("stages") or []].count(
            "unclear_retry_needed") == 1
        assert second.session_manager.get_session(sid).review_stage == "unclear_retry_needed"
    finally:
        second.shutdown()


def test_startup_does_not_clobber_settled_sessions(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    cancelled = _seed_idle_session_with_version(server, "Synthetic 768 settled cancelled")
    server.job_store.create("job_768_cancelled", cancelled.session_id, "minutes",
                            {"kind": "revise", "request_text": "취소된 요청",
                             "base_version": 1, "reuse_transcript": True, "mode": "live"})
    server.job_store.update("job_768_cancelled", stage="cancelled",
                            error="사용자 취소", owner_pid=DEAD_PID)
    cancelled.review_stage = "cancelled"
    cancelled._save_metadata()

    replaced = _seed_idle_session_with_version(server, "Synthetic 768 settled replaced")
    server.job_store.create("job_768_old", replaced.session_id, "minutes",
                            {"kind": "revise", "request_text": "옛 요청",
                             "base_version": 1, "reuse_transcript": True, "mode": "live"})
    server.job_store.update("job_768_old", stage="unclear_retry_needed",
                            error="서버 재시작", owner_pid=DEAD_PID)
    server.job_store.create("job_768_new", replaced.session_id, "minutes",
                            {"kind": "revise", "request_text": "새 요청",
                             "base_version": 1, "reuse_transcript": True, "mode": "live"})
    server.job_store.update(
        "job_768_new", stage="review_pending", owner_pid=DEAD_PID,
        result={"minutes_version": 1, "minutes_versions": [1],
                "review_stage": "review_pending"})
    replaced.review_stage = "review_pending"
    replaced._save_metadata()

    damaged = _seed_idle_session_with_version(server, "Synthetic 768 settled damaged")
    server.job_store.create("job_768_damaged", damaged.session_id, "minutes",
                            {"kind": "review_only", "base_version": 1,
                             "source_sha": "x", "reuse_transcript": True, "mode": "live"})
    server.job_store.update("job_768_damaged", stage="running", owner_pid=DEAD_PID,
                            claimed_by=DEAD_PID, attempts=1)
    damaged_sid = damaged.session_id
    damaged_dir = damaged.session_dir
    server.shutdown()
    (damaged_dir / "metadata.json").write_text("{broken", encoding="utf-8")

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        assert restarted.job_store.load("job_768_cancelled")["stage"] == "cancelled"
        assert restarted.session_manager.get_session(
            cancelled.session_id).review_stage == "cancelled"
        assert restarted.job_store.load("job_768_new")["stage"] == "review_pending"
        assert restarted.session_manager.get_session(
            replaced.session_id).review_stage == "review_pending"
        session = restarted.session_manager.get_session(damaged_sid)
        assert session.metadata_damaged
        assert session.review_stage == "idle"
    finally:
        restarted.shutdown()


def test_retimed_old_attempt_does_not_mask_newer_settled(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    session = _seed_idle_session_with_version(server, "Synthetic 768 retimed",
                                              reviewed=False)
    session.review_stage = "review_pending"
    session._save_metadata()
    sid = session.session_id
    server.job_store.create("job_768_ret_old", sid, "minutes",
                            {"kind": "revise", "request_text": "old",
                             "base_version": 1, "reuse_transcript": True, "mode": "live"})
    server.job_store.update("job_768_ret_old", stage="queued", owner_pid=DEAD_PID)
    server.job_store.create("job_768_ret_new", sid, "minutes",
                            {"kind": "revise", "request_text": "new",
                             "base_version": 1, "reuse_transcript": True, "mode": "live"})
    server.job_store.update("job_768_ret_new", stage="review_pending",
                            owner_pid=DEAD_PID,
                            result={"minutes_version": 1, "minutes_versions": [1],
                                    "review_stage": "review_pending"})
    assert server.job_store.load("job_768_ret_old")["created_at"] < \
        server.job_store.load("job_768_ret_new")["created_at"]
    server.shutdown()

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        assert restarted.job_store.load("job_768_ret_old")["stage"] == "unclear_retry_needed"
        assert restarted.job_store.load("job_768_ret_old")["updated_at"] > \
            restarted.job_store.load("job_768_ret_new")["updated_at"]
        assert restarted.session_manager.get_session(sid).review_stage == "review_pending"
        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                                return_value=None):
            status, data = _get(restarted, sid, "/api/meetings/recovery/status",
                                version="current")
        assert status == 200
        assert data["reason_code"] != "author_interrupted"
    finally:
        restarted.shutdown()


def test_interrupted_review_only_serves_matching_current_selection(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_two_version_review_case(server)
    server.shutdown()

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                                return_value=None):
            status, data = _get(restarted, sid, "/api/meetings/recovery/status",
                                version="current")
        assert status == 200
        assert data["action"] == "review_resume"
        assert data["reason_code"] == "author_interrupted"
        assert data["target_version"] == 2
        assert data["job_id"] == "job_768_two_rev"
    finally:
        restarted.shutdown()


def test_interrupted_review_only_ignores_historical_selection(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_two_version_review_case(server)
    server.shutdown()

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                                return_value=None):
            status, data = _get(restarted, sid, "/api/meetings/recovery/status",
                                version="1")
        assert status == 200
        assert data["action"] != "review_resume"
        assert data["target_version"] == 1
    finally:
        restarted.shutdown()


def test_interrupted_review_only_skips_reviewed_target(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_two_version_review_case(server)
    session = server.session_manager.get_session(sid)
    index_path = session.session_dir / "minutes" / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for ver in index.get("versions") or []:
        if isinstance(ver, dict) and ver.get("version") == 2:
            ver["trace"] = {"review": {"of_version": 2}}
    index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    server.shutdown()

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                                return_value=None):
            status, data = _get(restarted, sid, "/api/meetings/recovery/status",
                                version="current")
        assert status == 200
        assert data["action"] != "review_resume"
    finally:
        restarted.shutdown()


def test_interrupted_review_only_skips_changed_target(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_two_version_review_case(server)
    session = server.session_manager.get_session(sid)
    (session.session_dir / "minutes" / "v2" / "minutes.md").write_text(
        "# weekly\n\nedited after submit\n", encoding="utf-8")
    server.shutdown()

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                                return_value=None):
            status, data = _get(restarted, sid, "/api/meetings/recovery/status",
                                version="current")
        assert status == 200
        assert data["action"] != "review_resume"
        assert data["reason_code"] == "version_changed"
    finally:
        restarted.shutdown()


def test_interrupted_review_only_skips_missing_selection(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_two_version_review_case(server)
    server.shutdown()

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                                return_value=None):
            status, data = _get(restarted, sid, "/api/meetings/recovery/status",
                                version="99")
        assert status == 200
        assert data["action"] != "review_resume"
    finally:
        restarted.shutdown()


def test_interrupted_review_only_skips_user_edited_target(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    sid = _seed_two_version_review_case(server)
    session = server.session_manager.get_session(sid)
    index_path = session.session_dir / "minutes" / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    for ver in index.get("versions") or []:
        if isinstance(ver, dict) and ver.get("version") == 2:
            ver["origin"] = "user_edit"
    index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    server.shutdown()

    calls = []
    restarted = _restart_over_same_dir(tmp_path / "recordings", calls)
    try:
        assert calls == []
        with mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                                return_value=None):
            status, data = _get(restarted, sid, "/api/meetings/recovery/status",
                                version="current")
        assert status == 200
        assert data["action"] != "review_resume"
    finally:
        restarted.shutdown()


def test_interrupted_revise_of_existing_version_is_not_first_authoring_failure(tmp_path):
    server = _quiet_server(tmp_path / "recordings")
    try:
        sid = _seed_idle_session_with_version(server, "Synthetic 768 revise interruption").session_id
        job_id = "job_768_revise_interrupted"
        server.job_store.create(job_id, sid, "minutes",
                                {"kind": "revise", "request_text": "결정사항 추가",
                                 "base_version": 1, "reuse_transcript": True, "mode": "live"})
        server.job_store.update(job_id, stage="unclear_retry_needed",
                                error="서버 재시작 전 실행 중이던 작업 — 전사·작성 완료 여부 불명확.")
        path = server.job_store._path(job_id)
        record = json.loads(path.read_text(encoding="utf-8"))
        record["stages"] = [{"stage": "awaiting_answer", "at": "2026-01-01T00:00:00"},
                            {"stage": "unclear_retry_needed", "at": "2026-01-01T00:00:01"}]
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        with mock.patch.object(recording.RecordingServer, "_verified_transcript_available",
                               return_value=True), \
                mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                                  return_value=None), \
                mock.patch.object(web.MeetingsHandlerMixin, "_requester_id",
                                  return_value=None, create=True):
            status, data = _get(server, sid, "/api/meetings/recovery/status", version="2")
        assert status == 200
        assert data["reason_code"] == "author_failed", data
        assert data["action"] == "revise", data
        assert data["target_version"] == 1, data
        assert "기존 회의록 v1은 그대로 보존돼 있습니다" in data["action_detail"]
        assert "수정 대화에서 같은 요청을 다시 보내" in data["action_detail"]
    finally:
        server.shutdown()


def _seed_interrupted_revise(server, *, base_version=1, pre_stage="awaiting_answer"):
    sid = _seed_idle_session_with_version(server, "Synthetic 768 revise boundary").session_id
    job_id = "job_768_revise_boundary"
    server.job_store.create(job_id, sid, "minutes",
                            {"kind": "revise", "request_text": "결정사항 추가",
                             "base_version": base_version, "reuse_transcript": True, "mode": "live"})
    server.job_store.update(job_id, stage="unclear_retry_needed",
                            error="서버 재시작 전 실행 중이던 작업 — 전사·작성 완료 여부 불명확.")
    path = server.job_store._path(job_id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["stages"] = [{"stage": pre_stage, "at": "2026-01-01T00:00:00"},
                        {"stage": "unclear_retry_needed", "at": "2026-01-01T00:00:01"}]
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return sid, server.session_manager.get_session(sid)


def _revise_boundary_status(server, sid, version):
    with mock.patch.object(recording.RecordingServer, "_verified_transcript_available",
                           return_value=True), \
            mock.patch.object(web.MeetingsHandlerMixin, "_meet_transcribe_blocked",
                              return_value=None), \
            mock.patch.object(web.MeetingsHandlerMixin, "_requester_id",
                              return_value=None, create=True):
        return _get(server, sid, "/api/meetings/recovery/status", version=version)


@pytest.mark.parametrize("pre_stage", ["awaiting_answer", "queued"])
@pytest.mark.parametrize("case", ["missing_base", "changed_current"])
def test_interrupted_revise_checks_current_version_and_base_file(tmp_path, case, pre_stage):
    server = _quiet_server(tmp_path / "recordings")
    try:
        sid, session = _seed_interrupted_revise(server, pre_stage=pre_stage)
        minutes_dir = session.session_dir / "minutes"
        index_path = minutes_dir / "index.json"
        if case == "missing_base":
            (minutes_dir / "v1" / "minutes.md").unlink()
        else:
            index = json.loads(index_path.read_text(encoding="utf-8"))
            index["current_version"] = 2
            index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
        status, data = _revise_boundary_status(server, sid, "2")
        assert status == 200
        assert data["action"] == "select_version", data
        assert data["reason_code"] == "version_changed", data
        assert "현재 판본을 확인" in data["action_detail"]
        assert "수정 대화에서 같은 요청" not in data["action_detail"]
    finally:
        server.shutdown()
