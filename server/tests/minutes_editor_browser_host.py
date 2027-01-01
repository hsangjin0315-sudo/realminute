import html
import json
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

from realminute import web
from realminute.job import save_user_edit_version
from realminute.recording import RecordingServer
from test_recording import VALID_MINUTES_A
from test_web import _Host


DIST = Path(__file__).resolve().parents[2] / "apps/web/dist"
ASSETS = {
    "/meetings-app.js": "text/javascript",
    "/meetings-app.css": "text/css",
    **{f"/{font.name}": "font/woff2" for font in DIST.glob("meetings-font-*.woff2")},
}
PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="/meetings-app.css"></head><body><div id="app"></div>
<script type="module" src="/meetings-app.js"></script></body></html>"""


class MinutesHost(_Host):
    def do_GET(self):
        if self.path == "/":
            return self._write_html(200, PAGE)
        if self.path in ASSETS:
            return self._write(200, (DIST / self.path[1:]).read_bytes(), ASSETS[self.path])
        return super().do_GET()


def identity(handler):
    name = "Peer" if handler.headers.get("X-Synthetic-Editor") == "peer" else "Editor"
    return {"id": f"{name.lower()}@example.com", "name": f"Demo {name}"}


def main():
    backend = RecordingServer("127.0.0.1", 0, Path(sys.argv[1]) / "recordings", bind=False)
    try:
        web._MEET_BACKEND = backend
        web.configure(
            identity=identity,
            photos=SimpleNamespace(list_photos=lambda directory: []),
            markdown_render=SimpleNamespace(render=lambda text: SimpleNamespace(html=text, toc=[])),
            security=SimpleNamespace(sanitize_html=html.escape),
        )
        web._wire_live(backend)
        session = backend.session_manager.create_session(title="Demo meeting", title_source="explicit")
        session.stop(duration_seconds=90)
        version = save_user_edit_version(session.session_dir, VALID_MINUTES_A, {"version": 0})
        session.minutes_current_version = version["version"]
        session._save_metadata()
        with ThreadingHTTPServer(("127.0.0.1", 0), MinutesHost) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                print(json.dumps({"port": server.server_port, "sid": session.session_id}), flush=True)
                sys.stdin.buffer.read()
            finally:
                server.shutdown()
    finally:
        backend.shutdown()


if __name__ == "__main__":
    main()
