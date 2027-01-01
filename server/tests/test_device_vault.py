from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import shutil

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization

from realminute import data_backup, fileio, vault
from realminute.accounts import AccountStore
from realminute.data_backup import BackupError
from realminute.personal_devices import PersonalDevices
import test_data_backup
from test_data_backup import KEY, everything, raw, setup

restic = test_data_backup.restic

SYNTHETIC_KEY = "synthetic-identity-key-bytes-not-a-real-key\n"


class Handler:
    command = "GET"
    client_address = ("127.0.0.1", 0)

    def __init__(self, body=None, session=None):
        self.body = body
        self.headers = {} if session is None else {
            "X-Device-Id": session["device_id"], "Authorization": "Bearer " + session["session_token"]}
        self.status = 0
        self.result = None

    def _meet_write_allowed(self):
        return True

    def _meet_read_json(self, _limit):
        return self.body

    def _write_json(self, status, payload):
        self.status, self.result = status, payload


def _pair(dev):
    dev.leaf_cert_pin = "a" * 64
    pub = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo).hex()
    h = Handler({"code": dev.issue_pairing_code()["code"], "device_pub": pub, "client_nonce": "b" * 32})
    dev.pair(h)
    assert h.status == 200 and h.result["pc_id"] == dev.pc_id
    return h.result


def _auth(dev, session, expected):
    h = Handler(session=session)
    dev.route(h, "/recordings", {})
    assert h.status == expected
    h = Handler({"device_id": session["device_id"], "client_nonce": "c" * 32})
    dev.leaf_cert_pin = "a" * 64
    dev.auth_challenge(h)
    assert h.status == expected
    return h


def _accounts(data, token, original):
    store = AccountStore(data / "recordings/_auth")
    try:
        assert (store.resolve_session(token) is not None) == original
    finally:
        store.close()


def _seed(data, *, legacy_key=False):
    (data / "recordings/demo/attachments").mkdir(parents=True)
    (data / "recordings/demo/minutes.txt").write_text("synthetic minutes")
    (data / "recordings/demo/attachments/pc-identity.json").write_text("synthetic attachment")
    (data / "recordings/demo/attachments/paired-devices.json").write_text("synthetic attachment")
    (data / "pc-only.json").write_text('["private-demo"]')
    store = AccountStore(data / "recordings/_auth")
    try:
        user = store.bootstrap_admin("owner@example.com", "Demo Owner", "Example-only-passphrase-234!")
        _, token = store.create_session(user)
        store.create_reset_token(user["id"], user["id"])
    finally:
        store.close()
    if legacy_key:
        (data / vault.LEGACY_IDENTITY).write_text(SYNTHETIC_KEY)
        (data / "pc-identity.json.ABCDEF12.tmp").write_text(SYNTHETIC_KEY)
    return token


