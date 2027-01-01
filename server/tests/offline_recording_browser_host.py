from __future__ import annotations

import json
import mimetypes
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from realminute import web
from realminute.recording import RecordingServer

DIST = Path(sys.argv[1])
ROOT = Path(sys.argv[2])
ACCOUNTS = sys.argv[3:] == ["accounts"]
USERS = {"synth": "recorder@example.com", "other": "other@example.com"}
HTML = b"""<!doctype html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="/static/app/meetings-app.css">
<div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run" data-logout="none"></div>
<script type="module" src="/static/app/meetings-app.js"></script></html>"""


def cookie_user(handler):
    for part in handler.headers.get("Cookie", "").split("; "):
        name, _, value = part.partition("=")
        if name == "offline-test" and value in USERS:
            return USERS[value]
    return ""


class Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    def handle_one_request(self):
        if (ROOT.parent / "upstream-offline").is_file():
            self.close_connection = True
            return
        super().handle_one_request()

    def parse_request(self):
        if not super().parse_request():
            return False
        if (ROOT.parent / "upstream-502").is_file():
            self.close_connection = True
            self._meet_write_bytes(502, "text/html", b"<h1>bad gateway</h1>")
            return False
        return True

    def log_message(self, *_):
        pass

    def _security_headers(self):
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                         "media-src 'self' blob:; img-src 'self' data:; frame-ancestors 'none'")

    def _write_json(self, status, body):
        self._meet_write_bytes(status, "application/json", json.dumps(body).encode())

    def authorized(self):
        return bool(cookie_user(self))

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/test-login":
            query = parse_qs(parsed.query)
            self._meet_write_bytes(302, "text/plain", b"", {
                "Set-Cookie": "offline-test=%s; HttpOnly; Path=/; SameSite=Strict; Max-Age=10800"
                              % query.get("as", ["synth"])[0],
                "Location": query.get("next", ["/meetings"])[0],
            })
            return
        if ACCOUNTS and path == "/signed-out":
            self._meet_write_bytes(200, "text/html", b"<!doctype html><title>signed out</title>")
            return
        if ACCOUNTS and path in ("/", "/meetings") and not self.authorized():
            self._meet_write_bytes(303, "text/plain", b"", {"Location": "/signed-out"})
            return
        if not self.authorized():
            self._write_json(401, {"ok": False})
        elif ACCOUNTS and path == "/auth/session":
            self._write_json(200, {"user": cookie_user(self), "csrf": "synthetic"})
        elif path == "/meetings" or (ACCOUNTS and path == "/"):
            page = HTML
            if ACCOUNTS:
                user = cookie_user(self).encode()
                page = HTML.replace(b'data-logout="none"', b'data-logout-csrf="synthetic" data-user-id="%s" data-user-email="%s"'
                                    % (user, user))
            self._meet_write_bytes(200, "text/html", page, {"Cache-Control": "no-store"})
        elif path.startswith("/static/app/") and (asset := DIST / Path(path).name).is_file():
            self._meet_write_bytes(200, mimetypes.guess_type(asset)[0] or "application/octet-stream", asset.read_bytes())
        elif path == "/api/meetings/session" and "verify" in parse_qs(parsed.query) and (ROOT.parent / "withhold-proof").is_file():
            (ROOT.parent / "proof-attempted").touch()
            self._write_json(200, {"complete": False})
        elif not self._route_meetings_get(path, parse_qs(parsed.query), parsed):
            self._write_json(404, {"ok": False})

    def do_POST(self):
        parsed = urlparse(self.path)
        if not self.authorized():
            self._write_json(401, {"ok": False})
        elif ACCOUNTS and parsed.path == "/logout":
            self.rfile.read(int(self.headers["Content-Length"]))
            self._meet_write_bytes(303, "text/plain", b"", {
                "Set-Cookie": "offline-test=; HttpOnly; Path=/; SameSite=Strict; Max-Age=0", "Location": "/signed-out"})
        elif parsed.path == "/api/meetings/transcribe":
            self.rfile.read(int(self.headers["Content-Length"]))
            self._write_json(400, {"ok": False, "error": "Synthetic test has external models disabled."})
        elif not self._route_meetings_post(parsed):
            self._write_json(404, {"ok": False})


if __name__ == "__main__":
    backend = RecordingServer("127.0.0.1", 0, ROOT, bind=False)
    web._MEET_BACKEND = backend
    web.configure(identity=lambda handler: {"id": cookie_user(handler)},
                  photos=SimpleNamespace(list_photos=lambda _: []))
    host = ThreadingHTTPServer(("127.0.0.1", 0), Host)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=host.shutdown, daemon=True).start())
    print(json.dumps({"port": host.server_port}), flush=True)
    try:
        host.serve_forever()
    finally:
        host.server_close()
        backend.shutdown()
        backend.server_close()
