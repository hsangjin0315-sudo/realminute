from __future__ import annotations

import http.client
import json
import os
import shutil
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

import pytest

from realminute import backup_service, data_backup
from realminute.accounts import AccountStore
from realminute.personal_devices import PersonalDevices
from test_data_backup import KEY, restic, setup  # noqa: F401
from test_solo_contract import PASSWORD, XHR, send, signed_in

PHONE = "ab" * 16


def pair(data, *, revoked):
    record = {"device_id": PHONE, "revoked": revoked, "revoked_at": 0, "paired_at": 1,
              "account_scope": "cd" * 32, "device_pub": "04"}
    (data / "paired-devices.json").write_text(json.dumps(
        {"version": 2, "pc_id": "", "listener_enabled": True, "devices": {PHONE: record}, "uploads": {}}))


def browser_session(data):
    store = AccountStore(data / "recordings/_auth")
    admin = store.bootstrap_admin("owner@example.com", "Demo Owner", PASSWORD)
    _, token = store.create_session(admin)
    store.close()
    return token


def poster(server):
    def post(path, body, content=None):
        # A real restic derives its key on every call, so erasing outlasts the usual request timeout.
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=300)
        try:
            status, _, reply = send(
                conn, "POST", path, content or json.dumps(body).encode(),
                [XHR, ("Origin", server.origin), ("Content-Type", "audio/webm" if content else "application/json")],
                server.host, server.cookie)
        finally:
            conn.close()
        return status, json.loads(reply)

    return post


def assert_nobody_is_connected(restored, token, home=None):
    with patch.dict(os.environ, {"HOME": str(home)} if home is not None else {}):
        devices = PersonalDevices(restored, backend=None)
    assert devices.policy_ok and not devices.has_paired() and not devices.listener_enabled
    store = AccountStore(restored / "recordings/_auth")
    try:
        assert store.resolve_session(token) is None
    finally:
        store.close()


def test_a_restored_copy_does_not_reconnect_what_was_cut_off_later(tmp_path, restic):  # noqa: F811
    data, dest = setup(tmp_path, restic)
    (data / "recordings").mkdir()
    pair(data, revoked=False)
    token = browser_session(data)
    assert data_backup.run(data, key=KEY, restic=restic).complete
    pair(data, revoked=True)

    data_backup.restore(dest, KEY, tmp_path / "restored", restic=restic)

    assert_nobody_is_connected(tmp_path / "restored", token)


def test_attachments_named_like_the_link_files_are_restored_as_they_are(tmp_path, restic):  # noqa: F811
    data, dest = setup(tmp_path, restic)
    attachments = data / "recordings/meeting/attachments"
    attachments.mkdir(parents=True)
    names = ("paired-devices.json", "accounts.sqlite")
    for name in names:
        (attachments / name).write_bytes(b"synthetic attachment")
    pair(data, revoked=False)
    token = browser_session(data)
    team = AccountStore(data / "_auth")
    _, team_token = team.create_session(team.bootstrap_admin("owner@example.com", "Demo Owner", PASSWORD))
    team.close()
    assert data_backup.run(data, key=KEY, restic=restic).complete

    data_backup.restore(dest, KEY, tmp_path / "restored", restic=restic)

    for name in names:
        assert (tmp_path / "restored/recordings/meeting/attachments" / name).read_bytes() == b"synthetic attachment"
    assert_nobody_is_connected(tmp_path / "restored", token)
    team = AccountStore(tmp_path / "restored/_auth")
    assert team.resolve_session(team_token) is None
    team.close()