def test_backup_input_allowlist_keeps_keys_and_temps_out_with_a_literal_backslash_folder(tmp_path, restic):
    data, dest = setup(tmp_path, restic)
    folder = data / r"demo\branch"
    folder.mkdir()
    (folder / "note.txt").write_text("synthetic note")
    token = _seed(data)
    (data / "recordings/_upload_staging").mkdir()
    (data / "recordings/_upload_staging/part").write_text("synthetic partial")
    (data / "source_search").mkdir()
    (data / "source_search/index").write_text("synthetic index")
    (data / "backup-purge.txt").write_text("synthetic purge")
    (data / "backup-key").write_text("synthetic ignored key")

    dev = PersonalDevices(data, None)
    assert dev.policy_ok
    _pair(dev)
    (data / vault.LEGACY_IDENTITY).write_text(SYNTHETIC_KEY)
    (data / "pc-identity.json.ABCDEF12.tmp").write_text(SYNTHETIC_KEY)
    (data / vault.LEGACY_DEVICES).write_text('{"devices": {"stale": {"revoked": false}}}')
    staging, _ = data_backup._allowed_tree(data)
    try:
        assert not [p.name for p in staging.iterdir()
                    if p.name in (vault.LEGACY_IDENTITY, vault.LEGACY_DEVICES, vault.POINTER)
                    or vault.LEGACY_TEMP.fullmatch(p.name)
                    or p.name in ("lock", "backup.json", "source_search", "backup-purge.txt", "backup-key")]
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    assert data_backup.run(data, key=KEY, restic=restic).complete

    bodies = [body for _, body in everything(restic, dest) if body]
    assert SYNTHETIC_KEY.encode() not in b"".join(bodies)
    assert dev._pc_priv_pem.encode() not in b"".join(bodies)
    if restic == os.environ.get("REALMINUTE_TEST_RESTIC"):
        listing = [json.loads(line).get("path", "")
                   for line in raw(restic, dest, "ls", "--json", "latest").decode().splitlines() if line.strip()]
        assert "/" + r"demo\branch/note.txt" in listing
        names = {p.rsplit("/", 1)[-1] for p in listing}
        assert vault.POINTER not in names and "pc-identity.json.ABCDEF12.tmp" not in names
        assert not any(p.endswith("source_search/index") or p.endswith("_upload_staging/part") for p in listing)
    target = tmp_path / "restored"
    data_backup.restore(dest, KEY, target, restic=restic)
    assert (target / r"demo\branch/note.txt").read_text() == "synthetic note"
    assert (target / "recordings/demo/attachments/pc-identity.json").read_text() == "synthetic attachment"
    assert (target / "recordings/demo/attachments/paired-devices.json").read_text() == "synthetic attachment"
    assert not (target / vault.LEGACY_IDENTITY).exists()
    _accounts(target, token, False)


def test_restore_allocates_a_new_vault_and_ignores_rolled_back_identity(tmp_path, restic):
    pytest.importorskip("cryptography")
    data, dest = setup(tmp_path, restic)
    token = _seed(data)
    dev = PersonalDevices(data, None)
    dev.set_listener_enabled(True)
    old = _pair(dev)
    assert dev.devices_state["uploads"] == {}
    dev._remember_upload("01234567-89ab-cdef-0123-456789abcdef", "cd" * 32, "synthetic-session")
    assert data_backup.run(data, key=KEY, restic=restic).complete

    target = tmp_path / "restored"
    data_backup.restore(dest, KEY, target, restic=restic)
    assert (target / "recordings/demo/minutes.txt").read_text() == "synthetic minutes"
    _accounts(target, token, False)

    (target / vault.LEGACY_IDENTITY).write_text(dev._pc_priv_pem)
    (target / vault.LEGACY_DEVICES).write_text(json.dumps({
        "version": 2, "pc_id": dev.pc_id, "listener_enabled": True,
        "devices": {old["device_id"]: {
            "device_id": old["device_id"], "revoked": False, "account_scope": old["account_scope"],
            "device_pub": "04", "session_token_hash": "a" * 64, "session_expires_at": 2 ** 40}},
        "uploads": {}}))
    restored = PersonalDevices(target, None)
    assert restored.policy_ok and restored.vault_id != dev.vault_id
    assert restored.pc_id != dev.pc_id and not restored._pc_priv_pem
    assert not restored.has_paired() and not restored.listener_enabled
    assert restored.devices_state["uploads"]["01234567-89ab-cdef-0123-456789abcdef"]["session_id"] == "synthetic-session"
    _auth(restored, old, 401)
    denied = Handler({"device_id": old["device_id"], "server_nonce": "e" * 64, "device_sig": "00"})
    restored.auth_token(denied)
    assert denied.status == 401
    _auth(dev, old, 200)


