import hashlib
import json
from urllib.parse import quote

from test_desktop_attachments import start_meeting, write
from test_first_run_desktop import Client, serve_desktop
from realminute import web
from realminute.job import save_minutes_version

MINUTES = "# 축제\n\n## 회의 개요\n- 목적: 일정 확정\n\n## 주요 결정\n- 금요일에 엽니다.\n"


def test_a_share_brief_typed_by_hand_is_saved_and_read_back():
    def check(data, origin, port, secret):
        client = Client(port, origin, secret)
        sid = start_meeting(client)
        session = web._MEET_BACKEND.session_manager.get_session_for_write(sid)
        saved = save_minutes_version(session.session_dir.resolve(), MINUTES, {}, None, [], "review_pending")
        session.minutes_current_version = saved["version"]
        session._save_metadata()
        source = hashlib.sha256(MINUTES.encode()).hexdigest()

        status, answer = write(client, "POST", "/api/meetings/minutes/share-brief", json.dumps({
            "session_id": sid, "version": saved["version"], "source_sha256": source,
            "brief": "금요일에 축제를 엽니다."}).encode())
        assert status == 200, answer
        read = client.call(
            "GET", f"/api/meetings/minutes/share-brief?session_id={quote(sid)}&version={saved['version']}")[1]
        assert "금요일에 축제를 엽니다." in read["brief"]

    serve_desktop(check)
