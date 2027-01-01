from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from realminute import web
from realminute.recording import RecordingServer

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"


def _intake_module():
    from realminute import auto_intake
    return auto_intake


def _post_upload():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("auto_intake_watcher", SCRIPTS / "auto_intake_watcher.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.post_upload


class _Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _write(self, status, body: bytes, content_type: str, **_kw) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status, payload) -> None:
        self._write(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8")

    def _write_html(self, status, html: str, **_kw) -> None:
        self._write(status, html.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        if self._route_meetings_get(parsed.path, parse_qs(parsed.query or "", keep_blank_values=True), parsed):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})

    def do_POST(self):  # noqa: N802
        if self._route_meetings_post(urlparse(self.path)):
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"ok": False})


@pytest.fixture
def intake_server(tmp_path, monkeypatch):
    backend = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", bind=False)
    saved_backend = web._MEET_BACKEND
    saved_identity = web._IDENTITY
    saved_access = getattr(web, "_ACCESS", None)
    web._MEET_BACKEND = backend
    web.configure_access(enabled=True, admin_groups=(), approver_groups=())
    web.configure(identity=lambda handler: _identity_of(handler))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "base_url": f"http://127.0.0.1:{server.server_address[1]}",
            "backend": backend,
            "tmp": tmp_path,
            "account": ["alice@example.com"],
        }
    finally:
        server.shutdown()
        server.server_close()
        backend.shutdown()
        web._MEET_BACKEND = saved_backend
        web._IDENTITY = saved_identity
        web.configure_access(enabled=bool(saved_access))


def _identity_of(handler):
    account = handler.headers.get("X-Synthetic-Account") or ""
    if not account:
        return None
    return {"id": account, "name": account, "groups": []}


def _request(path, *, body=None, headers=None, method="POST"):
    import http.client
    parsed = urlparse(path)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=20)
    conn.request(method, parsed.path + ("?" + parsed.query if parsed.query else ""),
                 body=body, headers=headers or {})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, json.loads(raw) if raw else {}


def _upload(base_url, key, data: bytes | Path, account="alice@example.com"):
    return _request(
        f"{base_url}/api/meetings/upload?upload_key={key}&title=Demo&mime_type=audio/wav",
        body=data.read_bytes() if isinstance(data, Path) else data,
        headers={"Content-Type": "audio/wav", "X-Requested-With": "XMLHttpRequest",
                 "X-Synthetic-Account": account},
    )


def _make_watcher(intake_server, folder: Path | None, *, stable_polls=3, submit=None, account="alice@example.com"):
    auto_intake = _intake_module()
    state_dir = intake_server["tmp"] / "intake-state"
    config = auto_intake.IntakeConfig(
        folder=folder, state_dir=state_dir, stable_polls=stable_polls, min_quiet_sec=0.0,
        submit=submit or (lambda key, path, sha, title: _post_upload()(
            intake_server["base_url"], key, path, title=title,
            headers={"X-Synthetic-Account": account})),
    )
    return auto_intake.FolderAutoIntake(config)


def _sessions_count(intake_server) -> int:
    return len(intake_server["backend"].session_manager.sessions)


def test_default_off_does_not_watch_anything(intake_server, monkeypatch):
    auto_intake = _intake_module()
    monkeypatch.delenv("MINUTES_AUTO_INTAKE_DIR", raising=False)
    config = auto_intake.IntakeConfig.from_env()
    assert config.folder is None
    watcher = _make_watcher(intake_server, None)
    assert watcher.status()["enabled"] is False
    assert watcher.poll_once() == []
    assert _sessions_count(intake_server) == 0


def test_incomplete_write_is_ignored_then_submitted_once(intake_server, monkeypatch):
    folder = intake_server["tmp"] / "watch"
    folder.mkdir()
    watcher = _make_watcher(intake_server, folder)
    calls = []
    original_submit = watcher.config.submit

    def counted(key, path, sha, title):
        calls.append(key)
        return original_submit(key, path, sha, title)

    watcher.config = watcher.config.__class__(**{**watcher.config.__dict__, "submit": counted})
    partial = folder / "demo.wav"
    partial.write_bytes(b"RIFF" + b"\x00" * 20)
    assert watcher.poll_once() == []
    assert watcher.poll_once() == []
    assert calls == []

    with partial.open("ab") as stream:
        stream.write(b"complete audio bytes")
    assert watcher.poll_once() == []
    assert watcher.poll_once() == []
    events = watcher.poll_once()
    assert len(calls) == 1
    assert calls[0].startswith("auto-")
    assert any(event["action"] == "submitted" for event in events)
    assert watcher.poll_once() == []
    assert len(calls) == 1
    assert _sessions_count(intake_server) == 1


