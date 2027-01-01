from __future__ import annotations

import http.client
import itertools
import json
from types import SimpleNamespace

from realminute import desktop_ai, onboarding, solo_setup
from test_solo_account_keys import KEYS, LEGACY, PATH, SERVER, job_finished, listing, people, seed_revision
from test_solo_accounts import DOORS, call, running
from test_solo_shared_keys import (
    API, SHARED, SHARED_PATH, SharedInstall, external_events, install_shared, save_shared, setup_shared,
)

MIGRATE = {"provider": "gemini", "migrate_legacy": True}
REMOVE_LEGACY = {"provider": "gemini", "remove_legacy": True}


def page_body(server, person):
    host, headers = DOORS[person.door]
    origin = f"https://{host}" if host else server.origin
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=15)
    try:
        conn.request("GET", "/", headers={
            "Host": host or server.host, "Origin": origin, "Cookie": person.cookie,
            "X-Requested-With": "XMLHttpRequest", **dict(headers),
        })
        reply = conn.getresponse()
        assert reply.status == 200, reply.status
        return reply.read()
    finally:
        conn.close()


def test_legacy_key_moves_to_shared_only_after_verification(tmp_path):
    install = install_shared(tmp_path)
    with running(install) as server:
        users = people(install, server)
        admin, member = users["admin"], users["b"]
        status, _, state = admin.get(SHARED_PATH)
        assert (status, state["stored"], state["legacy_stored"]) == (200, False, False)
        assert json.loads(install.credential(admin.id).read_text()) == {"key": LEGACY, "voice": True, "writes": True}
        assert not install.credential("legacy").exists()
        for person in (member, users["guest"]):
            assert person.get(SHARED_PATH)[0] == 403
            assert person.post(SHARED_PATH, MIGRATE)[0] == 403
        assert admin.post(SHARED_PATH, MIGRATE)[0] == 400
        assert not install.credential("shared").exists()
        assert listing(member)["default"] == "none"
        assert not listing(member)["voice"]
        assert external_events(install) == []
        save_shared(admin)
        assert admin.post("/api/authoring", {"provider": "gemini", "consent": True})[0] == 200
        assert admin.post("/api/onboarding", API)[0] == 200
        assert external_events(install) == []


class RefusingInstall(SharedInstall):
    def command(self, *args, **kwargs):
        argv = super().command(*args, **kwargs)
        source = next(i for i, arg in enumerate(argv) if "desktop_ai.verify_gemini_key" in arg)
        argv[source] = argv[source].replace(
            'desktop_ai.verify_gemini_key = lambda key: event("verify", key)',
            'def _verify(key):\n'
            '    event("verify", key)\n'
            f'    if key == {LEGACY!r}:\n'
            '        raise desktop_ai.KeyRefused("synthetic refused")\n'
            'desktop_ai.verify_gemini_key = _verify',
        )
        return argv


def test_legacy_key_stays_when_verification_refuses_it(tmp_path):
    install = RefusingInstall(tmp_path)
    (tmp_path / "secrets").mkdir()
    install.credential("legacy").write_text(LEGACY)
    onboarding.update_onboarding(install.data, API)
    onboarding.set_authoring_consent(install.data, "gemini")
    from test_solo_accounts import turn_sign_in_on
    turn_sign_in_on(install)
    with running(install) as server:
        admin = people(install, server)["admin"]
        assert admin.post(SHARED_PATH, MIGRATE)[0] == 400
        assert json.loads(install.credential(admin.id).read_text())["key"] == LEGACY
        assert admin.post(PATH, {"key": LEGACY})[0] == 400
        assert json.loads(install.credential(admin.id).read_text())["key"] == LEGACY
        assert not install.credential("shared").exists()
        assert admin.get(SHARED_PATH)[2]["legacy_stored"] is False
        assert external_events(install) == []


