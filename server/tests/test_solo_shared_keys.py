from __future__ import annotations

import itertools
import json
import sqlite3
from types import SimpleNamespace

import pytest

from realminute import onboarding, solo_setup
from realminute.desktop_ai import AccountKeys, ApiKeys
from realminute.job import JobStore
from realminute.recording.manager import SessionManager
from test_solo_account_keys import (
    KEYS, LEGACY, NO_AI, PATH, SERVER, KeyInstall, job_finished, listing, people,
    seed_revision, transcribe, upload, wait_for,
)
from test_solo_accounts import call, running, turn_sign_in_on

SHARED = "synthetic-shared-key-000"
SHARED_PATH = "/api/ai-keys"
API = {"ai": {"transcription": {"mode": "api", "provider": "gemini", "model": "m"}}}


class SharedInstall(KeyInstall):
    def command(self, *args, **kwargs):
        script = super().command(*args, **kwargs)
        source = script.index(SERVER)
        script[source] = SERVER.replace(
            "from realminute.ai import send", "from realminute.ai import engines, send",
        ).replace(
            "local_server.main()", 'engines.WRITE["claude"] = lambda task, send: VALID_MINUTES_A\nlocal_server.main()',
        ).replace(
            "secret_store.account_store = FileStore",
            'secret_store.shared_store = lambda: FileStore("shared")\nsecret_store.account_store = FileStore',
        ).replace(
            'event("write", headers["x-goog-api-key"])',
            'assert json.loads(body)["store"] is False\n    event("write", headers["x-goog-api-key"])\n'
            '    if (home / "deny-write").exists():\n        return 429, b"{}"',
        )
        return script


def install_shared(tmp_path):
    install = SharedInstall(tmp_path)
    (tmp_path / "secrets").mkdir()
    install.credential("legacy").write_text(LEGACY)
    onboarding.update_onboarding(install.data, API)
    onboarding.set_authoring_consent(install.data, "gemini")
    turn_sign_in_on(install)
    return install


def save_shared(admin):
    assert admin.post(SHARED_PATH, {"provider": "gemini", "key": SHARED})[0] == 200


def setup_shared(admin, *, voice=False):
    save_shared(admin)
    assert admin.post("/api/authoring", {"provider": "gemini", "consent": True})[0] == 200
    if voice:
        assert admin.post("/api/onboarding", API)[0] == 200


def external_events(install):
    return [event for event in install.events() if event[0] == "write" or event[0] == "transcribe" and event[1]]


def shown(person, *, voice=False, write=True):
    menu = listing(person)
    choice = menu["default"] if write else "none"
    writer = next((item for item in menu["choices"] if item["id"] == choice), {})
    result = {"choice": choice, "sends_to": sorted(set(writer.get("sends_to", []) + (menu["voice"] if voice else [])))}
    if writer.get("key_source"):
        result["key_source"] = writer["key_source"]
    if voice and menu.get("voice_key_source"):
        result["voice_key_source"] = menu["voice_key_source"]
    return result


def test_shared_setup_and_staged_use(tmp_path):
    install = install_shared(tmp_path)
    with running(install) as server:
        users = people(install, server)
    revision = seed_revision(install, users["b"])
    with running(install) as server:
        users = people(install, server)
        admin, member, guest = (users[name] for name in ("admin", "b", "guest"))
        assert admin.post(PATH, {"key": KEYS["admin"]})[0] == 200
        assert listing(member)["default"] == "none"
        for user, verb in itertools.product((member, guest), ("GET", "POST", "DELETE")):
            status, _, _ = call(server, verb, SHARED_PATH, {}, cookie=user.cookie, csrf=user.csrf)
            assert status == 403
        save_shared(admin)
        assert listing(member)["default"] == "none"
        assert listing(member)["voice"] == []
        assert admin.post("/api/authoring", {"provider": "gemini", "consent": True})[0] == 200
        assert ["transcribe", SHARED] not in external_events(install)
        for user in users.values():
            assert not listing(user)["voice"]
        job_finished(member, transcribe(member, upload(member)))
        choice = next(item for item in listing(member)["choices"] if item["id"] == "gemini")
        assert choice["name"] == "Gemini (공용 키)"
        assert choice["sends_to"] == ["gemini"]
        assert external_events(install) == []
        press = shown(member)
        assert press["key_source"] == "shared"
        job_finished(member, member.post("/api/meetings/revise", {**revision, "author_choice": press}))
        assert external_events(install) and all(row == ["write", SHARED] for row in external_events(install))
        assert admin.post("/api/onboarding", API)[0] == 200
        assert listing(admin)["voice"] == []
        result = job_finished(member, transcribe(member, upload(member), shown(member, voice=True, write=False)))
        assert result["stage"] == "transcript_completed"
        assert external_events(install)[-1] == ["transcribe", SHARED]
        assert not install.credential("legacy").exists()
        assert json.loads(install.credential(admin.id).read_text())["key"] == KEYS["admin"]