def test_same_content_and_concurrent_same_key_make_one_session(intake_server):
    folder = intake_server["tmp"] / "watch"
    folder.mkdir()
    audio = b"synthetic identical audio content"
    (folder / "first.wav").write_bytes(audio)
    (folder / "second.wav").write_bytes(audio)
    watcher = _make_watcher(intake_server, folder)
    for _ in range(3):
        watcher.poll_once()
    assert _sessions_count(intake_server) == 1

    key = "auto-" + hashlib.sha256(audio).hexdigest()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _upload(intake_server["base_url"], key, audio), range(4)))
    assert all(status < 500 for status, _ in results), results
    assert _sessions_count(intake_server) == 1
    statuses = {status for status, _ in results}
    assert 200 in statuses


def test_concurrent_same_key_lock_never_returns_500(intake_server):
    from realminute.job import SessionLock
    folder = intake_server["tmp"] / "watch"
    folder.mkdir()
    sample = folder / "lock.wav"
    audio = b"synthetic audio for lock contention"
    sample.write_bytes(audio)
    key = "auto-" + hashlib.sha256(audio).hexdigest()
    recordings = Path(intake_server["backend"].recordings_dir)
    session = intake_server["backend"].session_manager.create_session(
        title="Reserved", upload_key=key, owner="alice@example.com")
    (recordings / "upload_keys.json").write_text(
        json.dumps({key: {"session_id": session.session_id, "audio_sha": None, "reserved": True}}),
        encoding="utf-8")
    lock = SessionLock(recordings / "upload_keys.lock")
    assert lock.acquire()
    try:
        def submit_once(_=None):
            status, payload = _upload(intake_server["base_url"], key, sample)
            if status == HTTPStatus.SERVICE_UNAVAILABLE and payload.get("retryable"):
                status, payload = _upload(intake_server["base_url"], key, sample)
            return status, payload

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit_once, range(2)))
    finally:
        lock.release()
    assert all(status < 500 for status, _ in results), results
    status, payload = _upload(intake_server["base_url"], key, sample)
    assert status == 200, payload
    assert _sessions_count(intake_server) == 1


def test_failure_preserves_original_quarantines_and_retries(intake_server):
    auto_intake = _intake_module()
    folder = intake_server["tmp"] / "watch"
    folder.mkdir()
    audio = b"synthetic audio that fails once"
    sample = folder / "flaky.wav"
    sample.write_bytes(audio)
    calls = {"n": 0}

    def flaky(key, path, sha, title):
        calls["n"] += 1
        if calls["n"] == 1:
            raise auto_intake.RetryableIntakeError("temporary intake failure")
        return _post_upload()(intake_server["base_url"], key, path, title=title,
                              headers={"X-Synthetic-Account": "alice@example.com"})

    watcher = _make_watcher(intake_server, folder, submit=flaky)
    for _ in range(3):
        watcher.poll_once()
    quarantined = list((intake_server["tmp"] / "intake-state" / "quarantine").glob("*.wav"))
    assert len(quarantined) == 1
    assert quarantined[0].read_bytes() == audio
    assert not sample.exists()
    assert _sessions_count(intake_server) == 0

    events = watcher.retry_quarantined()
    assert any(event["action"] == "submitted" for event in events), events
    assert list((intake_server["tmp"] / "intake-state" / "quarantine").glob("*.wav")) == []
    assert _sessions_count(intake_server) == 1


