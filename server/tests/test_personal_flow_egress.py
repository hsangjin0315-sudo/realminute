"""Characterization of the personal app's writing flow: what it produces and where it sends things.

Everything goes through the desktop server's HTTP routes, so the tests stay valid when the backend
behind them changes. Services, the model and the media tools are synthetic.
"""
import contextlib
import http.client
import io
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlencode

import pytest

import test_desktop_cli as cli
import test_first_run_desktop as first_run
import test_onboarding
from egress_guard import EgressBlocked, Reply, guarded
from realminute import desktop_cli, desktop_database, job, live, media_process, transcribe, web
from realminute.solo_server import SoloServer
from scripts import local_server

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the stub tools are shell scripts")

GOOGLE = "generativelanguage.googleapis.com"
SPOKEN = "금요일에 축제를 열기로 결정했습니다."
MEMO = "예산은 다음에 정함"
AI_MINUTES = "# 축제\n\n## 회의 개요\n- 목적: 일정 확정\n\n## 주요 결정\n- 금요일에 엽니다.\n"
AUDIO_SENT = ["gemini:upload-start", "gemini:upload", "gemini:audio", "gemini:delete"]


def google(seen):
    def respond(request):
        url = request.full_url
        assert request.get_header("X-goog-api-key") in (first_run.KEY, None)
        if request.get_method() == "DELETE":
            assert url == f"https://{GOOGLE}/v1beta/files/1"
            return "gemini:delete", Reply(b"{}")
        if url.endswith("/upload/v1beta/files"):
            return "gemini:upload-start", Reply(b"{}", {"X-Goog-Upload-URL": f"https://{GOOGLE}/upload-session"})
        if url.endswith("/upload-session"):
            return "gemini:upload", Reply(json.dumps(
                {"file": {"name": "files/1", "uri": "files/1", "state": "ACTIVE"}}).encode())
        body = json.loads(request.data)
        audio = "file_data" in body["contents"][0]["parts"][0]
        text = json.dumps({"segments": [{"speaker": "spk_1", "start_sec": 0, "end_sec": 1, "text": SPOKEN}]},
                          ensure_ascii=False) if audio else AI_MINUTES
        if not audio:
            seen.append(json.dumps(body, ensure_ascii=False))
        return ("gemini:audio" if audio else "gemini:text"), Reply(json.dumps(
            {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}]}).encode())

    return respond


def media_tools(folder):
    """ffmpeg, ffprobe and whisper-cli that only write the files their callers read."""
    scripts = {
        "ffmpeg": "import sys, wave\n"
                  "if sys.argv[-1].endswith('.wav'):\n"
                  "    with wave.open(sys.argv[-1], 'wb') as out:\n"
                  "        out.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))\n"
                  "        out.writeframes(bytes(32000))\n",
        "ffprobe": "print('1.0')\n",
        "whisper-cli": "import json, sys\n"
                       "out = sys.argv[sys.argv.index('-of') + 1] + '.json'\n"
                       f"row = {{'offsets': {{'from': 0, 'to': 1000}}, 'text': {SPOKEN!r}}}\n"
                       "open(out, 'w', encoding='utf-8').write(json.dumps({'transcription': [row]}))\n",
    }
    folder.mkdir()
    for name, body in scripts.items():
        (folder / f"{name}.py").write_text(body, encoding="utf-8")
        tool = folder / name
        tool.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{folder / name}.py" "$@"\n', encoding="utf-8")
        tool.chmod(0o700)


class Documents:
    """Stands for the connected database; `queries` is what left for it."""

    def __init__(self, egress):
        self.egress = egress
        self.queries = []

    def check_read_only(self):
        return ""

    def search(self, query, limit):
        self.egress.sent.append("db:search")
        self.queries.append(query)
        return {"hits": [{"snippet": "작년 축제 예산 문서"}]}


def transcribe_here(server, cmd, job_id, session, audio):
    out = io.StringIO()
    with pytest.MonkeyPatch.context() as patch:
        for name, value in server.transcribe_env().items():
            patch.setenv(name, value)
        patch.setattr(signal, "signal", lambda *args: None)
        patch.setattr(sys, "argv", ["transcribe", *cmd[cmd.index("-c") + 2:]])
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = transcribe.main()
    return subprocess.CompletedProcess(cmd, code, out.getvalue(), "")


