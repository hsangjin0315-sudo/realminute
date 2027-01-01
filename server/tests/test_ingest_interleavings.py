from __future__ import annotations

import datetime
import json
import threading

import pytest

from realminute import publish
from realminute.job import _SubmitFileLock
from realminute.recording import manager as managermod
from realminute.recording.server import RecordingServer
from test_ingest_stall_660 import QuickPublisher, _complete, _snapshot, _wait_for, _write_version


class GatedPublisher:
    def __init__(self, doc_id="orphan-doc", *, checkpoint=False, error=False):
        self.doc_id = doc_id
        self.checkpoint = checkpoint
        self.error = error
        self.entered = threading.Event()
        self.resume = threading.Event()
        self.checkpointed = threading.Event()
        self.finish = threading.Event()
        self.thread = None

    def publish(self, request, checkpoint):
        self.thread = threading.current_thread()
        self.entered.set()
        assert self.resume.wait(30)
        if self.checkpoint:
            checkpoint({"published_id": self.doc_id})
        self.checkpointed.set()
        assert self.finish.wait(30)
        if self.error:
            raise ValueError("synthetic publisher failure")
        return {"state": "done", "result": {"id": self.doc_id}}

    def close(self):
        self.resume.set()
        self.finish.set()
        if self.thread is not None:
            self.thread.join(5)
            assert not self.thread.is_alive()


def _meeting(server):
    session = server.session_manager.create_session(title="Synthetic Meeting", project="일반 회의")
    _complete(session)
    _write_version(session.session_dir)
    return session


def _submit(server, session, publisher):
    kw, error = publish.submit_kwargs(publisher, server.job_runner, server.job_store)
    assert not error
    out = publish.submit_request(session.session_dir, _snapshot(
        session.session_dir, session.session_id, "2026-10-13T01:00:00Z"), **kw)
    assert out["note"] == "accepted", out
    return out


def _job_done(server, job_id):
    return _wait_for(lambda: (server.job_store.load(job_id) or {}).get("stage") == "done", timeout=10)


def test_other_meeting_finishes_while_first_publish_stays_running(tmp_path):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    first = GatedPublisher()
    try:
        a = _meeting(server)
        a_out = _submit(server, a, first)
        assert first.entered.wait(10)
        b = _meeting(server)
        b_out = _submit(server, b, QuickPublisher())
        assert _job_done(server, b_out["job_id"]), server.job_store.load(b_out["job_id"])
        assert publish.load_record(b.session_dir, b_out["record"]["request_id"])["state"] == "done"
        assert server.job_store.load(a_out["job_id"])["stage"] == "running"
        assert publish.load_record(a.session_dir, a_out["record"]["request_id"])["state"] == "running"
        assert not first.resume.is_set()
        assert first.thread.is_alive()
    finally:
        first.close()
        server.shutdown()


@pytest.mark.parametrize("late_error", [False, True])
def test_old_checkpoint_cannot_change_running_retry_receipt(tmp_path, late_error):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    first = GatedPublisher(checkpoint=True, error=late_error)
    second = GatedPublisher("fresh-doc", checkpoint=True)
    try:
        session = _meeting(server)
        out = _submit(server, session, first)
        request_id = out["record"]["request_id"]
        assert first.entered.wait(10)
        assert server.cancel_minutes_job(session.session_id)["ok"]
        assert _wait_for(lambda: not server.job_runner.session_running(session.session_id), timeout=10)
        kw, _ = publish.submit_kwargs(second, server.job_runner, server.job_store)
        retry = publish.resume_request(session.session_dir, request_id, **kw)
        assert retry["note"] == "resumed", retry
        assert second.entered.wait(10)
        second.resume.set()
        assert second.checkpointed.wait(10)
        before = publish.load_record(session.session_dir, request_id)
        assert before["state"] == "running"
        assert before["attempts"] == 2
        assert before["published_id"] == "fresh-doc"
        first.resume.set()
        assert first.checkpointed.wait(10)
        assert publish.load_record(session.session_dir, request_id) == before
        first.finish.set()
        first.thread.join(10)
        assert not first.thread.is_alive()
        assert publish.load_record(session.session_dir, request_id) == before
        second.finish.set()
        assert _job_done(server, retry["job_id"])
        final = publish.load_record(session.session_dir, request_id)
        assert final["published_id"] == final["result"]["id"] == "fresh-doc"
        assert server.job_store.load(out["job_id"])["stage"] == "cancelled"
    finally:
        first.close()
        second.close()
        server.shutdown()