def meeting_with_spare(post, title):
    base = {"title": title, "mime_type": "audio/webm", "recording_started_at": "2026-10-23T10:00:00+09:00",
            "time_zone": "Asia/Seoul"}
    status, main = post("/api/meetings/start", base)
    assert status == 200, main
    status, spare = post("/api/meetings/start", {**base, "backup_of": main["session_id"]})
    assert status == 200, spare
    for sid in (spare["session_id"], main["session_id"]):
        status, reply = post("/api/meetings/chunk?" + urlencode({"session_id": sid, "seq": 0}),
                             None, b"\x1a\x45\xdf\xa3" + bytes(40))
        assert status == 200, reply
        status, reply = post("/api/meetings/stop", {"session_id": sid, "chunk_total": 1})
        assert status == 200, reply
    return main["session_id"], spare["session_id"]


@pytest.mark.skipif(not os.environ.get("REALMINUTE_TEST_RESTIC"), reason="REALMINUTE_TEST_RESTIC is not set")
def test_a_trashed_meeting_with_a_spare_is_erased_after_a_stop_between_two_snapshots(tmp_path):
    stop, dest, old = tmp_path / "stop", tmp_path / "backup", tmp_path / "old-snapshots"
    real = os.environ["REALMINUTE_TEST_RESTIC"]
    wrapper = tmp_path / "restic-wrapper"
    # What a power cut leaves once rewrite has saved the new snapshots and not yet removed the old ones.
    wrapper.write_text(f"""#!/bin/sh
case " $* " in *" rewrite "*) [ -e '{stop}' ] && {{
  cp -R '{dest}/snapshots' '{old}'; '{real}' "$@" >/dev/null; cp -n '{old}'/* '{dest}/snapshots/'; exit 1; }} ;; esac
exec '{real}' "$@"
""")
    wrapper.chmod(0o700)
    with signed_in(tmp_path, False, env={"REALMINUTE_RESTIC": str(wrapper)}) as server:
        data = tmp_path / "data"
        post = poster(server)
        sid, spare = meeting_with_spare(post, "합성 회의")
        other, other_spare = meeting_with_spare(post, "다른 합성 회의")

        def kept():
            return {p.relative_to(data).as_posix(): p.read_bytes() for p in (data / "recordings").rglob("*")
                    if p.is_file() and (f"/{other}/" in p.as_posix() or f"/{other_spare}/" in p.as_posix())}

        def act(action, **fields):
            status, reply = post("/api/backup", {"action": action, **fields})
            assert status == 200, reply
            return reply

        act("setup", dest=str(dest), daily_at="00:00", key=KEY)
        act("run")
        status, deleted = post("/api/meetings/delete", {"session_id": sid, "confirm_title": "합성 회의"})
        assert status == 200, deleted
        before = kept()
        assert any(other_spare in name for name in before)

        stop.touch()
        status, failed = post("/api/backup", {"action": "purge", "meeting_id": sid, "confirm": sid})
        assert (status, failed["status"]["pending_delete"]) == (409, sid), failed
        assert len(list((dest / "snapshots").iterdir())) > len(list(old.iterdir()))
        stop.unlink()

        assert not act("purge", meeting_id=sid, confirm=sid)["status"]["pending_delete"]
        assert act("run")["outcome"] == "already-completed"
        snapshot, = server.get_json("/api/backup?view=snapshots")["snapshots"]
        act("restore", snapshot=snapshot["id"], target=str(tmp_path / "after"))
        for root in (data, tmp_path / "after"):
            assert not [p for p in (root / "recordings").rglob("*") if sid in p.name or spare in p.name]
        assert list((tmp_path / "after").rglob(f"{other_spare}/metadata.json"))
        assert kept() == before


def test_a_spare_still_recording_is_not_erased(tmp_path):
    spare = SimpleNamespace(session_id="spare", backup_of="meeting", status="recording")
    erased = []
    backend = SimpleNamespace(
        recordings_dir=tmp_path,
        session_manager=SimpleNamespace(get_session=lambda sid: None, sessions={}),
        backup_manager=SimpleNamespace(sessions={"spare": spare}, delete_session=erased.append),
        job_store=SimpleNamespace(has_active=lambda stages: False), purge_trashed=erased.append)
    service = backup_service.BackupService(tmp_path, restic="unused", backend=lambda: backend,
                                           keys=SimpleNamespace(read=lambda: KEY))
    with pytest.raises(data_backup.BackupError, match="예비 녹음"):
        service.purge("meeting")
    assert not erased and not service.state()["pending_delete"]


