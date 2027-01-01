import datetime
import itertools
import json
import unittest
from unittest import mock
from urllib.parse import quote

import pytest

import test_access
from meet_http import meet_http
from realminute import web
from realminute.recording import RecordingServer, SessionManager
from realminute.recording import backup_merge
from realminute.recording import session as recording_session
from synthetic_gap_audio import synthetic_webm_chunks
from test_access_projects import BEFORE, MINHO, SEOJIN, YUNA, ProjectAccessTest as _ProjectAccess
from test_web import _Host

CHUNKS = synthetic_webm_chunks(8)
CHANGES = {
    "cut": lambda data: data[:37],
    "last byte": lambda data: data[:-1] + bytes([data[-1] ^ 1]),
    "empty": lambda data: b"",
}


class Meeting:
    def __init__(self, backend, call):
        self.backend, self.call = backend, call
        self.session = backend.session_manager.create_session(title="조각 회의", project="데모")

    def send(self, seq):
        return self.call(
            "POST", f"/api/meetings/chunk?session_id={quote(self.session.session_id)}&seq={seq}", CHUNKS[seq])

    def stop(self, total, **extra):
        return self.call("POST", "/api/meetings/stop", {
            "session_id": self.session.session_id, "chunk_total": total, "chunk_produced": total,
            "duration_seconds": float(total), **extra})

    def receive_late_chunk_after_damage(self, total, damaged, change="last byte", missing=()):
        first = min((*damaged, *missing))
        late = first - 1
        for seq in range(total):
            if seq != late and seq not in missing:
                assert self.send(seq)[0] == 200
        for seq in damaged:
            self.part(seq).write_bytes(CHANGES[change](CHUNKS[seq]))
        if late >= 0:
            assert self.send(late)[0] == 200

    def part(self, seq):
        return self.session._chunk_part_path(seq)

    def kept(self):
        return {path.name: path.read_bytes() for path in sorted(self.session.chunk_parts_dir.glob("*.part"))}

    def restart(self):
        self.backend.session_manager = SessionManager(base_dir=self.backend.session_manager.base_dir)
        self.session = self.backend.session_manager.get_session(self.session.session_id)

    def transcribe_block(self):
        return _Host._meet_transcribe_blocked(object.__new__(_Host), self.session)

    def gap_issue(self):
        return next((i for i in self.session.recording_issues if i["kind"] == "audio_gap"), None)


@pytest.fixture
def meeting(tmp_path):
    server = RecordingServer("127.0.0.1", 0, tmp_path, bind=False)
    try:
        with meet_http(server) as call:
            yield Meeting(server, call)
    finally:
        server.shutdown()


@pytest.mark.parametrize("change", CHANGES)
def test_a_damaged_part_is_told_with_its_place_and_nothing_finishes_unconfirmed(meeting, change):
    meeting.receive_late_chunk_after_damage(8, [3], change)
    kept = meeting.kept()

    for extra in ({}, {"unrecoverable_chunks": [3]}, {"unrecoverable_chunks": [3], "allow_gaps": True},
                  {"confirmed_damaged_ranges": []}, {"confirmed_damaged_ranges": [[4, 5]]}):
        status, body = meeting.stop(8, **extra)
        assert (status, body["block"]) == (409, "chunk-unassembled"), extra
        assert (body["damaged_ranges"], body["gap_times"]) == ([[3, 4]], [["00:00:03", "00:00:04"]])
        assert "3번(00:00:03–00:00:04)" in body["error"]
        assert (meeting.session.status, meeting.session.audio_gap_ack) == ("recording", {})
        assert meeting.gap_issue() is None
    assert meeting.kept() == kept


