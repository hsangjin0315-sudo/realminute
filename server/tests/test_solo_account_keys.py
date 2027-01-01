from __future__ import annotations

import http.client
import itertools
import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace
from urllib.parse import quote, urlparse

import pytest

from realminute import authoring_choices, onboarding, solo_phone
from realminute.desktop_database import _serialize, parse_connection
from realminute.job import JobStore, save_minutes_version
from realminute.personal_devices import PersonalDevices
from realminute.recording.manager import SessionManager
from test_first_run_desktop import DB_PAYLOAD
from test_recording import VALID_MINUTES_A
from test_solo_accounts import ADMIN, DOORS, Person, call, invite, running, set_address, turn_sign_in_on
from test_solo_contract import ROOT, XHR, Install

pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses the local server test's POSIX install")

LEGACY = "synthetic-legacy-admin-key-000"
KEYS = {name: f"synthetic-{name}-private-key-000" for name in ("admin", "a", "b")}
PRESS = {"choice": "gemini", "sends_to": ["gemini"]}
NO_AI = {"choice": "none", "sends_to": []}
PATH = "/api/my-key"
TEXT = "합성 회의에서 다음 점검 일정을 정했습니다."


class KeyInstall(Install):
    def command(self, *extra, port=0):
        command = super().command(*extra, port=port)
        script = command.index(str(ROOT / "scripts/local_server.py"))
        return [*command[:script], "-c", SERVER, str(ROOT), str(self.root), *command[script:]]

    def credential(self, name):
        return self.root / "secrets" / name.replace(":", "_")

    def events(self):
        path = self.root / "events"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


SERVER = """
import json
import os
import pathlib
import socket
import sys
import time

root, home = sys.argv[1:3]
sys.argv = sys.argv[3:]
home = pathlib.Path(home)
sys.path[:0] = [root, root + "/server/src", root + "/connect/src", root + "/server/tests"]
from scripts import local_server
from realminute import desktop_ai, desktop_database, secret_store
from realminute.ai import send
from realminute.solo_server import SoloServer
from test_recording import VALID_MINUTES_A

connect = socket.socket.connect
def loopback(self, address):
    assert self.family == socket.AF_UNIX or address[0] in ("127.0.0.1", "::1"), "nonloopback"
    return connect(self, address)
socket.socket.connect = loopback

class FileStore:
    def __init__(self, name):
        self.path = home / "secrets" / name.replace(":", "_")
    def read(self):
        return self.path.read_text() if self.path.exists() else None
    def write(self, value):
        self.path.write_text(value)
    def delete(self):
        self.path.unlink(missing_ok=True)

def event(*args):
    with (home / "events").open("a") as output:
        output.write(json.dumps(args) + "\\n")

secret_store.default_store = lambda: FileStore("legacy")
secret_store.account_store = FileStore
secret_store.database_store = lambda: FileStore("db")
desktop_ai.verify_gemini_key = lambda key: event("verify", key)
desktop_database._probe_socket = lambda *args: None

class Database:
    def check_read_only(self):
        return ""
    def search(self, query, limit):
        event("database", query)
        return []
    def close(self):
        pass

desktop_database.Databases._open_adapter = lambda self, connection: Database()

def external(self, method, url, body, headers, *rest):
    event("write", headers["x-goog-api-key"])
    return 200, json.dumps({"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": VALID_MINUTES_A}]}}]}).encode()
send.Send._external = external

child = r'''
import json, os, sys
from pathlib import Path
argv = sys.argv
def target(flag):
    return Path(argv[argv.index(flag) + 1])
with Path(argv[1]).open("a") as output:
    output.write(json.dumps(["transcribe", os.environ.get("GEMINI_API_KEY", "")]) + "\\n")
sys.path.insert(0, argv[2] + "/server/src")
from realminute.recording.inputs import _rebuild_transcript_base
segments = [{"start": "00:00:00", "end": "00:00:01", "text": "합성 회의에서 다음 점검 일정을 정했습니다."}]
target("--output-md").write_text(_rebuild_transcript_base(segments))
target("--output-json").write_text(json.dumps({"segments": segments}))
'''
SoloServer.transcribe_command = lambda self: [sys.executable, "-B", "-c", child, str(home / "events"), root]
def pause(method):
    def run(self, *args, **kwargs):
        if (home / "pause").exists():
            (home / "paused").touch()
            for _ in range(300):
                if not (home / "pause").exists():
                    break
                time.sleep(.03)
            else:
                raise AssertionError("test did not release the queue")
        return method(self, *args, **kwargs)
    return run
SoloServer.run_revise_job = pause(SoloServer.run_revise_job)
SoloServer.run_minutes_job = pause(SoloServer.run_minutes_job)
local_server.main()
"""