@pytest.mark.parametrize("change", ["add-own", "delete-own", "disable-shared", "delete-shared", "unknown"])
def test_queued_voice_does_not_cross_key_boundary(tmp_path, change):
    install = install_shared(tmp_path)
    with running(install) as server:
        users = people(install, server)
        admin, member = users["admin"], users["b"]
        setup_shared(admin, voice=True)
        if change == "delete-own":
            assert member.post(PATH, {"key": KEYS["b"], "voice": True})[0] == 200
        sid = upload(member)
        pause = tmp_path / "pause"
        pause.touch()
        jobs = JobStore(install.data / "recordings" / "_jobs")
        try:
            reply = transcribe(member, sid, shown(member, voice=True, write=False))
            assert reply[0] == 202, reply[2]
            wait_for((tmp_path / "paused").exists)
            if change == "add-own":
                assert member.post(PATH, {"key": KEYS["b"], "voice": True})[0] == 200
            elif change in ("delete-own", "delete-shared"):
                actor, route = (member, PATH) if change == "delete-own" else (admin, SHARED_PATH)
                status, _, _ = call(server, "DELETE", route, {"provider": "gemini"},
                                    cookie=actor.cookie, csrf=actor.csrf)
                assert status == 200
            elif change == "disable-shared":
                assert admin.post("/api/onboarding", solo_setup.LOCAL_TRANSCRIPTION)[0] == 200
            else:
                job_id = reply[2]["job_id"]
                request = jobs.load(job_id)["request"]
                request.pop("requested_by")
                jobs.update(job_id, request=request)
        finally:
            pause.unlink()
        result = job_finished(member, reply) if change != "unknown" else wait_for(
            lambda: (job := jobs.load(reply[2]["job_id"])) and job["stage"] == "failed" and job)
        assert result["stage"] == "failed", result
        assert "다시" in result["error"]
        assert external_events(install) == []


def test_guest_finish_depends_on_explicit_shared_default(tmp_path):
    install = install_shared(tmp_path)
    with running(install) as server:
        users = people(install, server)
        setup_shared(users["admin"], voice=True)
        sessions = [upload(users["guest"]) for _ in range(4)]
        former = users["b"]
        assert former.post(PATH, {"key": KEYS["b"], "voice": True})[0] == 200
        former_sid = upload(former)
    root = install.data / "recordings"
    jobs = JobStore(root / "_jobs")
    for sid in sessions:
        session = SessionManager(root).get_session_for_write(sid)
        session.author_model = "gemini"
        session.title = "테스트 회의 A"
        session.title_source = "explicit"
        session._save_metadata()
    with running(install) as server:
        users = people(install, server)
        admin, guest = users["admin"], users["guest"]
        menu = listing(guest)
        assert menu["default"] == "gemini" and menu["voice_key_source"] == "shared"
        assert menu["choices"][0]["sends_to"] == ["gemini"]
        assert external_events(install) == []
        status, _, stop = guest.post("/api/meetings/stop", {"session_id": sessions[0], "author_choice": shown(guest, voice=True)})
        assert (status, stop.get("minutes")) == (200, "requested"), stop
        wait_for(lambda: ["transcribe", SHARED] in external_events(install))
        wait_for(lambda: ["write", SHARED] in external_events(install))
        shared_job = wait_for(lambda: (job := jobs.latest(sessions[0], "minutes")) and
                              job["stage"] in ("done", "reviewed", "review_pending", "failed") and job)
        assert shared_job["stage"] != "failed", shared_job.get("error")
        with sqlite3.connect(root / "_auth" / "accounts.sqlite") as db:
            db.execute("UPDATE users SET groups_json = ? WHERE id = ?", ('["guest"]', users["b"].id))
        assert shown(users["b"], voice=True) == NO_AI
        assert users["b"].post("/api/meetings/stop", {"session_id": former_sid, "author_choice": NO_AI})[0] == 200
        assert json.loads(install.credential(users["b"].id).read_text())["key"] == KEYS["b"]
        for sid, change in zip(sessions[1:], ("off", "other", "unset")):
            if change == "off":
                assert admin.post("/api/authoring", {"provider": "gemini", "disconnect": True})[0] == 200
            elif change == "other":
                onboarding.set_authoring_consent(install.data, "gemini")
                onboarding.set_authoring_consent(install.data, "claude")
            else:
                onboarding.set_authoring_consent(install.data, "extractive")
            assert listing(guest)["voice"] == []
            assert guest.post("/api/meetings/stop", {"session_id": sid, "author_choice": shown(guest, voice=True)})[0] == 200
            job = wait_for(lambda: (job := jobs.latest(sid, "minutes")) and
                           job["stage"] in ("transcript_completed", "done", "review_pending", "reviewed", "failed") and job)
            assert job["stage"] != "failed", job.get("error")
        assert external_events(install).count(["transcribe", SHARED]) == 1


