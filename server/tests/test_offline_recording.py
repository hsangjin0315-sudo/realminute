import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
import shutil
from unittest.mock import Mock, patch
from urllib.parse import quote
from uuid import uuid4

import pytest

from realminute import web
from realminute.pretranscribe import PRETRANSCRIBE_ENV, PretranscribeWorker
from realminute.recording import SessionManager
import test_finish_recording
from test_finish_recording import BACKUP, EDITOR, RECORDER
from test_recording_segments import _tone_chunks


@pytest.fixture
def api():
    test = test_finish_recording.FinishRecordingTest()
    test.setUp()
    try:
        yield test
    finally:
        test.doCleanups()


def device_start(api, **fields):
    status, profile = api.request("device-profile", who=RECORDER)
    assert status == 200
    return {"device_principal": profile["principal"], "device_recording_key": uuid4().hex, **fields}


def post_start(api, body):
    status, response = api.request("start", body, who=RECORDER)
    assert status == 200, response
    return response["session_id"]


def days_ago(**delta):
    return (datetime.now().astimezone() - timedelta(**delta)).isoformat(timespec="seconds")


def age(session, **delta):
    past = timedelta(**delta)
    session.recording_started_at = (datetime.fromisoformat(session.recording_started_at) - past).isoformat()
    session.created_at -= past
    for name in ("last_audio_at", "last_chunk_at"):
        if getattr(session, name):
            setattr(session, name, (datetime.fromisoformat(getattr(session, name)) - past).isoformat())
    session._save_metadata()


def receive_up_to(api, sid, seconds):
    for seq in (*range(9000, seconds - 1, 9000), seconds - 1):
        status, response = api.chunk(sid, seq, b"synthetic %d" % seq)
        assert status == 200, response
    return response["auto_stopped"]


def proof(api, sid, who=RECORDER):
    return api.request(f"session?device_receipts=1&verify=1&id={quote(sid)}", who=who)


def test_repeated_device_key_keeps_prepared_attribution_after_restart(api):
    prepared = api.start("Prepared recording", prepare=True)
    body = device_start(api, prepared_session_id=prepared)
    with ThreadPoolExecutor(max_workers=4) as callers:
        assert set(callers.map(lambda _: post_start(api, body), range(6))) == {prepared}

    api.backend.session_manager = SessionManager(api.root)
    assert post_start(api, body) == prepared
    manager = api.backend.session_manager
    existing = manager.get_session_for_write(prepared)
    binding = manager.device_binding_path(existing.device_recording_key)
    binding.unlink()
    before = {p: p.read_bytes() for p in api.root.rglob("*") if p.is_file()}
    with patch.object(existing, "metadata_damaged", "Synthetic damage"):
        status, damaged = api.request("start", body, who=RECORDER)
        assert (status, damaged["block"]) == (409, "metadata-damaged")
    assert not binding.exists()
    assert {p: p.read_bytes() for p in api.root.rglob("*") if p.is_file()} == before
    assert post_start(api, body) == prepared
    assert binding.read_text(encoding="utf-8") == prepared
    status, refused = api.request("start", body, who=EDITOR)
    assert (status, refused["block"]) == (403, "device-account")
    separate = post_start(api, device_start(api, prepared_session_id=prepared))
    assert separate not in (prepared, api.sid)
    assert set(api.backend.session_manager.sessions) == {api.sid, prepared, separate}
    assert api.backend.session_manager.delete_session(prepared)["ok"]
    assert api.request("start", body, who=RECORDER)[0] == 410
    assert prepared not in api.backend.session_manager.sessions