@pytest.mark.parametrize("checkpoint,error", [(False, False), (True, False), (False, True)])
def test_orphan_ends_after_delete_without_recreating_session_and_restore_works(tmp_path, checkpoint, error):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    first = GatedPublisher(checkpoint=checkpoint, error=error)
    try:
        session = _meeting(server)
        out = _submit(server, session, first)
        assert first.entered.wait(10)
        assert server.cancel_minutes_job(session.session_id)["ok"]
        assert _wait_for(lambda: not server.job_runner.session_running(session.session_id), timeout=10)
        with _SubmitFileLock(server.job_store.jobs_dir):
            assert server.job_store.find_active(session.session_id, "ingest") is None
            deleted = server.session_manager.delete_session_unless_recording(session.session_id)
        assert deleted["ok"], deleted
        assert not session.session_dir.exists()
        first.close()
        assert not session.session_dir.exists()
        restored = server.session_manager.restore_session(session.session_id)
        assert restored["ok"], restored
        record = publish.load_record(session.session_dir, out["record"]["request_id"])
        assert record["state"] == "failed"
        assert "published_id" not in record
        assert server.job_store.load(out["job_id"])["stage"] == "cancelled"
    finally:
        first.close()
        server.shutdown()


def test_cancel_after_job_running_before_ingest_claim_never_calls_publisher(tmp_path, monkeypatch):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    reached = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original = publish.run_once
    publisher = QuickPublisher()

    def paused_claim(*args, **kwargs):
        reached.set()
        assert release.wait(10)
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(publish, "run_once", paused_claim)
    try:
        session = _meeting(server)
        out = _submit(server, session, publisher)
        assert reached.wait(10)
        assert server.job_store.load(out["job_id"])["stage"] == "running"
        assert server.cancel_minutes_job(session.session_id)["stage"] == "cancelled"
        before = publish.load_record(session.session_dir, out["record"]["request_id"])
        assert before["state"] == "failed"
        release.set()
        assert finished.wait(10)
        assert publisher.calls == []
        assert publish.load_record(session.session_dir, out["record"]["request_id"]) == before
        assert server.job_store.load(out["job_id"])["stage"] == "cancelled"
    finally:
        release.set()
        server.shutdown()


@pytest.mark.parametrize("replacement", ["retry", "delete"])
def test_delayed_cancelled_claim_cannot_own_replacement(tmp_path, monkeypatch, replacement):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    reached = threading.Event()
    release = threading.Event()
    original = publish.run_once
    first = QuickPublisher()
    second = GatedPublisher("fresh-doc")
    threads = []

    def paused_claim(*args, **kwargs):
        if args[2] is first:
            threads.append(threading.current_thread())
            reached.set()
            assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(publish, "run_once", paused_claim)
    try:
        session = _meeting(server)
        out = _submit(server, session, first)
        request_id = out["record"]["request_id"]
        assert reached.wait(10)
        assert server.cancel_minutes_job(session.session_id)["stage"] == "cancelled"
        assert _wait_for(lambda: not server.job_runner.session_running(session.session_id), timeout=10)
        if replacement == "retry":
            kw, _ = publish.submit_kwargs(second, server.job_runner, server.job_store)
            retry = publish.resume_request(session.session_dir, request_id, **kw)
            assert retry["note"] == "resumed", retry
            assert second.entered.wait(10)
            before = publish.load_record(session.session_dir, request_id)
            assert before["state"] == "running"
        else:
            with _SubmitFileLock(server.job_store.jobs_dir):
                deleted = server.session_manager.delete_session_unless_recording(session.session_id)
            assert deleted["ok"], deleted
            assert not session.session_dir.exists()
        release.set()
        threads[0].join(10)
        assert not threads[0].is_alive()
        assert first.calls == []
        if replacement == "retry":
            assert publish.load_record(session.session_dir, request_id) == before
        else:
            assert not session.session_dir.exists()
            assert server.session_manager.restore_session(session.session_id)["ok"]
        assert server.job_store.load(out["job_id"])["stage"] == "cancelled"
    finally:
        release.set()
        for thread in threads:
            thread.join(10)
        second.close()
        server.shutdown()


