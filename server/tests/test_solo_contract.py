from __future__ import annotations

import base64
import hashlib
import html.parser
import http.client
import ipaddress
import json
import os
import queue
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

import pytest

import test_onboarding
from realminute import meeting_info, onboarding, phone_tls
from realminute.job import save_minutes_version
from realminute.personal_devices import PersonalDevices
from realminute.recording.manager import SessionManager
from test_live import client_frame, read_server_frame
from test_recording import VALID_MINUTES_A
from scripts import local_server
from scripts.local_server import REQUIRED_WEB_ASSETS

pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses shell stubs and POSIX file locks")

ROOT = Path(__file__).resolve().parents[2]
USER, PASSWORD = "demo_user", "synthetic-password-1"
XHR = ("X-Requested-With", "XMLHttpRequest")


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Install:

    def __init__(self, root: Path):
        self.root = root
        self.data, self.dist, self.home, bin_dir = (root / name for name in ("data", "dist", "home", "bin"))
        for folder in (self.data, self.home, bin_dir):
            folder.mkdir(mode=0o700)
        self.dist.mkdir()
        for name in REQUIRED_WEB_ASSETS:
            (self.dist / name).write_bytes(b"asset " + name.encode())
        self.model = root / "model.bin"
        self.model.write_bytes(b"synthetic")
        for name in ("ffmpeg", "ffprobe", "whisper-cli"):
            tool = bin_dir / name
            tool.write_text("#!/bin/sh\necho 1.0\n")
            tool.chmod(0o700)
        self.env = {"PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin", "HOME": str(self.home),
                    "LANG": "C.UTF-8", "TMPDIR": str(root)}

    def command(self, *extra, port=0):
        return [sys.executable, "-B", "-X", "utf8", str(ROOT / "scripts/local_server.py"), "--data", str(self.data),
                "--dist", str(self.dist), "--model", str(self.model), "--port", str(port), *extra]

    def init_account(self):
        # A new session has no terminal, so getpass reads the piped lines.
        done = subprocess.run(self.command("--init", USER), input=f"{PASSWORD}\n{PASSWORD}\n", text=True,
                              env=self.env, capture_output=True, timeout=30, start_new_session=True)
        assert done.returncode == 0, done.stderr