def test_device_copy_requires_all_assembled_bytes_and_last_sequence(api):
    sid = post_start(api, device_start(api))
    first, middle, last = _tone_chunks(617, 3)
    assert api.chunk(sid, 0, first)[0] == 200
    assert api.chunk(sid, 1, middle)[0] == 200
    assert api.chunk(sid, 0, first)[0] == 200
    status, early = proof(api, sid)
    assert status == 200 and early["complete"] is False
    assert set(early["receipts"]) == {"0", "1"}
    assert api.request("stop", {"session_id": sid, "chunk_total": 3}, who=RECORDER)[0] == 409

    assert api.chunk(sid, 2, last)[0] == 200
    assert api.request("stop", {"session_id": sid, "chunk_total": 3}, who=RECORDER)[0] == 200
    assert api.chunk(sid, 2, last)[0] == 409
    status, complete = proof(api, sid)
    assert status == 200 and complete["complete"] is True
    assert complete["receipts"]["2"] == {"len": len(last), "sha": sha256(last).hexdigest()}
    raw = api.backend.session_manager.get_session(sid).audio_path
    with raw.open("r+b") as audio:
        audio.seek(-1, 2)
        final = audio.read(1)
        audio.seek(-1, 2)
        audio.write(bytes([final[0] ^ 1]))
    assert proof(api, sid)[1]["complete"] is False


def test_backup_receipts_are_separate_and_require_its_owner(api):
    backup = api.start("Backup source", who=BACKUP, backup_of=api.sid)
    (captured,) = _tone_chunks(947, 1)
    assert api.chunk(backup, 0, captured, who=BACKUP)[0] == 200
    assert api.request("stop", {"session_id": backup, "chunk_total": 1}, who=BACKUP)[0] == 200
    assert proof(api, backup, who=RECORDER)[0] == 404
    assert proof(api, backup, who=BACKUP)[1]["complete"] is True
    assert not proof(api, api.sid)[1]["receipts"]


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_the_device_offline_screen_keeps_a_feature_list_with_digits():
    script = """
const vm = require("vm"), saved = [];
const reply = type => ({ ok: true, headers: { get: () => type } });
const context = vm.createContext({ URL, crypto: require("crypto").webcrypto,
  self: { location: { origin: "http://app.example" }, addEventListener: () => {} },
  caches: { open: async () => ({ put: async (key, value) => saved.push(value) }), keys: async () => [] },
  fetch: async url => reply(url.pathname.endsWith(".js") ? "text/javascript" : "text/css"),
  Response: function (body) { this.body = body; } });
vm.runInContext(require("fs").readFileSync(0, "utf8"), context);
context.prepare({ script: "/meetings-app.js", style: "/meetings-app.css", features: "app-header upload-90mb" })
  .then(() => process.stdout.write(saved.at(-1).body));
"""
    worker = Path(web.__file__).with_name("offline-worker.js").read_text(encoding="utf-8")
    page = subprocess.run(["node", "-e", script], input=worker, capture_output=True, text=True, check=True).stdout
    assert 'data-features="app-header upload-90mb"' in page
def test_recording_sent_days_later_keeps_its_length_and_audio(api):
    sid = post_start(api, device_start(api, recording_started_at=days_ago(days=5)))
    chunks = _tone_chunks(617, 3)
    for seq, chunk in enumerate(chunks):
        status, response = api.chunk(sid, seq, chunk)
        assert status == 200 and response["auto_stopped"] is False, response
    assert api.request("stop", {"session_id": sid, "chunk_total": 3, "duration_seconds": 60}, who=RECORDER)[0] == 200
    session = api.backend.session_manager.get_session(sid)
    assert session.duration_seconds == 60
    assert session.audio_path.read_bytes() == b"".join(chunks)


def test_ending_a_stalled_late_upload_measures_the_audio_received(api):
    sid = post_start(api, device_start(api, recording_started_at=days_ago(days=5)))
    assert api.chunk(sid, 0, _tone_chunks(617, 3)[0])[0] == 200
    session = api.backend.session_manager.get_session(sid)
    session.last_audio_at = session.last_chunk_at = (datetime.now() - timedelta(minutes=10)).isoformat()
    with patch("realminute.transcribe.measure_audio_duration_sec", return_value=1.0):
        assert session.stop_stalled()
    assert session.duration_seconds == 1.0