def test_publish_waiting_for_same_session_does_not_block_other_meeting(tmp_path):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    author_entered = threading.Event()
    release_author = threading.Event()
    try:
        a = _meeting(server)
        b = _meeting(server)

        def author_factory(job_id):
            def run():
                author_entered.set()
                assert release_author.wait(10)
                server.job_store.update(job_id, stage="done")
            return run

        server.job_runner.submit(a.session_id, "minutes", {}, author_factory)
        assert author_entered.wait(10)
        a_out = _submit(server, a, QuickPublisher())
        assert _wait_for(lambda: (server.job_runner.queue_info(a_out["job_id"]) or {}).get("blocked"),
                         timeout=10)
        b_out = _submit(server, b, QuickPublisher())
        assert _job_done(server, b_out["job_id"])
        assert server.job_store.load(a_out["job_id"])["stage"] == "queued"
        assert not release_author.is_set()
    finally:
        release_author.set()
        server.shutdown()


def test_staging_error_leaves_request_resumable(tmp_path, monkeypatch):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    publisher = QuickPublisher()
    original = publish._stage_snapshot

    def fail_stage(*args, **kwargs):
        raise OSError("synthetic staging failure")

    monkeypatch.setattr(publish, "_stage_snapshot", fail_stage)
    try:
        session = _meeting(server)
        out = _submit(server, session, publisher)
        assert _wait_for(lambda: (server.job_store.load(out["job_id"]) or {}).get("stage") == "failed",
                         timeout=10)
        request_id = out["record"]["request_id"]
        failed = publish.load_record(session.session_dir, request_id)
        assert failed["state"] == "failed", failed
        assert publisher.calls == []
        assert _wait_for(lambda: not server.job_runner.session_running(session.session_id), timeout=10)
        monkeypatch.setattr(publish, "_stage_snapshot", original)
        kw, _ = publish.submit_kwargs(publisher, server.job_runner, server.job_store)
        retry = publish.resume_request(session.session_dir, request_id, **kw)
        assert retry["note"] == "resumed", retry
        assert _job_done(server, retry["job_id"])
        assert len(publisher.calls) == 1
    finally:
        server.shutdown()


def test_delayed_cancel_for_old_job_cannot_cancel_running_retry(tmp_path):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    first = GatedPublisher()
    second = GatedPublisher("fresh-doc", checkpoint=True)
    try:
        session = _meeting(server)
        out = _submit(server, session, first)
        request_id = out["record"]["request_id"]
        assert first.entered.wait(10)
        old_job = server.job_store.load(out["job_id"])
        assert server.cancel_minutes_job(session.session_id)["ok"]
        assert _wait_for(lambda: not server.job_runner.session_running(session.session_id), timeout=10)
        kw, _ = publish.submit_kwargs(second, server.job_runner, server.job_store)
        retry = publish.resume_request(session.session_dir, request_id, **kw)
        assert retry["note"] == "resumed", retry
        assert second.entered.wait(10)
        second.resume.set()
        assert second.checkpointed.wait(10)
        before = publish.load_record(session.session_dir, request_id)
        server._cancel_ingest_job(session.session_id, old_job)
        assert publish.load_record(session.session_dir, request_id) == before
        assert server.job_store.load(retry["job_id"])["stage"] == "running"
        second.finish.set()
        assert _job_done(server, retry["job_id"])
    finally:
        first.close()
        second.close()
        server.shutdown()


@pytest.mark.parametrize("action", ["approve", "resume"])
def test_retry_after_receipt_before_job_finalization_schedules_new_attempt(tmp_path, monkeypatch, action):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    reached = threading.Event()
    release = threading.Event()
    original = publish.run_once
    first_thread = []

    class HeldPublisher:
        def publish(self, request, checkpoint):
            return {"state": "needs_review" if action == "approve" else "failed",
                    "block": "runner_error", "error": "synthetic confirmation"}

    first = HeldPublisher()
    second = QuickPublisher()

    def pause_after_receipt(*args, **kwargs):
        out = original(*args, **kwargs)
        if args[2] is first:
            first_thread.append(threading.current_thread())
            reached.set()
            assert release.wait(10)
        return out

    monkeypatch.setattr(publish, "run_once", pause_after_receipt)
    try:
        session = _meeting(server)
        out = _submit(server, session, first)
        request_id = out["record"]["request_id"]
        assert reached.wait(10)
        kw, _ = publish.submit_kwargs(second, server.job_runner, server.job_store)
        retry = (publish.approve_request if action == "approve" else publish.resume_request)(
            session.session_dir, request_id, **kw)
        release.set()
        assert retry.get("job_id") != out["job_id"], retry
        assert _job_done(server, retry["job_id"]), server.job_store.load(retry["job_id"])
        assert len(second.calls) == 1
        final = publish.load_record(session.session_dir, request_id)
        assert final["state"] == "done"
        assert final["result"]["id"] == "fresh-doc"
        assert final["attempts"] == 2
    finally:
        release.set()
        for thread in first_thread:
            thread.join(10)
        server.shutdown()


