from functools import partial
from http.server import BaseHTTPRequestHandler
import http.client
import json
import os
import socket
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import test_onboarding
from realminute import desktop_ai, onboarding, solo_server
from realminute.transcribe import GeminiTranscribeClient
from scripts.local_server import LoopbackServer, forget_api_transcription

KEY = "demo-key-value-0000000000"


class MemoryStore:
    def __init__(self):
        self.value = None

    def read(self):
        return self.value

    def write(self, value):
        self.value = value

    def delete(self):
        self.value = None


def serve_desktop(check, preseed=None):
    test_onboarding.TestLocalServerOnboardingAPI()._run_with_server(check, preseed=preseed)


class Client:
    def __init__(self, port, origin, secret):
        self.host = f"127.0.0.1:{port}"
        self.port = port
        self.origin = origin
        response, _ = self.raw("GET", "/launch", headers={"X-App-Start": secret})
        self.cookie = response.getheader("Set-Cookie").split(";", 1)[0]
        _, page = self.raw("GET", "/")
        self.page = page.decode()
        self.csrf = test_onboarding._extract_csrf(self.page)
        self.seen = []

    def raw(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            sent = {"Host": self.host, **({"Cookie": self.cookie} if hasattr(self, "cookie") else {}),
                    **(headers or {})}
            conn.request(method, path, body=body, headers=sent)
            response = conn.getresponse()
            return response, response.read()
        finally:
            conn.close()

    def call(self, method, path, payload=None, *, csrf=True):
        headers = {}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers = {"Origin": self.origin, "Content-Type": "application/json"}
            if csrf:
                headers["X-CSRF-Token"] = self.csrf
        response, raw = self.raw(method, path, body, headers)
        self.seen.append(raw)
        return response.status, json.loads(raw)


def test_step_layout_changes_only_with_progress():
    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        path = onboarding.onboarding_path(data)
        url = "/api/onboarding"
        for progress in ({"step": 1}, {"step": 2, "step_layout": "three"}, {"step": 10}):
            assert client.call("POST", url, progress)[0] == 200
            assert client.call("POST", url, {"ai": {"transcription": {"mode": "local"}}})[0] == 200
            onboarding.set_authoring_consent(data, "claude")
            onboarding.disconnect_writer(data, "claude")
            state = client.call("GET", url)[1]["onboarding"]
            assert state["step"] == progress["step"]
            assert ("step_layout" in state) == ("step_layout" in progress)
            assert state.get("step_layout") == progress.get("step_layout")
            assert json.loads(path.read_bytes()) == state
        before = path.read_bytes()
        for invalid in ({"step_layout": "three"}, {"step": 1, "step_layout": "five"},
                        {"step": 1, "step_layout": None}, {"step": 4, "step_layout": "three"},
                        {"step": True, "step_layout": "three"}):
            assert client.call("POST", url, invalid)[0] == 400
            assert path.read_bytes() == before

    serve_desktop_with_database(check, MemoryStore(), MemoryStore())


@pytest.mark.parametrize("progress", [{"step_layout": "three"}, {"step": 4, "step_layout": "three"},
                                      {"step": 1, "step_layout": "unknown"}])
def test_damaged_step_layout_is_never_overwritten(tmp_path, progress):
    path = onboarding.onboarding_path(tmp_path)
    raw = json.dumps(progress)
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(onboarding.OnboardingCorruptError):
        onboarding.update_onboarding(tmp_path, {"step": 0})
    assert path.read_text(encoding="utf-8") == raw


def test_api_key_is_checked_stored_outside_files_and_never_returned():
    store = MemoryStore()

    def verify(key):
        if key != KEY:
            raise desktop_ai.KeyRefused("Google이 이 API 키를 받지 않았습니다. 키를 다시 확인하세요.")

    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        assert 'data-onboarding="1"' in client.page
        status, state = client.call("GET", "/api/onboarding")
        assert (status, state["has_meetings"], state["storage"]["can_change"]) == (200, False, True)
        assert state["storage"]["dir"] == str(data)

        api_mode = {"ai": {"transcription": {"mode": "api", "provider": "gemini"}}}
        assert client.call("POST", "/api/onboarding", api_mode)[0] == 400
        claim = {"ai": {"transcription": {"key_stored": True}}}
        assert client.call("POST", "/api/onboarding", claim)[0] == 400

        save = {"provider": "gemini", "key": KEY}
        assert client.call("POST", "/api/ai-keys", save, csrf=False)[0] == 403
        assert client.call("POST", "/api/ai-keys", {"provider": "gemini", "key": "wrong-key-value-000000"})[0] == 400
        assert store.value is None
        assert client.call("POST", "/api/ai-keys", save) == (200, {"ok": True, "supported": True, "reason": "", "stored": True})
        assert client.call("POST", "/api/onboarding", api_mode)[0] == 200
        status, state = client.call("GET", "/api/onboarding")
        assert state["onboarding"]["ai"]["transcription"]["key_stored"] is True
        assert state["sends_audio"] is True

        assert all(KEY.encode() not in raw for raw in client.seen)
        assert all(KEY.encode() not in path.read_bytes() for path in data.rglob("*") if path.is_file())
        assert KEY not in os.environ.values()

        assert client.call("DELETE", "/api/ai-keys", {"provider": "gemini"})[1]["stored"] is False
        assert store.value is None
        status, state = client.call("GET", "/api/onboarding")
        assert state["onboarding"]["ai"]["transcription"]["mode"] == "local"

    with patch("realminute.secret_store.default_store", lambda: store), \
            patch.object(desktop_ai, "verify_gemini_key", verify):
        serve_desktop(check)


def test_a_pc_without_a_credential_store_refuses_keys():
    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        status, answer = client.call("GET", "/api/ai-keys")
        assert (answer["supported"], answer["stored"]) == (False, False)
        assert client.call("POST", "/api/ai-keys", {"provider": "gemini", "key": KEY})[0] == 400

    with patch("realminute.secret_store.default_store", lambda: None):
        serve_desktop(check)


def test_shared_pc_never_touches_the_store():
    keys = desktop_ai.ApiKeys(MemoryStore(), shared_pc=True, verify=lambda key: None)
    assert keys.status()["supported"] is False
    with pytest.raises(desktop_ai.KeyRefused):
        keys.save(KEY)
    assert keys.store.value is None


API_MODE = {"ai": {"transcription": {"mode": "api", "provider": "gemini"}}}


def test_a_pc_that_cannot_use_keys_transcribes_locally_even_if_api_was_chosen():
    store = MemoryStore()
    chosen = []

    class Spy(solo_server.SoloServer):
        def __init__(self, *args, api_key, **kwargs):
            chosen.append(api_key)
            super().__init__(*args, api_key=api_key, **kwargs)

    def check(data, origin, port, secret):
        _, state = Client(port, origin, secret).call("GET", "/api/onboarding")
        assert state["sends_audio"] is False
        assert chosen[0]() is None

    saved = onboarding.apply_onboarding_patch(onboarding.default_onboarding(), API_MODE)
    with patch("realminute.secret_store.default_store", lambda: None), \
            patch.object(solo_server, "SoloServer", Spy):
        serve_desktop(check, preseed=json.dumps(saved))
    assert store.value is None


def test_a_shared_pc_start_removes_the_key_and_the_api_choice(tmp_path):
    store = MemoryStore()
    store.write(KEY)
    onboarding.update_onboarding(tmp_path, API_MODE)
    forget_api_transcription(tmp_path, store)
    assert store.value is None
    assert onboarding.load_onboarding(tmp_path)["ai"]["transcription"]["mode"] == "local"


def test_every_google_upload_request_has_a_time_limit(tmp_path):
    audio = tmp_path / "speech.wav"
    audio.write_bytes(b"synthetic")
    replies = [({"X-Goog-Upload-URL": "https://upload.example/session"}, {}),
               ({}, {"file": {"name": "files/demo", "state": "PROCESSING"}}),
               ({}, {"name": "files/demo", "state": "ACTIVE"})]
    limits = []

    class Reply:
        def __init__(self, headers, body):
            self.headers, self.body = headers, body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(self.body).encode()

    def urlopen(request, timeout=None):
        limits.append(timeout)
        return Reply(*replies.pop(0))

    with patch("urllib.request.urlopen", urlopen), patch("time.sleep", lambda seconds: None):
        GeminiTranscribeClient(api_key=KEY).upload_file(audio)
    assert len(limits) == 3 and all(limit and limit > 0 for limit in limits)


def test_database_api_checks_csrf_consent_and_hides_password():
    key_store = MemoryStore()
    db_store = MemoryStore()
    tested = []

    class FakeAdapter:
        def __init__(self, params):
            tested.append(params)

        def check_read_only(self):
            return ""

    db_payload = {
        "host": "db.example.com",
        "port": 5432,
        "dbname": "rm_connect",
        "user": "rm_connect_reader",
        "password": "db-secret-value-0000",
    }

    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        status, state = client.call("GET", "/api/database")
        assert (status, state["supported"], state["stored"]) == (200, True, False)
        assert client.call("POST", "/api/database/test", db_payload, csrf=False)[0] == 403
        assert client.call("POST", "/api/database/test", db_payload) == (200, {"ok": True, "read_only": True})
        assert db_store.value is None

        assert client.call("POST", "/api/database", db_payload)[0] == 400
        assert client.call("POST", "/api/database", {**db_payload, "consent": True})[0] == 400

        assert client.call("POST", "/api/ai-keys", {"provider": "gemini", "key": KEY})[0] == 200
        assert client.call("POST", "/api/authoring", {"provider": "gemini", "consent": True, "auto": False})[0] == 200

        status, saved = client.call("POST", "/api/database", {**db_payload, "consent": True})
        assert (status, saved["stored"], saved["host"], saved["dbname"]) == (200, True, "db.example.com", "rm_connect")
        assert "password" not in saved
        assert client.call("POST", "/api/database/test", {}) == (200, {"ok": True, "read_only": True})
        assert client.call("GET", "/api/onboarding")[1]["db_connected"] is True

        assert all(b"db-secret-value-0000" not in raw for raw in client.seen)
        assert all(b"db-secret-value-0000" not in path.read_bytes() for path in data.rglob("*") if path.is_file())
        assert client.raw("GET", "/mobile/api/database")[0].status == 404

        status, deleted = client.call("DELETE", "/api/database", {})
        assert (status, deleted["stored"]) == (200, False)
        assert db_store.value is None

        assert client.call("POST", "/api/database", {**db_payload, "consent": True})[1]["stored"] is True
        assert db_store.value is not None
        status, turned_off = client.call("POST", "/api/authoring", {"provider": "extractive", "auto": False})
        assert (status, turned_off["db_connected"]) == (200, False)
        assert db_store.value is None

        assert client.call("POST", "/api/authoring", {"provider": "gemini", "consent": True, "auto": False})[0] == 200
        assert client.call("POST", "/api/database", {**db_payload, "consent": True})[1]["stored"] is True
        assert db_store.value is not None
        assert client.call("DELETE", "/api/ai-keys", {"provider": "gemini"})[0] == 200
        assert db_store.value is None
        assert client.call("GET", "/api/onboarding")[1]["db_connected"] is False

    with patch("realminute.secret_store.default_store", lambda: key_store), \
            patch("realminute.secret_store.database_store", lambda: db_store), \
            patch("realminute.desktop_ai.verify_gemini_key", lambda key: None), \
            patch("realminute.desktop_database._probe_socket", lambda host, port, timeout: None), \
            patch("realminute.desktop_database.Databases._open_adapter", lambda self, conn: FakeAdapter(self.conninfo(conn))):
        serve_desktop(check)


class ReadOnlyAdapter:
    def check_read_only(self):
        return ""


def serve_desktop_with_database(check, key_store, db_store, claude_reason=lambda tool, env: ""):
    with patch("realminute.secret_store.default_store", lambda: key_store), \
            patch("realminute.secret_store.database_store", lambda: db_store), \
            patch("realminute.desktop_ai.verify_gemini_key", lambda key: None), \
            patch("realminute.desktop_cli.unusable_reason", claude_reason), \
            patch("realminute.desktop_database._probe_socket", lambda host, port, timeout: None), \
            patch("realminute.desktop_database.Databases._open_adapter", lambda self, conn: ReadOnlyAdapter()):
        serve_desktop(check)


DB_PAYLOAD = {"host": "db.example.com", "port": 5432, "dbname": "rm_connect", "user": "rm_connect_reader",
              "password": "db-secret-value-0000", "consent": True}
GEMINI_ON = {"provider": "gemini", "consent": True, "auto": True}
CLAUDE_ON = {"provider": "claude", "consent": True, "auto": True}


def test_a_database_allowed_for_another_writer_is_reconfirmed_without_the_password():
    db_store = MemoryStore()

    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        client.call("POST", "/api/ai-keys", {"provider": "gemini", "key": KEY})
        client.call("POST", "/api/authoring", GEMINI_ON)
        assert client.call("POST", "/api/database", DB_PAYLOAD)[1]["send_to"] == "gemini"
        assert client.call("POST", "/api/authoring", CLAUDE_ON)[0] == 200
        assert client.call("GET", "/api/onboarding")[1]["db_send_to"] == "gemini"

        again = {"reconfirm": "claude", "consent": True}
        assert client.call("POST", "/api/database", {"reconfirm": "claude"})[0] == 400
        assert client.call("POST", "/api/database", {"reconfirm": "gemini", "consent": True})[0] == 400
        assert json.loads(db_store.value)["send_to"] == "gemini"
        status, saved = client.call("POST", "/api/database", again)
        assert (status, saved["send_to"]) == (200, "claude")
        assert json.loads(db_store.value)["password"] == DB_PAYLOAD["password"]

        client.call("DELETE", "/api/database", {})
        assert client.call("POST", "/api/database", again)[0] == 400
        assert db_store.value is None

    serve_desktop_with_database(check, MemoryStore(), db_store)


@pytest.mark.parametrize("provider", ["gemini", "claude"])
def test_automatic_writing_can_be_turned_off_when_the_writer_is_unusable(provider):
    key_store = MemoryStore()
    broken = []

    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        client.call("POST", "/api/ai-keys", {"provider": "gemini", "key": KEY})
        assert client.call("POST", "/api/authoring", {"provider": provider, "consent": True, "auto": True})[0] == 200
        key_store.value = None
        broken.append("로그인하세요.")

        off = {"provider": provider, "consent": True, "auto": False}
        status, state = client.call("PATCH", "/api/authoring", off)
        assert (status, state["onboarding"]["authoring_consent"]["auto"]) == (200, False)
        assert client.call("PATCH", "/api/authoring", dict(off, auto=True))[0] == 400
        assert client.call("POST", "/api/authoring", {"provider": "extractive"})[0] == 200
        assert client.call("PATCH", "/api/authoring", off)[0] == 400
        assert client.call("GET", "/api/onboarding")[1]["sends_text"] == ""

    serve_desktop_with_database(check, key_store, MemoryStore(), lambda tool, env: broken[0] if broken else "")


def test_starting_damaged_settings_over_forgets_the_database():
    db_store = MemoryStore()

    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        client.call("POST", "/api/ai-keys", {"provider": "gemini", "key": KEY})
        client.call("POST", "/api/authoring", GEMINI_ON)
        assert client.call("POST", "/api/database", DB_PAYLOAD)[0] == 200
        assert client.call("POST", "/api/onboarding", {"reset_corrupt": True})[0] == 400
        assert db_store.value is not None
        onboarding.onboarding_path(data).write_text("{broken", encoding="utf-8")
        status, state = client.call("POST", "/api/onboarding", {"reset_corrupt": True})
        assert (status, state["db_connected"]) == (200, False)
        assert db_store.value is None

    serve_desktop_with_database(check, MemoryStore(), db_store)


def test_a_browser_opening_many_connections_at_once_is_not_dropped():
    server = LoopbackServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    opened = []
    try:
        for _ in range(40):
            opened.append(socket.create_connection(("127.0.0.1", server.server_port), timeout=1))
    finally:
        for connection in opened:
            connection.close()
        server.server_close()
    assert len(opened) == 40


def test_changing_automatic_writing_from_a_stale_screen_turns_nothing_back_on():
    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        client.call("POST", "/api/ai-keys", {"provider": "gemini", "key": KEY})
        client.call("POST", "/api/authoring", GEMINI_ON)
        status, state = client.call("PATCH", "/api/authoring", dict(GEMINI_ON, auto=False))
        assert (status, state["onboarding"]["authoring_consent"]["auto"]) == (200, False)

        client.call("POST", "/api/authoring", {"provider": "extractive"})
        for auto in (False, True):
            assert client.call("PATCH", "/api/authoring", dict(GEMINI_ON, auto=auto))[0] == 400
        assert client.call("GET", "/api/onboarding")[1]["sends_text"] == ""

        client.call("POST", "/api/authoring", CLAUDE_ON)
        assert client.call("PATCH", "/api/authoring", dict(GEMINI_ON, auto=False))[0] == 400
        assert client.call("GET", "/api/onboarding")[1]["sends_text"] == "claude"

    serve_desktop_with_database(check, MemoryStore(), MemoryStore())


def test_a_database_save_for_a_writer_the_screen_no_longer_shows_is_refused():
    db_store = MemoryStore()

    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        client.call("POST", "/api/authoring", CLAUDE_ON)
        assert client.call("POST", "/api/database", dict(DB_PAYLOAD, provider="gemini"))[0] == 400
        assert db_store.value is None
        assert client.call("POST", "/api/database", dict(DB_PAYLOAD, provider="claude"))[0] == 200

    serve_desktop_with_database(check, MemoryStore(), db_store)


def test_the_phone_listener_does_not_serve_the_pc_settings_route():
    listeners = []

    class Recorded(LoopbackServer):
        def __init__(self, *args):
            super().__init__(*args)
            listeners.append(self)

    plain = SimpleNamespace(wrap_socket=lambda sock, **_: sock)
    with_phone = partial(test_onboarding.serve, device_endpoint=("127.0.0.1", 0, "localhost", plain))

    def check(data, origin, port, secret):
        phone = next(server for server in listeners if server.server_port != port)
        for host in (phone.phone_host, f"127.0.0.1:{port}"):
            conn = http.client.HTTPConnection("127.0.0.1", phone.server_port, timeout=10)
            try:
                conn.request("PATCH", "/api/authoring", headers={"Host": host})
                assert conn.getresponse().status == 405
            finally:
                conn.close()

    with patch("scripts.local_server.LoopbackServer", Recorded), patch.object(test_onboarding, "serve", with_phone):
        serve_desktop(check)