def people(install, server):
    names = {"admin": ADMIN["email"], "a": "a@example.com", "b": "b@example.com", "guest": "guest@example.com"}
    admin = Person(server, names["admin"])
    if not (install.root / "invited").exists():
        set_address(admin)
        for name, role in (("a", "user"), ("b", "user"), ("guest", "guest")):
            invite(admin, server, names[name], [role])
        (install.root / "invited").touch()
    return {name: Person(server, email, "https" if name == "a" else "this_pc") for name, email in names.items()}


def installation(tmp_path):
    install = KeyInstall(tmp_path)
    (tmp_path / "secrets").mkdir()
    install.credential("legacy").write_text(LEGACY)
    onboarding.update_onboarding(install.data, {"ai": {"transcription": {"mode": "api", "provider": "gemini", "model": "m"}}})
    onboarding.set_authoring_consent(install.data, "gemini")
    turn_sign_in_on(install)
    return install


def listing(person):
    status, _, answer = person.get("/api/meetings/authoring-choices")
    assert status == 200, answer
    return answer


def job_finished(person, reply):
    assert reply[0] == 202, reply[2]
    path = "/api/meetings/job?job_id=" + quote(reply[2]["job_id"])
    for _ in range(140):
        status, _, data = person.get(path)
        assert status == 200, data
        if data["job"]["stage"] not in ("queued", "running", "authoring", "transcribing", "checking"):
            return data["job"]
        time.sleep(.04)
    pytest.fail("test job did not finish")


def seed_revision(install, person):
    session = SessionManager(install.data / "recordings").create_session(
        title="테스트 회의 A", owner=person.id, status="completed", author_model="gemini")
    session.transcribe_status = "completed"
    session.bundle_path.write_text(json.dumps({"segments": [{"start": "00:00:00", "end": "00:00:01", "text": TEXT}]}))
    version = save_minutes_version(session.session_dir, VALID_MINUTES_A, {}, None, [], "review_pending")["version"]
    session.minutes_current_version, session.review_stage = version, "review_pending"
    session._save_metadata()
    return {"session_id": session.session_id, "request_text": "짧게", "base_version": version}


def upload(person, *, writer=""):
    server = person.server
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
    headers = {"Host": server.host, "Origin": server.origin, "Cookie": person.cookie, "X-CSRF-Token": person.csrf,
               "Content-Type": "audio/webm", XHR[0]: XHR[1]}
    try:
        conn.request("POST", "/api/meetings/upload?title=synthetic&mime_type=audio/webm&author_model=" + writer,
                     b"synthetic", headers)
        answer = conn.getresponse()
        data = json.loads(answer.read())
        assert answer.status == 200, data
        return data["session_id"]
    finally:
        conn.close()


def transcribe(person, sid, shown=NO_AI):
    return person.post("/api/meetings/transcribe", {"session_id": sid, "force_short": True, "author_choice": shown,
                                                   "operation": "transcript_only"})