def test_publish_thread_start_failure_does_not_stop_other_meetings(tmp_path, monkeypatch):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    failed_start = threading.Event()
    original_start = threading.Thread.start
    publisher = QuickPublisher()

    def fail_first_publish_thread(thread):
        if thread.name.startswith("publish-job-") and not failed_start.is_set():
            failed_start.set()
            raise RuntimeError("synthetic thread resource failure")
        return original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_first_publish_thread)
    try:
        first = _meeting(server)
        out = _submit(server, first, publisher)
        assert failed_start.wait(10)
        assert _wait_for(lambda: (server.job_store.load(out["job_id"]) or {}).get("stage") == "failed",
                         timeout=10)
        assert publisher.calls == []
        assert server.job_runner._threads["publish"].is_alive()
        second = _meeting(server)
        other = _submit(server, second, QuickPublisher())
        assert _job_done(server, other["job_id"])
        kw, _ = publish.submit_kwargs(publisher, server.job_runner, server.job_store)
        retry = publish.resume_request(first.session_dir, out["record"]["request_id"], **kw)
        assert retry["note"] == "resumed", retry
        assert _job_done(server, retry["job_id"])
        assert len(publisher.calls) == 1
    finally:
        monkeypatch.setattr(threading.Thread, "start", original_start)
        server.shutdown()


def test_late_inner_thread_start_error_preserves_cancelled_job(tmp_path, monkeypatch):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    entered = threading.Event()
    release = threading.Event()
    original_start = threading.Thread.start
    publisher = QuickPublisher()

    def fail_inner_start(thread):
        if threading.current_thread().name.startswith("publish-job-"):
            entered.set()
            assert release.wait(30)
            raise RuntimeError("synthetic inner thread start failure")
        return original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_inner_start)
    try:
        session = _meeting(server)
        out = _submit(server, session, publisher)
        assert entered.wait(10)
        assert server.job_store.load(out["job_id"])["stage"] == "running"
        assert server.cancel_minutes_job(session.session_id)["stage"] == "cancelled"
        cancelled = server.job_store.load(out["job_id"])
        receipt = publish.load_record(session.session_dir, out["record"]["request_id"])
        release.set()
        assert _wait_for(lambda: not server.job_runner.session_running(session.session_id), timeout=10)
        assert server.job_store.load(out["job_id"]) == cancelled
        assert publish.load_record(session.session_dir, out["record"]["request_id"]) == receipt
        assert publisher.calls == []
    finally:
        release.set()
        monkeypatch.setattr(threading.Thread, "start", original_start)
        server.shutdown()


@pytest.mark.parametrize("restore_early", [False, True])
def test_delete_during_scheduling_never_recreates_session(tmp_path, monkeypatch, restore_early):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    entered = threading.Event()
    release = threading.Event()
    original_submit = server.job_runner.submit
    publisher = QuickPublisher()
    results = []
    errors = []

    def paused_submit(*args, **kwargs):
        entered.set()
        assert release.wait(30)
        return original_submit(*args, **kwargs)

    monkeypatch.setattr(server.job_runner, "submit", paused_submit)
    session = _meeting(server)
    kw, error = publish.submit_kwargs(publisher, server.job_runner, server.job_store)
    assert not error
    snapshot = _snapshot(session.session_dir, session.session_id, "2026-10-13T01:00:00Z")

    def submit():
        try:
            results.append(publish.submit_request(session.session_dir, snapshot, **kw))
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=submit)
    try:
        thread.start()
        assert entered.wait(10)
        with _SubmitFileLock(server.job_store.jobs_dir):
            assert server.job_store.find_active(session.session_id, "ingest") is None
            deleted = server.session_manager.delete_session_unless_recording(session.session_id)
        assert deleted["ok"], deleted
        assert not session.session_dir.exists()
        if restore_early:
            restored = server.session_manager.restore_session(session.session_id)
            assert restored["ok"], restored
            restored_records = publish.load_records(session.session_dir)
        release.set()
        thread.join(10)
        assert not thread.is_alive()
        assert not errors, errors
        assert results
        if restore_early:
            assert publish.load_records(session.session_dir) == restored_records
        else:
            assert not session.session_dir.exists()
        assert _wait_for(lambda: not server.job_runner.session_running(session.session_id), timeout=10)
        assert server.job_store.find_active(session.session_id, "ingest") is None
        assert publisher.calls == []
        if not restore_early:
            restored = server.session_manager.restore_session(session.session_id)
            assert restored["ok"], restored
    finally:
        release.set()
        thread.join(10)
        server.shutdown()


