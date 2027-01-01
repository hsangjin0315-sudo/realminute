"""Issue #465 review: a completed session with damaged audio must not ack a retransmit as stored."""
import datetime
import tempfile
from pathlib import Path

from meet_http import meet_http
from realminute.recording import RecordingServer


def _post_chunk(call, sid, seq, data):
    return call("POST", f"/api/meetings/chunk?session_id={sid}&seq={seq}", data)


def test_completed_damaged_audio_retransmit_is_not_acked_as_stored():
    tmp = tempfile.TemporaryDirectory()
    server = RecordingServer("127.0.0.1", 0, Path(tmp.name), bind=False)
    try:
      with meet_http(server) as call:
        sid = server.session_manager.create_session(title="verify-auto").session_id
        status, _ = _post_chunk(call, sid, 0, b"audio-bytes-0")
        assert status == 200
        session = server.session_manager.get_session(sid)
        session.created_at = datetime.datetime.now() - datetime.timedelta(hours=5)
        session.recording_started_at = (
            datetime.datetime.now() - datetime.timedelta(hours=5)).isoformat()
        status, body = _post_chunk(call, sid, 1, b"audio-bytes-1")
        assert status == 200
        assert body.get("auto_stopped") is True
        assert session.status == "completed"
        # Damage the assembled audio while keeping the receipt, with no
        # retained parts left to heal from (post-save state).
        for part in (Path(tmp.name) / sid / "chunks").glob("*.part"):
            part.unlink()
        audio_path = Path(tmp.name) / sid / "audio.webm"
        audio_path.write_bytes(b"X")
        assert session.chunk_index.get("0", {}).get("len") == len(b"audio-bytes-0")
        # Retransmitting the stored bytes must not be reported as stored:
        # the browser blob stays available for recovery instead of draining.
        status, body = _post_chunk(call, sid, 0, b"audio-bytes-0")
        assert status == 409
        assert body.get("block") == "audio-damaged"
        assert body.get("ok") is False
        assert body.get("dedup") is not True
        assert audio_path.read_bytes() == b"X"
        assert session.chunk_index.get("0", {}).get("len") == len(b"audio-bytes-0")
    finally:
        server.shutdown()
        tmp.cleanup()