def test_original_pc_migrates_once_and_keeps_its_connection(tmp_path):
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec as ec_mod

    data = tmp_path / "original"
    data.mkdir()
    ident = ec_mod.generate_private_key(ec_mod.SECP256R1())
    spki = ident.public_key().public_bytes(ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo).hex()
    pc_id, pin = "a" * 32, vault.pin_for_spki(spki)
    pem = ident.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()).decode()
    (data / vault.LEGACY_IDENTITY).write_text(json.dumps({
        "version": 2, "pc_id": pc_id, "pc_pin": pin, "private_key_pem": pem,
        "public_key_spki_der_hex": spki}))
    uploads = {"01234567-89ab-cdef-0123-456789abcdef": {
        "account_scope": "cd" * 32, "session_id": "synthetic-session", "pc_only": False}}
    (data / vault.LEGACY_DEVICES).write_text(json.dumps({
        "version": 2, "pc_id": pc_id, "listener_enabled": True,
        "devices": {"b" * 32: {
            "device_id": "b" * 32, "revoked": False, "account_scope": "cd" * 32, "device_pub": "04",
            "session_token_hash": "e" * 64, "session_expires_at": 2 ** 40}},
        "uploads": uploads}))

    dev = PersonalDevices(data, None)
    assert dev.policy_ok and dev.pc_id == pc_id and dev.pc_pin == pin and dev.listener_enabled
    assert dev.devices_state["uploads"] == uploads
    assert not (data / vault.LEGACY_IDENTITY).exists() and not (data / vault.LEGACY_DEVICES).exists()
    assert vault.read_id(data) == dev.vault_id
    reboot = PersonalDevices(data, None)
    assert reboot.policy_ok and reboot.pc_id == pc_id and reboot.pc_pin == pin
    assert not reboot.devices_state["devices"]["b" * 32]["revoked"]
    assert reboot.devices_state["uploads"] == uploads


@pytest.mark.parametrize("retry_first", [True, False])
def test_ensp_c_converges_on_first_use_and_restored_copy(tmp_path, monkeypatch, retry_first):
    pytest.importorskip("cryptography")
    for initial in (False, True):
        data = tmp_path / ("restored" if initial else "first-use")
        live = PersonalDevices(data, None)
        if initial:
            _pair(live)
            vault.save(live.vault_id, vault.new_state(live.vault_id))
        original = fileio._replace
        target = None

        def no_space(src, dst):
            if target is not None and Path(dst) == target:
                raise OSError(errno.ENOSPC, "synthetic storage condition")
            return original(src, dst)

        monkeypatch.setattr(fileio, "_replace", no_space)
        restored = PersonalDevices(data, None)
        target = restored.devices_path
        with pytest.raises(OSError):
            restored._ensure_identity()
        assert not vault.load(data)["private_key_pem"]
        monkeypatch.undo()
        if retry_first:
            restored._ensure_identity()
        assert restored.policy_ok
        assert restored.devices_state["pc_id"] == restored.pc_id
        session = _pair(restored)
        reboot = PersonalDevices(data, None)
        assert reboot.policy_ok and reboot.pc_pin == restored.pc_pin
        _auth(reboot, session, 200)


def test_disabled_exclusion_is_detected(tmp_path, monkeypatch, restic):
    data, _ = setup(tmp_path, restic)
    identity_name = vault.LEGACY_IDENTITY
    (data / identity_name).write_text(SYNTHETIC_KEY)
    staging, _ = data_backup._allowed_tree(data)
    try:
        assert not (staging / identity_name).exists()
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    monkeypatch.setattr(data_backup, "_NOT_BACKED_UP", ())
    with pytest.raises(BackupError):
        data_backup._allowed_tree(data)
    monkeypatch.setattr(data_backup.vault, "LEGACY_IDENTITY", "not-the-identity-file")
    staging, _ = data_backup._allowed_tree(data)
    try:
        assert (staging / identity_name).read_text() == SYNTHETIC_KEY
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def test_symlink_to_vault_identity_is_refused(tmp_path, restic):
    data, _ = setup(tmp_path, restic)
    (data / "linked.txt").symlink_to(vault.vault_root() / "vault.json")
    with pytest.raises(BackupError):
        data_backup._allowed_tree(data)