def _reservation_operation(session, snapshot, operation):
    if operation != "submit":
        out = publish.submit_request(session.session_dir, snapshot)
        request_id = out["record"]["request_id"]
        if operation in ("approve", "resume"):
            class HeldPublisher:
                def publish(self, request, checkpoint):
                    return {"state": "needs_review" if operation == "approve" else "failed",
                            "block": "runner_error", "error": "synthetic reservation retry"}
            publish.run_once(session.session_dir, request_id, HeldPublisher())
            public_call = publish.approve_request if operation == "approve" else publish.resume_request
            return lambda **kwargs: public_call(session.session_dir, request_id, **kwargs)
    return lambda **kwargs: publish.submit_request(session.session_dir, snapshot, **kwargs)


@pytest.mark.parametrize("operation", ["submit", "pending", "approve", "resume"])
@pytest.mark.parametrize("restore_early", [False, True])
def test_identity_save_failure_after_admission_unlock_preserves_deleted_incarnation(
        tmp_path, monkeypatch, restore_early, operation):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    reached, release = threading.Event(), threading.Event()
    original_save, original_submit = publish._save_state, server.job_runner.submit
    publisher = QuickPublisher()
    results, errors = [], []
    session = _meeting(server)
    snapshot = _snapshot(session.session_dir, session.session_id, "2026-10-13T01:00:00Z")
    kwargs, error = publish.submit_kwargs(publisher, server.job_runner, server.job_store)
    assert not error

    def fail_identity(path, state):
        if any(record.get("job_id") for record in state["records"].values()) and not reached.is_set():
            raise OSError("synthetic identity write failure")
        return original_save(path, state)

    def pause_failed_admission(*args, **kwargs):
        try:
            return original_submit(*args, **kwargs)
        except OSError:
            reached.set()
            assert release.wait(30)
            raise

    operation_call = _reservation_operation(session, snapshot, operation)

    def submit():
        try:
            results.append(operation_call(**kwargs))
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(publish, "_save_state", fail_identity)
    monkeypatch.setattr(server.job_runner, "submit", pause_failed_admission)
    thread = threading.Thread(target=submit)
    try:
        thread.start()
        assert reached.wait(10)
        with _SubmitFileLock(server.job_store.jobs_dir):
            assert server.job_store.find_active(session.session_id, "ingest") is None
            assert not server.job_runner.session_running(session.session_id)
            assert server.session_manager.delete_session_unless_recording(session.session_id)["ok"]
        assert not session.session_dir.exists()
        if restore_early:
            assert server.session_manager.restore_session(session.session_id)["ok"]
            before = publish.ingest_state_path(session.session_dir).read_bytes()
        release.set()
        thread.join(10)
        assert not thread.is_alive()
        assert not errors, errors
        assert results
        assert publisher.calls == []
        if restore_early:
            assert publish.ingest_state_path(session.session_dir).read_bytes() == before
        else:
            assert not session.session_dir.exists()
            assert server.session_manager.restore_session(session.session_id)["ok"]
    finally:
        release.set()
        thread.join(10)
        server.shutdown()