class Server:
    def __init__(self, port, desktop, secret, process=None):
        self.port, self.desktop, self.secret, self.process = port, desktop, secret, process
        self.host = f"127.0.0.1:{port}"
        self.origin = f"http://{self.host}"
        self.cookie = self.csrf = ""

    def raw(self, method, path, body=None, headers=(), *, host=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            return send(conn, method, path, body, headers,
                        self.host if host is None else host, self.cookie if cookie is None else cookie)
        finally:
            conn.close()

    def form(self, path, fields, headers=()):
        return self.raw("POST", path, urlencode(fields).encode(),
                        [("Origin", self.origin), ("Content-Type", "application/x-www-form-urlencoded"), *headers])

    def sign_in(self):
        if self.desktop:
            status, headers, _ = self.raw("GET", "/launch", headers=[("X-App-Start", self.secret)])
        else:
            status, headers, _ = self.form("/login", {"user": USER, "password": PASSWORD})
        assert status == 303 and headers["Location"] == "/", status
        self.set_cookie = headers["Set-Cookie"]
        self.cookie = self.set_cookie.split(";", 1)[0]
        self.csrf = self.page()["data-logout-csrf"]
        return self

    def page(self):
        status, _, body = self.raw("GET", "/")
        assert status == 200

        class App(html.parser.HTMLParser):
            attrs = None

            def handle_starttag(self, tag, attrs):
                if dict(attrs).get("id") == "app":
                    self.attrs = {key: value for key, value in attrs if key != "id"}

        parser = App()
        parser.feed(body.decode())
        assert parser.attrs is not None, body
        return parser.attrs

    def get_json(self, path):
        status, _, body = self.raw("GET", path, headers=[XHR])
        assert status == 200, (path, status, body)
        return json.loads(body)

    def websocket(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        sock.sendall((f"GET /api/meetings/ws HTTP/1.1\r\nHost: {self.host}\r\nOrigin: {self.origin}\r\n"
                      f"Cookie: {self.cookie}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n").encode())
        assert sock.recv(12) == b"HTTP/1.1 101"
        return sock


def send(conn, method, path, body, headers, host, cookie):
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for value in [host] if isinstance(host, str) else host:
        conn.putheader("Host", value)
    if cookie:
        conn.putheader("Cookie", cookie)
    for name, value in headers:
        conn.putheader(name, value)
    if body is not None or method in ("POST", "PATCH", "DELETE"):
        conn.putheader("Content-Length", str(len(body or b"")))
    conn.endheaders(body)
    response = conn.getresponse()
    return response.status, dict(response.getheaders()), response.read()


def closed(sock, within):
    deadline = time.monotonic_ns() + int(within * 1e9)
    while time.monotonic_ns() < deadline:
        sock.settimeout(0.1)
        try:
            if not sock.recv(65536):
                return True
        except TimeoutError:
            pass
        except OSError:
            return True
    return False


@contextmanager
def running(install: Install, *, desktop: bool, extra=(), env=None):
    secret = secrets.token_hex(32)
    flags = ("--desktop",) if desktop else ()
    errors = (install.root / "stderr.txt").open("w+")
    process = subprocess.Popen(install.command(*flags, *extra), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=errors, text=True, env={**install.env, **(env or {})})
    try:
        if desktop:
            process.stdin.write(secret + "\n")
            process.stdin.flush()
        lines = queue.Queue()
        threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
        origin = lines.get(timeout=30).strip()
        errors.seek(0)
        assert origin.startswith("http://127.0.0.1:"), (origin, errors.read())
        yield Server(int(origin.rsplit(":", 1)[1]), desktop, secret, process)
    finally:
        if desktop:
            process.stdin.close()
        else:
            process.terminate()
        try:
            process.wait(timeout=20)
        finally:
            process.kill()
            process.wait()
            process.stdout.close()
            errors.close()


@contextmanager
def signed_in(tmp_path, desktop, **kwargs):
    install = Install(tmp_path)
    if not desktop:
        install.init_account()
    with running(install, desktop=desktop, **kwargs) as server:
        yield server.sign_in()



CLOSED = "403 not offered by this install"
MISSING = "404 no such route"
UNGUARDED = "403 meeting write guard"
NO_CSRF = "403 setup CSRF"
RELOGIN = "403 login form"
NAMED = {
    (403, "이 설치에서는 사용할 수 없습니다."): CLOSED,
    (404, "경로를 찾을 수 없습니다."): MISSING,
    (403, "회의록 페이지에서 다시 시도하세요."): UNGUARDED,
    (403, "화면을 새로 열고 다시 시도하세요."): NO_CSRF,
    (403, "로그인 화면을 다시 여세요."): RELOGIN,
}


def outcome_without_write_credentials(server, method, path):
    headers = [XHR] if method == "GET" else [("Origin", server.origin), ("Content-Type", "application/json")]
    status, _, body = server.raw(method, path, None if method == "GET" else b"{}", headers)
    try:
        message = json.loads(body).get("error")
    except (ValueError, AttributeError):
        message = None
    return NAMED.get((status, message), status)


def desktop_and_password_table(text):
    names = {"closed": CLOSED, "missing": MISSING, "guard": UNGUARDED, "csrf": NO_CSRF, "relogin": RELOGIN}
    rows = {}
    for line in filter(None, text.strip().splitlines()):
        request, *cells = [part.strip() for part in line.split("|")]
        rows[tuple(request.split())] = [names[c] if c in names else int(c) for c in cells]
    return rows


ROUTES = desktop_and_password_table("""
GET /                                               | 200     | 200
GET /meetings                                       | 200     | 200
GET /login                                          | 200     | 200
GET /meetings-app.js                                | 200     | 200
GET /meetings-app.css                               | 200     | 200
GET /meetings-app.wasm                              | 200     | 200
GET /caption-processor.js                           | 200     | 200
GET /static/app/meetings-app.js                     | missing | missing
GET /launch                                         | missing | missing
GET /logout                                         | missing | missing
GET /healthz                                        | missing | missing
GET /signup                                         | missing | missing
GET /reset                                          | missing | missing
GET /forgot                                         | missing | missing
GET /promote                                        | missing | missing
GET /setup                                          | missing | missing
GET /auth/session                                   | missing | missing
GET /auth/invites                                   | missing | missing
GET /auth/users                                     | missing | missing
GET /mobile                                         | 404     | missing
GET /mobile/route                                   | 404     | missing
GET /api/onboarding                                 | 200     | missing
GET /api/authoring                                  | 405     | missing
GET /api/ai-keys                                    | 200     | missing
GET /api/database                                   | 200     | missing
GET /api/database/test                              | 405     | missing
GET /api/ai-tools                                   | 200     | missing
GET /api/personal-devices                           | 200     | missing
GET /api/meetings/offline-worker.js                 | 200     | 200
GET /api/meetings/device-profile                    | 200     | 200
GET /api/meetings/ws                                | 400     | 400
GET /api/meetings/live                              | 200     | 200
GET /api/meetings/intake-key                        | 200     | 200
GET /api/meetings/attendee-directory                | 200     | 200
GET /api/meetings/access                            | missing | missing
GET /api/meetings/access/audit                      | missing | missing
GET /api/meetings/approval                          | missing | missing
GET /api/meetings/sessions                          | 200     | 200
GET /api/meetings/facets                            | 200     | 200
GET /api/meetings/projects                          | 200     | 200
GET /api/meetings/profile-options                   | 200     | 200
GET /api/meetings/session                           | 400     | 400
GET /api/meetings/developer                         | 404     | 404
GET /api/meetings/job                               | 400     | 400
GET /api/meetings/minutes                           | 400     | 400
GET /api/meetings/minutes/download                  | 400     | 400
GET /api/meetings/minutes/brief                     | 400     | 400
GET /api/meetings/minutes/share-brief               | 400     | 400
GET /api/meetings/minutes/review-changes            | 400     | 400
GET /api/meetings/minutes/versions                  | 400     | 400
GET /api/meetings/minutes/trace                     | 400     | 400
GET /api/meetings/minutes/html                      | 400     | 400
GET /api/meetings/hwpx/status                       | 400     | 400
GET /api/meetings/hwpx/download                     | 400     | 400
GET /api/meetings/photos                            | 400     | 400
GET /api/meetings/photo                             | 400     | 400
GET /api/meetings/attachments                       | 400     | 400
GET /api/meetings/attachment                        | 400     | 400
GET /api/meetings/wiki/status                       | 400     | 400
GET /api/meetings/recovery/status                   | 400     | 400
GET /api/meetings/recovery/audio                    | 400     | 400
GET /api/meetings/inputs                            | 400     | 400
GET /api/meetings/pending                           | 400     | 400
GET /api/meetings/transcript                        | 400     | 400
GET /api/meetings/transcript/segments               | 400     | 400
GET /api/meetings/transcript/download               | 400     | 400
GET /api/meetings/compare                           | 400     | 400
GET /api/meetings/audio                             | 400     | 400
GET /api/meetings/chat                              | 400     | 400

POST /api/meetings/start                            | guard   | guard
POST /api/meetings/chunk                            | guard   | guard
POST /api/meetings/stop                             | guard   | guard
POST /api/meetings/stop-stalled                     | guard   | guard
POST /api/meetings/pause                            | guard   | guard
POST /api/meetings/finalize-received                | guard   | guard
POST /api/meetings/upload                           | guard   | guard
POST /api/meetings/memo                             | guard   | guard
POST /api/meetings/transcribe                       | guard   | guard
POST /api/meetings/trim                             | guard   | guard
POST /api/meetings/trim/suggest                     | guard   | guard
POST /api/meetings/attachment                       | guard   | guard
POST /api/meetings/cancel                           | guard   | guard
POST /api/meetings/minutes/edit                     | guard   | guard
POST /api/meetings/minutes/preview                  | guard   | guard
POST /api/meetings/minutes/share-brief              | guard   | guard
POST /api/meetings/discard                          | guard   | guard
POST /api/meetings/delete                           | guard   | guard
POST /api/meetings/restore                          | guard   | guard
POST /api/meetings/hwpx/render                      | guard   | guard
POST /api/meetings/recovery/analyze                 | guard   | guard
POST /api/meetings/recovery/apply                   | guard   | guard
POST /api/meetings/caption-input/open               | closed  | closed
POST /api/meetings/caption-input/frame              | closed  | closed
POST /api/meetings/caption-input/close              | closed  | closed
POST /api/meetings/captions/snapshot                | closed  | closed
POST /api/meetings/captions/translation             | closed  | closed
POST /api/meetings/relay-seen                       | closed  | closed
POST /api/meetings/photo                            | closed  | closed
POST /api/meetings/photo/delete                     | closed  | closed
POST /api/meetings/answer                           | guard  | guard
POST /api/meetings/questions/dismiss                | guard  | guard
POST /api/meetings/revise                           | guard  | guard
POST /api/meetings/wiki/request                     | guard  | guard
POST /api/meetings/wiki/approve                     | guard  | guard
POST /api/meetings/wiki/resume                      | guard  | guard
POST /api/meetings/review/resume                    | guard  | guard
POST /api/meetings/minutes/restore-shared           | guard   | guard
POST /api/meetings/info/undo                        | guard   | guard
POST /api/meetings/minutes/confirm                  | guard  | guard
POST /api/meetings/access                           | closed  | closed
POST /api/meetings/approval                         | closed  | closed
POST /api/onboarding                                | csrf    | closed
POST /api/authoring                                 | csrf    | closed
POST /api/ai-keys                                   | csrf    | closed
POST /api/database                                  | csrf    | closed
POST /api/database/test                             | csrf    | closed
POST /api/ai-tools                                  | 405     | closed
POST /api/personal-devices                          | 403     | closed
POST /login                                         | relogin | relogin
POST /logout                                        | relogin | relogin
POST /auth/login                                    | closed  | closed
POST /auth/signup                                   | closed  | closed
POST /auth/reset                                    | closed  | closed
POST /auth/forgot                                   | closed  | closed
POST /auth/promote                                  | closed  | closed
POST /auth/setup                                    | closed  | closed
POST /auth/password                                 | closed  | closed
POST /auth/logout-all                               | closed  | closed
POST /auth/invites                                  | closed  | closed
POST /auth/users/demo                               | closed  | closed

DELETE /api/meetings/attachment                     | guard   | guard
DELETE /api/meetings/session                        | missing | missing
DELETE /api/meetings/delete                         | missing | missing
DELETE /api/onboarding                              | 405     | missing
DELETE /api/authoring                               | 405     | missing
DELETE /api/ai-keys                                 | csrf    | missing
DELETE /api/database                                | csrf    | missing
DELETE /api/personal-devices                        | 403     | missing
DELETE /auth/invites/demo                           | missing | missing

PATCH /api/authoring                                | csrf    | missing
PATCH /api/onboarding                               | 405     | missing
PATCH /api/meetings/memo                            | missing | missing

PUT /api/meetings/memo                              | 501     | 501
OPTIONS /api/meetings/memo                          | 501     | 501
HEAD /                                              | 501     | 501
""")


@pytest.mark.parametrize("desktop", [True, False], ids=["installed app", "password run"])
def test_every_method_and_path_is_served_refused_or_unknown_as_before(tmp_path, desktop):
    with signed_in(tmp_path, desktop) as server:
        seen = {request: outcome_without_write_credentials(server, *request) for request in ROUTES}
    assert seen == {request: cells[0 if desktop else 1] for request, cells in ROUTES.items()}



def test_the_one_person_install_undoes_info_changes_and_restores_the_saved_minutes(tmp_path):
    install = Install(tmp_path)
    session = SessionManager(base_dir=install.data / "recordings").create_session(
        title="합성 회의", owner="owner", status="completed", meeting_date="2026-12-25")
    session.status = session.transcribe_status = "completed"
    saved = save_minutes_version(session.session_dir, VALID_MINUTES_A, {}, None, [], "review_pending")["version"]
    session.minutes_current_version, session.venue = saved, "본사"
    (change,) = meeting_info.record_changes(session, [("venue", "화상회의", "본사")], by="ai", version=saved)
    session._save_metadata()
    sid = session.session_id

    with running(install, desktop=True) as server:
        server.sign_in()

        def post(route, body):
            status, _, reply = server.raw("POST", f"/api/meetings/{route}", json.dumps(body).encode(),
                                          [XHR, ("Origin", server.origin), ("Content-Type", "application/json")])
            return status, json.loads(reply)

        sock = server.websocket()
        reader = sock.makefile("rb")
        while reader.readline().strip():
            pass

        def receive(kind):
            while True:
                op, data = read_server_frame(reader)
                if op == 1 and json.loads(data).get("t") == kind:
                    return json.loads(data)

        screen = receive("hello")["me"]["screen"]
        sock.sendall(client_frame(1, json.dumps({"t": "edit.join", "sid": sid, "join": "join-1"}).encode()))
        admission = {"room": receive("edit.state")["room"], "join": "join-1", "screen": screen}
        status, reviewed = post("minutes/restore-shared",
                                {"session_id": sid, "admission": admission, "review": True, "next_seq": 0})
        assert status == 200, reviewed
        status, restored = post("minutes/restore-shared",
                                {"session_id": sid, "admission": admission, "expected": reviewed["expected"]})
        sock.close()
        assert (status, restored.get("version")) == (200, saved), restored

        status, undone = post("info/undo", {"session_id": sid, "change_id": change["id"], "direction": "undo"})
        assert (status, undone.get("change", {}).get("state")) == (200, "undone"), undone


def principal(user):
    return hashlib.sha256(user.encode()).hexdigest()


@pytest.mark.parametrize("desktop, user", [(True, "owner"), (False, USER)], ids=["installed app", "password run"])
def test_the_identity_that_waiting_recordings_are_sent_under_stays(tmp_path, desktop, user):
    with signed_in(tmp_path, desktop) as server:
        assert server.get_json("/api/meetings/device-profile") == {"principal": principal(user)}
        expected = {
            "data-user-email": user, "data-logout-csrf": server.csrf,
            "data-features": "review materials wiki app-header accounts upload-90mb backup hwpx", "data-product": "RealMinute · AI 작성 꺼짐",
        }
        if desktop:
            expected.update({"data-phone-link": "1", "data-onboarding": "1"})
        assert server.page() == expected
        status, _, body = server.raw(
            "POST", "/api/meetings/upload?" + urlencode({"title": "합성 회의", "mime_type": "audio/webm"}),
            b"synthetic", [XHR, ("Origin", server.origin), ("Content-Type", "audio/webm")])
        assert status == 200, body
        sid = json.loads(body)["session_id"]
        saved = json.loads(next((tmp_path / "data/recordings").glob("*/metadata.json")).read_text("utf-8"))
        assert (saved["session_id"], saved["owner"]) == (sid, user)

        status, headers, _ = server.raw("GET", "/")
        assert headers["Cache-Control"] == "no-store" and headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Content-Security-Policy"] == (
            "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; object-src 'none'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; "
            "media-src 'self' blob:; worker-src 'self' blob:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        assert server.set_cookie == f"{server.cookie}; Path=/; HttpOnly; SameSite=Strict"
        assert server.cookie.startswith(f"rm_{server.port}=")


class ReadsInput(Install):
    LAUNCH = """
import sys
sys.path[:0] = [{root!r}, {root!r} + "/server/src"]
from scripts import local_server
from realminute.solo_server import SoloServer
SoloServer.transcribe_command = lambda self: [sys.executable, "-c", {child!r}]
local_server.main()
"""

    def command(self, *extra, port=0):
        command = super().command(*extra, port=port)
        script = command.index(str(ROOT / "scripts/local_server.py"))
        child = f"import pathlib, sys; pathlib.Path({str(self.root / 'read')!r}).write_text(repr(sys.stdin.read()))"
        return [*command[:script], "-c", self.LAUNCH.format(root=str(ROOT), child=child), *command[script + 1:]]


def test_a_transcription_does_not_wait_on_the_pipe_that_keeps_the_app_open(tmp_path):
    with running(ReadsInput(tmp_path), desktop=True) as server:
        server.sign_in()
        sent = [XHR, ("Origin", server.origin)]
        status, _, body = server.raw(
            "POST", "/api/meetings/upload?" + urlencode({"title": "합성 회의", "mime_type": "audio/webm"}),
            b"synthetic", [*sent, ("Content-Type", "audio/webm")])
        assert status == 200, body
        status, _, body = server.raw(
            "POST", "/api/meetings/transcribe",
            json.dumps({"session_id": json.loads(body)["session_id"], "force_short": True}).encode(),
            [*sent, ("Content-Type", "application/json")])
        assert status in (200, 202), body
        deadline = time.monotonic() + 15
        while not (tmp_path / "read").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (tmp_path / "read").exists(), "the transcription is still waiting for input"
        assert (tmp_path / "read").read_text() == "''"
        assert server.process.poll() is None


@pytest.mark.parametrize("desktop", [True, False], ids=["installed app", "password run"])
def test_launch_without_the_app_secret_gives_no_session(tmp_path, desktop):
    with signed_in(tmp_path, desktop) as server:
        status, headers, _ = server.raw("GET", "/launch", cookie="")
        assert status == 401 and "Set-Cookie" not in headers


def test_a_shared_pc_start_withdraws_what_the_last_user_turned_on(tmp_path):
    install = Install(tmp_path)
    onboarding.set_authoring_consent(install.data, "claude")
    onboarding.update_onboarding(install.data, {"ai": {"transcription": {
        "mode": "api", "provider": "gemini", "model": "gemini-2.5-flash"}}})
    with running(install, desktop=True, extra=("--shared-pc",)) as server:
        state = server.sign_in().get_json("/api/onboarding")["onboarding"]
    assert state["authoring_consent"] is None
    assert state["ai"]["transcription"]["mode"] == "local"


def test_developer_mode_shows_on_the_page_only_when_asked_for(tmp_path):
    with signed_in(tmp_path, True, env={"REALMINUTE_DEVELOPER": "1"}) as server:
        assert server.page()["data-developer"] == "1"



@pytest.mark.parametrize("desktop", [True, False], ids=["installed app", "password run"])
def test_other_hosts_origins_proxies_and_strangers_are_refused(tmp_path, desktop):
    with signed_in(tmp_path, desktop) as server:
        port = server.port
        foreign = {
            "localhost": {"host": f"localhost:{port}"},
            "other port": {"host": "127.0.0.1:1"},
            "no port": {"host": "127.0.0.1"},
            "two hosts": {"host": [server.host, server.host]},
            "no host": {"host": []},
            "other origin": {"headers": [("Origin", "http://attacker.example")]},
            "null origin": {"headers": [("Origin", "null")]},
            "proxy": {"headers": [("X-Forwarded-Proto", "https")]},
            "cross-site": {"headers": [("Sec-Fetch-Site", "cross-site")]},
            "same-site": {"headers": [("Sec-Fetch-Site", "same-site")]},
        }
        requests = [("GET", "/"), ("GET", "/meetings-app.js"), ("GET", "/api/meetings/sessions"),
                    ("GET", "/launch"), ("POST", "/login"), ("POST", "/api/meetings/memo"),
                    ("DELETE", "/api/meetings/attachment")]
        for name, change in foreign.items():
            for method, path in requests:
                status = server.raw(method, path, **change)[0]
                assert status == 403, (name, method, path, status)
        for site in ("same-origin", "none"):
            assert server.raw("GET", "/", headers=[("Sec-Fetch-Site", site)])[0] == 200

        for cookie in ("", f"rm_{port}=forged", server.cookie.replace(f"rm_{port}=", "rm_1=")):
            for method, path in (("GET", "/api/meetings/sessions"), ("GET", "/meetings-app.js"),
                                 ("GET", "/api/meetings/ws"), ("GET", "/api/onboarding"), ("GET", "/healthz"),
                                 ("POST", "/api/meetings/memo"), ("DELETE", "/api/meetings/attachment")):
                status = server.raw(method, path, headers=[XHR], cookie=cookie)[0]
                assert status == 401, (cookie, method, path, status)
            status, _, body = server.raw("GET", "/", cookie=cookie)
            assert status == 200 and b"data-logout-csrf" not in body
            assert (b'action="/login"' in body) is not desktop

        assert server.raw("GET", "/launch", cookie="", headers=[("X-App-Start", "0" * 64)])[0] == (
            403 if desktop else 401)
        if not desktop:
            server.cookie = ""
            for user, password in ((USER, "wrong-password-1"), ("owner", PASSWORD)):
                status, headers, _ = server.form("/login", {"user": user, "password": password})
                assert status == 401 and "Set-Cookie" not in headers



def test_the_listener_the_app_opens_serves_no_pc_api(monkeypatch):
    pytest.importorskip("cryptography")
    monkeypatch.setattr(phone_tls, "interfaces", lambda: [])
    monkeypatch.setattr(phone_tls, "select", lambda rows: ipaddress.IPv4Interface("127.0.0.1/8"))
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    real = local_server.serve

    def serve(args, *rest, **kwargs):
        args.no_phone_qr = False
        devices = PersonalDevices(args.data, None)
        devices.set_listener_enabled(True)
        devices.close()
        return real(args, *rest, **kwargs)

    def check(data, origin, port, secret):
        from realminute import vault
        phone = json.loads((vault.vault_dir(vault.read_id(data)) / vault.STATE).read_text())["listener_port"]
        conn = http.client.HTTPSConnection("127.0.0.1", phone, context=context, timeout=10)
        try:
            conn.request("GET", "/api/meetings/sessions", headers=dict([XHR]))
            assert conn.getresponse().status == 404
        finally:
            conn.close()

    monkeypatch.setattr(test_onboarding, "serve", serve)
    test_onboarding.TestLocalServerOnboardingAPI()._run_with_server(check)


def test_the_phone_listener_serves_no_pc_api(tmp_path):
    pytest.importorskip("cryptography")
    if not shutil.which("openssl"):
        pytest.skip("openssl is required")
    cert, key, port = tmp_path / "cert.pem", tmp_path / "key.pem", free_port()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                    "/CN=localhost", "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    extra = ("--device-listener", "127.0.0.1", str(port), "127.0.0.1", str(cert), str(key))
    host = f"127.0.0.1:{port}"
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE

    with signed_in(tmp_path, True, extra=extra) as server:
        def phone(method, path, cookie=""):
            conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=10)
            try:
                headers = [XHR, ("Origin", f"https://{host}"), ("Content-Type", "application/json")]
                return send(conn, method, path, None if method in ("GET", "HEAD", "OPTIONS") else b"{}",
                            headers, host, cookie)[0]
            finally:
                conn.close()

        assert phone("GET", "/meetings-app.js") == 200
        paths = sorted({path for method, path in ROUTES
                        if path.startswith(("/api/", "/auth/")) or path in ("/", "/meetings", "/login", "/logout",
                                                                             "/launch", "/healthz")})
        for cookie in ("", server.cookie):
            seen = {(method, path): phone(method, path, cookie)
                    for method in ("GET", "POST", "DELETE", "PATCH") for path in paths}
            assert seen == {(method, path): 405 if method == "PATCH" else 404 for method, path in seen}
        for method in ("HEAD", "PUT", "OPTIONS", "TRACE"):
            for path in ("/api/onboarding", "/api/meetings/sessions", "/mobile/route"):
                assert phone(method, path, server.cookie) == 501, (method, path)
        assert not 200 <= phone("GET", "/mobile/route") < 300
        for path in ("/mobile", "/mobile/pair"):
            assert server.raw("GET", path)[0] == 404



def run_to_exit(install, *flags, port=0):
    return subprocess.run(install.command(*flags, port=port), input=secrets.token_hex(32) + "\n", text=True,
                          env=install.env, capture_output=True, timeout=30)


def test_a_second_start_on_the_same_data_folder_fails(tmp_path):
    install = Install(tmp_path)
    with running(install, desktop=True) as server:
        second = run_to_exit(install, "--desktop")
        assert second.returncode != 0 and "http://" not in second.stdout
        assert "BlockingIOError" in second.stderr
        assert server.sign_in().get_json("/api/meetings/sessions")["ok"]
    with running(install, desktop=True):
        pass


@pytest.mark.parametrize("desktop", [True, False], ids=["installed app", "password run"])
def test_a_taken_port_is_reported_and_no_other_port_is_used(tmp_path, desktop):
    install = Install(tmp_path)
    if not desktop:
        install.init_account()
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        done = run_to_exit(install, *(("--desktop",) if desktop else ()), port=other.getsockname()[1])
    assert done.returncode != 0 and "http://" not in done.stdout
    assert done.stdout == ("port-unavailable\n" if desktop else "")



@pytest.mark.parametrize("desktop", [True, False], ids=["installed app", "password run"])
def test_logout_ends_the_session_and_its_live_connection(tmp_path, desktop):
    with signed_in(tmp_path, desktop) as server:
        other = Server(server.port, desktop, server.secret).sign_in()
        with server.websocket() as mine, other.websocket() as theirs:
            assert not closed(mine, 0.5)
            status, headers, _ = server.form("/logout", {"csrf": server.csrf})
            assert status == 303 and "Max-Age=0" in headers["Set-Cookie"]
            assert closed(mine, 10)
            assert not closed(theirs, 0.5)
        assert server.raw("GET", "/api/meetings/sessions", headers=[XHR])[0] == 401


def test_a_session_and_its_live_connection_end_after_twelve_hours(monkeypatch):
    real_timer, real_monotonic = threading.Timer, time.monotonic
    later, expiries = [0.0], []

    def timer(interval, function, args=None, kwargs=None):
        if interval != 43200:
            return real_timer(interval, function, args, kwargs)
        held = real_timer(10 ** 6, function, args, kwargs)
        expiries.append(lambda: function(*(args or ()), **(kwargs or {})))
        return held

    monkeypatch.setattr(threading, "Timer", timer)
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + later[0])

    def check(data, origin, port, secret):
        server = Server(port, True, secret).sign_in()
        assert len(expiries) == 1
        with server.websocket() as sock:
            later[0] = 43100
            assert server.raw("GET", "/api/meetings/sessions", headers=[XHR])[0] == 200
            assert not closed(sock, 0.5)
            later[0] = 43201
            assert server.raw("GET", "/api/meetings/sessions", headers=[XHR])[0] == 401
            expiries[0]()
            assert closed(sock, 10)
        assert server.raw("GET", "/api/meetings/sessions", headers=[XHR])[0] == 401

    test_onboarding.TestLocalServerOnboardingAPI()._run_with_server(check)