def test_symlink_and_path_escape_are_refused(intake_server):
    outside = intake_server["tmp"] / "outside"
    outside.mkdir()
    secret = outside / "private.wav"
    secret.write_bytes(b"outside audio must never be submitted")
    folder = intake_server["tmp"] / "watch"
    folder.mkdir()
    (folder / "link.wav").symlink_to(secret)
    (folder / "nested").mkdir()
    (folder / "nested" / "deep.wav").write_bytes(b"nested audio")
    (folder / "escape").symlink_to(outside, target_is_directory=True)
    calls = []
    watcher = _make_watcher(intake_server, folder, submit=lambda *args: calls.append(args))
    for _ in range(3):
        watcher.poll_once()
    assert calls == []
    assert secret.read_bytes() == b"outside audio must never be submitted"
    assert _sessions_count(intake_server) == 0

    auto_intake = _intake_module()
    with pytest.raises(ValueError):
        auto_intake.IntakeConfig(folder=folder / "escape", state_dir=intake_server["tmp"] / "s")


def test_decision_table_covers_every_exit_and_write_state(tmp_path):
    import itertools
    auto_intake = _intake_module()
    rows = []
    for symlink, outside_target, complete in itertools.product((False, True), repeat=3):
        case = tmp_path / f"case-{int(symlink)}{int(outside_target)}{int(complete)}"
        watch = case / "watch"
        out = case / "outside"
        watch.mkdir(parents=True)
        out.mkdir()
        data = b"synthetic audio content" if complete else b"RIFF-partial"
        if symlink:
            target = (out if outside_target else watch) / ".real.wav"
            target.write_bytes(data)
            (watch / "audio.wav").symlink_to(target)
        else:
            target = (out if outside_target else watch) / "audio.wav"
            target.write_bytes(data)
        submitted = []
        watcher = auto_intake.FolderAutoIntake(auto_intake.IntakeConfig(
            folder=watch, state_dir=case / "state", stable_polls=2, min_quiet_sec=10.0,
            submit=lambda key, path, sha, title: submitted.append(key) or {"session_id": "synthetic"}))
        moment = (target.stat().st_mtime + 20) if complete else target.stat().st_mtime
        for _ in range(2):
            watcher.poll_once(now=moment)
        expected = not symlink and not outside_target and complete
        assert bool(submitted) is expected, (symlink, outside_target, complete)
        rows.append((symlink, outside_target, complete, expected))
    assert len(rows) == 8
    assert all(admitted == (not symlink and not outside and complete)
               for symlink, outside, complete, admitted in rows)


def test_account_isolation_after_logout(intake_server):
    folder = intake_server["tmp"] / "watch"
    folder.mkdir()
    (folder / "alice.wav").write_bytes(b"synthetic private meeting audio")
    watcher = _make_watcher(intake_server, folder, account="alice@example.com")
    for _ in range(3):
        watcher.poll_once()
    sid = watcher.status()["submitted"][0]
    assert _sessions_count(intake_server) == 1

    status, payload = _request(
        f"{intake_server['base_url']}/api/meetings/session?session_id={sid}",
        headers={"X-Synthetic-Account": "bob@example.com"}, method="GET")
    assert status in (403, 404), (status, payload)
    status, payload = _request(
        f"{intake_server['base_url']}/api/meetings/session?session_id={sid}",
        headers={"X-Synthetic-Account": "alice@example.com"}, method="GET")
    assert status == 200, (status, payload)


def test_restart_cannot_adopt_unverified_quarantine(intake_server):
    from realminute.job import SessionLock

    folder = intake_server["tmp"] / "watch"
    folder.mkdir()
    audio = b"synthetic interrupted prior account"
    (folder / "original.wav").write_bytes(audio)
    first = _make_watcher(intake_server, folder, stable_polls=1)
    lock = SessionLock(Path(intake_server["backend"].recordings_dir) / "upload_keys.lock")
    assert lock.acquire()
    try:
        assert first.poll_once()[0]["action"] == "quarantined"
    finally:
        lock.release()
    other = _make_watcher(intake_server, folder, account="bob@example.com")
    events = other.retry_quarantined()
    assert _sessions_count(intake_server) == 0, events
    assert other.status()["quarantined"] == []
    assert events == []
    recovered, = first.retry_quarantined()
    session = intake_server["backend"].session_manager.get_session(recovered["session_id"])
    assert session.owner == "alice@example.com"
    assert session.audio_path.read_bytes() == audio