def test_legacy_key_removal_is_explicit_and_preserves_shared_key(tmp_path):
    install = install_shared(tmp_path)
    with running(install) as server:
        users = people(install, server)
        admin, member = users["admin"], users["b"]
        setup_shared(admin, voice=True)
        assert admin.get(SHARED_PATH)[2]["legacy_stored"] is False
        assert admin.post(SHARED_PATH, MIGRATE)[0] == 400
        assert json.loads(install.credential(admin.id).read_text())["key"] == LEGACY
        assert install.credential("shared").read_text() == SHARED
        assert member.get(SHARED_PATH)[0] == 403
        assert call(server, "DELETE", SHARED_PATH, REMOVE_LEGACY,
                    cookie=member.cookie, csrf=member.csrf)[0] == 403
        reply = call(server, "DELETE", SHARED_PATH, REMOVE_LEGACY, cookie=admin.cookie, csrf=admin.csrf)
        assert reply[0] == 200, reply[2]
        assert not install.credential("legacy").exists()
        assert install.credential("shared").read_text() == SHARED
        assert admin.get(SHARED_PATH)[2] == {
            "ok": True, "supported": True, "reason": "", "stored": True, "legacy_stored": False,
        }
        assert external_events(install) == []


def test_personal_key_failure_never_uses_shared_key(tmp_path):
    install = install_shared(tmp_path)
    with running(install) as server:
        created = people(install, server)
    revision = seed_revision(install, created["b"])
    with running(install) as server:
        users = people(install, server)
        admin, member = users["admin"], users["b"]
        setup_shared(admin, voice=True)
        assert member.post(PATH, {"key": KEYS["b"], "voice": True})[0] == 200
        own = {"choice": "gemini", "sends_to": ["gemini"], "key_source": "own", "voice_key_source": "own"}
        (tmp_path / "deny-write").touch()
        result = job_finished(member, member.post("/api/meetings/revise", {**revision, "author_choice": own}))
        assert result["stage"] == "failed", result
        assert external_events(install) == [["write", KEYS["b"]]]
        assert member.get(PATH)[2]["stored"] is True
        assert admin.get(SHARED_PATH)[2]["stored"] is True
        assert listing(member)["voice_key_source"] == "own"


def test_no_member_falls_back_from_failed_personal_key_to_shared(tmp_path):
    saved = json.dumps({"key": KEYS["b"], "voice": False, "writes": False})
    keys = desktop_ai.AccountKeys(lambda account: Memory(saved), lambda account: True)
    app = SimpleNamespace(desktop=True, shared_pc=False, account_role=lambda account: "member",
                          keys=desktop_ai.ApiKeys(Memory(SHARED)), account_keys=keys,
                          args=SimpleNamespace(data=tmp_path))
    onboarding.update_onboarding(tmp_path, API)
    onboarding.set_authoring_consent(tmp_path, "gemini")
    selected = solo_setup.gemini_key(app, "synthetic")
    assert (selected.key, selected.voice, selected.writes, selected.source) == (KEYS["b"], False, False, "own")
    assert solo_setup.transcription_credential(app, "synthetic") is None
    assert solo_setup.authoring_writer(app, "gemini", "synthetic") is None
    for role, own_key in itertools.product(("member", "guest", "blocked"), (False, True)):
        keys = desktop_ai.AccountKeys(
            lambda account: Memory(json.dumps({"key": KEYS["b"], "voice": True, "writes": True})) if own_key else None,
            lambda account: role == "member",
        )
        app.account_keys, app.account_role = keys, lambda account: role
        selected = solo_setup.gemini_key(app, "synthetic")
        expected = ("own" if role == "member" and own_key
                    else "shared" if role in ("member", "guest") and not own_key else None)
        assert (selected.source if selected else None) == expected


def test_personal_key_menu_only_for_signed_in_members(tmp_path):
    install = install_shared(tmp_path)
    with running(install) as server:
        users = people(install, server)
        for name, person in users.items():
            body = page_body(server, person)
            assert (b'data-personal-key="1"' in body) == (name != "guest"), name


class Memory:
    def __init__(self, value=None):
        self.value = value

    def read(self):
        return self.value
