import io
import tempfile
from pathlib import Path
from unittest import mock

from realminute import live
from realminute.recording import SessionManager
from realminute.recording.backups import BackupManager, start
from test_trash_memo_restore import messages


def _managers(tmp):
    main = SessionManager(Path(tmp) / "recordings")
    backups = BackupManager(Path(tmp) / "recordings" / "_backups", main)
    return main, backups


def test_delete_is_refused_while_a_backup_records():
    with tempfile.TemporaryDirectory() as tmp:
        main, backups = _managers(tmp)
        meeting = main.create_session(title="Synthetic joint meeting", status="recording",
                                      recording_source="portal_recording")
        backup, _ = start(main, backups, meeting.session_id, cloud=False)
        assert backup is not None and backup.status == "recording"

        res = main.delete_session(meeting.session_id)

        assert res.get("block") == "backup-recording-in-progress"
        assert res.get("ok") is not True
        assert meeting.session_id in main.sessions
        assert backup.session_id in backups.sessions
        assert (Path(tmp) / "recordings" / meeting.session_id).is_dir()


def test_ordinary_delete_is_refused_while_a_backup_records():
    with tempfile.TemporaryDirectory() as tmp:
        main, backups = _managers(tmp)
        meeting = main.create_session(title="Synthetic joint meeting", status="recording",
                                      recording_source="portal_recording")
        backup, _ = start(main, backups, meeting.session_id, cloud=False)
        assert backup is not None
        meeting.status = "completed"
        meeting._save_metadata()

        res = main.delete_session_unless_recording(meeting.session_id)

        assert res.get("block") == "backup-recording-in-progress"
        assert meeting.session_id in main.sessions
        assert backup.session_id in backups.sessions


def test_delete_succeeds_once_the_backup_finished():
    with tempfile.TemporaryDirectory() as tmp:
        main, backups = _managers(tmp)
        meeting = main.create_session(title="Synthetic joint meeting", status="recording",
                                      recording_source="portal_recording")
        backup, _ = start(main, backups, meeting.session_id, cloud=False)
        assert backup is not None
        assert backup.stop(duration_seconds=1).get("ok") is True
        assert backup.status == "completed"

        res = main.delete_session(meeting.session_id)

        assert res.get("ok") is True
        assert meeting.session_id not in main.sessions


def test_delete_announces_removal_when_backups_are_attached_but_idle():
    with tempfile.TemporaryDirectory() as tmp:
        main, backups = _managers(tmp)
        meeting = main.create_session(title="Synthetic joint meeting", status="recording",
                                      recording_source="portal_recording")
        backup, _ = start(main, backups, meeting.session_id, cloud=False)
        assert backup is not None
        assert backup.stop(duration_seconds=1).get("ok") is True
        hub, stream = live.Hub(), io.BytesIO()
        hub.conns.append(live.Conn(stream, {"id": "notice@example.com", "name": "Example notice viewer"}))
        with mock.patch.object(live, "HUB", hub):
            res = main.delete_session(meeting.session_id)

        assert res.get("ok") is True
        assert messages(stream)[-1]["session"] == {
            "session_id": meeting.session_id, "status": "deleted", "note_revision": ""}