def _legacy_pair(data):
    devices = PersonalDevices(data, None)
    devices.set_listener_enabled(True)
    session = _pair(devices)
    state = devices.devices_state
    identity = {key: state[key] for key in ("pc_id", "pc_pin", "private_key_pem", "public_key_spki_der_hex")}
    listing = {key: state[key] for key in ("pc_id", "devices", "listener_enabled")}
    (data / vault.LEGACY_IDENTITY).write_text(json.dumps({"version": 2, **identity}))
    (data / vault.LEGACY_DEVICES).write_text(json.dumps({"version": 2, **listing}))
    (data / vault.POINTER).unlink()
    return session


@pytest.mark.skipif(os.name == "nt", reason="absolute daily snapshots use a POSIX directory descriptor")
def test_manual_restore_resets_devices_at_absolute_daily_root(tmp_path):
    restic = os.environ.get("REALMINUTE_TEST_RESTIC")
    if not restic:
        pytest.skip("REALMINUTE_TEST_RESTIC is not set")
    data, dest = setup(tmp_path, restic)
    old = _legacy_pair(data)
    raw(restic, dest, "backup", str(data), "--tag", "realminute-absolute-source")
    source = PersonalDevices(data, None)
    assert source.revoke_device(old["device_id"])
    target = tmp_path / "restored"
    data_backup.restore(dest, KEY, target, restic=restic)
    actual = target / data.relative_to("/")
    assert (actual / "account.json").is_file()
    assert not (actual / vault.LEGACY_IDENTITY).exists()
    restored = PersonalDevices(actual, None)
    assert not restored.listener_enabled
    _auth(restored, old, 401)


@pytest.mark.parametrize("missing", [True, False])
def test_unverified_original_never_enables_devices_or_removes_files(tmp_path, missing):
    data = tmp_path / "original"
    old = _legacy_pair(data)
    identity = data / vault.LEGACY_IDENTITY
    if missing:
        identity.unlink()
    else:
        other = PersonalDevices(tmp_path / "other", None)
        other.issue_pairing_code()
        record = json.loads(identity.read_text())
        record["private_key_pem"] = other._pc_priv_pem
        identity.write_text(json.dumps(record))
    before = {p.name: p.read_bytes() for p in data.iterdir()}
    reopened = PersonalDevices(data, None)
    assert not reopened.policy_ok and not reopened.listener_enabled
    _auth(reopened, old, 503)
    assert {p.name: p.read_bytes() for p in data.iterdir()} == before


@pytest.mark.parametrize("name", [vault.STATE, vault.POINTER])
def test_retry_after_first_vault_write_fails(tmp_path, name, monkeypatch):
    from test_personal_devices_rm2 import _FakeHandler

    replace = fileio._replace

    def no_space(src, dst):
        if Path(dst).name == name:
            raise OSError(errno.ENOSPC, "synthetic storage condition")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(fileio, "_replace", no_space)
        devices = PersonalDevices(tmp_path, None)
        assert not devices.policy_ok
    handler = _FakeHandler(body={"action": "enable"})
    devices.manage(handler)
    assert handler.status == 200
    assert PersonalDevices(tmp_path, None).listener_enabled


@pytest.mark.parametrize("name", [vault.STATE, "pc-identity.json.1234.tmp", "backup-key", vault.LEGACY_DEVICES])
def test_reject_protected_hard_links(tmp_path, name):
    data = tmp_path / "original"
    dev = PersonalDevices(data, None)
    _pair(dev)
    source = dev.devices_path if name == vault.STATE else data / name
    if name != vault.STATE:
        source.write_text(SYNTHETIC_KEY)
    alias = data / "recordings/demo/note"
    alias.parent.mkdir(parents=True)
    os.link(source, alias)
    with pytest.raises(BackupError):
        data_backup._allowed_tree(data)