@pytest.mark.parametrize("change", CHANGES)
def test_a_confirmed_finish_uses_the_rest_and_marks_the_meeting(meeting, change):
    meeting.receive_late_chunk_after_damage(8, [3], change)
    kept = meeting.kept()

    status, body = meeting.stop(8, confirmed_damaged_ranges=[[3, 4]])

    assert (status, body["session"]["status"]) == (200, "completed"), body
    for restarted in (False, True):
        if restarted:
            meeting.restart()
        issue = meeting.gap_issue()
        assert (issue["outcome"], issue["ranges"]) == ("partial", [["00:00:03", "00:00:04"]])
        assert "손상" in issue["detail"]
        assert meeting.transcribe_block() is None
        assert meeting.session.effective_audio_path().read_bytes() == b"".join(CHUNKS[:3] + CHUNKS[4:])
        assert meeting.session.device_receipts()["complete"] is False
        assert backup_merge.present_seqs(meeting.session) == [0, 1, 2, 4, 5, 6, 7]
        assert meeting.kept() == kept
        status, body = meeting.stop(8)
        assert status == 200, body
        assert meeting.kept() == kept


def test_the_first_part_can_be_the_damaged_one(meeting):
    meeting.receive_late_chunk_after_damage(8, [0])

    assert meeting.stop(8, confirmed_damaged_ranges=[[0, 1]])[0] == 200

    assert meeting.session.effective_audio_path().read_bytes().endswith(b"".join(CHUNKS[1:]))
    assert meeting.transcribe_block() is None


def test_every_damaged_part_must_be_confirmed(meeting):
    meeting.receive_late_chunk_after_damage(8, [2, 5, 6])

    status, body = meeting.stop(8, confirmed_damaged_ranges=[[2, 3]])

    assert (status, body["damaged_ranges"]) == (409, [[5, 7]])
    assert meeting.session.status == "recording"
    assert meeting.stop(8, confirmed_damaged_ranges=[[2, 3], [5, 7]])[0] == 200
    assert meeting.gap_issue()["ranges"] == [["00:00:02", "00:00:03"], ["00:00:05", "00:00:07"]]


def test_confirming_an_intact_part_leaves_it_in(meeting):
    meeting.receive_late_chunk_after_damage(8, [3])

    assert meeting.stop(8, confirmed_damaged_ranges=[[0, 8]])[0] == 200

    assert meeting.session.audio_gap_ack["damaged"] == [3]
    assert meeting.session.effective_audio_path().read_bytes() == b"".join(CHUNKS[:3] + CHUNKS[4:])


def test_a_part_that_cannot_be_read_right_now_is_not_offered_as_lost(meeting, monkeypatch):
    meeting.receive_late_chunk_after_damage(4, [2])
    meeting.part(2).write_bytes(CHUNKS[2])
    read = recording_session.read_session_bytes

    def busy(path):
        if path == meeting.part(2):
            raise PermissionError("synthetic")
        return read(path)

    monkeypatch.setattr(recording_session, "read_session_bytes", busy)
    status, body = meeting.stop(4, confirmed_damaged_ranges=[[2, 3]])
    assert (status, body["damaged_ranges"]) == (409, [])
    monkeypatch.undo()
    assert meeting.stop(4)[0] == 200
    assert meeting.session.audio_path.read_bytes() == b"".join(CHUNKS[:4])


@pytest.mark.parametrize("damaged,missing", [([5], [2]), ([2], [5]), ([3], [2])])
def test_a_missing_and_a_damaged_part_are_told_together(meeting, damaged, missing):
    meeting.receive_late_chunk_after_damage(8, damaged, missing=missing)

    for extra in ({}, {"unrecoverable_chunks": missing}, {"confirmed_damaged_ranges": [[damaged[0], damaged[0] + 1]]}):
        status, body = meeting.stop(8, **extra)
        assert status == 409, extra
        assert body.get("gap_handoff", False) is ("confirmed_damaged_ranges" in extra), extra
        assert meeting.session.status == "recording"
    status, body = meeting.stop(8)
    assert (body["missing"], body["damaged_ranges"]) == (missing, [[damaged[0], damaged[0] + 1]])
    assert len(body["gap_times"]) == (1 if damaged == [3] else 2)

    status, body = meeting.stop(8, unrecoverable_chunks=missing,
                                confirmed_damaged_ranges=[[damaged[0], damaged[0] + 1]])

    assert status == 200, body
    assert meeting.transcribe_block() is None
    assert meeting.session.effective_audio_path().read_bytes() == b"".join(
        CHUNKS[seq] for seq in range(8) if seq not in (*damaged, *missing))
    detail = meeting.gap_issue()["detail"]
    assert "손상" in detail and "도착하지 않아" in detail