def test_restart_cannot_consume_another_accounts_duplicate(intake_server):
    folder = intake_server["tmp"] / "watch"
    folder.mkdir()
    sample = folder / "same.wav"
    audio = b"synthetic duplicate"
    sample.write_bytes(audio)
    first = _make_watcher(intake_server, folder, stable_polls=1)
    event, = first.poll_once()
    sample.write_bytes(audio)
    other = _make_watcher(intake_server, folder, stable_polls=1, account="bob@example.com")
    assert other.poll_once() == []
    assert other.status()["submitted"] == []
    assert sample.read_bytes() == audio
    assert first.poll_once()[0]["session_id"] == event["session_id"]


def test_cli_only_original_server_and_account_can_retry(intake_server, monkeypatch, capsys):
    from types import SimpleNamespace
    from realminute.job import SessionLock

    monkeypatch.syspath_prepend(str(SCRIPTS))
    import auto_intake_watcher as cli

    root = intake_server["tmp"]
    folder = root / "watch"
    folder.mkdir()
    sample = folder / "pending.wav"
    audio = b"synthetic account-bound audio"
    sample.write_bytes(audio)
    os.utime(sample, (1, 1))
    headers = root / "headers.json"
    url = intake_server["base_url"]

    def run(account, *options, api=url):
        headers.write_text(json.dumps({"X-Synthetic-Account": account}), encoding="utf-8")
        cli.main(["--folder", str(folder), "--state-dir", str(root / "state"),
                  "--api", api, "--headers-file", str(headers), *options])
        return [json.loads(line) for line in capsys.readouterr().out.splitlines()]

    polls = iter(range(2))

    def sleep(interval):
        if next(polls, None) is None:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "time", SimpleNamespace(sleep=sleep))
    owner = "alice@example.com"
    lock = SessionLock(Path(intake_server["backend"].recordings_dir) / "upload_keys.lock")
    assert lock.acquire()
    try:
        assert run(owner)[-1][0]["action"] == "quarantined"
    finally:
        lock.release()
    for account, server in [("bob@example.com", url), ("", url), (owner, url.replace("127.0.0.1", "localhost"))]:
        status, *events = run(account, "--once", api=server)
        assert _sessions_count(intake_server) == 0, events
        assert not status["quarantined"] and not status["submitted"]
    assert len(run(owner, "--status")[0]["quarantined"]) == 1
    event, = run(owner, "--once")[-1]
    session = intake_server["backend"].session_manager.get_session(event["session_id"])
    assert session.owner == owner and session.audio_path.read_bytes() == audio
    assert run(owner, "--status")[0]["submitted"] == [session.session_id]
    assert run("bob@example.com", "--status")[0]["submitted"] == []


@pytest.mark.parametrize("change", ["append", "replace"])
def test_changed_after_acceptance_is_preserved_and_observed_again(intake_server, change):
    folder = intake_server["tmp"] / "watch"
    folder.mkdir()
    sample = folder / "growing.wav"
    raw = b"synthetic initial"
    added = b" later audio"
    final = raw + added if change == "append" else b"x" * len(raw)
    sample.write_bytes(raw)
    upload = _make_watcher(intake_server, folder).config.submit

    def complete_then_change(key, path, sha, title):
        response = upload(key, path, sha, title)
        if sample.read_bytes() == raw:
            if change == "append":
                with sample.open("ab") as stream:
                    stream.write(added)
            else:
                replacement = folder / "new.tmp"
                replacement.write_bytes(final)
                replacement.replace(sample)
        return response

    watcher = _make_watcher(intake_server, folder, stable_polls=2, submit=complete_then_change)
    assert watcher.poll_once() == []
    first, = watcher.poll_once()
    sessions = intake_server["backend"].session_manager
    stored = sessions.get_session(first["session_id"]).audio_path.read_bytes()
    assert stored == raw
    retained = sample.read_bytes() if sample.exists() else b""
    missing = len(final) - len(stored) if final.startswith(stored) else len(final)
    assert retained == final, f"lost {missing} of {len(final)} bytes"
    assert watcher.poll_once() == []
    second, = watcher.poll_once()
    assert sessions.get_session(second["session_id"]).audio_path.read_bytes() == final
    assert second["upload_key"] == "auto-" + hashlib.sha256(final).hexdigest()


