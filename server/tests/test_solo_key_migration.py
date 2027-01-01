import itertools
import json

import pytest

from realminute import onboarding
from test_solo_account_keys import KEYS, LEGACY, PATH, job_finished, listing, people, transcribe, upload
from test_solo_accounts import ADMIN, Person, call, running, turn_sign_in_on
from test_solo_legacy_key import MIGRATE, REMOVE_LEGACY
from test_solo_shared_keys import API, SHARED, SHARED_PATH, SharedInstall, external_events, save_shared, shown


class MigrationInstall(SharedInstall):
    def command(self, *args, **kwargs):
        argv = super().command(*args, **kwargs)
        index = argv.index("-c") + 1
        argv[index] = argv[index].replace("local_server.main()", """
fault = (home / "fault").read_text() if (home / "fault").exists() else ""
secret_store.old_store = lambda: FileStore("old")
def legacy():
    if fault == "open-error":
        raise OSError("unavailable")
    return FileStore("legacy")
secret_store.default_store = legacy
read, write, delete = FileStore.read, FileStore.write, FileStore.delete
def save(self, value):
    if fault == "missing":
        return
    if fault == "write-error":
        raise OSError("unavailable")
    if fault == "wrong-key":
        value = json.dumps({**json.loads(value), "key": "synthetic-wrong-key"})
    write(self, "different" if fault == "different" else value)
def load(self):
    if fault == "read-error" and self.path.name != "legacy" and self.path.exists():
        raise OSError("unavailable")
    return read(self)
def remove(self):
    if fault == "delete-error":
        raise OSError("unavailable")
    if fault != "ignored":
        delete(self)
FileStore.read, FileStore.write, FileStore.delete = load, save, remove
local_server.main()
""")
        return argv


@pytest.fixture
def install(tmp_path):
    (tmp_path / "secrets").mkdir()
    return MigrationInstall(tmp_path)


@pytest.mark.parametrize("voice,writes", itertools.product((False, True), repeat=2))
def test_only_first_admin_inherits_solo_key(install, voice, writes):
    install.credential("legacy").write_text(LEGACY)
    if voice:
        onboarding.update_onboarding(install.data, API)
    if writes:
        onboarding.set_authoring_consent(install.data, "gemini")
    turn_sign_in_on(install)
    with running(install) as server:
        users = people(install, server)
        admin, member = users["admin"], users["b"]
        migrate = admin.post(SHARED_PATH, MIGRATE)[0]
        enable = admin.post("/api/onboarding", API)[0]
        job_finished(member, transcribe(member, upload(member), shown(member, voice=True, write=False)))
        assert external_events(install) == []
        assert (migrate, enable) == (400, 400)
        assert not member.get(PATH)[2]["stored"]
        assert json.loads(install.credential(admin.id).read_text()) == dict(key=LEGACY, voice=voice, writes=writes)
        assert not install.credential("legacy").exists() and not install.credential("shared").exists()
        assert not install.credential("old").exists()
        state = onboarding.load_onboarding(install.data)
        assert state["ai"]["transcription"]["mode"] == "local"
        assert "gemini" not in onboarding.connected_writers(state)
        saved = admin.post(PATH, {"key": KEYS["admin"]})[2]
        assert not saved["voice"] and saved["writes"]


@pytest.mark.parametrize("fault", ["missing", "different", "wrong-key", "read-error", "write-error", "delete-error", "ignored"])
def test_failed_copy_keeps_original_and_recovery_code(install, fault):
    install.credential("legacy").write_text(LEGACY)
    (install.root / "fault").write_text(fault)
    with running(install) as server:
        server.sign_in()
        status, _, reply = call(server, "POST", "/api/access", {"action": "admin", **ADMIN},
                                cookie=server.cookie, csrf=server.csrf)
        assert status == 200 and reply["recovery_code"]
        assert install.credential("legacy").read_text() == LEGACY
        assert reply.get("key_warning") and LEGACY not in json.dumps(reply)
    (install.root / "fault").unlink()
    with running(install) as server:
        admin = Person(server, ADMIN["email"])
        assert admin.get(SHARED_PATH)[2]["legacy_stored"]
        assert install.credential("old").read_text() == LEGACY
        assert not install.credential("legacy").exists()
        assert not install.credential("shared").exists()
        assert admin.get(PATH)[2]["stored"] == (fault in ("delete-error", "ignored"))
        assert admin.post(PATH, {"key": KEYS["admin"]})[0] == 200


@pytest.mark.parametrize("fault", ["open-error", "delete-error", "ignored"])
def test_legacy_removal_requires_confirmed_absence(install, fault):
    turn_sign_in_on(install)
    install.credential("legacy").write_text(LEGACY)
    (install.root / "fault").write_text(fault)
    for failed in (True, False):
        with running(install) as server:
            admin = Person(server, ADMIN["email"])
            status, _, reply = call(server, "DELETE", SHARED_PATH, REMOVE_LEGACY,
                                    cookie=admin.cookie, csrf=admin.csrf)
            if failed:
                assert status == 500
                assert install.credential("legacy").read_text() == LEGACY
                (install.root / "fault").unlink()
            else:
                assert status == 200 and not reply["legacy_stored"]
                assert not any(install.credential(name).exists() for name in ("legacy", "old"))


def test_existing_accounts_cannot_claim_or_share_residual_key(install):
    turn_sign_in_on(install)
    install.credential("legacy").write_text(LEGACY)
    onboarding.update_onboarding(install.data, API)
    onboarding.set_authoring_consent(install.data, "gemini")
    for _ in range(2):
        with running(install) as server:
            users = people(install, server)
            admin, member = users["admin"], users["b"]
            assert admin.post(SHARED_PATH, MIGRATE)[0] == 400
            assert member.post(SHARED_PATH, MIGRATE)[0] == 403
            assert not admin.get(PATH)[2]["stored"] and not member.get(PATH)[2]["stored"]
            assert install.credential("old").read_text() == LEGACY
            assert not install.credential("legacy").exists()
            assert not install.credential("shared").exists()
            assert not listing(member)["voice"]
            assert install.events() == []
    with running(install) as server:
        users = people(install, server)
        admin, member = users["admin"], users["b"]
        save_shared(admin)
        assert not listing(member)["voice"] and listing(member)["default"] == "none"
        assert call(server, "DELETE", SHARED_PATH, REMOVE_LEGACY, cookie=admin.cookie, csrf=admin.csrf)[0] == 200
        assert install.credential("shared").read_text() == SHARED
        assert not install.credential("old").exists()