class Memory:
    def __init__(self, value=None):
        self.value = value

    def read(self):
        return self.value


@pytest.mark.parametrize("role,own,shared,voice,writes,guest_default", itertools.product(
    ("member", "guest", "blocked"), (False, True), (False, True), (False, True), (False, True), (False, True),
))
def test_key_decision_table(tmp_path, role, own, shared, voice, writes, guest_default):
    saved = json.dumps({"key": KEYS["b"], "voice": voice, "writes": writes}) if own else None
    keys = AccountKeys(lambda account: Memory(saved), lambda account: role == "member")
    if voice:
        onboarding.update_onboarding(tmp_path, API)
    if writes:
        onboarding.set_authoring_consent(tmp_path, "gemini")
        if not guest_default:
            onboarding.set_authoring_consent(tmp_path, "claude")
    app = SimpleNamespace(desktop=True, shared_pc=False, account_role=lambda account: role,
                          keys=ApiKeys(Memory(SHARED if shared else None)), account_keys=keys,
                          args=SimpleNamespace(data=tmp_path))
    selected = solo_setup.gemini_key(app, "synthetic")
    expected = {"blocked": None, "member": "own" if own else "shared" if shared else None,
                "guest": "shared" if shared and not own and writes and guest_default else None}[role]
    assert (selected.source if selected else None) == expected
    if expected:
        assert (selected.key, selected.voice, selected.writes) == (
            KEYS["b"] if expected == "own" else SHARED, voice, writes)


def test_personal_write_rejection_and_changed_source_never_bill_shared(tmp_path):
    install = install_shared(tmp_path)
    with running(install) as server:
        users = people(install, server)
        setup_shared(users["admin"], voice=True)
    revision = seed_revision(install, users["b"])
    with running(install) as server:
        users = people(install, server)
        member = users["b"]
        shared_press = shown(member)
        pause = tmp_path / "pause"
        pause.touch()
        try:
            reply = member.post("/api/meetings/revise", {**revision, "author_choice": shared_press})
            assert reply[0] == 202, reply[2]
            wait_for((tmp_path / "paused").exists)
            assert member.post(PATH, {"key": KEYS["b"]})[0] == 200
        finally:
            pause.unlink()
        result = job_finished(member, reply)
        assert result["stage"] == "failed", result
        assert "다시" in result["error"]
        assert external_events(install) == []
        assert listing(member)["voice"] == []
        assert member.post(PATH, {"writes": False})[0] == 200
        assert member.post("/api/meetings/revise", {**revision, "author_choice": shared_press})[0] == 409
        assert external_events(install) == []
        assert member.post(PATH, {"writes": True})[0] == 200
        (tmp_path / "deny-write").touch()
        personal_press = {**shared_press, "key_source": "own"}
        result = job_finished(member, member.post("/api/meetings/revise", {**revision, "author_choice": personal_press}))
        assert result["stage"] == "failed", result
        assert external_events(install) == [["write", KEYS["b"]]]