class App:
    def __init__(self, root, egress):
        self.root = root
        self.egress = egress
        self.data = root / "data"
        self.data.mkdir(mode=0o700)
        self.dist = root / "dist"
        test_onboarding._write_dist(self.dist)
        self.keys = first_run.MemoryStore()
        self.database_store = first_run.MemoryStore()
        self.documents = Documents(egress)
        self.google_texts = []
        egress.allow_host(GOOGLE, google(self.google_texts))
        tools = root / "tools"
        media_tools(tools)
        for name in ("ffmpeg", "ffprobe", "whisper-cli"):
            egress.allow_program(name)
        stub_root = root / "claude"
        stub_root.mkdir()
        self.claude = cli.Stub(stub_root)
        self.claude.set(events=cli.answer(AI_MINUTES))
        egress.allow_program("claude", "cli:claude")
        self.path = f"{tools}{os.pathsep}{os.environ['PATH']}"

    @contextmanager
    def running(self):
        secret, salt = secrets.token_hex(32), secrets.token_hex(16)
        account = {"user": "owner", "salt": salt, "hash": local_server.digest(secret, salt)}
        args = SimpleNamespace(data=self.data, dist=self.dist, model=self.root / "model.bin", port=0,
                               no_phone_qr=True)
        read_fd, write_fd = os.pipe()
        reader = os.fdopen(read_fd, "rb")
        lines = []
        stdout = SimpleNamespace(write=lambda text: lines.append(text) or len(text), flush=lambda: None)
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("PATH", self.path)
            patch.setattr(sys, "stdin", SimpleNamespace(buffer=reader))
            patch.setattr(sys, "stdout", stdout)
            # serve() assigns these; setting each to itself restores it afterwards.
            for owner, name in ((tempfile, "tempdir"), (job, "local_index_root"), (media_process, "_local"),
                                (web, "_BACKEND_FACTORY"), (web, "_MEET_BACKEND"), (web, "_IDENTITY"),
                                (web, "meeting_photos"), (web, "meet_markdown_render"), (web, "meet_security")):
                patch.setattr(owner, name, getattr(owner, name))
            patch.setattr(live, "HUB", live.Hub())
            patch.setattr(SoloServer, "_run_transcribe_process", transcribe_here)
            patch.setattr("realminute.secret_store.default_store", lambda: self.keys)
            patch.setattr("realminute.secret_store.database_store", lambda: self.database_store)
            patch.setattr(desktop_database, "_probe_socket", lambda *args: None)
            patch.setattr(desktop_database.Databases, "_open_adapter", lambda db, connection: self.documents)
            patch.setattr(desktop_cli, "tool_environment", lambda env: self.claude.env)
            patch.setattr(desktop_cli, "_managed_paths", lambda env: [self.root / "no-policy.json"])
            patch.setattr("realminute.desktop_ai.verify_gemini_key", lambda key: None)
            thread = threading.Thread(target=local_server.serve, args=(args, account, True), daemon=True)
            thread.start()
            try:
                wait(lambda: any(line.startswith("http://127.0.0.1:") for line in lines))
                origin = next(line for line in lines if line.startswith("http://")).strip()
                yield Client(int(origin.rsplit(":", 1)[1]), origin, secret)
            finally:
                os.close(write_fd)
                thread.join(timeout=20)
                reader.close()
                assert not thread.is_alive(), "the server did not stop"


class Client(first_run.Client):
    def raw(self, method, path, body=None, headers=None):
        # The meeting routes accept only the page's own scripts.
        return super().raw(method, path, body, {"X-Requested-With": "XMLHttpRequest", "Origin": self.origin,
                                                **(headers or {})})

    def ok(self, method, path, payload=None):
        status, answer = self.call(method, path, payload)
        assert status in (200, 202), (path, status, answer)
        return answer

    def upload(self, title="축제", project=""):
        response, raw = self.raw(
            "POST", "/api/meetings/upload?" + urlencode({"title": title, "project": project, "mime_type": "audio/webm"}),
            b"synthetic", {"Content-Type": "audio/webm"})
        assert response.status == 200, raw
        return json.loads(raw)["session_id"]

    def job(self, session_id, **body):
        accepted = self.ok("POST", "/api/meetings/transcribe", {"session_id": session_id, "dry_run": False, **body})
        done = []

        def finished():
            answer = self.ok("GET", quote(accepted["job_url"], safe="/?=&"))
            record = answer.get("job", answer)
            done.append(record)
            return record["stage"] in ("review_pending", "transcript_completed", "failed")

        wait(finished)
        return done[-1]

    def minutes(self, session_id):
        return self.ok("GET", "/api/meetings/minutes?" + urlencode({"session_id": session_id}))


def wait(check, seconds=30):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


@pytest.fixture
def egress():
    with guarded() as made:
        yield made
    assert made.blocked == []


@pytest.fixture
def app(tmp_path, egress):
    return App(tmp_path.resolve(), egress)


def setup(client, transcription, writer):
    if "api" == transcription:
        client.ok("POST", "/api/ai-keys", {"provider": "gemini", "key": first_run.KEY})
        client.ok("POST", "/api/onboarding", {"ai": {"transcription": {"mode": "api", "provider": "gemini"}}})
    provider, auto = writer
    if provider == "gemini":
        client.ok("POST", "/api/ai-keys", {"provider": "gemini", "key": first_run.KEY})
    if provider != "extractive":
        client.ok("POST", "/api/authoring", {"provider": provider, "auto": auto, "consent": True})