def test_personal_keys_through_existing_meeting_routes(tmp_path):
    install = installation(tmp_path)
    install.credential("db").write_text(_serialize(parse_connection({**DB_PAYLOAD, "send_to": "claude"})))
    with running(install) as server:
        created = people(install, server)
    revisions = {name: seed_revision(install, created[name]) for name in KEYS}
    with running(install) as server:
        users = people(install, server)
        admin, a, b = (users[name] for name in ("admin", "a", "b"))
        root = install.data / "recordings"
        authoring_choices.settings_path(root).write_text(json.dumps({
            "default": "gemini", "items": [{"id": "gemini", "on": False, "alias": "Admin alias"}],
        }))
        assert admin.post(PATH, {"key": KEYS["admin"]})[0] == 200
        local = job_finished(b, transcribe(b, upload(b)))
        assert local["stage"] == "transcript_completed", local
        assert b.post("/api/meetings/revise", {**revisions["b"], "author_choice": PRESS})[0] == 409
        assert listing(b)["default"] == "none"
        assert install.events() == [["verify", KEYS["admin"]], ["transcribe", ""]]
        for name, person in (("a", a), ("b", b)):
            other = admin.id if name == "b" else b.id
            status, _, state = person.post(PATH, {"key": KEYS[name], "account_id": other})
            assert (status, state["stored"], state["voice"], state["writes"]) == (200, True, False, True)
        for name in ("admin", "a", "b"):
            user = users[name]
            offered = listing(user)
            gemini = next(item for item in offered["choices"] if item["id"] == "gemini")
            assert gemini["name"] == "Gemini (내 키)"
            assert not offered["voice"]
            assert offered["default"] == "none"
            revision = revisions[name]
            assert user.post("/api/meetings/revise", revision)[0] == 409
            result = job_finished(user, user.post("/api/meetings/revise", {**revision, "author_choice": PRESS}))
            assert result["stage"] in ("done", "review_pending", "reviewed"), result
            assert ["write", KEYS[name]] in install.events()
        writes = [key for kind, key in install.events() if kind == "write"]
        assert set(writes) == set(KEYS.values())
        assert not any(kind == "database" for kind, _ in install.events())
        assert admin.post("/api/database", {**DB_PAYLOAD, "provider": "gemini"})[0] == 200
        db_before = install.credential("db").read_bytes()
        assert job_finished(b, transcribe(b, upload(b)))["stage"] == "transcript_completed"
        assert install.events()[-1] == ["transcribe", ""]
        assert b.post(PATH, {"voice": True})[2]["voice"] is True
        assert job_finished(b, transcribe(b, upload(b), {**NO_AI, "sends_to": ["gemini"]}))["stage"] == "transcript_completed"
        assert install.events()[-1] == ["transcribe", KEYS["b"]]
        status, _, answer = call(server, "DELETE", PATH, {}, cookie=b.cookie, csrf=b.csrf)
        assert status == 200 and answer["stored"] is False
        assert install.credential("db").read_bytes() == db_before
        assert admin.post("/logout", {})[0] in (200, 303)
        admin = Person(server, ADMIN["email"])
        assert admin.get(PATH)[2]["stored"] is True
    with running(install) as server:
        users = people(install, server)
        assert [users[name].get(PATH)[2]["stored"] for name in ("admin", "a", "b")] == [True, True, False]
        assert not any(key in json.dumps(listing(users["a"])) for key in (*KEYS.values(), LEGACY))
        confirmed = users["admin"].get("/api/database")[2]
        assert confirmed["stored"] and confirmed["send_to"] == "gemini"
    assert not install.credential("legacy").exists()
    assert json.loads(install.credential(users["admin"].id).read_text())["key"] == KEYS["admin"]
    for path in (install.root / "stderr.txt", *install.data.rglob("*.json"), *install.data.rglob("*.jsonl"),
                 *install.data.rglob("*.log")):
        assert not any(key.encode() in path.read_bytes() for key in (*KEYS.values(), LEGACY)), path


def test_personal_key_api_matrix(tmp_path):
    install = installation(tmp_path)
    with running(install) as server:
        users = people(install, server)
        for door, role, verb in itertools.product(DOORS, ("admin", "a", "guest", "anonymous"), ("GET", "POST", "DELETE")):
            person = users.get(role)
            allowed = door in ("this_pc", "https") and role in ("admin", "a")
            cookie = person.cookie.partition("=")[2] if person else ""
            name = "__Host-rm_session" if door == "https" else "rm_session"
            status, _, reply = call(server, verb, PATH, None if verb == "GET" else {"key": KEYS["a"]},
                                    door=door, cookie=f"{name}={cookie}" if cookie else "",
                                    csrf=person.csrf if person else "")
            expected = 200 if allowed else 401 if door in ("this_pc", "https") and role == "anonymous" else 403
            assert status == expected, (door, role, verb, reply)
            assert all(key not in json.dumps(reply) for key in (*KEYS.values(), LEGACY))
        a = users["a"]
        assert a.post(PATH, {"key": KEYS["a"]}, extra=[("Origin", "https://other.example")])[0] == 403
        assert call(server, "POST", PATH, {"key": KEYS["a"]}, door=a.door, cookie=a.cookie)[0] == 403
        assert users["admin"].post("/api/ai-keys", {"key": KEYS["b"], "provider": "gemini"})[0] == 403
    assert not install.credential("legacy").exists()


def wait_for(observe):
    for _ in range(180):
        result = observe()
        if result:
            return result
        time.sleep(.04)
    pytest.fail("expected local state did not appear")