def test_generation_payloads_disable_storage(monkeypatch, tmp_path):
    from unittest.mock import MagicMock
    from realminute import caption_translate, transcribe as speech
    from realminute.ai import send
    from realminute.desktop_authoring import write_gemini

    seen = []
    response = {"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": '{"segments":[{"start":"00:00:00","end":"00:00:01","text":"Synthetic speech"}]}'}
    ]}}]}
    wire = json.dumps(response).encode()
    fake_response = MagicMock()
    fake_response.read.return_value = wire
    fake_response.__enter__.return_value = fake_response

    def urlopen(request, **kwargs):
        assert request.full_url.endswith(":generateContent")
        seen.append(json.loads(request.data))
        return fake_response

    def writing(self, method, url, body, headers, *args):
        assert url.endswith(":generateContent")
        seen.append(json.loads(body))
        return 200, wire

    monkeypatch.setattr(speech.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(send.Send, "_external", writing)
    monkeypatch.setattr(speech, "get_audio_duration_sec", lambda path: 2.0)
    client = speech.GeminiTranscribeClient(SHARED)
    monkeypatch.setattr(client, "upload_file", lambda path: {"uri": "https://example.com/synthetic", "name": "test"})
    monkeypatch.setattr(client, "_delete_file", lambda name: None)
    audio = tmp_path / "synthetic.wav"
    client.transcribe(audio)
    response["candidates"][0]["content"]["parts"][0]["text"] = "[00:00] A: Synthetic speech"
    fake_response.read.return_value = json.dumps(response).encode()
    client.transcribe_llm(audio)
    write_gemini(SHARED, "Synthetic instruction", "Synthetic record",
                 send.Send(send.permit("gemini", lambda: True), lambda: False))
    caption_translate.GeminiTextClient(SHARED).translate("Synthetic caption", "ko", source_lang="en")
    assert len(seen) == 4
    assert all(body["store"] is False for body in seen)


def test_gemini_generation_destinations_are_covered_by_payload_test():
    from collections import Counter
    from pathlib import Path

    project = Path(__file__).resolve().parents[2]
    urls = Counter()
    for tree in ("server/src", "connect/src"):
        for path in (project / tree).rglob("*.py"):
            count = path.read_text(encoding="utf-8").count(":generateContent")
            if count:
                urls[path.name] += count
    assert urls == {"desktop_authoring.py": 1, "transcribe.py": 2, "caption_translate.py": 1}


@pytest.mark.parametrize("saved_press", [False, True])
def test_restart_preserves_press_without_using_a_different_key(tmp_path, saved_press):
    install = install_shared(tmp_path)
    with running(install) as server:
        users = people(install, server)
        member = users["b"]
        setup_shared(users["admin"], voice=True)
        sid = upload(member, writer="gemini")
        request = {"requested_by": {"id": member.id}}
        if saved_press:
            request["press"] = shown(member, voice=True)
            assert member.post(PATH, {"key": KEYS["b"], "voice": True})[0] == 200
        assert external_events(install) == []
    root = install.data / "recordings"
    session = SessionManager(root).get_session_for_write(sid)
    session.transcribe_status = "transcribing"
    session._save_metadata()
    jobs = JobStore(root / "_jobs")
    jobs.create("interrupted_synthetic_job", sid, "minutes", request)
    jobs.update("interrupted_synthetic_job", stage="running", owner_pid=2**30, claimed_by=2**30, attempts=1)
    with running(install):
        result = wait_for(lambda: (job := jobs.latest(sid, "minutes")) and
                          job["job_id"] != "interrupted_synthetic_job" and job["stage"] == "failed" and job)
        assert result["request"].get("press") == request.get("press")
        assert result["request"]["requested_by"] == request["requested_by"]
        assert external_events(install) == []


def test_upload_and_reconnect_without_press_never_send(tmp_path):
    install = install_shared(tmp_path)
    with running(install) as server:
        users = people(install, server)
        setup_shared(users["admin"], voice=True)
        member, guest = users["b"], users["guest"]
        upload(member, writer="gemini")
        started = member.post("/api/meetings/start", {"title": "합성 회의", "relay": "cloud"})[2]
        sid = started["session_id"]
        status, _, _ = member.post("/api/meetings/relay-seen", {"session_id": sid, "quiet_sec": 0, "paused": True})
        assert status == 200
        status, _, _ = member.post("/api/meetings/relay-seen", {
            "session_id": sid, "quiet_sec": 0, "paused": False, "relay_resume_id": "c" * 32,
        })
        assert status == 200
        status, _, stop = guest.post("/api/meetings/stop", {"session_id": upload(guest, writer="gemini")})
        assert (status, stop.get("minutes")) == (200, "skipped")
        assert external_events(install) == []


@pytest.mark.parametrize("shared_voice", [True, False])
def test_restart_requires_fresh_press_for_shared_key(tmp_path, monkeypatch, shared_voice):
    original_command = SharedInstall.command
    child_start = 'with Path(argv[1]).open("a") as output:'
    wait_for_interruption = """import time
parent = os.getppid()
waiting = Path(argv[1]).parent / "first-child-waiting"
if not waiting.exists():
    waiting.touch()
    for _ in range(300):
        if os.getppid() != parent:
            sys.exit(0)
        time.sleep(.04)
    sys.exit(1)
"""

    def command(self, *args, **kwargs):
        argv = original_command(self, *args, **kwargs)
        source = argv.index("-c") + 1
        assert argv[source].count(child_start) == 1
        argv[source] = argv[source].replace(child_start, wait_for_interruption + child_start)
        return argv

    monkeypatch.setattr(SharedInstall, "command", command)
    install = install_shared(tmp_path)
    with running(install) as server:
        users = people(install, server)
        setup_shared(users["admin"], voice=shared_voice)
        sid = upload(users["b"], writer="gemini")

    root = install.data / "recordings"
    session = SessionManager(root).get_session_for_write(sid)
    session.title = "테스트 회의 A"
    session.title_source = "explicit"
    session.add_note(0, "합성 메모를 보관합니다.")
    audio, memo = session.effective_audio_path(), session.notes_path
    original_inputs = (audio.read_bytes(), memo.read_bytes())
    jobs = JobStore(root / "_jobs")
    route = "/api/meetings/transcribe"
    request = {"session_id": sid, "force_short": True, "dry_run": False}
    with running(install) as server:
        member = people(install, server)["b"]
        press = shown(member, voice=True)
        assert press["key_source"] == "shared"
        assert press.get("voice_key_source") == ("shared" if shared_voice else None)
        status, _, accepted = member.post(route, {**request, "author_choice": press})
        assert status == 202, accepted
        wait_for((tmp_path / "first-child-waiting").exists)
        job_id = accepted["job_id"]
        original_request = jobs.load(job_id)["request"]
        assert original_request["press"] == press
        assert original_request["requested_by"]["id"] == member.id
        assert json.loads(session.meta_path.read_bytes())["transcribe_status"] == "transcribing"
        assert external_events(install) == []
        server.process.kill()
        assert server.process.wait(timeout=5) < 0

    with running(install) as server:
        member = people(install, server)["b"]
        retry = wait_for(lambda: (job := jobs.latest(sid, "minutes")) and job["job_id"] != job_id
                         and job["stage"] in ("failed", "review_pending", "done") and job)
        assert external_events(install) == []
        assert retry["stage"] == "failed" and "누르기 전에는 외부로 보내지 않습니다." in retry["error"]
        assert retry["request"]["auto_restart_of"] == job_id
        assert retry["request"]["press"] == press
        assert retry["request"]["requested_by"] == original_request["requested_by"]
        assert jobs.load(job_id)["request"] == original_request
        assert (audio.read_bytes(), memo.read_bytes()) == original_inputs

        fresh = member.post(route, {**request, "author_choice": shown(member, voice=True)})
        assert fresh[0] == 202 and fresh[2]["is_new"], fresh[2]
        assert job_finished(member, fresh)["stage"] == "review_pending"
        events = external_events(install)
        assert all(key == SHARED for _, key in events)
        kinds = [kind for kind, _ in events]
        assert kinds.count("transcribe") == int(shared_voice)
        assert "write" in kinds
        assert (audio.read_bytes(), memo.read_bytes()) == original_inputs
