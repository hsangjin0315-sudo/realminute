#!/usr/bin/env python3
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
from pathlib import Path
import ssl
import subprocess
import tempfile
from unittest import mock

from run_server_segment_check import IOS, make_self_signed_cert, serving_tls

from realminute import live, teamserver, web
from realminute.recording import RecordingServer


class SignInRedirect(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        self.send_response(302)
        self.send_header("Location", "https://sign-in.example/login")
        self.send_header("Content-Length", "0")
        self.end_headers()


def prepare_meeting(port: int, cookie: str, csrf: str) -> str:
    conn = http.client.HTTPSConnection("127.0.0.1", port, context=ssl._create_unverified_context(), timeout=10)
    headers = {"Cookie": cookie, "Origin": f"https://127.0.0.1:{port}", "X-Requested-With": "XMLHttpRequest",
               "Content-Type": "application/json", "X-CSRF-Token": csrf}
    conn.request("POST", "/api/meetings/start", body=json.dumps({"prepare": True, "title": "Prepared"}), headers=headers)
    started = json.loads(conn.getresponse().read())
    conn.request("GET", "/api/meetings/device-profile", headers=headers)
    principal = json.loads(conn.getresponse().read())["principal"]
    conn.close()
    return started["session_id"], principal


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="rm-expiry-") as tmp:
        work = Path(tmp)
        cert, key = make_self_signed_cert(work)
        binary = work / "session_expiry_check"
        sources = ["Bridge", "Contract", "PersonalPCTrust", "LinkReconnectAdapter", "Vault",
                   "SegmentUploader", "ServerSegmentTransport", "Tests/session_expiry_check"]
        subprocess.run(["swiftc", "-module-cache-path", str(work / "modules"), "-o", str(binary),
                        *[str(IOS / f"{name}.swift") for name in sources]], check=True)
        dist = work / "dist"
        dist.mkdir()
        for name in ("meetings-app.js", "meetings-app.css", "caption-processor.js"):
            (dist / name).write_text("", encoding="utf-8")
        recordings = work / "recordings"
        backend = RecordingServer("127.0.0.1", 0, recordings, bind=False)
        patched = ("_IDENTITY", "meeting_photos", "_ACCESS", "_ACCESS_ADMINS", "_APPROVERS")
        with (
            mock.patch.object(live, "HUB", live.Hub()),
            mock.patch.object(web, "_MEET_BACKEND", backend),
            mock.patch.multiple(web, **{name: getattr(web, name) for name in patched}),
        ):
            server = teamserver.build_server(teamserver.settings_from({
                "REALMINUTE_AUTH_MODE": "local",
                "MINUTES_RECORDINGS_DIR": str(recordings),
                "REALMINUTE_WEB_DIR": str(dist),
            }), "127.0.0.1", 0)
            store = server.account_store
            try:
                owner = store.bootstrap_admin("owner@example.com", "Synthetic Owner", "synthetic-passphrase-0001")
                session, token = store.create_session(owner)
                cookie = f"{teamserver.HTTPS_COOKIE}={token}"
                with serving_tls(server, cert, key) as port:
                    with serving_tls(ThreadingHTTPServer(("127.0.0.1", 0), SignInRedirect), cert, key) as away:
                        prepared, principal = prepare_meeting(port, cookie, session["csrf_token"])
                        subprocess.run([str(binary), f"https://127.0.0.1:{port}", principal, cookie, prepared,
                                        f"https://127.0.0.1:{away}"], check=True, timeout=90)
                assert list(backend.session_manager.sessions) == [prepared], list(backend.session_manager.sessions)
                meeting = backend.session_manager.get_session(prepared)
                assert meeting.title == "Prepared", meeting.title
                assert meeting.audio_path.stat().st_size > 44, "no audio on the prepared meeting"
                print(f"VERIFIED one_meeting={prepared} status={meeting.status}")
            finally:
                store.close()
                backend.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
