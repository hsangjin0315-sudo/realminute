"""realminute.publish: request bookkeeping around a host publisher.

Sessions are built in a temporary folder; publishers are fakes. Nothing is written outside the folder.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from realminute import publish
from realminute.job import JobStore, SingleJobRunner

from test_web_confirm import eager_publish_worker

MINUTES = "# 주간 회의\n\n## 회의 개요\n- 목적: 일정 점검\n\n## 결정사항\n- 다음 주 현장 점검을 진행함\n"


def test_web_import_defers_job_settings_until_host_init(tmp_path):
    # The suite imports job during collection, so inspect a fresh interpreter.
    code = textwrap.dedent("""\
        import os
        import sys
        from pathlib import Path
        from unittest import mock

        sys.path.insert(0, sys.argv[1])
        host = Path(sys.argv[2])
        os.environ['MINUTES_REPO_ROOT'] = str(host / 'before-host-init')
        from realminute import web, publish
        assert 'realminute.job' not in sys.modules, 'web imported job before host setup'
        initialized = []

        def host_init():
            os.environ['MINUTES_REPO_ROOT'] = str(host)
            os.environ['MINUTES_SEARCH_CLI'] = 'synthetic-search'
            initialized.append(True)

        web.configure(host_init=host_init)
        web._ensure_host()
        web._ensure_host()
        assert initialized == [True]
        from realminute import job
        assert job.REPO_ROOT == host.resolve()
        assert job.SEARCH_CLI == 'synthetic-search'
        assert job.AGENT_WORKDIR == host.resolve()
        # Publication must still use job's one process-wide model guard.
        with mock.patch.object(job, 'PAID_MODEL_LOCK') as lock:
            operation = mock.Mock(return_value='synthetic-result')
            result = publish.call_paid_model(operation, 'synthetic-input',
                                            should_cancel=lambda: False, extra=7)
            assert result == 'synthetic-result'
            operation.assert_called_once_with('synthetic-input', extra=7)
            lock.__enter__.assert_called_once()
            lock.__exit__.assert_called_once()
        """)
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code,
         str(Path(__file__).resolve().parents[1] / "src"), str(tmp_path / "host")],
        cwd=tmp_path, env={}, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def make_session(tmp: Path, versions: int = 2, reviewed: bool = True, title: str = "주간 회의") -> Path:
    session = tmp / "sess-a"
    entries = []
    for v in range(1, versions + 1):
        text = MINUTES + f"\n판본 {v}\n"
        vdir = session / "minutes" / f"v{v}"
        vdir.mkdir(parents=True)
        (vdir / "minutes.md").write_text(text, encoding="utf-8")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        meta = {"version": v, "sha256": digest, "stage": "review_pending", "validation_errors": [],
                "needs_confirmation": [], "files": [{"name": "minutes.md", "kind": "main", "sha256": digest}]}
        if reviewed:
            meta["trace"] = {"review": {"of_version": v}}
        (vdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        entries.append(meta)
    (session / "minutes" / "index.json").write_text(
        json.dumps({"current_version": versions, "versions": entries}, ensure_ascii=False), encoding="utf-8")
    (session / "metadata.json").write_text(json.dumps({"title": title}, ensure_ascii=False), encoding="utf-8")
    return session


def snapshot(session: Path, version: int = 2, project: str = "일반 회의", at: str = "2026-10-13T01:00:00Z"):
    built = publish.build_snapshot(session, "sess-a", version, "record", project, requested_at=at,
                                   meeting_date="2026-10-12")
    assert built["ok"], built
    return built["snapshot"]


class FakePublisher:
    def __init__(self, outcomes=None):
        self.calls = []
        self.outcomes = list(outcomes or [])

    def publish(self, request, checkpoint):
        self.calls.append(request)
        if self.outcomes:
            out = self.outcomes.pop(0)
            if callable(out):
                return out(request, checkpoint)
            return out
        return {"state": "done", "result": {"wiki_path": f"wiki/meetings/{request['document_id']}.md"}}

    def document_url(self, result):
        return "/w/" + result["wiki_path"][len("wiki/"):-3] if result.get("wiki_path") else None


def submit(session, snap=None):
    out = publish.submit_request(session, snap or snapshot(session))
    return out, out["record"]["request_id"]


def test_request_id_ignores_meeting_date(tmp_path):
    session = make_session(tmp_path)
    snap = snapshot(session)
    without = {k: v for k, v in snap.items() if k != "meeting_date"}
    assert publish.snapshot_request_id(snap) == publish.snapshot_request_id(without)
    assert snap["meeting_date"] == "2026-10-12"


def test_publish_records_result_and_applied(tmp_path):
    session = make_session(tmp_path)
    out, rid = submit(session)
    assert out["note"] == "accepted"
    pub = FakePublisher()
    done = publish.run_once(session, rid, pub)
    assert done["ok"] and done["record"]["state"] == "done"
    request = pub.calls[0]
    assert request["meeting_date"] == "2026-10-12"
    assert request["document_id"] == "주간_회의_sess-a"
    assert Path(request["staged_path"]).read_text(encoding="utf-8") == (
        session / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8")
    state = json.loads((session / "ingest" / "state.json").read_text(encoding="utf-8"))
    assert [a["version"] for a in state["applied"]] == [2]
    shown = publish.present(done["record"], 1, pub)
    assert shown["status"] == "done" and shown["wiki_url"] == "/w/meetings/주간_회의_sess-a"


def test_same_content_is_not_published_twice(tmp_path):
    session = make_session(tmp_path)
    _out, rid = submit(session)
    publish.run_once(session, rid, FakePublisher())
    again = publish.submit_request(session, snapshot(session, at="2026-10-13T02:00:00Z"))
    assert again["note"] == "same_content"
    resent = publish.submit_request(session, snapshot(session, at="2026-10-13T01:00:00Z"))
    assert resent["note"] == "resent"


def test_reclick_while_held_joins_instead_of_new_record(tmp_path):
    # #188: a held publish keeps its question form; a repeated click with a
    # fresh timestamp must not record a new pending request or bypass caps.
    session = make_session(tmp_path)
    _out, rid = submit(session)
    held = publish.run_once(session, rid, FakePublisher([{
        "state": "needs_review", "block": "verify_failed", "error": "need q",
        "questions": [{"id": "q1", "question": "Q?"}]}]))
    assert held["record"]["state"] == "needs_review"
    again = publish.submit_request(session, snapshot(session, at="2026-10-13T02:00:00Z"))
    assert again["note"] == "resent" and again["is_new"] is False
    assert again["record"]["request_id"] == rid
    recs = publish.records_for_version(session, 2)
    assert len(recs) == 1 and recs[0]["state"] == "needs_review"
    shown = publish.display_request(session, 2, recs, FakePublisher())
    assert shown["status"] == "needs_confirm" and shown["questions"] == [{"id": "q1", "question": "Q?"}]


def test_busy_submit_stores_nothing(tmp_path):
    # #188: while another ingest run is active, a new request is refused
    # before storing, so the held/failed request stays the newest on screen.
    session = make_session(tmp_path)

    class BusyStore:
        def find_active(self, _sid, _phase):
            return {"job_id": "job-busy", "request": {"ingest_request_id": "other"}}

    out = publish.submit_request(
        session, snapshot(session), job_runner=object(), job_store=BusyStore(),
        run_fn_factory=lambda *a: (lambda: None))
    assert out["note"] == "busy" and out["is_new"] is False
    assert publish.records_for_version(session, 2) == []


def test_request_time_503_refusal_survives_reload(tmp_path):
    # #188: a request-time 503 (unavailable publisher) is recorded apart from
    # records so the confirmed version still shows its failure after reload.
    session = make_session(tmp_path)
    entry = publish.record_refusal(session, 2, "위키 등록이 연결되지 않았습니다.", "runner_missing")
    assert entry["block"] == "runner_missing"
    assert publish.records_for_version(session, 2) == []
    # Reload from disk: the refusal is still there.
    reloaded = publish.read_refusal(session, 2)
    assert reloaded is not None and reloaded["error"] == "위키 등록이 연결되지 않았습니다."
    assert reloaded["block"] == "runner_missing"
    shown = publish.display_request(session, 2, publish.records_for_version(session, 2), FakePublisher())
    assert shown is None


def test_busy_refusal_keeps_held_questions_after_reload(tmp_path):
    # #188: a 409 while held stores the refusal apart; the hold's questions
    # stay the newest record and both survive reload.
    session = make_session(tmp_path)
    _out, rid = submit(session)
    held = publish.run_once(session, rid, FakePublisher([{
        "state": "needs_review", "block": "verify_failed", "error": "need q",
        "questions": [{"id": "q1", "question": "Q?"}]}]))
    assert held["record"]["state"] == "needs_review"

    class BusyStore:
        def find_active(self, _sid, _phase):
            return {"job_id": "job-busy", "request": {"ingest_request_id": "other"}}

    # A changed draft while another run is active: the click is refused apart,
    # the original hold stays the newest record.
    (session / "minutes" / "v2" / "minutes.md").write_text(MINUTES + "\n판본 2 개정\n", encoding="utf-8")
    out = publish.submit_request(
        session, snapshot(session, at="2026-10-13T03:00:00Z"), job_runner=object(),
        job_store=BusyStore(), run_fn_factory=lambda *a: (lambda: None))
    assert out["note"] == "busy" and out["is_new"] is False
    recs = publish.records_for_version(session, 2)
    assert len(recs) == 1 and recs[0]["request_id"] == rid
    shown = publish.display_request(session, 2, recs, FakePublisher())
    assert shown["status"] == "needs_confirm" and shown["questions"] == [{"id": "q1", "question": "Q?"}]
    refusal = publish.read_refusal(session, 2)
    assert refusal is not None and refusal["block"] == "eligibility_busy"
    # Reload: held record and sidecar refusal are both intact.
    assert publish.load_record(session, rid)["state"] == "needs_review"
    assert publish.read_refusal(session, 2)["error"] == refusal["error"]


def test_approve_after_resume_limit_is_refused_without_new_call(tmp_path):
    # #188: after the retry budget is spent, question-free approval is refused
    # and schedules no new paid publisher call.
    session = make_session(tmp_path)

    class DummyRunner:
        def __init__(self):
            self.calls = 0

        def submit(self, *args):
            self.calls += 1
            return ({"job_id": f"job-{self.calls}"}, None)

    class DummyStore:
        def find_active(self, _sid, _phase):
            return None

        def update(self, *args, **kwargs):
            return None

    runner, store = DummyRunner(), DummyStore()
    factory = lambda *a: (lambda: None)  # noqa: E731
    _out, rid = submit(session)
    pub = FakePublisher([{"state": "needs_review", "block": "wiki_changed",
                          "error": "위키가 바뀌었습니다"}])
    held = publish.run_once(session, rid, pub)
    assert held["record"]["state"] == "needs_review"
    assert "questions" not in held["record"]
    # Spend the budget through question-free approvals that keep holding.
    for _ in range(publish.INGEST_RESUME_MAX):
        approved = publish.approve_request(
            session, rid, job_runner=runner, job_store=store, run_fn_factory=factory)
        assert approved["note"] == "approved", approved
        back = publish.run_once(session, rid, FakePublisher([{
            "state": "needs_review", "block": "wiki_changed", "error": "위키가 바뀌었습니다"}]))
        assert back["record"]["state"] == "needs_review"
    record = publish.load_record(session, rid)
    assert int(record.get("resume_count") or 0) >= publish.INGEST_RESUME_MAX
    calls_before = runner.calls
    refused = publish.approve_request(
        session, rid, job_runner=runner, job_store=store, run_fn_factory=factory)
    assert refused["ok"] is False and refused["note"] == "resume_limit"
    assert refused["record"]["state"] == "needs_review"
    assert refused["record"]["block"] == "resume_limit"
    assert runner.calls == calls_before
    assert publish.load_record(session, rid)["block"] == "resume_limit"


def test_unreviewed_version_waits_for_a_person(tmp_path):
    session = make_session(tmp_path, reviewed=False)
    out, rid = submit(session)
    assert out["note"] == "block"
    assert out["record"]["state"] == "needs_review"
    assert out["record"]["block"] == "eligibility_blocked"
    assert "검토" in out["record"]["error"]
    assert publish.run_once(session, rid, FakePublisher())["ok"] is False


def test_changed_version_fails(tmp_path):
    session = make_session(tmp_path)
    snap = snapshot(session)
    (session / "minutes" / "v2" / "minutes.md").write_text("# 바뀐 본문\n", encoding="utf-8")
    out = publish.submit_request(session, snap)
    assert out["note"] == "fail" and out["record"]["block"] == "eligibility_failed"


def test_questions_then_approval_delivers_answers_once(tmp_path):
    session = make_session(tmp_path)
    _out, rid = submit(session)
    pub = FakePublisher([{"state": "needs_review", "block": "verify_failed", "error": "확인 필요",
                          "questions": [{"id": "q1", "question": "귀속 사업은?"}]}])
    held = publish.run_once(session, rid, pub)
    assert held["record"]["state"] == "needs_review"
    assert held["record"]["questions"][0]["id"] == "q1"
    assert publish.present(held["record"], 1)["status"] == "needs_confirm"
    # Resume without answers is refused while questions are open.
    assert publish.resume_request(session, rid)["note"] == "questions"
    approved = publish.approve_request(session, rid, answers=[{"id": "q1", "answer": "일반 회의"}])
    assert approved["note"] == "approved" and approved["record"]["state"] == "pending"
    done = publish.run_once(session, rid, pub)
    assert done["record"]["state"] == "done"
    assert pub.calls[1]["answers"] == [{"id": "q1", "answer": "일반 회의"}]
    assert "questions" not in done["record"] and "resume_answers" not in done["record"]


def test_checkpoint_survives_a_crash_and_comes_back_as_memo(tmp_path):
    session = make_session(tmp_path)
    _out, rid = submit(session)

    def crash(request, checkpoint):
        checkpoint({"base": "rev-1", "state": "ignored"})
        raise RuntimeError("worker died")

    failed = publish.run_once(session, rid, FakePublisher([crash]))
    assert failed["record"]["state"] == "failed" and failed["record"]["block"] == "runner_error"
    assert failed["record"]["base"] == "rev-1"
    resumed = publish.resume_request(session, rid)
    # No job runner here: resume re-checks and reports that execution is not wired.
    assert resumed["ok"] is False
    pub = FakePublisher()
    record = publish.load_record(session, rid)
    record["state"] = "pending"
    state = publish._load_state(session)
    state["records"][rid] = record
    publish._save_state(session, state)
    assert publish.run_once(session, rid, pub)["record"]["state"] == "done"
    assert pub.calls[0]["memo"] == {"base": "rev-1"}


def test_refused_block_is_not_resumed(tmp_path):
    session = make_session(tmp_path)
    _out, rid = submit(session)
    publish.run_once(session, rid, FakePublisher([{"state": "needs_review", "block": "wiki_changed",
                                                   "error": "위키가 바뀌었습니다"}]))
    out = publish.resume_request(session, rid)
    assert out["note"] == "refused_block" and out["block"] == "wiki_changed"


def test_run_fn_factory_records_job_stage(tmp_path):
    session = make_session(tmp_path)
    _out, rid = submit(session)

    class Store:
        def __init__(self):
            self.updates = []

        def update(self, job_id, **fields):
            self.updates.append((job_id, fields))

    store = Store()
    publish.run_fn_factory(FakePublisher(), store)(str(session), rid, "job-1")()
    assert store.updates[-1][1]["stage"] == "done"
    assert store.updates[-1][1]["result"] == {"ingest_state": "done", "request_id": rid}


@pytest.mark.parametrize("operation", ["submit", "duplicate", "approve", "resume"])
def test_eager_publish_worker_preserves_request_and_completes_after_unlock(tmp_path, operation):
    session = make_session(tmp_path)
    snap = snapshot(session)
    rid = publish.snapshot_request_id(snap)
    originals = {path: path.read_bytes() for path in (
        session / "minutes" / "v2" / "minutes.md", session / "minutes" / "v2" / "meta.json",
        session / "minutes" / "index.json", session / "metadata.json")}
    answers = [{"id": "q1", "answer": "Demo approval"}]
    if operation != "submit":
        out = publish.submit_request(session, snap)
        assert out["record"]["request_id"] == rid
        if operation == "approve":
            held = publish.run_once(session, rid, FakePublisher([{
                "state": "needs_review", "block": "questions", "error": "Demo approval required",
                "questions": [{"id": "q1", "question": "Proceed with the demo?"}],
            }]))
            assert held["record"]["state"] == "needs_review"
        elif operation == "resume":
            failed = publish.run_once(session, rid, FakePublisher([{
                "state": "failed", "block": "runner_error", "error": "Demo transient failure",
            }]))
            assert failed["record"]["state"] == "failed"

    store = JobStore(tmp_path / "jobs")
    runner = SingleJobRunner(store)
    pub = FakePublisher()
    try:
        kwargs, error = publish.submit_kwargs(pub, runner, store)
        assert not error
        with eager_publish_worker(runner) as finished:
            if operation in ("submit", "duplicate"):
                out = publish.submit_request(session, snap, **kwargs)
                assert out["note"] == ("accepted" if operation == "submit" else "resumed"), out
            elif operation == "approve":
                out = publish.approve_request(session, rid, answers=answers, **kwargs)
                assert out["note"] == "approved", out
            else:
                out = publish.resume_request(session, rid, **kwargs)
                assert out["note"] == "resumed", out
            assert finished.wait(timeout=5), "publishing callback did not finish"

        record = publish.load_record(session, rid)
        assert record["state"] == "done", record
        assert record["attempts"] == (2 if operation in ("approve", "resume") else 1)
        assert store.load(out["job_id"])["stage"] == "done"
        assert len(pub.calls) == 1
        request = pub.calls[0]
        for key in ("version", "sha256", "meeting_date", "requested_at", "project"):
            assert request[key] == snap[key]
            assert record[key] == snap[key]
        assert Path(request["staged_path"]).read_bytes() == originals[session / "minutes" / "v2" / "minutes.md"]
        if operation == "approve":
            assert request["answers"] == answers
            assert "resume_answers" not in record
            assert "questions" not in record
        if operation == "resume":
            assert record["resume_count"] == 1
        for path, content in originals.items():
            assert path.read_bytes() == content
        reloaded = publish.load_records(session)
        assert len(reloaded) == 1
        assert reloaded[0]["state"] == "done"
        assert reloaded[0]["sha256"] == snap["sha256"]
    finally:
        runner.close(timeout=5)


@pytest.mark.parametrize("lock_error", [TimeoutError, PermissionError])
@pytest.mark.parametrize("operation", ["submit", "duplicate", "approve", "resume"])
def test_submit_lock_failure_preserves_request_and_does_not_schedule(tmp_path, monkeypatch, lock_error, operation):
    from realminute import job
    from unittest.mock import Mock

    session = make_session(tmp_path)
    snap = snapshot(session)
    rid = publish.snapshot_request_id(snap)
    if operation != "submit":
        publish.submit_request(session, snap)
        if operation == "approve":
            publish.run_once(session, rid, FakePublisher([{
                "state": "needs_review", "block": "questions", "error": "Demo approval required",
                "questions": [{"id": "q1", "question": "Proceed with the demo?"}],
            }]))
        elif operation == "resume":
            publish.run_once(session, rid, FakePublisher([{
                "state": "failed", "block": "runner_error", "error": "Demo transient failure",
            }]))
    before = {path.relative_to(session): path.read_bytes()
              for path in publish.ingest_dir(session).rglob("*.json")}
    store = JobStore(tmp_path / "jobs")
    runner = SingleJobRunner(store)
    scheduled = Mock(return_value=({"job_id": "unexpected-job"}, False))
    monkeypatch.setattr(runner, "submit", scheduled)
    failure = lock_error("synthetic private lock path")
    monkeypatch.setattr(job._SubmitFileLock, "__enter__", Mock(side_effect=failure))
    try:
        kwargs, error = publish.submit_kwargs(FakePublisher(), runner, store)
        assert not error
        expected = publish.IngestBusyError if lock_error is TimeoutError else lock_error
        with pytest.raises(expected) as rejected:
            if operation in ("submit", "duplicate"):
                publish.submit_request(session, snap, **kwargs)
            elif operation == "approve":
                publish.approve_request(session, rid, answers=[{"id": "q1", "answer": "Demo approval"}], **kwargs)
            else:
                publish.resume_request(session, rid, **kwargs)
        if expected is publish.IngestBusyError:
            assert rejected.value.__cause__ is failure
            assert "synthetic private lock path" not in str(rejected.value)
        else:
            assert rejected.value is failure
        assert {path.relative_to(session): path.read_bytes()
                for path in publish.ingest_dir(session).rglob("*.json")} == before
        assert list(store.jobs_dir.glob("*.json")) == []
        scheduled.assert_not_called()
    finally:
        runner.close(timeout=5)


@pytest.mark.parametrize("lock_error", [TimeoutError, PermissionError])
def test_later_submit_lock_failure_keeps_pending_request_for_retry(tmp_path, monkeypatch, lock_error):
    from realminute import job
    from unittest.mock import Mock

    session = make_session(tmp_path)
    snap = snapshot(session)
    rid = publish.snapshot_request_id(snap)
    original_minutes = (session / "minutes" / "v2" / "minutes.md").read_bytes()
    store = JobStore(tmp_path / "jobs")
    runner = SingleJobRunner(store)
    pub = FakePublisher()
    scheduled = Mock(wraps=runner.submit)
    monkeypatch.setattr(runner, "submit", scheduled)
    enter = job._SubmitFileLock.__enter__
    acquisitions = 0

    def fail_second_acquisition(lock):
        nonlocal acquisitions
        acquisitions += 1
        if acquisitions == 2:
            raise lock_error("synthetic private lock path")
        return enter(lock)

    monkeypatch.setattr(job._SubmitFileLock, "__enter__", fail_second_acquisition)
    try:
        kwargs, error = publish.submit_kwargs(pub, runner, store)
        assert not error
        with pytest.raises(publish.IngestBusyError if lock_error is TimeoutError else lock_error):
            publish.submit_request(session, snap, **kwargs)
        scheduled.assert_not_called()
        assert list(store.jobs_dir.glob("*.json")) == []
        record = publish.load_record(session, rid)
        assert record["state"] == "pending"
        request_path = publish.ingest_requests_dir(session) / f"{rid}.json"
        request_bytes = request_path.read_bytes()
        assert json.loads(request_bytes) == {"snapshot": snap, "request_id": rid}
        assert (session / "minutes" / "v2" / "minutes.md").read_bytes() == original_minutes

        with eager_publish_worker(runner) as finished:
            retried = publish.submit_request(session, snap, **kwargs)
            assert retried["note"] == "resumed"
            assert retried["record"]["request_id"] == rid
            assert finished.wait(timeout=5), "publishing callback did not finish"
        assert scheduled.call_count == 1
        assert len(pub.calls) == 1
        assert publish.load_record(session, rid)["state"] == "done"
        assert len(publish.load_records(session)) == 1
        assert len(list(store.jobs_dir.glob("*.json"))) == 1
        assert store.load(retried["job_id"])["stage"] == "done"
        assert request_path.read_bytes() == request_bytes
        assert (session / "minutes" / "v2" / "minutes.md").read_bytes() == original_minutes
    finally:
        runner.close(timeout=5)


def test_approve_and_resume_while_running_return_busy(tmp_path):
    session = make_session(tmp_path)
    _out, rid = submit(session)
    # run_once holds the ingest lock for the whole publisher call; an
    # approve/resume arriving mid-run must get a busy answer, not an exception.
    lock = publish.SessionLock(publish.ingest_lock_path(session))
    with lock:
        approved = publish.approve_request(session, rid, note="사용자 승인")
        assert approved.get("ok") is False and approved.get("note") == "busy"
        resumed = publish.resume_request(session, rid)
        assert resumed.get("ok") is False and resumed.get("note") == "busy"


def test_overview_marks_reflected_and_unreflected_versions(tmp_path):
    session = make_session(tmp_path, versions=3)
    snap = snapshot(session, version=2)
    _out, rid = submit(session, snap)
    publish.run_once(session, rid, FakePublisher())
    index = json.loads((session / "minutes" / "index.json").read_text(encoding="utf-8"))
    ov = publish.overview(session, index, FakePublisher())
    assert ov["reflected_version"] == 2
    assert {e["version"]: e["status"] for e in ov["entries"]} == {1: "none", 2: "done", 3: "none"}


def test_unavailable_reason():
    assert publish.unavailable_reason(None)
    assert publish.unavailable_reason(FakePublisher()) == ""

    class Down(FakePublisher):
        def unavailable_reason(self):
            return "점검 중"

    assert publish.submit_kwargs(Down(), object(), object()) == (None, "점검 중")


class FakeAdapter:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def publish_minutes(self, title, content, date, project_id=None, metadata=None):
        self.calls.append((title, date, project_id, metadata))
        if self.fail:
            raise ValueError("unknown project")
        return {"id": f"minutes/{date}_{len(self.calls)}.md"}


def test_adapter_publisher_publishes_once(tmp_path):
    session = make_session(tmp_path)
    _out, rid = submit(session)
    adapter = FakeAdapter()
    done = publish.run_once(session, rid, publish.AdapterPublisher(adapter))
    assert done["record"]["result"]["id"] == "minutes/2026-10-12_1.md"
    assert adapter.calls[0][:3] == ("주간 회의", "2026-10-12", None)
    assert adapter.calls[0][3]["version"] == 2
    # A rerun of the same request reuses the saved id instead of publishing again.
    record = publish.load_record(session, rid)
    record["state"] = "pending"
    state = publish._load_state(session)
    state["records"][rid] = record
    publish._save_state(session, state)
    publish.run_once(session, rid, publish.AdapterPublisher(adapter))
    assert len(adapter.calls) == 1


def test_adapter_publisher_reports_refusal(tmp_path):
    session = make_session(tmp_path)
    _out, rid = submit(session, snapshot(session, project="없는 사업"))
    failed = publish.run_once(session, rid, publish.AdapterPublisher(FakeAdapter(fail=True)))
    assert failed["record"]["state"] == "failed"
    assert "unknown project" in failed["record"]["error"]


def test_adapter_publisher_with_markdown_folder(tmp_path):
    md = pytest.importorskip("realminute_connect.adapters.markdown_folder")
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    session = make_session(tmp_path)
    _out, rid = submit(session)
    adapter = md.MarkdownFolderAdapter(str(wiki))
    done = publish.run_once(session, rid, publish.AdapterPublisher(adapter))
    assert done["record"]["state"] == "done"
    doc = adapter.get_document(done["record"]["result"]["id"])
    assert "다음 주 현장 점검" in doc["content"]
    # A project whose id differs from its display title publishes by id.
    proj_dir = wiki / "projects" / "river-survey"
    proj_dir.mkdir(parents=True)
    (proj_dir / "Home.md").write_text(
        "---\ntitle: 하천 수질조사\n---\n# 하천 수질조사\n", encoding="utf-8")
    session2 = make_session(tmp_path / "labeled")
    snap2 = _snapshot_with_project(session2, "하천 수질조사", "river-survey",
                                   at="2026-10-13T04:00:00Z")
    assert snap2["project_id"] == "river-survey"
    out2 = publish.submit_request(session2, snap2)
    adapter2 = md.MarkdownFolderAdapter(str(wiki))
    done2 = publish.run_once(session2, out2["record"]["request_id"],
                             publish.AdapterPublisher(adapter2))
    assert done2["record"]["state"] == "done", done2["record"]
    assert done2["record"]["project"] == "하천 수질조사"
    assert done2["record"]["project_id"] == "river-survey"
    assert done2["record"]["result"]["id"] in \
        adapter2.get_project("river-survey")["past_minutes"]


class ResolvingAdapter(FakeAdapter):
    def __init__(self, projects, fail=False):
        super().__init__(fail=fail)
        self._projects = list(projects)

    def list_projects(self):
        return {"projects": list(self._projects)}


def _snapshot_with_project(session, project, project_id="", at="2026-10-13T01:00:00Z"):
    built = publish.build_snapshot(session, "sess-a", 2, "record", project, project_id=project_id,
                                   requested_at=at, meeting_date="2026-10-12")
    assert built["ok"], built
    return built["snapshot"]


def test_adapter_publisher_sends_project_id_not_display_label(tmp_path):
    session = make_session(tmp_path)
    snap = _snapshot_with_project(session, "하천 수질조사", "river-survey")
    assert snap["project"] == "하천 수질조사"
    assert snap["project_id"] == "river-survey"
    out = publish.submit_request(session, snap)
    rid = out["record"]["request_id"]
    adapter = ResolvingAdapter([{"id": "river-survey", "name": "하천 수질조사"}])
    done = publish.run_once(session, rid, publish.AdapterPublisher(adapter))
    assert done["record"]["state"] == "done", done["record"]
    assert adapter.calls[0][2] == "river-survey"


def test_adapter_publisher_resolves_free_text_label_only_when_unique(tmp_path):
    session = make_session(tmp_path / "unique")
    snap = _snapshot_with_project(session, "하천 수질조사")
    out = publish.submit_request(session, snap)
    rid = out["record"]["request_id"]
    adapter = ResolvingAdapter([{"id": "river-survey", "name": "하천 수질조사"},
                                {"id": "other", "name": "다른 사업"}])
    done = publish.run_once(session, rid, publish.AdapterPublisher(adapter))
    assert done["record"]["state"] == "done", done["record"]
    assert adapter.calls[0][2] == "river-survey"
    # Ambiguous label matching two projects is refused before writing.
    session_b = make_session(tmp_path / "ambiguous")
    snap_b = _snapshot_with_project(session_b, "river-survey",
                                    at="2026-10-13T02:00:00Z")
    out_b = publish.submit_request(session_b, snap_b)
    adapter_b = ResolvingAdapter([{"id": "river-survey", "name": "첫 사업"},
                                  {"id": "second", "name": "river-survey"}])
    failed = publish.run_once(session_b, out_b["record"]["request_id"],
                              publish.AdapterPublisher(adapter_b))
    assert failed["record"]["state"] == "failed", failed["record"]
    assert adapter_b.calls == []
    # Unknown label is refused before writing.
    session_c = make_session(tmp_path / "unknown")
    snap_c = _snapshot_with_project(session_c, "없는 사업", at="2026-10-13T03:00:00Z")
    out_c = publish.submit_request(session_c, snap_c)
    adapter_c = ResolvingAdapter([{"id": "river-survey", "name": "하천 수질조사"}])
    failed_c = publish.run_once(session_c, out_c["record"]["request_id"],
                                publish.AdapterPublisher(adapter_c))
    assert failed_c["record"]["state"] == "failed", failed_c["record"]
    assert adapter_c.calls == []


def test_adapter_publisher_refuses_label_without_listing(tmp_path):
    session = make_session(tmp_path / "nolisting")
    snap = _snapshot_with_project(session, "Survey", at="2026-10-13T05:00:00Z")
    out = publish.submit_request(session, snap)
    adapter = FakeAdapter()
    failed = publish.run_once(session, out["record"]["request_id"],
                              publish.AdapterPublisher(adapter))
    assert failed["record"]["state"] == "failed", failed["record"]
    assert adapter.calls == []


def test_adapter_publisher_preserves_sentinel_project_id(tmp_path):
    projects = [{"id": "일반 회의", "name": "Survey"}]
    session = make_session(tmp_path / "sentinel-explicit")
    snap = _snapshot_with_project(session, "Survey", "일반 회의",
                                  at="2026-10-13T06:00:00Z")
    out = publish.submit_request(session, snap)
    adapter = ResolvingAdapter(projects)
    done = publish.run_once(session, out["record"]["request_id"],
                            publish.AdapterPublisher(adapter))
    assert done["record"]["state"] == "done", done["record"]
    assert adapter.calls[0][2] == "일반 회의"
    # A free-text label that uniquely resolves to the sentinel id is also kept verbatim.
    session_b = make_session(tmp_path / "sentinel-resolved")
    snap_b = _snapshot_with_project(session_b, "Survey", at="2026-10-13T07:00:00Z")
    out_b = publish.submit_request(session_b, snap_b)
    adapter_b = ResolvingAdapter(projects)
    done_b = publish.run_once(session_b, out_b["record"]["request_id"],
                              publish.AdapterPublisher(adapter_b))
    assert done_b["record"]["state"] == "done", done_b["record"]
    assert adapter_b.calls[0][2] == "일반 회의"


def test_snapshot_preserves_the_existing_positional_timestamp_contract(tmp_path):
    session = make_session(tmp_path / "legacy-position")
    stamp = "2026-01-01T00:00:00Z"
    built = publish.build_snapshot(session, "demo-position", 2, "record", "Demo project", stamp)
    assert built["ok"] and built["snapshot"]["requested_at"] == stamp
    assert built["snapshot"]["project_id"] == ""


def test_busy_refusal_is_durable_while_the_publisher_owns_the_ingest_lock(tmp_path):
    session = make_session(tmp_path)
    stale = publish._load_state(session)
    with publish.SessionLock(publish.ingest_lock_path(session)):
        publish.record_refusal(session, 2, "Synthetic publisher still running", "eligibility_busy")
        assert publish.read_refusal(session, 2)["error"] == "Synthetic publisher still running"
        # An in-flight publisher must not overwrite a refusal with its stale state.
        publish._save_state(session, stale)
        assert publish.read_refusal(session, 2)["block"] == "eligibility_busy"
    submit(session)
    assert publish.read_refusal(session, 2) is None


def test_http_request_during_publisher_call_records_busy_without_touching_held_work(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from realminute import web
    session_dir = make_session(tmp_path)
    session = SimpleNamespace(session_id="sess-a", session_dir=session_dir, project="일반 회의",
                              project_id="", meeting_date="2026-01-01", display_title=lambda: "Synthetic busy")
    backend = SimpleNamespace(job_store=SimpleNamespace(find_active=lambda *a: None), recordings_dir=tmp_path)
    handler = web.MeetingsHandlerMixin()
    monkeypatch.setattr(web, "_PUBLISHER", FakePublisher())
    monkeypatch.setattr(handler, "_meet_minutes_target", lambda *a: (2, session_dir / "minutes/v2/minutes.md"))
    monkeypatch.setattr(handler, "_meet_ingest_guard", lambda *a: True)
    monkeypatch.setattr(handler, "_meet_ingest_exec_wiring", lambda *a: ({"job_runner": object(),
        "job_store": backend.job_store, "run_fn_factory": lambda *a: (lambda: None)}, ""))
    with publish.SessionLock(publish.ingest_lock_path(session_dir)):
        status, body = handler._meet_wiki_submit(backend, session, {"version": 2})
        assert status == 409 and body["block"] == "busy"
        assert publish.read_refusal(session_dir, 2)["block"] == "eligibility_busy"
        assert publish.records_for_version(session_dir, 2) == []


def test_corrected_date_is_refused_not_reused(tmp_path):
    # #339: same bytes with a corrected meeting_date must not answer accepted/reused.
    session = make_session(tmp_path)
    _out, rid = submit(session)
    assert publish.run_once(session, rid, FakePublisher())["record"]["state"] == "done"
    built = publish.build_snapshot(session, "sess-a", 2, "record", "일반 회의",
                                   requested_at="2026-10-13T02:00:00Z", meeting_date="2026-10-13")
    assert built["ok"], built
    out = publish.submit_request(session, built["snapshot"])
    assert out["note"] == "metadata_conflict" and out["is_new"] is False
    assert out["note"] not in ("accepted", "same_content", "resent")
    assert "2026-10-12" in (out.get("error") or "") and "일반 회의" in (out.get("error") or "")
    assert out["record"]["request_id"] == rid
    assert publish.load_records(session) and len(publish.load_records(session)) == 1


def test_corrected_project_is_refused_not_reused(tmp_path):
    # #339: same bytes with a different project must not answer accepted/reused.
    session = make_session(tmp_path)
    _out, rid = submit(session)
    assert publish.run_once(session, rid, FakePublisher())["record"]["state"] == "done"
    built = publish.build_snapshot(session, "sess-a", 2, "record", "다른 사업",
                                   requested_at="2026-10-13T03:00:00Z", meeting_date="2026-10-12")
    assert built["ok"], built
    out = publish.submit_request(session, built["snapshot"])
    assert out["note"] == "metadata_conflict" and out["is_new"] is False
    assert "2026-10-12" in (out.get("error") or "") and "일반 회의" in (out.get("error") or "")
    assert out["record"]["request_id"] == rid


def test_corrected_project_id_is_refused_not_reused(tmp_path):
    # #339: same display label with a different adapter project id is also a correction.
    session = make_session(tmp_path / "pid")
    snap = _snapshot_with_project(session, "하천 수질조사", "river-survey")
    out = publish.submit_request(session, snap)
    assert publish.run_once(session, out["record"]["request_id"],
                            FakePublisher())["record"]["state"] == "done"
    other = _snapshot_with_project(session, "하천 수질조사", "other-id",
                                   at="2026-10-13T02:00:00Z")
    again = publish.submit_request(session, other)
    assert again["note"] == "metadata_conflict" and again["is_new"] is False
    assert "하천 수질조사" in (again.get("error") or "")


def test_corrected_metadata_while_open_is_refused_not_joined(tmp_path):
    # #339: an in-progress request joined by content alone must also refuse a correction.
    session = make_session(tmp_path)
    _out, rid = submit(session)
    assert publish.load_record(session, rid)["state"] == "pending"
    built = publish.build_snapshot(session, "sess-a", 2, "record", "일반 회의",
                                   requested_at="2026-10-13T02:00:00Z", meeting_date="2026-10-13")
    out = publish.submit_request(session, built["snapshot"])
    assert out["note"] == "metadata_conflict" and out["is_new"] is False
    assert out["record"]["request_id"] == rid
    assert publish.records_for_version(session, 2) and len(publish.records_for_version(session, 2)) == 1


def test_corrected_date_web_submit_is_conflict_without_accepted(tmp_path, monkeypatch):
    # #339: the HTTP layer must not answer ok/accepted/reused for a corrected date.
    from types import SimpleNamespace
    from realminute import web
    session_dir = make_session(tmp_path)
    _out, rid = submit(session_dir)
    assert publish.run_once(session_dir, rid, FakePublisher())["record"]["state"] == "done"
    session = SimpleNamespace(session_id="sess-a", session_dir=session_dir, project="일반 회의",
                              project_id="", meeting_date="2026-10-13",
                              display_title=lambda: "Synthetic corrected")
    backend = SimpleNamespace(job_store=SimpleNamespace(find_active=lambda *a: None), recordings_dir=tmp_path)
    handler = web.MeetingsHandlerMixin()
    monkeypatch.setattr(web, "_PUBLISHER", FakePublisher())
    monkeypatch.setattr(handler, "_meet_minutes_target", lambda *a: (2, session_dir / "minutes/v2/minutes.md"))
    monkeypatch.setattr(handler, "_meet_ingest_guard", lambda *a: True)
    monkeypatch.setattr(handler, "_meet_ingest_exec_wiring", lambda *a: ({"job_runner": object(),
        "job_store": backend.job_store, "run_fn_factory": lambda *a: (lambda: None)}, ""))
    status, body = handler._meet_wiki_submit(backend, session, {"version": 2})
    assert status == 409, body
    assert body.get("ok") is False and body.get("accepted", True) is not True
    assert body.get("reused", False) is not True
    assert body.get("block") == "metadata_conflict"
    assert "2026-10-12" in (body.get("error") or "")


def _add_identical_version(session: Path, vnum: int, source_version: int = 2) -> None:
    # A new version number with byte-identical minutes (duplicate matching
    # ignores the version, so this still counts as the same content).
    data = (session / "minutes" / f"v{source_version}" / "minutes.md").read_bytes()
    vdir = session / "minutes" / f"v{vnum}"
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "minutes.md").write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    (vdir / "meta.json").write_text(json.dumps(
        {"version": vnum, "sha256": digest, "stage": "review_pending",
         "validation_errors": [], "needs_confirmation": [],
         "trace": {"review": {"of_version": vnum}},
         "files": [{"name": "minutes.md", "kind": "main", "sha256": digest}]},
        ensure_ascii=False), encoding="utf-8")


def test_corrected_date_conflict_needs_changed_content_not_just_new_version(tmp_path):
    # #339 review: duplicate matching ignores the version, so a new version
    # with identical bytes and corrected metadata still conflicts. The guidance
    # must say the content has to change, not just the version.
    session = make_session(tmp_path)
    _out, rid = submit(session)
    assert publish.run_once(session, rid, FakePublisher())["record"]["state"] == "done"
    _add_identical_version(session, 3)
    built = publish.build_snapshot(session, "sess-a", 3, "record", "일반 회의",
                                   requested_at="2026-10-13T04:00:00Z",
                                   meeting_date="2026-10-13")
    assert built["ok"], built
    out = publish.submit_request(session, built["snapshot"])
    assert out["note"] == "metadata_conflict" and out["is_new"] is False
    assert out["note"] not in ("accepted", "same_content", "resent")
    error = out.get("error") or ""
    assert "2026-10-12" in error and "일반 회의" in error
    assert "내용" in error and "같으면" in error


def test_metadata_conflict_names_unfinished_request_not_publication(tmp_path):
    # #339 review: a pending request with zero publisher attempts has not been
    # published, so the refusal must not claim it was.
    session = make_session(tmp_path)
    _out, rid = submit(session)
    assert publish.load_record(session, rid)["state"] == "pending"
    built = publish.build_snapshot(session, "sess-a", 2, "record", "일반 회의",
                                   requested_at="2026-10-13T02:00:00Z",
                                   meeting_date="2026-10-13")
    assert built["ok"], built
    out = publish.submit_request(session, built["snapshot"])
    assert out["note"] == "metadata_conflict" and out["is_new"] is False
    error = out.get("error") or ""
    assert "게시됐습니다" not in error
    assert "등재 요청" in error and "2026-10-12" in error
