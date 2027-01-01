import html
import json
import os
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

from realminute import web
from realminute.recording import RecordingServer
from realminute.recording.inputs import store_optional_inputs
from test_web import _Host

DIST = Path(__file__).resolve().parents[2] / "apps/web/dist"
ASSETS = {
    "/meetings-app.js": "text/javascript",
    "/meetings-app.css": "text/css",
    **{f"/{font.name}": "font/woff2" for font in DIST.glob("meetings-font-*.woff2")},
}
PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="/meetings-app.css"></head><body><div id="app" data-user-email="{}"></div>
<script type="module" src="/meetings-app.js"></script></body></html>"""

ALICE = "alice@example.com"
BOB = "bob@example.com"
DIRECTORY = {
    "organization": "예시기관",
    "people": [
        {"department": "기획", "name": "예시 가람", "role": "담당"},
        {"department": "지원", "name": "예시 나래"},
        {"department": "지원", "name": "예시 보람"},
    ],
}
HISTORY = [
    ("예시 주간 점검", "2026-12-20", "예시기관: 예시 가람 담당, 예시 나래"),
    ("예시 주간 점검", "2026-12-10", "예시기관: 예시 가람 담당"),
    ("예시 사업 협의", "2026-12-25", "예시기관: 예시 보람\n협력 기관: 외부 한명"),
    ("예시 점검 협의", "2026-12-24", "예시기관: 예시 가람 담당, 예시 보람"),
]


class ManualPrepHost(_Host):
    def do_GET(self):  # noqa: N802
        if self.path in ("/", "/meetings", "/meetings/"):
            account = html.escape(self.headers.get("X-Synthetic-Account", ALICE), quote=True)
            return self._write_html(200, PAGE.format(account))
        if self.path in ASSETS:
            return self._write(200, (DIST / self.path[1:]).read_bytes(), ASSETS[self.path])
        return super().do_GET()


def identity(handler):
    account = handler.headers.get("X-Synthetic-Account", ALICE)
    return {"id": account, "name": "Demo " + account.split("@")[0]}


def main():
    root = Path(sys.argv[1])
    directory = root / "directory.json"
    directory.write_text(json.dumps(DIRECTORY, ensure_ascii=False), encoding="utf-8")
    os.environ["MINUTES_ATTENDEE_DIRECTORY"] = str(directory)
    backend = RecordingServer("127.0.0.1", 0, root / "recordings", bind=False)
    try:
        web._MEET_BACKEND = backend
        web.configure(
            identity=identity,
            photos=SimpleNamespace(list_photos=lambda directory: []),
            markdown_render=SimpleNamespace(render=lambda text: SimpleNamespace(html=text, toc=[])),
            security=SimpleNamespace(sanitize_html=html.escape),
        )
        web.configure_access(enabled=True, admin_groups=["admin"])
        web._wire_live(backend)
        for index, (title, date, participants) in enumerate(HISTORY):
            session = backend.session_manager.create_session(
                title=title, title_source="explicit", owner=ALICE, meeting_date=date,
            )
            store_optional_inputs(session, participants_text=participants)
            session.stop(duration_seconds=60 + index)
        prepared = backend.session_manager.create_session(
            title="", status="preparing", owner=ALICE,
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), ManualPrepHost) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                print(json.dumps({"port": server.server_port, "sid": prepared.session_id}), flush=True)
                sys.stdin.buffer.read()
            finally:
                server.shutdown()
    finally:
        backend.shutdown()


if __name__ == "__main__":
    main()