@pytest.mark.parametrize("operation", ["submit", "pending", "approve", "resume"])
def test_receipt_created_before_schedule_cannot_adopt_restored_incarnation(tmp_path, monkeypatch, operation):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    reached, release = threading.Event(), threading.Event()
    original_schedule = publish._schedule
    publisher = QuickPublisher()
    results, errors = [], []
    session = _meeting(server)
    snapshot = _snapshot(session.session_dir, session.session_id, "2026-10-13T01:00:00Z")
    kwargs, error = publish.submit_kwargs(publisher, server.job_runner, server.job_store)
    assert not error

    def pause_schedule(*args, **kwargs):
        reached.set()
        assert release.wait(30)
        return original_schedule(*args, **kwargs)

    operation_call = _reservation_operation(session, snapshot, operation)

    def submit():
        try:
            results.append(operation_call(**kwargs))
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(publish, "_schedule", pause_schedule)
    thread = threading.Thread(target=submit)
    try:
        thread.start()
        assert reached.wait(10)
        assert publish.load_records(session.session_dir)[0]["state"] == "pending"
        with _SubmitFileLock(server.job_store.jobs_dir):
            assert server.job_store.find_active(session.session_id, "ingest") is None
            assert not server.job_runner.session_running(session.session_id)
            assert server.session_manager.delete_session_unless_recording(session.session_id)["ok"]
        assert server.session_manager.restore_session(session.session_id)["ok"]
        before = publish.ingest_state_path(session.session_dir).read_bytes()
        release.set()
        thread.join(10)
        assert not thread.is_alive()
        assert not errors, errors
        server.job_runner.close(10)
        assert publisher.calls == []
        assert publish.ingest_state_path(session.session_dir).read_bytes() == before
        assert results[0]["note"] == "superseded", results
    finally:
        release.set()
        thread.join(10)
        server.shutdown()


@pytest.mark.parametrize("restore_early", [False, True])
def test_cancel_chat_after_delete_cannot_write_old_incarnation(tmp_path, monkeypatch, restore_early):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    publisher = GatedPublisher()
    reached, release = threading.Event(), threading.Event()
    original_cancel = publish.cancel_request
    results, errors = [], []
    session = _meeting(server)
    out = _submit(server, session, publisher)
    assert publisher.entered.wait(10)

    def pause_after_cancel(*args, **kwargs):
        result = original_cancel(*args, **kwargs)
        reached.set()
        assert release.wait(30)
        return result

    def cancel():
        try:
            results.append(server.cancel_minutes_job(session.session_id))
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(publish, "cancel_request", pause_after_cancel)
    thread = threading.Thread(target=cancel)
    try:
        thread.start()
        assert reached.wait(10)
        assert _wait_for(lambda: not server.job_runner.session_running(session.session_id), timeout=10)
        with _SubmitFileLock(server.job_store.jobs_dir):
            assert server.session_manager.delete_session_unless_recording(session.session_id)["ok"]
        if restore_early:
            assert server.session_manager.restore_session(session.session_id)["ok"]
            before = {p.relative_to(session.session_dir): p.read_bytes()
                      for p in session.session_dir.rglob("*") if p.is_file()}
        release.set()
        thread.join(10)
        assert not thread.is_alive()
        assert not errors, errors
        assert results[0]["ok"], results
        publisher.close()
        if restore_early:
            assert {p.relative_to(session.session_dir): p.read_bytes()
                    for p in session.session_dir.rglob("*") if p.is_file()} == before
        else:
            assert not session.session_dir.exists()
            assert server.session_manager.restore_session(session.session_id)["ok"]
        assert server.job_store.load(out["job_id"])["stage"] == "cancelled"
    finally:
        release.set()
        thread.join(10)
        publisher.close()
        server.shutdown()


@pytest.mark.parametrize("operation", ["submit", "approve", "resume", "cancel"])
def test_public_reservation_on_deleted_session_creates_no_directory(tmp_path, operation):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    try:
        session = _meeting(server)
        snapshot = _snapshot(session.session_dir, session.session_id, "2026-10-13T01:00:00Z")
        out = publish.submit_request(session.session_dir, snapshot)
        request_id = out["record"]["request_id"]
        with _SubmitFileLock(server.job_store.jobs_dir):
            assert server.session_manager.delete_session_unless_recording(session.session_id)["ok"]
        if operation == "submit":
            publish.submit_request(session.session_dir, snapshot)
        else:
            getattr(publish, operation + "_request")(session.session_dir, request_id)
        assert not session.session_dir.exists()
        assert server.session_manager.restore_session(session.session_id)["ok"]
    finally:
        server.shutdown()