@pytest.mark.skipif(not os.environ.get("REALMINUTE_TEST_RESTIC"), reason="REALMINUTE_TEST_RESTIC is not set")
def test_the_screen_sets_up_runs_restores_and_erases(tmp_path):
    broken, restic_failing_rewrite = tmp_path / "rewrite-fails", tmp_path / "restic-wrapper"
    restic_failing_rewrite.write_text(f"""#!/bin/sh
case " $* " in *" rewrite "*) [ -e '{broken}' ] && exit 1 ;; esac
exec '{os.environ["REALMINUTE_TEST_RESTIC"]}' "$@"
""")
    restic_failing_rewrite.chmod(0o700)
    env = {"REALMINUTE_RESTIC": str(restic_failing_rewrite)}
    with signed_in(tmp_path, False, env=env) as server:
        data, dest = tmp_path / "data", tmp_path / "backup"

        post = poster(server)

        def act(action, **fields):
            status, reply = post("/api/backup", {"action": action, **fields})
            assert status == 200, reply
            return reply

        pair(data, revoked=False)
        token = browser_session(data)
        status, uploaded = post("/api/meetings/upload?" + urlencode({"title": "합성 회의", "mime_type": "audio/webm"}),
                                None, b"synthetic")
        assert status == 200, uploaded
        sid = uploaded["session_id"]
        status, stopped = post("/api/meetings/stop", {"session_id": sid})
        assert status == 200, stopped

        assert act("setup", dest=str(dest), daily_at="00:00", key=KEY)["status"]["configured"]
        assert act("run")["outcome"] == "completed"
        pair(data, revoked=True)
        first, = server.get_json("/api/backup?view=snapshots")["snapshots"]

        act("restore", snapshot=first["id"], target=str(tmp_path / "before"))
        assert list((tmp_path / "before/recordings").glob(f"{sid}*/metadata.json"))
        assert_nobody_is_connected(tmp_path / "before", token, home=tmp_path / "home")

        status, deleted = post("/api/meetings/delete", {"session_id": sid, "confirm_title": "합성 회의"})
        assert status == 200, deleted
        row, = server.get_json("/api/backup?view=meetings")["meetings"]
        assert (row["id"], row["in_trash"]) == (sid, True)
        shutil.rmtree(data / "recordings/_trash")
        row, = server.get_json("/api/backup?view=meetings")["meetings"]
        assert (row["id"], row["title"], row["in_trash"]) == (sid, "합성 회의", False)

        status, refused = post("/api/backup", {"action": "purge", "meeting_id": sid})
        assert status == 409, refused
        assert server.get_json("/api/backup?view=meetings")["meetings"]

        broken.touch()
        status, failed = post("/api/backup", {"action": "purge", "meeting_id": sid, "confirm": sid})
        assert (status, failed["status"]["pending_delete"]) == (409, sid), failed
        status, held = post("/api/backup", {"action": "restore", "snapshot": first["id"],
                                            "target": str(tmp_path / "held")})
        assert status == 409 and not (tmp_path / "held").exists(), held
        status, other = post("/api/backup", {"action": "purge", "meeting_id": "other", "confirm": "other"})
        assert (status, other["status"]["pending_delete"]) == (409, sid), other
        broken.unlink()
        assert not act("purge", meeting_id=sid, confirm=sid)["status"]["pending_delete"]
        assert server.get_json("/api/backup?view=meetings")["meetings"] == []
        assert not list((data / "recordings").rglob(f"*{sid}*"))
        kept, = server.get_json("/api/backup?view=snapshots")["snapshots"]
        act("restore", snapshot=kept["id"], target=str(tmp_path / "after"))
        assert not list((tmp_path / "after").rglob(f"*{sid}*"))
        assert act("run")["outcome"] == "already-completed"