def test_recording_registered_while_it_ran_still_stops_at_the_limit(api):
    sid = post_start(api, device_start(api, recording_started_at=days_ago(hours=4, seconds=30)))
    session = api.backend.session_manager.get_session(sid)
    session.created_at -= timedelta(hours=4, seconds=30)
    receive_up_to(api, sid, 4 * 3600 - 60)
    assert (session.status, session.stop_reason) == ("completed", "auto")


def test_failed_measurement_does_not_make_a_late_recording_too_short(api):
    sid = post_start(api, device_start(api, recording_started_at=days_ago(days=5)))
    assert api.chunk(sid, 0, _tone_chunks(617, 3)[0])[0] == 200
    session = api.backend.session_manager.get_session(sid)
    session.last_audio_at = session.last_chunk_at = (datetime.now() - timedelta(minutes=10)).isoformat()
    with patch("realminute.transcribe.measure_audio_duration_sec", return_value=None):
        assert session.stop_stalled()
        assert session.duration_seconds >= web.MIN_AUDIO_SEC


@pytest.mark.parametrize("measured, final", [(3.0, 3.0), (None, 60)])
def test_device_finish_replaces_the_length_of_a_stalled_late_upload(api, measured, final):
    sid = post_start(api, device_start(api, recording_started_at=days_ago(days=5)))
    chunks = _tone_chunks(617, 3)
    assert api.chunk(sid, 0, chunks[0])[0] == 200
    session = api.backend.session_manager.get_session(sid)
    session.last_audio_at = session.last_chunk_at = (datetime.now() - timedelta(minutes=10)).isoformat()
    with patch("realminute.transcribe.measure_audio_duration_sec", return_value=1.0):
        assert session.stop_stalled()
    for seq in (1, 2):
        assert api.chunk(sid, seq, chunks[seq])[0] == 200
    with patch("realminute.transcribe.measure_audio_duration_sec", return_value=measured):
        assert api.request("stop", {"session_id": sid, "chunk_total": 3, "duration_seconds": 60}, who=RECORDER)[0] == 200
    assert session.duration_seconds == final
    assert session.audio_path.read_bytes() == b"".join(chunks)


def test_late_upload_into_a_prepared_meeting_is_not_stopped(api):
    prepared = api.start("Prepared recording", prepare=True)
    sid = post_start(api, device_start(api, prepared_session_id=prepared, recording_started_at=days_ago(days=5)))
    assert sid == prepared
    status, response = api.chunk(sid, 0, _tone_chunks(617, 3)[0])
    assert status == 200 and response["auto_stopped"] is False, response


def early_step(api, sid, peak=-10.0):
    session = api.backend.session_manager.get_session(sid)
    transcriber = Mock(PRETRANSCRIBE_COMPATIBLE=True, PRETRANSCRIBE_DIRNAME="pre", CHUNK_THRESHOLD_SEC=0,
                       CHUNK_SECONDS=1, SILENT_AUDIO_MAX_DB=-50.0)
    transcriber.pretranscribe_chunk.return_value = "new"
    transcriber.detect_max_volume_db.return_value = peak
    client = Mock()
    worker = PretranscribeWorker(Mock(sessions={sid: session}, get_session_for_write=lambda _: session),
                                 Mock(has_active=lambda: False), api.root, lambda: transcriber,
                                 lambda language: "transcribe", client_factory=client,
                                 may_send=api.backend.pretranscriber.may_send)
    with patch.dict("os.environ", {PRETRANSCRIBE_ENV: "1"}), \
            patch.object(session, "recording_elapsed_sec", return_value=600):
        worker.run_once()
    assert client.called is transcriber.pretranscribe_chunk.called
    return client.called


def restart(api):
    api.backend.session_manager = SessionManager(api.root)
    api.backend._record_presses.clear()


PRESSED = {"record_choice": {"sends_to": ["gemini"]}}


@pytest.fixture
def pressing(api):
    with patch.object(api.backend, "require_press", True):
        yield api


@pytest.mark.parametrize("prepare", [False, True])
@pytest.mark.parametrize("lag", [{"seconds": 0}, {"seconds": 5}, {"seconds": 40}, {"hours": 1}, {"days": 5}])
@pytest.mark.parametrize("choice, sends", [
    ({}, False), ({"record_choice": None}, False), ({"record_choice": {"sends_to": []}}, False),
    ({"record_choice": {"sends_to": ["google"]}}, False), (PRESSED, True)])