def test_owned_server_shutdown_releases_maintenance_threads(tmp_path):
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    maintenance = [thread for thread in threading.enumerate()
                   if getattr(getattr(thread, "_target", None), "__self__", None) is server]
    assert len(maintenance) == 2
    server.shutdown()
    assert not any(thread.is_alive() for thread in maintenance)


def _frozen_creator(monkeypatch, at):
    real_dt = datetime.datetime

    class _FrozenDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            if tz is not None:
                return at.replace(tzinfo=datetime.timezone.utc).astimezone(tz)
            return at

    monkeypatch.setattr(managermod.datetime, "datetime", _FrozenDT)


def test_recreated_session_is_new_object_despite_same_id_and_empty_revision(tmp_path, monkeypatch):
    _frozen_creator(monkeypatch, datetime.datetime(2026, 10, 24, 2, 0, 0))
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    try:
        first = server.session_manager.create_session(title="Synthetic Meeting", project="일반 회의")
        assert server.session_manager.get_session(first.session_id) is first
        assert publish._session_revision(first.session_dir) == ""
        second = server.session_manager.create_session(title="Synthetic Meeting", project="일반 회의")
        assert second.session_id != first.session_id
        _complete(first)
        assert server.session_manager.delete_session_unless_recording(first.session_id)["ok"]
        assert not first.session_dir.exists()
        third = server.session_manager.create_session(title="Synthetic Meeting", project="일반 회의")
        assert third.session_id == first.session_id
        assert publish._session_revision(third.session_dir) == ""
        assert third is not first
        assert server.session_manager.get_session(first.session_id) is third
        meta_path = third.session_dir / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta.pop("note_revision", None)
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        legacy = server.session_manager._load_session_dir(third.session_dir, readonly=True)
        assert legacy is not None and legacy.note_revision == ""
    finally:
        server.shutdown()


@pytest.mark.parametrize("operation", ["pending", "approve", "resume"])
def test_recreated_incarnation_rejects_stale_scheduling_catch(tmp_path, monkeypatch, operation):
    _frozen_creator(monkeypatch, datetime.datetime(2026, 10, 24, 3, 0, 0))
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    reached, release = threading.Event(), threading.Event()
    original_save, original_submit = publish._save_state, server.job_runner.submit
    publisher = QuickPublisher()
    results, errors = [], []
    session = _meeting(server)
    old_rev = publish._session_revision(session.session_dir)
    assert old_rev == ""
    snapshot = _snapshot(session.session_dir, session.session_id, "2026-10-13T01:00:00Z")
    kwargs, error = publish.submit_kwargs(publisher, server.job_runner, server.job_store,
                                          _owner_resolve=server.session_manager.get_session)
    assert not error
    operation_call = _reservation_operation(session, snapshot, operation)

    def fail_identity(path, state):
        if any(record.get("job_id") for record in state["records"].values()) and not reached.is_set():
            raise OSError("synthetic identity write failure")
        return original_save(path, state)

    def pause_failed_admission(*args, **kw):
        try:
            return original_submit(*args, **kw)
        except OSError:
            reached.set()
            assert release.wait(30)
            raise

    def submit():
        try:
            results.append(operation_call(**kwargs))
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(publish, "_save_state", fail_identity)
    monkeypatch.setattr(server.job_runner, "submit", pause_failed_admission)
    thread = threading.Thread(target=submit)
    try:
        thread.start()
        assert reached.wait(10)
        with _SubmitFileLock(server.job_store.jobs_dir):
            assert server.job_store.find_active(session.session_id, "ingest") is None
            assert not server.job_runner.session_running(session.session_id)
            assert server.session_manager.delete_session_unless_recording(session.session_id)["ok"]
        assert not session.session_dir.exists()
        new_session = server.session_manager.create_session(
            title="Synthetic Meeting", project="일반 회의")
        assert new_session.session_id == session.session_id
        assert publish._session_revision(new_session.session_dir) == ""
        release.set()
        thread.join(10)
        assert not thread.is_alive()
        assert not errors, errors
        assert results and results[0].get("note") == "superseded", results
        assert publisher.calls == []
        assert not (new_session.session_dir / "ingest" / "state.json").exists()
        assert publish.load_records(new_session.session_dir) == []
    finally:
        release.set()
        thread.join(10)
        server.shutdown()