def test_changed_before_post_is_not_sent_under_stale_key(intake_server):
    folder = intake_server["tmp"] / "watch"
    folder.mkdir()
    sample = folder / "changing.wav"
    sample.write_bytes(b"synthetic initial")
    upload = _make_watcher(intake_server, folder).config.submit

    def change_then_upload(key, path, sha, title):
        sample.write_bytes(b"synthetic updated")
        return upload(key, path, sha, title)

    watcher = _make_watcher(intake_server, folder, stable_polls=1, submit=change_then_upload)
    watcher.poll_once()
    assert _sessions_count(intake_server) == 0
    assert sample.read_bytes() == b"synthetic updated"
    assert watcher.status()["quarantined"] == []


@pytest.mark.parametrize("route", ["new", "duplicate", "quarantine", "retry"])
@pytest.mark.parametrize("change", ["append", "open-handle", "replace", "collision", "cross-device"])
def test_input_survives_cleanup(tmp_path, monkeypatch, route, change):
    import errno

    intake = _intake_module()
    folder, state = tmp_path / "watch", tmp_path / "state"
    folder.mkdir()
    sample = folder / "late.wav"
    raw, extra = b"synthetic initial", b" later audio"
    sample.write_bytes(raw)
    accepted = []
    fail = route in ("quarantine", "retry")

    def send(key, path, sha, title):
        if fail:
            raise intake.RetryableIntakeError("synthetic busy")
        accepted.append((key, path.read_bytes()))
        return {"session_id": "synthetic"}

    watcher = intake.FolderAutoIntake(intake.IntakeConfig(
        folder, state, stable_polls=2, min_quiet_sec=0, submit=send, scope="synthetic"))
    if route in ("duplicate", "retry"):
        assert watcher.poll_once() == []
        assert watcher.poll_once()
        if route == "duplicate":
            sample.write_bytes(raw)
        else:
            sample, = (state / "quarantine").glob("*.wav")
            fail = False
    if route != "retry":
        assert watcher.poll_once() == []

    unlink = Path.unlink
    rename = getattr(intake, "_rename_exclusive", None)
    touched = []
    final = raw[::-1] if change == "replace" else raw + extra

    def intervene(source, destination):
        if source != sample or touched:
            return
        touched.append(destination)
        if change == "replace":
            replacement = tmp_path / "replacement.tmp"
            replacement.write_bytes(final)
            replacement.replace(sample)
        elif change == "append":
            with sample.open("ab") as stream:
                stream.write(extra)
                stream.flush()
                os.fsync(stream.fileno())
        elif change == "collision" and destination is not None:
            destination.write_bytes(b"already here")
        elif change == "cross-device" and destination is not None:
            raise OSError(errno.EXDEV, "different volumes")

    def remove(source, *args, **kwargs):
        intervene(source, None)
        return unlink(source, *args, **kwargs)

    def move(source, destination, *args):
        intervene(source, destination)
        return rename(source, destination, *args)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", remove)
        if rename:
            patch.setattr(intake, "_rename_exclusive", move)
        handle = sample.open("ab") if change == "open-handle" else None
        try:
            event, = watcher.retry_quarantined() if route == "retry" else watcher.poll_once()
        finally:
            if handle:
                with handle:
                    handle.write(extra)
                    handle.flush()
                    os.fsync(handle.fileno())
    destination, = touched
    if route == "quarantine":
        copy, = (state / "quarantine").glob("*.wav")
        assert copy.read_bytes() == raw and not accepted
    else:
        assert accepted == [("auto-" + hashlib.sha256(raw).hexdigest(), raw)]
    if change in ("collision", "cross-device"):
        assert sample.read_bytes() == raw
        assert event["cleanup_pending"] == str(sample)
        if change == "collision":
            assert destination.read_bytes() == b"already here"
        return
    remaining = [p.read_bytes() for p in tmp_path.rglob("*.wav")]
    assert final in remaining, f"{route} lost {len(extra) if change != 'replace' else len(final)} of {len(final)} bytes"
    if change == "open-handle":
        assert (sample if sample.exists() else destination).read_bytes() == final
    elif route != "retry":
        assert sample.read_bytes() == final
        fail = False
        assert watcher.poll_once() == []
        updated, = watcher.poll_once()
        assert updated["upload_key"] == "auto-" + hashlib.sha256(final).hexdigest()
        assert accepted[-1] == (updated["upload_key"], final)
    else:
        assert watcher.retry_quarantined() == [] and len(accepted) == 1