WRITERS = [("extractive", False), ("gemini", True), ("gemini", False), ("claude", True), ("claude", False)]
TEXT_CALL = {"extractive": [], "gemini": ["gemini:text"]}


def chosen_calls(app, provider):
    """What one writing request sends. The CLI is also run for its help, login and empty rehearsal."""
    sent = app.egress.take()
    if provider != "claude":
        return sent
    assert set(sent) <= {"cli:claude"}, sent
    return ["cli:claude"] if sent else []


def pressed(provider, transcription="local"):
    writer = None if provider == "extractive" else provider
    places = [place for place in (writer, "gemini" if transcription == "api" else None) if place]
    return {"choice": writer or "none", "sends_to": sorted(set(places))}


def agreed(client):
    _, listing = client.call("GET", "/api/meetings/authoring-choices")
    return {**pressed("gemini"), "excerpts": True, "excerpts_for": listing["choices"][0]["excerpts_for"]}


@pytest.mark.parametrize("writer", WRITERS, ids=lambda w: f"{w[0]}-{'auto' if w[1] else 'manual'}")
@pytest.mark.parametrize("transcription", ["local", "api"])
def test_the_whole_flow_sends_only_to_what_was_chosen(app, transcription, writer):
    provider, auto = writer
    written = TEXT_CALL.get(provider, ["cli:claude"])
    audio = AUDIO_SENT if transcription == "api" else []
    with_ai = provider != "extractive"
    press = pressed(provider, transcription)
    with app.running() as client:
        setup(client, transcription, writer)
        app.egress.take()
        sid = client.upload()
        assert app.egress.take() == []

        unpressed = client.job(sid)
        assert app.egress.take() == []
        assert unpressed["stage"] == ("failed" if with_ai or audio else "transcript_completed"), unpressed

        record = client.job(sid, author_choice=press)
        done_already = not with_ai and not audio
        assert record["stage"] == ("review_pending" if with_ai else "failed" if done_already
                                   else "transcript_completed"), record
        sent = app.egress.take()
        assert [call for call in sent if call in AUDIO_SENT] == audio
        assert set(sent) - set(AUDIO_SENT) == set(written)
        if with_ai:
            assert "금요일에 엽니다" in json.dumps(client.minutes(sid), ensure_ascii=False)

        again = client.job(sid, operation="author_only", author_choice=press)
        assert again["stage"] == ("review_pending" if with_ai else "failed"), again
        assert set(chosen_calls(app, provider)) == set(written)

        memo = client.upload("축제")
        noted = client.job(memo, memo_only=True, memo_text=MEMO, author_choice=press)
        assert noted["stage"] == ("review_pending" if with_ai else "failed"), noted
        assert set(chosen_calls(app, provider)) == set(written)

        only = client.upload("녹취만")
        transcript = client.job(only, operation="transcript_only",
                                author_choice=pressed("extractive", transcription))
        assert transcript["stage"] == "transcript_completed", transcript
        assert app.egress.take() == audio

    if provider == "claude":
        assert MEMO in app.claude.ran()["stdin"]
    else:
        assert any(MEMO in text for text in app.google_texts) is (provider == "gemini")


DATABASE = {"host": "db.example", "port": 5432, "dbname": "docs", "user": "reader", "password": "synthetic",
            "consent": True}


def test_the_database_is_searched_only_for_the_writer_it_was_confirmed_for(app):
    with app.running() as client:
        setup(client, "local", ("gemini", False))
        client.ok("POST", "/api/database", DATABASE)
        app.egress.take()
        sid = client.upload(project="가을 행사")
        assert client.job(sid)["stage"] == "failed"
        assert app.egress.take() == []
        assert client.job(sid, author_choice=agreed(client))["stage"] == "review_pending"
        assert set(app.egress.take()) == {"db:search", "gemini:text"}
        assert set(app.documents.queries) == {"가을 행사"}
        assert "작년 축제 예산 문서" in app.google_texts[-1]