def test_the_original_sent_again_restores_the_recording_before_and_after_the_confirmation(meeting):
    for confirmed in (False, True):
        meeting.session = meeting.backend.session_manager.create_session(title="조각 회의", project="데모")
        meeting.receive_late_chunk_after_damage(8, [3])
        if confirmed:
            assert meeting.stop(8, confirmed_damaged_ranges=[[3, 4]])[0] == 200
        assert meeting.send(3)[0] == 200
        status, body = meeting.stop(8)
        assert status == 200, body
        assert meeting.session.effective_audio_path().read_bytes() == b"".join(CHUNKS)
        assert meeting.transcribe_block() is None
        assert meeting.gap_issue() is None or meeting.gap_issue()["outcome"] == "fixed"


def test_an_original_stored_just_before_the_server_went_down_is_joined_on_the_next_finish(meeting):
    meeting.receive_late_chunk_after_damage(8, [3], missing=[5])
    assert meeting.stop(8, unrecoverable_chunks=[5], confirmed_damaged_ranges=[[3, 4]])[0] == 200
    meeting.part(3).write_bytes(CHUNKS[3])
    meeting.restart()

    assert meeting.stop(8, unrecoverable_chunks=[5])[0] == 200
    assert meeting.session.effective_audio_path().read_bytes() == b"".join(CHUNKS[:5] + CHUNKS[6:])


@pytest.mark.parametrize("missing", [[], [5]])
def test_an_original_that_arrives_after_transcription_started_changes_nothing(meeting, missing):
    meeting.receive_late_chunk_after_damage(8, [3], missing=missing)
    assert meeting.stop(8, unrecoverable_chunks=missing, confirmed_damaged_ranges=[[3, 4]])[0] == 200
    meeting.session.audio_gap_ack["frozen"] = True
    meeting.session.transcribe_status = "completed"
    meeting.session._save_metadata()
    audio, kept = meeting.session.effective_audio_path().read_bytes(), meeting.kept()

    status, body = meeting.send(3)
    assert (status, body["block"]) == (409, "session-completed")
    assert meeting.stop(8, unrecoverable_chunks=missing)[0] == 200
    meeting.restart()

    assert meeting.session.effective_audio_path().read_bytes() == audio
    assert meeting.kept() == kept
    assert meeting.gap_issue()["outcome"] == "partial"
    assert meeting.transcribe_block() is None


def cut_off(session):
    started = datetime.datetime.now() - datetime.timedelta(hours=5)
    session.created_at, session.recording_started_at = started, started.isoformat()
    session.last_audio_at = session.last_chunk_at = started.isoformat()
    assert session.auto_stop_if_overdue()


def test_without_the_recording_device_the_received_audio_is_finished_after_a_confirmation(meeting):
    meeting.receive_late_chunk_after_damage(8, [3])
    cut_off(meeting.session)
    kept = meeting.kept()

    def finalize(**extra):
        return meeting.call("POST", "/api/meetings/finalize-received",
                            {"session_id": meeting.session.session_id, **extra})

    for extra in ({}, {"confirmed_damaged_ranges": [[4, 5]]}):
        status, body = finalize(**extra)
        assert (status, body["block"], body["damaged_ranges"]) == (409, "damaged-parts", [[3, 4]])
        assert body["gap_times"] == [["00:00:03", "00:00:04"]]
        assert not meeting.session.client_finalized
    assert finalize(confirmed_damaged_ranges="all")[0] == 400
    assert meeting.kept() == kept

    status, body = finalize(confirmed_damaged_ranges=[[3, 4]])
    assert status == 200, body
    assert meeting.kept() == kept
    assert meeting.transcribe_block() is None
    assert meeting.gap_issue()["outcome"] == "partial"
    assert meeting.session.effective_audio_path().read_bytes() == b"".join(CHUNKS[:3] + CHUNKS[4:])

    status, body = meeting.stop(8)
    assert (status, body["damaged_ranges"]) == (200, [[3, 4]]), "the recording device learns to keep its original"