def test_unregistered_directory_refuses_writes_even_after_late_registration(tmp_path, monkeypatch):
    _frozen_creator(monkeypatch, datetime.datetime(2026, 10, 24, 4, 0, 0))
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    try:
        session = _meeting(server)
        assert publish._session_revision(session.session_dir) == ""
        del server.session_manager.sessions[session.session_id]
        assert server.session_manager.get_session(session.session_id) is None
        snapshot = _snapshot(session.session_dir, session.session_id, "2026-10-13T01:00:00Z")
        kwargs, error = publish.submit_kwargs(QuickPublisher(), server.job_runner, server.job_store,
                                              _owner_resolve=server.session_manager.get_session)
        assert not error
        out = publish.submit_request(session.session_dir, snapshot, **kwargs)
        assert out.get("note") == "superseded", out
        assert not (session.session_dir / "ingest" / "state.json").exists()
        owner = publish._capture_owner(server.session_manager.get_session,
                                       session.session_id, "")
        assert owner.session is None and not owner.standalone
        with publish._incarnation_lock(session.session_dir, "", owner) as valid:
            assert not valid
        late = server.session_manager._load_session_dir(session.session_dir, readonly=True)
        assert late is not None
        server.session_manager.sessions[session.session_id] = late
        try:
            with publish._incarnation_lock(session.session_dir, "", owner) as valid:
                assert not valid
        finally:
            del server.session_manager.sessions[session.session_id]
    finally:
        server.shutdown()


def test_recreated_incarnation_rejects_stale_catch(tmp_path, monkeypatch):
    _frozen_creator(monkeypatch, datetime.datetime(2026, 10, 24, 2, 30, 0))
    server = RecordingServer("127.0.0.1", 0, tmp_path / "rec", bind=False)
    reached, release = threading.Event(), threading.Event()
    original_save, original_submit = publish._save_state, server.job_runner.submit
    publisher = QuickPublisher()
    results, errors = [], []
    session = _meeting(server)
    old_rev = publish._session_revision(session.session_dir)
    assert old_rev == ""
    old_obj = server.session_manager.get_session(session.session_id)
    assert old_obj is session
    snapshot = _snapshot(session.session_dir, session.session_id, "2026-10-13T01:00:00Z")
    kwargs, error = publish.submit_kwargs(publisher, server.job_runner, server.job_store,
                                          _owner_resolve=server.session_manager.get_session)
    assert not error

    def fail_identity(path, state):
        if any(record.get("job_id") for record in state["records"].values()) and not reached.is_set():
            raise OSError("synthetic identity write failure")
        return original_save(path, state)

    def pause_failed_admission(*args, **kw):
        try:
            return original_submit(*args, **kw)
        except OSError:
            reached.set()
            assert release.wait(30)
            raise

    def submit():
        try:
            results.append(publish.submit_request(session.session_dir, snapshot, **kwargs))
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(publish, "_save_state", fail_identity)
    monkeypatch.setattr(server.job_runner, "submit", pause_failed_admission)
    thread = threading.Thread(target=submit)
    try:
        thread.start()
        assert reached.wait(10)
        with _SubmitFileLock(server.job_store.jobs_dir):
            assert server.job_store.find_active(session.session_id, "ingest") is None
            assert not server.job_runner.session_running(session.session_id)
            assert server.session_manager.delete_session_unless_recording(session.session_id)["ok"]
        assert not session.session_dir.exists()
        new_session = server.session_manager.create_session(
            title="Synthetic Meeting", project="일반 회의")
        assert new_session.session_id == session.session_id
        assert new_session is not old_obj
        new_rev = publish._session_revision(new_session.session_dir)
        assert new_rev == "" and new_rev == old_rev
        before = {str(p.relative_to(new_session.session_dir)): p.read_bytes()
                  for p in sorted(new_session.session_dir.rglob("*")) if p.is_file()}
        release.set()
        thread.join(10)
        assert not thread.is_alive()
        assert not errors, errors
        assert results and results[0]["note"] == "superseded", results
        assert publisher.calls == []
        after = {str(p.relative_to(new_session.session_dir)): p.read_bytes()
                 for p in sorted(new_session.session_dir.rglob("*")) if p.is_file()}
        assert not (new_session.session_dir / "ingest" / "state.json").exists()
        assert all(k in before and after[k] == before[k] for k in after)
        assert publish._session_revision(new_session.session_dir) == new_rev
    finally:
        release.set()
        thread.join(10)
        server.shutdown()