def test_restarted_retry_keeps_another_receipt_generation(tmp_path):
    intake = _intake_module()
    watch, state = tmp_path / "watch", tmp_path / "state"
    watch.mkdir()
    (watch / "sample.wav").write_bytes(b"synthetic")
    calls = []

    def send(*args):
        calls.append(args[0])
        if len(calls) == 1:
            raise intake.RetryableIntakeError("busy")
        replacement = tmp_path / "other.tmp"
        replacement.write_bytes(receipt.read_bytes())
        replacement.replace(receipt)
        return {"session_id": "accepted"}

    config = intake.IntakeConfig(watch, state, stable_polls=1, min_quiet_sec=0, submit=send, scope="owner")
    assert intake.FolderAutoIntake(config).poll_once()[0]["action"] == "quarantined"
    receipt, = (state / "quarantine").glob("*.json")
    assert intake.FolderAutoIntake(config).retry_quarantined()[0]["session_id"] == "accepted"
    assert receipt.exists()
    assert intake.FolderAutoIntake(config).retry_quarantined() == []
    assert receipt.exists() and len(calls) == 2


def test_pending_move_does_not_reset_retries_or_repeat_accepted_upload(tmp_path, monkeypatch):
    intake = _intake_module()
    watch, state = tmp_path / "watch", tmp_path / "state"
    watch.mkdir()
    sample = watch / "sample.wav"
    raw = b"synthetic"
    sample.write_bytes(raw)
    calls = []

    def send(key, path, sha, title):
        calls.append(key)
        if len(calls) < 3:
            raise intake.RetryableIntakeError("busy")
        return {"session_id": "accepted"}

    config = intake.IntakeConfig(watch, state, stable_polls=1, min_quiet_sec=0, submit=send, scope="owner")
    rename = intake._rename_exclusive

    def blocked(source, destination, *args):
        if destination.parent == state / "retained":
            raise PermissionError("held open")
        rename(source, destination, *args)

    with monkeypatch.context() as patch:
        patch.setattr(intake, "_rename_exclusive", blocked)
        for _ in range(4):
            w = intake.FolderAutoIntake(config)
            w.poll_once()
            w.retry_quarantined()
            assert sample.read_bytes() == raw
        assert len(calls) == 3 and w.status()["submitted"] == ["accepted"]
    w = intake.FolderAutoIntake(config)
    assert w.poll_once()[0]["action"] == "dedup"
    w.retry_quarantined()
    assert not sample.exists() and not list((state / "quarantine").iterdir())
    assert len(calls) == 3
    assert [Path(p).read_bytes() for p in w.status()["retained"]] == [raw, raw]


def test_retained_only_is_private_and_cannot_be_adopted(tmp_path):
    intake = _intake_module()
    watch, state = tmp_path / "watch", tmp_path / "state"
    watch.mkdir()
    (watch / "sample.wav").write_bytes(b"synthetic")

    def open_as(scope):
        return intake.FolderAutoIntake(intake.IntakeConfig(
            watch, state, stable_polls=1, min_quiet_sec=0, scope=scope,
            submit=lambda *_: {"session_id": "accepted"}))

    event, = open_as("owner").poll_once()
    (state / "ledger.json").unlink()
    assert open_as("owner").status()["retained"] == [event["retained"]]
    assert "retained" not in open_as("other").status()
    (state / "owner").unlink()
    other = open_as("other")
    assert not other.enabled and other.poll_once() == [] and "retained" not in other.status()
    assert Path(event["retained"]).read_bytes() == b"synthetic"


def test_state_cannot_overlap_watch_through_case_alias(tmp_path):
    intake = _intake_module()
    folder, alias = tmp_path / "Watch", tmp_path / "watch"
    folder.mkdir()
    if not alias.exists():
        alias.symlink_to(folder, target_is_directory=True)
    for state in (alias, alias / "state"):
        with pytest.raises(ValueError):
            intake.IntakeConfig(folder, state)