def test_without_the_recording_device_a_part_that_never_arrived_still_blocks(meeting):
    meeting.receive_late_chunk_after_damage(8, [3], missing=[5])
    cut_off(meeting.session)
    status, body = meeting.call("POST", "/api/meetings/finalize-received", {
        "session_id": meeting.session.session_id, "confirmed_damaged_ranges": [[3, 4]]})
    assert (status, body["block"]) == (409, "chunk-gap")
    assert not meeting.session.client_finalized
    assert meeting.session.audio_gap_ack == {}


def test_a_recording_ended_automatically_is_finished_the_same_way(meeting):
    meeting.receive_late_chunk_after_damage(8, [3])
    started = datetime.datetime.now() - datetime.timedelta(hours=5)
    meeting.session.created_at, meeting.session.recording_started_at = started, started.isoformat()
    assert meeting.session.auto_stop_if_overdue()

    assert meeting.stop(8)[0] == 409
    assert not meeting.session.client_finalized
    assert meeting.stop(8, confirmed_damaged_ranges=[[3, 4]])[0] == 200
    assert meeting.transcribe_block() is None


def test_nothing_finishes_when_no_sound_is_left(meeting):
    meeting.receive_late_chunk_after_damage(2, [1], missing=[0])
    kept = meeting.kept()
    assert kept

    status, body = meeting.stop(2, unrecoverable_chunks=[0], confirmed_damaged_ranges=[[1, 2]])

    assert (status, body["block"]) == (409, "gap-unusable")
    assert (meeting.session.status, meeting.session.audio_gap_ack) == ("recording", {})
    assert meeting.kept() == kept


@pytest.mark.parametrize("ranges", ["3", [3], [[3]], [[4, 3]], [[3, 3]], [[-1, 2]], [[2, 4], [3, 5]],
                                    [[True, 2]], [[0, 10 ** 9]], [["3", 4]]])
def test_a_malformed_confirmation_is_refused(meeting, ranges):
    meeting.receive_late_chunk_after_damage(4, [2])

    assert meeting.stop(4, confirmed_damaged_ranges=ranges)[0] == 400
    assert meeting.session.status == "recording"


def test_no_mix_of_damage_loss_and_confirmation_finishes_quietly_or_drops_a_part(tmp_path, monkeypatch):
    monkeypatch.setattr(recording_session, "gap_audio_usable", lambda path: True)
    chunks = [bytes([letter]) * 50 for letter in b"ABCD"]
    states = ("intact", "damaged", "missing")
    for case, (state, confirm, declare, restart) in enumerate(itertools.product(
            itertools.product(states, repeat=4), (False, True), (False, True), (False, True))):
        label = (state, confirm, declare, restart)
        seqs = {name: [i for i, s in enumerate(state) if s == name] for name in states}
        received = seqs["intact"] + seqs["damaged"]
        if not seqs["intact"]:
            continue
        base = tmp_path / str(case)
        session = SessionManager(base_dir=base).create_session(title="조각 회의", project="데모")
        original = session._chunk_part_path

        for seq in sorted(received, reverse=True):
            if seq in seqs["damaged"]:
                with monkeypatch.context() as patch:
                    patch.setattr(session, "_assemble_chunk_prefix", lambda: None)
                    session.append_chunk_checked(chunks[seq], seq=seq)
                original(seq).write_bytes(b"damaged")
            else:
                session.append_chunk_checked(chunks[seq], seq=seq)
        if restart:
            session._save_metadata()
            session = SessionManager(base_dir=base).get_session(session.session_id)
        before = {p.name: p.read_bytes() for p in session.chunk_parts_dir.glob("*.part")}
        assert session.set_expected_chunks(4, 4, "client", unrecoverable=seqs["missing"] if declare else [])
        gate = session.stop(duration_seconds=4.0, check_chunks=True,
                            gap_ack=seqs["missing"] if declare else [],
                            confirmed_damaged=seqs["damaged"] if confirm else [])

        allowed = (not seqs["damaged"] or confirm) and (not seqs["missing"] or declare)
        assert gate["ok"] == allowed == (session.status == "completed"), label
        after = {p.name: p.read_bytes() for p in session.chunk_parts_dir.glob("*.part")}
        assert after == before, label
        if allowed:
            assert session.effective_audio_path().read_bytes().endswith(
                b"".join(chunks[seq] for seq in seqs["intact"])), label
            lost = sorted(seqs["damaged"] + seqs["missing"])
            issues = [i for i in session.recording_issues if i["kind"] == "audio_gap" and i["outcome"] == "partial"]
            assert bool(issues) == bool(lost), label
            assert session.chunk_gate()["unassembled"] == [], label
            json.dumps(session.audio_gap_ack)