@pytest.mark.parametrize("change", ["off", "another_ai", "database_off"])
def test_a_setting_changed_while_the_database_is_read_is_obeyed(app, change):
    with app.running() as client:
        setup(client, "local", ("gemini", False))
        client.ok("POST", "/api/database", DATABASE)
        sid = client.upload(project="가을 행사")
        client.job(sid)
        app.egress.take()
        search = app.documents.search

        def search_then_change(query, limit):
            found = search(query, limit)
            if change == "off":
                client.ok("POST", "/api/authoring", {"provider": "extractive"})
            elif change == "another_ai":
                client.ok("POST", "/api/authoring", {"provider": "claude", "consent": True, "auto": False})
            else:
                client.ok("DELETE", "/api/database", {})
            return found

        app.documents.search = search_then_change
        job = client.job(sid, author_choice=agreed(client))
        sent = app.egress.take()
        if change == "database_off":
            assert job["stage"] == "review_pending", job
            assert app.google_texts and not any("작년 축제 예산 문서" in text for text in app.google_texts)
        elif change == "another_ai":
            # Connections are kept side by side: the pressed writer finishes and the new one is given no input.
            assert job["stage"] == "review_pending", job
            assert "gemini:text" in sent and app.claude.ran() is None
        else:
            assert job["stage"] == "failed", job
            assert "gemini:text" not in sent and app.google_texts == []

        setup(client, "local", ("claude", False))
        app.egress.take()
        searched = len(app.documents.queries)
        assert client.job(sid, operation="author_only", author_choice=pressed("claude"))["stage"] == "review_pending"
        assert set(chosen_calls(app, "claude")) == {"cli:claude"}
        assert len(app.documents.queries) == searched
        assert "작년 축제 예산 문서" not in app.claude.ran()["stdin"]


@pytest.mark.parametrize("route", ["revise", "review/resume"])
def test_writing_again_needs_its_own_press(app, route):
    with app.running() as client:
        setup(client, "api", ("gemini", True))
        sid = client.upload()
        assert client.job(sid, author_choice=pressed("gemini", "api"))["stage"] == "review_pending"
        app.egress.take()
        status, answer = client.call("POST", f"/api/meetings/{route}",
                                     {"session_id": sid, "request_text": "줄여 주세요"})
        assert status >= 400, answer
        assert app.egress.take() == []


def test_a_restart_after_an_interrupted_job_sends_nothing(app):
    with app.running() as client:
        setup(client, "api", ("gemini", True))
        sid = client.upload()
    jobs = job.JobStore(app.data / "recordings" / "_jobs")
    jobs.create("interrupted", sid, "minutes", {"reuse_transcript": True})
    jobs.update("interrupted", stage="running")
    # A killed server leaves its own process id behind, which is no longer alive.
    path = jobs.jobs_dir / "interrupted.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record.update(owner_pid=None, claimed_by=None)
    path.write_text(json.dumps(record), encoding="utf-8")
    app.egress.take()
    with app.running() as client:
        record = client.ok("GET", "/api/meetings/job?job_id=interrupted")
        assert record.get("job", record)["stage"] == "unclear_retry_needed"
        assert [path.stem for path in jobs.jobs_dir.glob("*.json")] == ["interrupted"]
    assert app.egress.take() == []


def test_the_installed_entry_point_drops_outside_keys_and_pretranscription(tmp_path, monkeypatch, egress):
    seen = {}
    tools = tmp_path / "tools"
    media_tools(tools)
    model = tmp_path / "model.bin"
    model.write_bytes(b"synthetic")
    test_onboarding._write_dist(tmp_path / "dist")
    for name in local_server.REQUIRED_WEB_ASSETS:
        (tmp_path / "dist" / name).write_bytes(b"asset")
    monkeypatch.setattr(os, "environ", {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
                                        "GEMINI_API_KEY": "outside", "GOOGLE_API_KEY": "outside"})
    monkeypatch.setattr(sys, "argv", ["local_server", "--data", str(tmp_path / "data"), "--desktop",
                                      "--model", str(model), "--dist", str(tmp_path / "dist")])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=SimpleNamespace(readline=lambda limit: b"0" * 64)))
    monkeypatch.setattr(local_server, "serve", lambda *args, **kwargs: seen.update(os.environ))
    monkeypatch.setattr(local_server.signal, "signal", lambda *args: None)
    mask = os.umask(0o077)
    try:
        local_server.main()
    finally:
        os.umask(mask)
    assert seen["MINUTES_PRETRANSCRIBE"] == "0"
    assert not {"GEMINI_API_KEY", "GOOGLE_API_KEY"} & seen.keys()


def test_the_guard_refuses_what_was_not_allowed():
    import socket
    import subprocess
    import urllib.request

    with guarded() as egress:
        for attempt in (lambda: urllib.request.urlopen("https://search.example/?q=x"),
                        lambda: http.client.HTTPConnection("203.0.113.9", 80, timeout=1).request("GET", "/"),
                        lambda: socket.getaddrinfo("search.example", 443),
                        lambda: subprocess.run([sys.executable, "-c", ""])):
            with pytest.raises(EgressBlocked):
                attempt()
        assert len(egress.blocked) == 4 and egress.sent == []
        egress.allow_host("search.example", lambda request: ("search", Reply(b"ok")))
        assert urllib.request.urlopen("https://search.example/?q=x").read() == b"ok"
        assert egress.sent == ["search"]