def test_only_the_shown_start_press_of_a_recording_on_time_sends_audio_early(pressing, choice, sends, lag, prepare):
    api = pressing
    extra = {"prepared_session_id": api.start("Prepared recording", prepare=True)} if prepare else {}
    sid = post_start(api, device_start(api, recording_started_at=days_ago(**lag), **extra, **choice))
    chunk = _tone_chunks(617, 3)[0]
    assert api.chunk(sid, 0, chunk)[0] == 200
    sends = sends and timedelta(**lag) < timedelta(minutes=2)
    assert early_step(api, sid) is sends
    restart(api)
    assert early_step(api, sid) is sends
    assert early_step(api, sid, peak=-90.0) is False
    session = api.backend.session_manager.get_session(sid)
    assert session.early_silence is sends
    assert session.audio_path.read_bytes() == chunk


@pytest.mark.parametrize("pressed", [False, True])
def test_a_reconnect_neither_makes_nor_loses_a_press(pressing, pressed):
    api = pressing
    body = device_start(api, recording_started_at=days_ago(seconds=1))
    sid = post_start(api, {**body, **(PRESSED if pressed else {})})
    chunks = _tone_chunks(617, 3)
    assert api.chunk(sid, 0, chunks[0])[0] == 200
    for restarted in (False, True):
        if restarted:
            restart(api)
        assert post_start(api, body) == sid
        assert api.chunk(sid, 0, chunks[0])[0] == 200
        assert early_step(api, sid) is pressed
    other = post_start(api, device_start(api))
    assert not api.backend.record_may_send(other, "gemini")
    assert api.backend.session_manager.get_session(sid).audio_path.read_bytes() == chunks[0]


@pytest.mark.parametrize("lag, measures", [({"seconds": 1}, False), ({"hours": 1}, True), ({"days": 5}, True)])
def test_a_late_recording_ended_without_its_device_gets_the_length_of_its_audio(api, lag, measures):
    sid = post_start(api, device_start(api, recording_started_at=days_ago(**lag)))
    assert api.chunk(sid, 0, _tone_chunks(617, 3)[0])[0] == 200
    session = api.backend.session_manager.get_session(sid)
    session.last_audio_at = session.last_chunk_at = (datetime.now() - timedelta(minutes=10)).isoformat()
    with patch("realminute.transcribe.measure_audio_duration_sec", return_value=1.5) as measure:
        assert session.stop_stalled()
    assert measure.called is measures
    if measures:
        assert session.duration_seconds == 1.5


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("registered_after, passes", [({"seconds": 0}, {"hours": 5}),
                                                      ({"hours": 3, "minutes": 50}, {"minutes": 20})])
def test_four_hours_passing_before_the_upload_ends_keeps_the_recording(pressing, registered_after, passes, restarted):
    api = pressing
    body = device_start(api, recording_started_at=days_ago(**registered_after), **PRESSED)
    sid = post_start(api, body)
    chunks = _tone_chunks(617, 3)
    assert api.chunk(sid, 0, chunks[0])[1]["auto_stopped"] is False
    meetings = set(api.backend.session_manager.sessions)
    age(api.backend.session_manager.get_session(sid), **passes)
    if restarted:
        restart(api)
    assert post_start(api, body) == sid
    for seq in (1, 2):
        status, response = api.chunk(sid, seq, chunks[seq])
        assert status == 200 and response["auto_stopped"] is False, response
        assert early_step(api, sid) is False
    assert api.request("stop", {"session_id": sid, "chunk_total": 3, "duration_seconds": 60}, who=RECORDER)[0] == 200
    session = api.backend.session_manager.get_session(sid)
    assert (session.status, session.stop_reason, session.duration_seconds) == ("completed", "manual", 60)
    assert session.audio_path.read_bytes() == b"".join(chunks)
    assert set(api.backend.session_manager.sessions) == meetings


