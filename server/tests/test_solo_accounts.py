from __future__ import annotations

import base64
from contextlib import contextmanager
import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

import pytest

from realminute import access, solo_accounts, web
from realminute.accounts import AccountStore
from realminute.job import save_minutes_version
from realminute.recording.manager import SessionManager
from test_live import client_frame, read_server_frame
from test_recording import VALID_MINUTES_A
from test_solo_contract import XHR, Install, Server, closed


pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses shell stubs and POSIX file locks")

ADDRESS = "pc.tailnet.example"
PASSWORD = "synthetic-password-9"
ADMIN = {"email": "admin@example.com", "name": "관리자", "password": PASSWORD}
JSON = ("Content-Type", "application/json")
HTTPS = [("X-Forwarded-Proto", "https"), ("X-Forwarded-For", "100.64.0.2")]
DOORS = {
    "this_pc": (None, []),
    "https": (ADDRESS, HTTPS),
    "http": (ADDRESS, [("X-Forwarded-Proto", "http")]),
    "no_proto": (ADDRESS, []),
    "two_protos": (ADDRESS, [("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "https")]),
    "other_name": ("evil.example", HTTPS),
    "funnel": (ADDRESS, [*HTTPS, ("Tailscale-Funnel-Request", "?1")]),
    "spoofed_this_pc": (None, HTTPS),
}
REFUSED = tuple(name for name in DOORS if name not in ("this_pc", "https"))


@contextmanager
def running(install, *, desktop=True):
    secret = secrets.token_hex(32)
    errors = (install.root / "stderr.txt").open("a+")
    process = subprocess.Popen(install.command("--desktop"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=errors, text=True, env=install.env)
    try:
        process.stdin.write(secret + "\n")
        process.stdin.flush()
        line = process.stdout.readline().strip()
        server = Server(int(line.split()[0].rsplit(":", 1)[1]) if line.startswith("http") else 0,
                        True, secret, process)
        server.line = line
        yield server
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=20)
        finally:
            process.kill()
            process.wait()
            process.stdout.close()
            errors.close()


def call(server, method, path, body=None, *, door="this_pc", cookie="", csrf="", extra=()):
    host, headers = DOORS[door]
    origin = f"https://{host}" if host else server.origin
    sent = [*headers, ("Origin", origin), XHR, *extra]
    if csrf:
        sent.append(("X-CSRF-Token", csrf))
    if body is not None:
        sent.append(JSON)
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in [("Host", host or server.host), *sent, *([("Cookie", cookie)] if cookie else [])]:
            conn.putheader(name, value)
        content = None if body is None else json.dumps(body).encode()
        if method != "GET":
            conn.putheader("Content-Length", str(len(content or b"")))
        conn.endheaders(content)
        response = conn.getresponse()
        status, data = response.status, response.read()
        reply = dict(response.getheaders())
        reply["cookies"] = response.headers.get_all("Set-Cookie") or []
    finally:
        conn.close()
    try:
        payload = json.loads(data)
    except ValueError:
        payload = {}
    return status, reply, payload


class Person:
    def __init__(self, server, email, door="this_pc", cookies=""):
        status, reply, payload = call(server, "POST", "/auth/login", {"email": email, "password": PASSWORD},
                                      door=door, cookie=cookies)
        assert status == 200, (status, payload)
        self.server, self.door, self.csrf, self.id = server, door, payload["csrf"], payload["user"]["id"]
        self.set_cookie = next(value for value in reply["cookies"] if "rm_session=" in value)
        self.cookie = self.set_cookie.split(";", 1)[0]

    def get(self, path, **extra):
        return call(self.server, "GET", path, door=self.door, cookie=self.cookie, **extra)

    def post(self, path, body, **extra):
        return call(self.server, "POST", path, body, door=self.door, cookie=self.cookie, csrf=self.csrf, **extra)

    def meetings(self, *, trash=False):
        status, _, payload = self.get("/api/meetings/sessions" + ("?status=deleted" if trash else ""))
        assert status == 200, (status, payload)
        return sorted(row["session_id"] for row in payload["sessions"])


def seed(install: Install) -> dict:
    recordings = install.data / "recordings"
    manager = SessionManager(base_dir=recordings)
    made = {}
    for name, owner in (("desktop", "owner"), ("unnamed", None), ("legacy", "익명"), ("project", "owner"),
                        ("prepared", "owner"), ("deleted", "owner")):
        session = manager.create_session(title=f"{name} meeting", owner=owner, status="completed",
                                         **({"project_source": "fixed", "project_id": "p1"} if name == "project" else {}))
        if name == "prepared":
            session.prepared_by = {"id": "owner", "name": "owner"}
            session._save_metadata()
        session.status = "completed"
        session._save_metadata()
        made[name] = session.session_id
    assert manager.delete_session(made["deleted"])
    access.change_projects(recordings, lambda data: data.update(
        projects={"p1": {"name": "Demo project", "members": [], "removed": {}}}))
    return made


def turn_sign_in_on(install: Install) -> str:
    with running(install, desktop=True) as server:
        server.sign_in()
        status, _, payload = call(server, "POST", "/api/access", {"action": "admin", **ADMIN},
                                  cookie=server.cookie, csrf=server.csrf)
        assert status == 200, payload
    return payload["recovery_code"]


def set_address(admin: Person, url=f"https://{ADDRESS}"):
    status, _, payload = admin.post("/api/access", {"action": "address" if url else "off", "url": url})
    assert status == 200, payload
    return payload


def invite(admin: Person, server, email: str, groups):
    status, _, payload = admin.post("/auth/invites", {"groups": groups, "ttl_sec": 3600})
    assert status == 201, payload
    token = payload["link"].split("token=")[1]
    status, _, payload = call(server, "POST", "/auth/signup",
                              {"token": token, "email": email, "name": email.split("@")[0], "password": PASSWORD})
    assert status == 201, payload


def test_turning_sign_in_on_keeps_the_administrators_meetings_and_trash(tmp_path):
    install = Install(tmp_path)
    made = seed(install)
    with running(install, desktop=True) as server:
        server.sign_in()
        before = [sorted(row["session_id"] for row in server.get_json("/api/meetings/sessions" + query)["sessions"])
                  for query in ("", "?status=deleted")]
    assert before == [sorted(sid for name, sid in made.items() if name != "deleted"), [made["deleted"]]]
    turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        assert [admin.meetings(), admin.meetings(trash=True)] == before
        invite(admin, server, "new@example.com", ["user"])
        new = Person(server, "new@example.com")
        assert new.meetings() == [] and new.meetings(trash=True) == []
        status, _, payload = admin.post("/api/meetings/access",
                                        {"session_id": made["desktop"], "user": new.id, "role": "viewer"})
        assert status == 403, payload
        assert new.meetings() == []
        access.change_projects(install.data / "recordings",
                               lambda data: data["projects"]["p1"].update(members=[new.id]))
        assert new.meetings() == [made["project"]]


def test_the_server_stops_serving_without_sign_in_as_soon_as_the_account_exists(tmp_path):
    install = Install(tmp_path)
    with running(install, desktop=True) as server:
        server.sign_in()
        status, _, payload = call(server, "POST", "/api/access", {"action": "admin", **ADMIN},
                                  cookie=server.cookie, csrf=server.csrf)
        assert status == 200 and payload["recovery_code"], payload
        assert server.raw("GET", "/api/meetings/sessions", headers=[XHR])[0] == 503
    with running(install, desktop=True) as server:
        status, reply, _ = server.raw("GET", "/launch", headers=[("X-App-Start", server.secret)], cookie="")
        assert status == 303 and "rm_session" not in reply["Set-Cookie"]
        assert server.raw("GET", "/api/meetings/sessions", headers=[XHR], cookie="")[0] == 401
        status, reply, _ = server.raw("GET", "/", headers=[("Accept", "text/html")], cookie="")
        assert status == 303 and reply["Location"].startswith("/login")


def test_access_table(tmp_path):
    install = Install(tmp_path)
    seed(install)
    data_path, setup_path = "/api/meetings/sessions", "/api/ai-keys"
    got, expected = {}, {}

    with running(install, desktop=True) as server:
        server.sign_in()
        for door in DOORS:
            for role, cookie in (("nobody", ""), ("app", server.cookie)):
                for path in (data_path, setup_path):
                    got["no account", door, role, path] = call(server, "GET", path, door=door, cookie=cookie)[0]
                    expected["no account", door, role, path] = (
                        403 if door != "this_pc" else 401 if role == "nobody" else 200)
        status = call(server, "POST", "/api/access", {"action": "address", "url": f"https://{ADDRESS}"},
                      cookie=server.cookie, csrf=server.csrf)[0]
        assert status == 409, "access can't be turned on without an account"

    turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        invite(admin, server, "guest@example.com", ["guest"])
        invite(admin, server, "user@example.com", ["user"])
        emails = {"guest": "guest@example.com", "user": "user@example.com", "admin": ADMIN["email"]}
        for switch in ("off", "on"):
            set_address(admin, f"https://{ADDRESS}" if switch == "on" else "")
            here = {role: Person(server, email).cookie for role, email in emails.items()}
            there = ({role: Person(server, email, "https").cookie for role, email in emails.items()}
                     if switch == "on" else {})
            for door in DOORS:
                for role in ("nobody", *emails):
                    if door == "https" and there:
                        cookie = there.get(role, "")
                    else:
                        value = here.get(role, "").partition("=")[2]
                        name = "__Host-rm_session" if door != "this_pc" else "rm_session"
                        cookie = f"{name}={value}" if value else ""
                    allowed = door == "this_pc" or (door == "https" and switch == "on")
                    for path in (data_path, setup_path):
                        key = (f"account, access {switch}", door, role, path)
                        got[key] = call(server, "GET", path, door=door, cookie=cookie)[0]
                        if not allowed:
                            expected[key] = 403
                        elif role == "nobody":
                            expected[key] = 401
                        elif path == setup_path:
                            expected[key] = 200 if door == "this_pc" and role == "admin" else 403
                        else:
                            expected[key] = 200
    assert got == expected


def test_turning_access_off_ends_what_is_open_from_other_devices(tmp_path):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        set_address(admin)
        remote = Person(server, ADMIN["email"], "https")
        assert remote.cookie.startswith("__Host-rm_session=") and "Secure" in remote.set_cookie
        page = remote.get("/")[0]
        live = Server(server.port, True, "")
        live.host, live.origin, live.cookie = ADDRESS, f"https://{ADDRESS}", remote.cookie
        sock = _websocket(live)
        assert page == 200
        set_address(admin, "")
        assert closed(sock, 5)
        sock.close()
        assert remote.get("/api/meetings/sessions")[0] == 403


def _websocket(server):
    sock = socket.create_connection(("127.0.0.1", server.port), timeout=10)
    key = base64.b64encode(secrets.token_bytes(16)).decode()
    sock.sendall((f"GET /api/meetings/ws HTTP/1.1\r\nHost: {server.host}\r\nOrigin: {server.origin}\r\n"
                  f"X-Forwarded-Proto: https\r\nCookie: {server.cookie}\r\nUpgrade: websocket\r\n"
                  "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                  f"Sec-WebSocket-Key: {key}\r\n\r\n").encode())
    assert sock.recv(12) == b"HTTP/1.1 101"
    return sock


def test_the_address_is_announced_to_the_desktop_app_and_links_use_it(tmp_path):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        for bad in ("http://pc.tailnet.example", "https://127.0.0.1", "https://localhost", "https://a.example/x", ""):
            assert admin.post("/api/access", {"action": "address", "url": bad})[0] == 400, bad
        assert set_address(admin, "HTTPS://PC.tailnet.example:443/")["public_url"] == f"https://{ADDRESS}"
        status, _, body = server.raw("GET", "/", cookie=admin.cookie)
        assert f'data-public-origin="https://{ADDRESS}"'.encode() in body and b'data-onboarding="1"' in body
    with running(install) as server:
        assert server.line.endswith(" remote-access=on")


def test_the_app_window_stays_signed_in_and_other_browsers_keep_the_usual_length(tmp_path):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        _, reply, _ = server.raw("GET", "/launch", headers=[("X-App-Start", server.secret)], cookie="")
        mark = reply["Set-Cookie"].split(";", 1)[0]
        window = Person(server, ADMIN["email"], cookies=mark)
        assert "Max-Age=34560000" in window.set_cookie
        assert "Max-Age=1209600" in Person(server, ADMIN["email"]).set_cookie
    with running(install, desktop=True) as server:
        status, reply, _ = server.raw("GET", "/launch", headers=[("X-App-Start", server.secret)], cookie=window.cookie)
        assert status == 303
        assert server.raw("GET", "/api/meetings/sessions", headers=[XHR], cookie=window.cookie)[0] == 200


def test_the_recovery_code_sets_a_password_once_at_this_computer_only(tmp_path):
    install = Install(tmp_path)
    code = turn_sign_in_on(install)
    changed = "synthetic-password-new"
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        set_address(admin)
        body = {"token": code, "password": changed}
        assert call(server, "POST", "/auth/reset", body, door="https")[0] == 400
        status, reply, _ = call(server, "POST", "/auth/reset", body)
        assert status == 200 and any("rm_session=;" in value for value in reply["cookies"])
        assert admin.get("/api/meetings/sessions")[0] == 401
        assert call(server, "POST", "/auth/reset", body)[0] == 400
        assert call(server, "POST", "/auth/login", {"email": ADMIN["email"], "password": changed})[0] == 200


def test_with_more_accounts_the_recovery_code_only_makes_another_administrator(tmp_path):
    install = Install(tmp_path)
    code = turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        set_address(admin)

        def page(path, door="this_pc"):
            host, headers = DOORS[door]
            return server.raw("GET", path, headers=headers, host=host, cookie="")

        assert b'data-reset="code"' in page("/login")[2] and b"--reset-password" in page("/login")[2]
        invite(admin, server, "user@example.com", ["user"])
        invite(admin, server, "guest@example.com", ["guest"])
        assert b'data-reset="promote"' in page("/login")[2] and page("/promote")[0] == 200
        outside = page("/login", "https")[2]
        assert b'data-reset=""' in outside and b"--reset-password" not in outside
        assert page("/promote", "https")[0] == 403

        status, _, payload = call(server, "POST", "/auth/reset", {"token": code, "password": "synthetic-password-new"})
        assert status == 400 and "관리자로 올리거나" in payload["error"], payload
        private = admin.post("/api/meetings/start", {
            "title": "합성 비공개 회의", "prepare": True, "time_zone": "Asia/Seoul"})[2]["session_id"]
        user = Person(server, "user@example.com")
        body = {"token": code, "email": "user@example.com"}
        assert call(server, "POST", "/auth/promote", body, door="https")[0] == 403
        for refused in ({**body, "email": "guest@example.com"}, {**body, "token": "wrong"}):
            assert call(server, "POST", "/auth/promote", refused)[0] == 400
        assert call(server, "POST", "/auth/promote", body)[0] == 200
        assert call(server, "POST", "/auth/promote", body)[0] == 400

        assert admin.get("/auth/users")[0] == user.get("/auth/users")[0] == 200
        opened = f"/api/meetings/session?id={private}"
        assert user.get(opened)[0] == 404
        grant = {"session_id": private, "user": user.id, "role": "viewer"}
        assert user.post("/api/meetings/access", grant)[0] == 200
        assert user.get(opened)[0] == 200
    log = "".join(path.read_text("utf-8") for path in (install.data / "recordings/_audit").iterdir())
    events = [json.loads(line) for line in log.splitlines()]
    promoted, = (event for event in events if event["action"] == "auth/recovery/promote")
    assert (promoted["actor"], promoted["session_id"], promoted["issuer"]) == ("recovery-code", user.id, admin.id)
    assert any(event["actor"] == user.id and event["session_id"] == private and event["result"] == "allowed"
               for event in events)


def test_recovery_guesses_share_one_limit(tmp_path):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        bad = {"token": "wrong", "password": "synthetic-password-new", "email": "user@example.com"}
        paths = ["/auth/reset", "/auth/promote"] * 3
        assert [call(server, "POST", path, bad)[0] for path in paths] == [400] * 5 + [429]


def reset_at_this_computer(install, *args, email=ADMIN["email"], passwords=("synthetic-password-new",) * 2, env=()):
    command = [install.command()[0], "-I", "-B", "-X", "utf8", install.command()[4], "--reset-password", email, *args]
    return subprocess.run(command, input="".join(f"{text}\n" for text in passwords), text=True, capture_output=True,
                          env={**install.env, **dict(env)}, timeout=60, start_new_session=True)


def test_the_command_resets_a_password_only_while_the_app_is_closed(tmp_path):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    data = ("--data", str(install.data))
    with running(install, desktop=True) as server:
        kept = Person(server, ADMIN["email"])
        done = reset_at_this_computer(install, *data)
        assert done.returncode == 1 and "완전히 끈 뒤" in done.stderr
    assert reset_at_this_computer(install, *data, email="nobody@example.com").returncode == 1
    assert reset_at_this_computer(install, *data, passwords=("synthetic-password-new", "another-password")).returncode == 1
    empty = tmp_path / "empty"
    assert reset_at_this_computer(install, "--data", str(empty)).returncode == 1
    assert not empty.exists()
    done = reset_at_this_computer(install, *data)
    assert done.returncode == 0, done.stderr
    with running(install, desktop=True) as server:
        assert call(server, "GET", "/api/meetings/sessions", cookie=kept.cookie)[0] == 401
        changed = {"email": ADMIN["email"], "password": "synthetic-password-new"}
        assert call(server, "POST", "/auth/login", changed)[0] == 200


@pytest.mark.parametrize("saved, works", [
    (None, True), ({"schema": 1, "data_dir": None}, True), ({"schema": 1, "data_dir": "moved"}, True),
    ({"schema": 2, "data_dir": None}, False), ({"schema": 1, "data_dir": "relative"}, False), ("{", False)])
def test_the_command_finds_the_folder_the_app_opens_or_stops(tmp_path, saved, works):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    profile = tmp_path / "local app data" / "RealMinute" / "Desktop"
    (profile / "config").mkdir(parents=True)
    moved = isinstance(saved, dict) and saved["data_dir"] == "moved"
    folder = tmp_path / "옮긴 회의" if moved else profile / "meetings"
    install.data.rename(folder)
    if moved:
        saved = {**saved, "data_dir": str(folder)}
    if saved is not None:
        text = saved if isinstance(saved, str) else json.dumps(saved)
        (profile / "config" / "install-mode.json").write_text(text, "utf-8")
    done = reset_at_this_computer(install, env={"LOCALAPPDATA": str(tmp_path / "local app data")})
    assert (done.returncode == 0) is works, done.stderr


def test_the_shown_command_hides_the_windows_account_name(monkeypatch):
    home = "C:\\Users\\demo\\AppData\\Local"
    root = home + "\\Programs\\RealMinutePreview\\resources\\app"
    monkeypatch.setenv("LOCALAPPDATA", home)
    monkeypatch.setattr(solo_accounts.sys, "executable", root + "\\python\\python.exe")
    shown = solo_accounts.reset_command(Path("unused"), windows=True)
    assert shown.startswith('& "$env:LOCALAPPDATA\\Programs\\RealMinutePreview\\resources\\app\\python\\python.exe" -I')
    assert "demo" not in shown.split(" -I ")[0]


def test_setup_is_for_this_computers_administrator(tmp_path):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        invite(admin, server, "user@example.com", ["user"])
        user = Person(server, "user@example.com")
        for path in ("/api/onboarding", "/api/ai-keys", "/api/database", "/api/ai-tools", "/api/access"):
            assert (admin.get(path)[0], user.get(path)[0]) == (200, 403), path
        for path in ("/api/onboarding", "/api/authoring", "/api/database", "/api/database/test", "/api/access"):
            assert user.post(path, {})[0] == 403, path
        assert admin.get("/api/onboarding")[2]["storage"]["can_change"] is False
        assert admin.get("/api/personal-devices")[0] == 404


@pytest.mark.parametrize("stopped_after", ["database", "admin", "owner", "address saved", "address cleared"])
def test_a_crash_at_any_step_restarts_into_the_same_state(tmp_path, stopped_after):
    install = Install(tmp_path)
    made = seed(install)
    recordings = install.data / "recordings"
    store = AccountStore(recordings / "_auth")
    if stopped_after != "database":
        user = store.bootstrap_admin(ADMIN["email"], ADMIN["name"], PASSWORD)
    if stopped_after not in ("database", "admin"):
        access.change_projects(recordings, lambda data: data.__setitem__("orphan_owner", user["id"]))
    if stopped_after == "address saved":
        store.set_setting("public_host", ADDRESS)
    if stopped_after == "address cleared":
        store.set_setting("public_host", ADDRESS)
        store.set_setting("public_host", "")
    store.close()
    if stopped_after == "database":
        turn_sign_in_on(install)
    for _ in range(2):
        with running(install, desktop=True) as server:
            admin = Person(server, ADMIN["email"])
            assert admin.meetings() == sorted(sid for name, sid in made.items() if name != "deleted")
            assert admin.meetings(trash=True) == [made["deleted"]]
            assert access.read_projects(recordings)["orphan_owner"] == admin.id
            assert call(server, "GET", "/healthz", door="https")[0] == (200 if stopped_after == "address saved" else 403)


@pytest.mark.parametrize("damage", ["database bytes", "database removed", "projects bytes"])
def test_unreadable_sign_in_state_stops_the_start(tmp_path, damage):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    recordings = install.data / "recordings"
    if damage == "projects bytes":
        (recordings / "_access").mkdir(exist_ok=True)
        (recordings / "_access" / "projects.json").write_text("{", encoding="utf-8")
        assert access.read_projects(recordings) is None
    else:
        for path in (recordings / "_auth").glob("accounts.sqlite*"):
            path.unlink()
        if damage == "database bytes":
            (recordings / "_auth" / "accounts.sqlite").write_bytes(b"not a database" * 100)
    with running(install) as server:
        assert server.line == "accounts-unreadable"


def test_a_recording_on_any_device_refuses_the_restart(tmp_path):
    install = Install(tmp_path)
    SessionManager(base_dir=install.data / "recordings").create_session(title="live", owner="owner")
    with running(install, desktop=True) as server:
        server.sign_in()
        status, _, payload = call(server, "POST", "/api/access", {"action": "admin", **ADMIN},
                                  cookie=server.cookie, csrf=server.csrf)
        assert status == 409 and "녹음" in payload["error"]
    assert not (install.data / "recordings" / "_auth" / "accounts.sqlite").exists()


def test_restarting_is_refused_while_any_device_records(tmp_path):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        assert admin.post("/api/access", {"action": "restart"})[0] == 200
    SessionManager(base_dir=install.data / "recordings").create_session(title="live", owner="owner")
    with running(install, desktop=True) as server:
        status, _, payload = Person(server, ADMIN["email"]).post("/api/access", {"action": "restart"})
        assert status == 409 and "녹음" in payload["error"]


def test_nothing_of_a_meeting_is_served_before_signing_in(tmp_path):
    install = Install(tmp_path)
    sid = seed(install)["desktop"]
    turn_sign_in_on(install)
    paths = ["/api/meetings/sessions", "/api/meetings/sessions?status=deleted", "/api/meetings/facets",
             "/api/meetings/live", "/api/meetings/ws", "/api/meetings/pending",
             *(f"/api/meetings/{name}?session_id={sid}" for name in (
                 "session", "audio", "attachments", "attachment", "memo", "minutes", "minutes/download",
                 "minutes/html", "minutes/versions", "captions/snapshot", "hwpx/download"))]
    with running(install, desktop=True) as server:
        set_address(Person(server, ADMIN["email"]))
        got = {(door, path): call(server, "GET", path, door=door)[0]
               for door in ("this_pc", "https") for path in paths}
        assert got == dict.fromkeys(got, 401)


def test_a_suspended_account_loses_its_session_and_live_connection(tmp_path):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        set_address(admin)
        invite(admin, server, "user@example.com", ["user"])
        user = Person(server, "user@example.com", "https")
        live = Server(server.port, True, "")
        live.host, live.origin, live.cookie = ADDRESS, f"https://{ADDRESS}", user.cookie
        sock = _websocket(live)
        status, _, payload = admin.post(f"/auth/users/{user.id}/suspend", {})
        assert status == 200, payload
        assert closed(sock, 5)
        sock.close()
        assert user.get("/api/meetings/sessions")[0] == 401


def test_a_killed_server_restarts_into_the_same_state(tmp_path):
    install = Install(tmp_path)
    made = seed(install)
    kept = sorted(sid for name, sid in made.items() if name != "deleted")
    with running(install, desktop=True) as server:
        server.sign_in()
        assert call(server, "POST", "/api/access", {"action": "admin", **ADMIN},
                    cookie=server.cookie, csrf=server.csrf)[0] == 200
        server.process.kill()
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        assert admin.meetings() == kept
        set_address(admin)
        server.process.kill()
    with running(install, desktop=True) as server:
        assert call(server, "GET", "/healthz", door="https")[0] == 200
        set_address(Person(server, ADMIN["email"]), "")
        server.process.kill()
    with running(install, desktop=True) as server:
        assert call(server, "GET", "/healthz", door="https")[0] == 403
        assert Person(server, ADMIN["email"]).meetings() == kept


def test_signing_in_starts_no_outside_ai_the_administrator_never_allowed(tmp_path):
    install = Install(tmp_path)
    sent = tmp_path / "sent.txt"
    stub = tmp_path / "bin" / "claude"
    stub.write_text(f'#!/bin/sh\necho "$@" >> "{sent}"\n', encoding="utf-8")
    stub.chmod(0o700)
    turn_sign_in_on(install)
    with running(install) as server:
        admin = Person(server, ADMIN["email"])
        set_address(admin)
        invite(admin, server, "user@example.com", ["user"])
        owner = Person(server, "user@example.com").id
    manager = SessionManager(base_dir=install.data / "recordings")
    session = manager.create_session(title="합성 회의", owner=owner, status="completed")
    session.status = session.transcribe_status = "completed"
    session.bundle_path.write_text(json.dumps({"segments": [{"start": 0, "end": 1, "text": "합성 발언"}]}),
                                   encoding="utf-8")
    version = save_minutes_version(session.session_dir, "# 합성 회의\n\n## 회의 개요\n- 목적: 시험\n", {}, None, [],
                                   "review_pending")["version"]
    session.minutes_current_version, session.review_stage = version, "review_pending"
    session._save_metadata()

    with running(install) as server:
        user = Person(server, "user@example.com", "https")
        sid = session.session_id
        assert user.post("/api/meetings/memo", {"session_id": sid, "author_model": "opus"})[0] == 200
        replies = {name: user.post(f"/api/meetings/{name}", body) for name, body in (
            ("revise", {"session_id": sid, "request_text": "짧게", "base_version": version}),
            ("answer", {"session_id": sid, "job_id": "none", "answers": []}),
            ("review/resume", {"session_id": sid, "version": version}),
            ("caption-input/open", {"session_id": sid}),
            ("authoring-choices", {}))}
        for reply in replies.values():
            job = reply[2].get("job_id")
            for _ in range(100 if job else 0):
                if user.get(f"/api/meetings/job?job_id={quote(job)}")[2]["job"]["stage"] not in ("queued", "running", "authoring"):
                    break
                time.sleep(.1)
    assert ({name: reply[0] for name, reply in replies.items()}, sent.exists()) == (
        {"revise": 409, "answer": 400, "review/resume": 409, "caption-input/open": 409, "authoring-choices": 403},
        False)


def test_signing_in_refuses_no_team_server_route_as_unavailable_here(tmp_path):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    with running(install, desktop=True) as server:
        admin = Person(server, ADMIN["email"])
        replies = [admin.post(path, {})[2] for path in [*web._MEET_POST_ROUTES, *web._ACCESS_POST_ROUTES]]
    assert "이 설치에서는 사용할 수 없습니다." not in [reply.get("error") for reply in replies]


def _offered(person):
    status, _, body = person.server.raw("GET", "/", cookie=person.cookie)
    assert status == 200
    return set(re.search(rb'data-features="([^"]*)"', body).group(1).decode().split())


def test_the_signed_in_screen_offers_no_button_this_computer_always_refuses(tmp_path):
    install = Install(tmp_path)
    turn_sign_in_on(install)
    with running(install) as server:
        admin = Person(server, ADMIN["email"])
        invite(admin, server, "user@example.com", ["user"])
        user = Person(server, "user@example.com")
        shown = {"review", "materials", "wiki", *web.PRODUCT_FEATURES}
        assert _offered(admin) - {"hwpx"} == shown | {"backup"}
        assert _offered(user) - {"hwpx"} == shown
        assert (admin.get("/api/backup")[0], user.get("/api/backup")[0]) == (200, 403)


def _join_shared_minutes(person, sid):
    live = Server(person.server.port, True, "")
    live.host, live.origin, live.cookie = ADDRESS, f"https://{ADDRESS}", person.cookie
    sock = _websocket(live)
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
    return sock, {"room": receive("edit.state")["room"], "join": "join-1", "screen": screen}


def test_confirming_and_restoring_follow_meeting_permission_and_start_no_ai(tmp_path):
    install = Install(tmp_path)
    sent = tmp_path / "sent.txt"
    stub = tmp_path / "bin" / "claude"
    stub.write_text(f'#!/bin/sh\necho "$@" >> "{sent}"\n', encoding="utf-8")
    stub.chmod(0o700)
    turn_sign_in_on(install)
    with running(install) as server:
        admin = Person(server, ADMIN["email"])
        set_address(admin)
        for name in ("owner", "editor", "viewer", "stranger", "guest"):
            invite(admin, server, f"{name}@example.com", ["guest" if name == "guest" else "user"])
        owner_id = Person(server, "owner@example.com").id
        editor_id = Person(server, "editor@example.com").id
    access.change_projects(install.data / "recordings", lambda data: data.update(
        projects={"p1": {"name": "Demo project", "members": [editor_id], "removed": {}}}))
    session = SessionManager(base_dir=install.data / "recordings").create_session(
        title="합성 회의", owner=owner_id, status="completed", meeting_date="2026-12-25",
        project_source="fixed", project_id="p1")
    session.status = session.transcribe_status = "completed"
    version = save_minutes_version(session.session_dir, VALID_MINUTES_A, {}, None, [], "review_pending")["version"]
    session.minutes_current_version, session.review_stage = version, "review_pending"
    session._save_metadata()
    sid = session.session_id

    with running(install) as server:
        people = {name: Person(server, f"{name}@example.com", "https")
                  for name in ("owner", "editor", "viewer", "stranger", "guest", "admin")}
        owner = people["owner"]
        assert owner.post("/api/meetings/access",
                          {"session_id": sid, "user": people["viewer"].id, "role": "viewer"})[0] == 403

        sock, admission = _join_shared_minutes(owner, sid)
        review = {"session_id": sid, "admission": admission, "review": True, "next_seq": 0}
        reviewed = {name: person.post("/api/meetings/minutes/restore-shared", review)
                    for name, person in people.items()}
        assert {name: reply[0] for name, reply in reviewed.items()} == {
            "owner": 200, "editor": 409, "viewer": 404, "stranger": 404, "guest": 404, "admin": 404}

        def self_view(role):
            admin = people["admin"]
            assert admin.post("/api/meetings/access", {"session_id": sid, "user": admin.id, "role": role})[0] == 200

        self_view("viewer")
        assert people["admin"].post("/api/meetings/minutes/restore-shared", review)[0] == 403
        self_view(None)
        status, _, restored = owner.post("/api/meetings/minutes/restore-shared", {
            "session_id": sid, "admission": admission, "expected": reviewed["owner"][2]["expected"]})
        sock.close()
        assert (status, restored.get("version")) == (200, version)
        sock, admission = _join_shared_minutes(people["editor"], sid)
        assert people["editor"].post("/api/meetings/minutes/restore-shared",
                                     {**review, "admission": admission})[0] == 200
        sock.close()

        final = {"session_id": sid, "confirmed": True, "meeting_date": "2026-12-25", "project": "일반 회의"}
        status, _, refused = owner.post("/api/meetings/minutes/confirm", {**final, "version": version})
        assert status == 422 and "고쳐 저장" in refused["error"], refused
        status, _, edited = owner.post("/api/meetings/minutes/edit", {
            "session_id": sid, "base_version": version, "minutes": VALID_MINUTES_A.replace("A 결정", "고친 결정")})
        assert status == 200, edited
        final["version"] = edited["version"]
        assert {name: person.post("/api/meetings/minutes/confirm", final)[0]
                for name, person in reversed(people.items())} == {
            "owner": 200, "editor": 403, "viewer": 404, "stranger": 404, "guest": 404, "admin": 404}
        status, _, again = owner.post("/api/meetings/minutes/confirm", final)
        assert status == 409 and again["confirmed"]["version"] == edited["version"]
    assert not sent.exists()