def old_meeting(folder, sid, title, **extra):
    folder.mkdir(parents=True)
    (folder / "audio.webm").write_bytes(b"old audio of " + sid.encode())
    (folder / "metadata.json").write_text(json.dumps({
        "session_id": sid, "title": title, "status": "completed", "mime_type": "audio/webm",
        "created_at": "2026-01-05T10:00:00", "owner": "owner", "owner_name": "owner", **extra,
    }, ensure_ascii=False), encoding="utf-8")


def snapshot(folder):
    return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


OLD_CONSENT = {"provider": "claude", "at": "2026-01-05T10:00:00+00:00", "auto": False}


def test_an_old_data_folder_opens_with_the_same_list_and_trash(tmp_path):
    install = Install(tmp_path)
    recordings = install.data / "recordings"
    old_meeting(recordings / "20260105_100000_demo", "20260105_100000_demo", "합성 회의")
    old_meeting(recordings / "_trash/20260105_110000_gone__20260106T090000", "20260105_110000_gone", "지운 회의",
                deleted_at="2026-01-06T09:00:00", purge_after="2126-01-01T00:00:00")
    onboarding.onboarding_path(install.data).write_text(json.dumps({
        "onboarding_version": onboarding.ONBOARDING_VERSION, "org_name": "한빛솔루션",
        "authoring_consent": OLD_CONSENT,
    }, ensure_ascii=False), encoding="utf-8")
    before = snapshot(install.data)

    server_settings = {"MINUTES_INTAKE_URL": "http://127.0.0.1:1", "MINUTES_INTAKE_KEY_SECRET": "synthetic-secret",
               "MINUTES_RECORDINGS_DIR": str(tmp_path / "elsewhere")}
    with running(install, desktop=True, env=server_settings) as server:
        server.sign_in()
        assert server.get_json("/api/meetings/intake-key") == {"ok": True, "enabled": False}
        rows = server.get_json("/api/meetings/sessions")["sessions"]
        assert [(row["session_id"], row["title"], row["status"], row["owner"]) for row in rows] == [
            ("20260105_100000_demo", "합성 회의", "completed", "owner")]
        trash = server.get_json("/api/meetings/sessions?status=deleted")["sessions"]
        assert [(row["session_id"], row["title"]) for row in trash] == [("20260105_110000_gone", "지운 회의")]
        status, _, audio = server.raw("GET", "/api/meetings/audio?session_id=20260105_100000_demo", headers=[XHR])
        assert (status, audio) == (200, b"old audio of 20260105_100000_demo")
        first_run = server.get_json("/api/onboarding")
        assert first_run["has_meetings"] and first_run["user_id"] == "owner"
        assert first_run["onboarding"]["org_name"] == "한빛솔루션"
        assert first_run["onboarding"]["authoring_consent"] == OLD_CONSENT

    after = snapshot(install.data)
    assert {name: after.get(name) for name in before} == before


def test_the_saved_consent_keeps_exactly_the_keys_an_earlier_version_accepts(tmp_path):
    onboarding.set_authoring_consent(tmp_path, "claude")
    saved = json.loads(onboarding.onboarding_path(tmp_path).read_text("utf-8"))
    assert set(saved["authoring_consent"]) == {"provider", "at", "auto"}