@pytest.mark.parametrize("elapsed, paused, received, stops", [
    (4 * 3600 - 30, 0, 4 * 3600 - 60, False),
    (4 * 3600 + 30, 0, 4 * 3600 - 60, True),
    (5 * 3600 + 30, 3600, 4 * 3600 - 60, True),
    (5 * 3600, 2 * 3600, 3 * 3600, False),
    (4 * 3600 + 30, 0, 4 * 3600 - 300, False),
    (25 * 3600, 0, 4 * 3600, False),
    (25 * 3600, 0, 4 * 3600 + 1, True)])
def test_the_server_ends_a_live_recording_or_more_than_four_hours_of_audio(api, elapsed, paused, received, stops):
    sid = post_start(api, device_start(api, recording_started_at=days_ago(seconds=elapsed)))
    session = api.backend.session_manager.get_session(sid)
    session.paused_total_sec = paused
    with patch("realminute.transcribe.measure_audio_duration_sec", return_value=None):
        assert receive_up_to(api, sid, received) is stops
    assert session.status == ("completed" if stops else "recording")
    if stops:
        assert abs(session.duration_seconds - received) <= 120


def test_ending_a_resumed_upload_that_stalled_counts_only_the_audio_received(api):
    sid = post_start(api, device_start(api, recording_started_at=days_ago(seconds=0)))
    session = api.backend.session_manager.get_session(sid)
    age(session, hours=5)
    receive_up_to(api, sid, 3600)
    session.last_audio_at = session.last_chunk_at = (datetime.now() - timedelta(minutes=10)).isoformat()
    with patch("realminute.transcribe.measure_audio_duration_sec", return_value=None):
        assert session.stop_stalled()
    assert session.duration_seconds == 3600


@pytest.mark.parametrize("measured, final", [(3.0, 3.0), (None, 60)])
def test_device_finish_corrects_a_length_far_from_the_audio_received(api, measured, final):
    sid = post_start(api, device_start(api, recording_started_at=days_ago(seconds=1)))
    chunks = _tone_chunks(617, 3)
    assert api.chunk(sid, 0, chunks[0])[0] == 200
    session = api.backend.session_manager.get_session(sid)
    session.last_audio_at = session.last_chunk_at = (datetime.now() - timedelta(minutes=10)).isoformat()
    assert session.stop_stalled()
    session.duration_seconds = 3600
    for seq in (1, 2):
        assert api.chunk(sid, seq, chunks[seq])[0] == 200
    with patch("realminute.transcribe.measure_audio_duration_sec", return_value=measured):
        assert api.request("stop", {"session_id": sid, "chunk_total": 3, "duration_seconds": 60}, who=RECORDER)[0] == 200
    assert session.duration_seconds == final


def test_a_late_recording_in_several_pieces_is_not_measured_before_they_are_joined(api):
    sid = post_start(api, device_start(api, recording_started_at=days_ago(hours=5)))
    session = api.backend.session_manager.get_session(sid)
    receive_up_to(api, sid, 3600)
    session.audio_segments = [{"seq": 1800, "offset": 1}]
    session.last_audio_at = session.last_chunk_at = (datetime.now() - timedelta(minutes=10)).isoformat()
    with patch("realminute.transcribe.measure_audio_duration_sec", return_value=1800.0):
        assert session.stop_stalled()
    assert session.duration_seconds == 3600


def test_the_product_as_shipped_sends_early_only_after_a_press(tmp_path):
    script = """
import sys
from pathlib import Path
from realminute.recording import RecordingServer
server = RecordingServer("127.0.0.1", 0, Path(sys.argv[1]), bind=False)
pressed, quiet = (server.session_manager.create_session(title=t) for t in ("Pressed", "Quiet"))
server.note_record_press(pressed.session_id, {"sends_to": ["gemini"]})
print(server.require_press, *(server.pretranscriber.may_send(s) for s in (pressed, quiet)))
server.server_close()
"""
    ran = subprocess.run([sys.executable, "-c", script, str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert ran.stdout.split() == ["True", "True", "False"], ran.stderr