class WhoMayConfirmTest(unittest.TestCase):
    setUp_base = test_access.AccessTest.setUp
    request = test_access.AccessTest.request
    upload_bytes = test_access.AccessTest.upload_bytes
    prepare = test_access.AccessTest.prepare
    root = test_access.AccessTest.root
    raw = _ProjectAccess.raw
    projects = _ProjectAccess.projects
    start = _ProjectAccess.start
    step = _ProjectAccess.step

    def setUp(self):
        patch = mock.patch.dict(test_access.ACCOUNTS, {
            "guest": {"id": "guest@example.com", "name": "Guest", "groups": ["guest"]}})
        patch.start()
        self.addCleanup(patch.stop)
        self.setUp_base()
        self.projects(alpha=([SEOJIN, MINHO, YUNA], {}))

    def damaged_recording(self, user="yuna", path="/api/meetings/chunk", sid=None):
        sid = sid or self.start(user)[0]
        session = self.backend.session_manager.get_session(sid)
        for seq in (0, 2, 3, 1):
            if seq == 1:
                session._chunk_part_path(2).write_bytes(b"damaged")
            status, raw = self.upload_bytes(user, f"{path}?session_id={sid}&seq={seq}", CHUNKS[seq])
            self.assertEqual(status, 200, raw)
        return sid, session

    def confirm(self, sid, user):
        return self.step("stop", sid, user, chunk_total=4, chunk_produced=4, duration_seconds=4,
                         confirmed_damaged_ranges=[[2, 3]])

    def assert_untouched(self, session):
        self.assertEqual((session.status, session.audio_gap_ack), ("recording", {}))
        self.assertEqual(session._chunk_part_path(2).read_bytes(), b"damaged")
        self.assertEqual(session._chunk_part_path(3).read_bytes(), CHUNKS[3])

    def grant_admin(self):
        status, raw = self.request("admin", "GET", "/api/meetings/access")
        self.assertEqual(status, 200, raw)
        ref, = [row["ref"] for row in json.loads(raw)["meetings"]
                if row["owner"] == test_access.ACCOUNTS["guest"]["id"]]
        status, raw = self.request("admin", "POST", "/api/meetings/access", {
            "session_id": ref, "user": test_access.ACCOUNTS["admin"]["id"], "role": "editor"})
        self.assertEqual(status, 200, raw)

    def test_the_recorder_and_an_editor_may_confirm(self):
        for user in ("yuna", "minho"):
            with self.subTest(user):
                sid, session = self.damaged_recording()
                status, reply = self.confirm(sid, user)
                self.assertEqual(status, 200, reply)
                self.assertEqual(session.audio_gap_ack["damaged"], [2])

    def test_viewers_and_outsiders_may_not(self):
        sid, session = self.damaged_recording()
        folder = self.root() / "_access"
        folder.mkdir(exist_ok=True)
        (folder / f"{sid}.json").write_text(json.dumps(
            {"grants": [{"user": test_access.ACCOUNTS["approver"]["id"], "role": "viewer"}]}), encoding="utf-8")
        for user, expected in (("approver", 404), ("outsider", 404), ("guest", 404), (None, 401)):
            with self.subTest(user):
                self.assertEqual(self.confirm(sid, user)[0], expected)
                self.assert_untouched(session)

    def test_without_the_recording_device_only_an_editor_may_confirm(self):
        sid, session = self.damaged_recording()
        cut_off(session)
        folder = self.root() / "_access"
        folder.mkdir(exist_ok=True)
        (folder / f"{sid}.json").write_text(json.dumps(
            {"grants": [{"user": test_access.ACCOUNTS["approver"]["id"], "role": "viewer"}]}), encoding="utf-8")
        for user, expected in (("approver", 404), ("outsider", 404), ("guest", 404), (None, 401), ("minho", 200)):
            with self.subTest(user):
                self.assertFalse(session.client_finalized)
                status, raw = self.request(user, "POST", "/api/meetings/finalize-received", {
                    "session_id": sid, "confirmed_damaged_ranges": [[2, 3]]})
                self.assertEqual(status, expected, raw)
        self.assertEqual(session.audio_gap_ack["damaged"], [2])

    def test_a_recorder_removed_from_the_project_may_send_but_not_confirm(self):
        sid, session = self.damaged_recording()
        self.projects(alpha=([SEOJIN, MINHO], {YUNA: BEFORE}))

        status, reply = self.step("stop", sid, "yuna", chunk_total=4, chunk_produced=4)
        self.assertEqual((status, reply["block"]), (409, "chunk-unassembled"))
        self.assertNotIn("damaged_ranges", reply)
        status, reply = self.confirm(sid, "yuna")

        self.assertEqual((status, reply["block"]), (403, "gap-confirm-denied"), reply)
        self.assert_untouched(session)
        self.assertEqual(self.confirm(sid, "minho")[0], 200)
        status, reply = self.step("stop", sid, "yuna", chunk_total=4, chunk_produced=4)
        self.assertEqual((status, reply["damaged_ranges"]), (200, [[2, 3]]),
                         "the recorder's device must learn to keep its original")

    def test_a_guest_confirms_only_its_own_recording(self):
        status, raw = self.request("guest", "POST", "/api/meetings/start", {"title": "Call", "time_zone": "Asia/Seoul"})
        sid, session = self.damaged_recording("guest", sid=json.loads(raw)["session_id"])
        status, reply = self.step("stop", sid, "guest", chunk_total=4, chunk_produced=4)
        self.assertEqual((status, reply["damaged_ranges"], reply["gap_times"]),
                         (409, [[2, 3]], [["00:00:02", "00:00:03"]]))
        with mock.patch.object(self.backend, "run_minutes_job"):
            self.assertEqual(self.confirm(sid, "guest")[0], 200)
        self.assertEqual(session.audio_gap_ack["damaged"], [2])

    def test_a_removed_recorder_learns_that_the_first_part_was_left_out(self):
        sid = self.start("yuna")[0]
        session = self.backend.session_manager.get_session(sid)
        with mock.patch.object(session, "_assemble_chunk_prefix"):
            for seq in range(4):
                self.assertEqual(self.upload_bytes("yuna", f"/api/meetings/chunk?session_id={sid}&seq={seq}",
                                                   CHUNKS[seq])[0], 200)
        session._chunk_part_path(0).write_bytes(b"damaged")
        self.projects(alpha=([SEOJIN, MINHO], {YUNA: BEFORE}))
        status, reply = self.step("stop", sid, "minho", chunk_total=4, chunk_produced=4, duration_seconds=4,
                                  confirmed_damaged_ranges=[[0, 1]])
        self.assertEqual((status, session.bytes_written), (200, 0), reply)

        status, reply = self.step("stop", sid, "yuna", chunk_total=4, chunk_produced=4)

        self.assertEqual((status, reply.get("damaged_ranges")), (200, [[0, 1]]), reply)
        status, raw = self.upload_bytes("yuna", f"/api/meetings/chunk?session_id={sid}&seq=0", CHUNKS[0])
        self.assertEqual(status, 200, raw)
        self.assertEqual(session.effective_audio_path().read_bytes(), b"".join(CHUNKS[:4]))

    def test_a_guest_device_can_send_its_original_before_minutes_start(self):
        status, raw = self.request("guest", "POST", "/api/meetings/start", {"title": "Call", "time_zone": "Asia/Seoul"})
        sid, session = self.damaged_recording("guest", sid=json.loads(raw)["session_id"])
        cut_off(session)
        self.grant_admin()
        status, raw = self.request("admin", "POST", "/api/meetings/finalize-received", {
            "session_id": sid, "confirmed_damaged_ranges": [[2, 3]]})
        self.assertEqual(status, 200, raw)
        stop = {"chunk_total": 4, "chunk_produced": 4, "duration_seconds": 4}

        with mock.patch.object(web, "MIN_AUDIO_SEC", 0), mock.patch.object(self.backend, "run_minutes_job"):
            status, reply = self.step("stop", sid, "guest", **stop)
            self.assertEqual((status, reply["damaged_ranges"], reply["minutes"]), (200, [[2, 3]], "skipped"), reply)
            self.assertIsNone(self.backend.job_store.latest(sid, "minutes"))
            status, raw = self.upload_bytes("guest", f"/api/meetings/chunk?session_id={sid}&seq=2", CHUNKS[2])
            self.assertEqual(status, 200, raw)
            status, reply = self.step("stop", sid, "guest", damaged_resent=True, **stop)

        self.assertEqual((status, reply.get("damaged_ranges"), reply["minutes"]), (200, None, "requested"), reply)
        self.assertEqual(session.effective_audio_path().read_bytes(), b"".join(CHUNKS[:4]))
        self.assertIsNotNone(self.backend.job_store.latest(sid, "minutes"))

    def test_a_guest_device_without_the_original_still_gets_minutes(self):
        status, raw = self.request("guest", "POST", "/api/meetings/start", {"title": "Call", "time_zone": "Asia/Seoul"})
        sid, session = self.damaged_recording("guest", sid=json.loads(raw)["session_id"])
        cut_off(session)
        self.grant_admin()
        self.assertEqual(self.request("admin", "POST", "/api/meetings/finalize-received", {
            "session_id": sid, "confirmed_damaged_ranges": [[2, 3]]})[0], 200)

        with mock.patch.object(web, "MIN_AUDIO_SEC", 0), mock.patch.object(self.backend, "run_minutes_job"):
            status, reply = self.step("stop", sid, "guest", chunk_total=4, chunk_produced=4, duration_seconds=4,
                                      damaged_resent=True)

        self.assertEqual((status, reply["damaged_ranges"], reply["minutes"]), (200, [[2, 3]], "requested"), reply)

    def test_handing_over_an_unassigned_recording_confirms_nothing(self):
        unassigned = "/api/meetings/unassigned"
        people = [{**account, "email": account["id"], "groups": [], "status": "active"}
                  for account in test_access.ACCOUNTS.values()]
        self.enterContext(mock.patch.object(web, "_PEOPLE", lambda: people))
        self.enterContext(mock.patch.object(web, "_INACTIVE", lambda: []))
        status, raw = self.request("admin", "POST", unassigned + "/start", {
            "device_recording_key": "a" * 32, "mime_type": "audio/webm", "time_zone": "Asia/Seoul",
            "recording_started_at": "2026-12-20T10:00:00+09:00"})
        self.assertEqual(status, 200, raw)
        sid, session = self.damaged_recording("admin", unassigned + "/chunk", json.loads(raw)["session_id"])

        status, raw = self.request("admin", "POST", unassigned + "/stop", {
            "session_id": sid, "attachments": [], "chunk_total": 4, "chunk_produced": 4,
            "confirmed_damaged_ranges": [[2, 3]]})

        self.assertEqual((status, json.loads(raw)["block"]), (409, "chunk-unassembled"), raw)
        self.assert_untouched(session)
