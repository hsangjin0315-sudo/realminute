import argparse
import html
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from realminute import live, web
from realminute.job import JobStore, save_user_edit_version
from realminute.recording import RecordingServer, SessionManager
from test_recording import VALID_MINUTES_A
from test_web import _Host


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--sid")
    args = parser.parse_args()
    root = Path(args.root)
    backend = object.__new__(RecordingServer)
    backend.recordings_dir = root / "recordings"
    backend.session_manager = SessionManager(backend.recordings_dir)
    backend.job_store = JobStore(root / "jobs")
    if args.sid:
        session = backend.session_manager.get_session(args.sid)
    else:
        session = backend.session_manager.create_session(title="Demo restore", title_source="explicit", status="completed",
                                                         agenda="Demo review", meeting_purpose="cooperation")
        record = save_user_edit_version(session.session_dir, VALID_MINUTES_A, {
            "version": 0, "meeting_purpose": "cooperation", "meeting_purpose_mode": "manual"})
        session.minutes_current_version = record["version"]
        session._save_metadata()
    web._MEET_BACKEND = backend
    web.configure(
        markdown_render=SimpleNamespace(render=lambda text: SimpleNamespace(html=text)),
        security=SimpleNamespace(sanitize_html=html.escape),
    )
    web.meeting_photos = SimpleNamespace(list_photos=lambda directory: [])
    web._IDENTITY = lambda handler: {"id": "editor@example.com", "name": "Demo editor"}
    live.HUB = live.Hub()
    web._wire_live(backend)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
    print(json.dumps({"port": server.server_port, "sid": session.session_id, "directory": str(session.session_dir)}), flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