def test_legacy_cleanup_cannot_turn_a_linked_key_into_an_attachment(tmp_path):
    data = tmp_path / "original"
    _legacy_pair(data)
    alias = data / "recordings/demo/attachment"
    alias.parent.mkdir(parents=True)
    os.link(data / vault.LEGACY_IDENTITY, alias)
    PersonalDevices(data, None)
    with pytest.raises(BackupError):
        data_backup._allowed_tree(data)


def test_secret_replacement_cannot_leave_a_detached_key_in_a_meeting(tmp_path):
    data = tmp_path / "original"
    dev = PersonalDevices(data, None)
    _pair(dev)
    alias = data / "recordings/demo/attachment"
    alias.parent.mkdir(parents=True)
    os.link(dev.devices_path, alias)
    with pytest.raises(ValueError):
        dev.set_listener_enabled(True)
    assert not dev.listener_enabled
    with pytest.raises(BackupError):
        data_backup._allowed_tree(data)


def test_missing_staging_tree_does_not_lose_uploads_or_copy_extra_fields(tmp_path):
    data = tmp_path / "original"
    dev = PersonalDevices(data, None)
    key = "00000000-0000-0000-0000-000000000000"
    dev._remember_upload(key, "cd" * 32, "synthetic-session")
    expected = dev.devices_state["uploads"]
    state = vault.load(data)
    state["uploads"][key]["unexpected"] = SYNTHETIC_KEY
    vault.save(dev.vault_id, state)
    for name in ("backup-key.1234.tmp", "paired-devices.json.1234.tmp"):
        (data / name).write_text(SYNTHETIC_KEY)
    stage, _ = data_backup._allowed_tree(data)
    shutil.rmtree(stage)
    stage, _ = data_backup._allowed_tree(data)
    assert {p.name for p in stage.iterdir()} == {vault.LEGACY_DEVICES}
    assert json.loads((stage / vault.LEGACY_DEVICES).read_text())["uploads"] == expected


def test_failed_copy_of_only_file_never_reports_success(tmp_path, restic, monkeypatch):
    data, _ = setup(tmp_path, restic)

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "synthetic storage condition")

    monkeypatch.setattr(shutil, "copy2", full)
    assert not data_backup.run(data, key=KEY, restic=restic).complete
    assert not data_backup.status(data)["last_success"]


def test_purge_without_shared_history_erases_staged_audio_and_metadata(tmp_path, restic):
    data, _ = setup(tmp_path, restic)
    audio = data / "recordings/private-demo/audio.webm"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"synthetic recording")
    assert data_backup.run(data, key=KEY, restic=restic).complete
    stage, _, meta = data_backup._staging_paths(data)
    shutil.rmtree(audio.parent)
    data_backup.purge(data, "private-demo", key=KEY, restic=restic)
    assert not (stage / audio.relative_to(data)).exists()
    assert not meta.exists() or "private-demo" not in meta.read_text()


def test_purge_after_reopening_the_same_folder_with_different_case(tmp_path, restic):
    data, _ = setup(tmp_path, restic)
    reopened = data.with_name(data.name.upper())
    if not reopened.exists() or not reopened.samefile(data):
        pytest.skip("requires a case-insensitive filesystem")
    audio = data / "recordings/private-demo/audio.webm"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"synthetic recording")
    assert data_backup.run(data, key=KEY, restic=restic).complete
    first, _, meta = data_backup._staging_paths(data)
    assert (first / audio.relative_to(data)).read_bytes() == audio.read_bytes()
    assert "private-demo" in meta.read_text()
    assert data_backup.run(reopened, key=KEY, restic=restic).complete
    second, _, other_meta = data_backup._staging_paths(reopened)
    shutil.rmtree(audio.parent)
    data_backup.purge(reopened, "private-demo", key=KEY, restic=restic)
    assert not [path for path in (first, meta, second, other_meta) if path.exists()]