@pytest.mark.parametrize("action", ("suspend", "delete", "guest", "unknown"))
@pytest.mark.parametrize("operation", ("writing", "voice"))
def test_pending_requests_recheck_account_before_using_key(tmp_path, action, operation):
    install = installation(tmp_path)
    jobs = JobStore(install.data / "recordings" / "_jobs")
    if operation == "writing":
        with running(install) as server:
            created = people(install, server)
        revision = seed_revision(install, created["b"])
    with running(install) as server:
        users = people(install, server)
        admin, b = users["admin"], users["b"]
        assert admin.post(PATH, {"key": KEYS["admin"]})[0] == 200
        assert b.post(PATH, {"key": KEYS["b"], "voice": operation == "voice"})[0] == 200
        kept = install.credential(b.id).read_bytes()
        admin_key = install.credential(admin.id).read_bytes()
        pause = tmp_path / "pause"
        pause.touch()
        try:
            if operation == "writing":
                reply = b.post("/api/meetings/revise", {**revision, "author_choice": PRESS})
            else:
                reply = transcribe(b, upload(b), {**NO_AI, "sends_to": ["gemini"]})
            assert reply[0] == 202, reply[2]
            wait_for((tmp_path / "paused").exists)
            if action == "guest":
                with sqlite3.connect(install.data / "recordings" / "_auth" / "accounts.sqlite") as db:
                    updated = db.execute("UPDATE users SET groups_json = ? WHERE id = ?", ('["guest"]', b.id))
                    assert updated.rowcount == 1
                assert b.get(PATH)[0] == 403
            elif action == "unknown":
                job_id = reply[2]["job_id"]
                request = dict(jobs.load(job_id)["request"])
                request.pop("requested_by")
                jobs.update(job_id, request=request)
            else:
                endpoint = f"/auth/users/{quote(b.id, safe='')}/{action}"
                assert admin.post(endpoint, {})[0] == 200
                assert b.get(PATH)[0] == 401
        finally:
            pause.unlink()
        job_id = reply[2]["job_id"]
        terminal = wait_for(lambda: (job := jobs.load(job_id)) and
                            job["stage"] in ("failed", "cancelled", "transcript_completed") and job)
        assert not any(kind == "write" or (kind == "transcribe" and value)
                       for kind, value in install.events()), terminal
        assert install.credential(admin.id).read_bytes() == admin_key
        assert not install.credential("legacy").exists()
        if action == "delete":
            assert not install.credential(b.id).exists()
        else:
            assert install.credential(b.id).read_bytes() == kept


def test_guest_finish_uses_local_transcript_even_with_preparers_gemini(tmp_path):
    install = installation(tmp_path)
    recordings = install.data / "recordings"
    with running(install) as server:
        users = people(install, server)
        assert users["admin"].post(PATH, {"key": KEYS["admin"], "voice": True})[0] == 200
        sessions = [upload(users["guest"]) for _ in range(2)]
    prepared = SessionManager(recordings).get_session_for_write(sessions[-1])
    prepared.author_model = "gemini"
    prepared._save_metadata()
    jobs = JobStore(recordings / "_jobs")
    with running(install) as server:
        guest = people(install, server)["guest"]
        assert listing(guest)["default"] == "none"
        for sid in sessions:
            status, _, stop = guest.post("/api/meetings/stop", {"session_id": sid, "author_choice": NO_AI})
            assert (status, stop.get("minutes")) == (200, "requested"), stop
            result = wait_for(lambda: (job := jobs.latest(sid, "minutes")) and
                              job["stage"] in ("failed", "transcript_completed") and job)
            assert result["stage"] == "transcript_completed", result
    assert [row for row in install.events() if row[0] != "verify"] == [["transcribe", ""], ["transcribe", ""]]


def test_qr_dispatch_rejects_both_key_routes_without_store_access(monkeypatch):
    from realminute import secret_store

    def unexpected(*args):
        pytest.fail("QR dispatch crossed the credential boundary")

    monkeypatch.setattr(secret_store, "default_store", unexpected)
    monkeypatch.setattr(secret_store, "account_store", unexpected)
    devices = object.__new__(PersonalDevices)
    devices.lock = threading.Lock()
    devices._authenticate = lambda handler: (({}, {}), None)
    statuses = []
    handler = SimpleNamespace(
        app=SimpleNamespace(devices=devices), send_asset=lambda path: False, _meet_write_allowed=lambda: True,
        _write_json=lambda status, payload: statuses.append(status), _err=lambda status, message: statuses.append(status),
    )
    for verb, prefix, route in itertools.product(("GET", "POST", "DELETE"), ("", "/mobile"), (PATH, "/api/ai-keys")):
        handler.command = verb
        solo_phone.mobile_dispatch(handler, urlparse(prefix + route))
        assert statuses.pop() == 404
    assert not statuses


def test_switches_and_queued_voice_are_independent(tmp_path):
    install = installation(tmp_path)
    with running(install) as server:
        b = people(install, server)["b"]
        assert b.post(PATH, {"key": KEYS["b"]})[0] == 200
        for voice, writes in itertools.product((False, True), repeat=2):
            assert b.post(PATH, {"voice": voice, "writes": writes})[0] == 200
            choices = listing(b)
            assert bool(choices["voice"]) == voice
            assert any(item["id"] == "gemini" for item in choices["choices"]) == writes
        assert b.post(PATH, {"voice": False})[0] == 200
        sid = upload(b, writer="gemini")
        pause = tmp_path / "pause"
        pause.touch()
        try:
            reply = b.post("/api/meetings/transcribe", {"session_id": sid, "force_short": True, "dry_run": False, "author_choice": PRESS})
            assert reply[0] == 202, reply[2]
            wait_for((tmp_path / "paused").exists)
            assert b.post(PATH, {"voice": True})[0] == 200
        finally:
            pause.unlink()
        result = job_finished(b, reply)
        assert result["stage"] == "failed", result
        assert install.events() == [["verify", KEYS["b"]]]
