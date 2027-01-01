import datetime
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_finish_recording as finish
from minutes_editor_browser_host import MinutesHost
from realminute import web
from realminute.recording.audio import WEBM_CLUSTER_ID


def tone(frequency):
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
         f"sine=frequency={frequency}:sample_rate=48000:duration=2", "-c:a", "libopus", "-b:a", "24k",
         "-cluster_time_limit", "400", "-f", "webm", "-live", "1", "pipe:1"],
        timeout=30,
    )


def prepare(app, root):
    first, tail, unconfirmed = tone(440), tone(880), tone(990)
    prefix = first[:first.index(WEBM_CLUSTER_ID, first.index(WEBM_CLUSTER_ID) + len(WEBM_CLUSTER_ID))]
    main = app.backend.session_manager.get_session_for_write(app.sid)
    backup_id = app.start("Example backup", who=finish.BACKUP, backup_of=app.sid)
    backup = app.backend.backup_manager.get_session_for_write(backup_id)
    captured = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for track in (main, backup):
        assert app.chunk(track.session_id, 0, prefix, who=track.owner)[0] == 200
    assert app.chunk(app.sid, 2, first[len(prefix):] + tail, who=main.owner)[0] == 200
    assert main.stop(reason="auto")["ok"]
    sock, reader = app.connect()
    try:
        app.receive(reader, "hello")
        status, data = app.remote(app.admission(sock, reader), sources=[backup_id])
        assert status == 200, data
    finally:
        reader.close()
        sock.close()
    marker = data["session"]["recording_finish_requested"]["at"]
    status, stopped = app.request("stop", {
        "session_id": backup_id, "chunk_total": 1, "recording_finish_at": marker,
        "recording_finish_unverified": True,
    }, who=backup.owner)
    assert status == 200, stopped
    backup.client_finalized = False
    backup._save_metadata()
    for track in (main, backup):
        assert track.acknowledge_recording_finish_hold(marker)
    status, data = app.request("memo", {
        "session_id": app.sid, "memo_text": "Demo memo survives audio recovery",
        "participants_text": "Demo team: Example recorder",
    }, who=main.owner)
    assert status == 200, data
    main.save_attachment_stream("example.md", io.BytesIO(b"Demo attachment survives audio recovery"))
    for name, data in (("allowed.webm", first + tail), ("unconfirmed.webm", first + tail + unconfirmed),
                       ("other.webm", unconfirmed), ("first.webm", first), ("tail.webm", tail)):
        (root / name).write_bytes(data)
    return {"port": app.server.server_port, "sid": app.sid, "backup": backup_id, "captured": captured, "finishAt": marker}


def main():
    app = finish.FinishRecordingTest()
    with mock.patch.object(finish, "_Host", MinutesHost):
        app.setUp()
    try:
        web.configure(
            identity=lambda request: {
                "id": request.headers.get("X-Test-User", finish.RECORDER),
                "name": "Demo recorder",
            },
            photos=SimpleNamespace(list_photos=lambda directory: []),
            list_projects=lambda: [],
        )
        web.configure_note_edit_access(lambda who, sid: who != finish.VIEWER)
        print(json.dumps(prepare(app, Path(sys.argv[1]))), flush=True)
        sys.stdin.buffer.read()
    finally:
        app.doCleanups()


if __name__ == "__main__":
    main()
