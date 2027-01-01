"""The reference team server behind an authentication proxy, with synthetic accounts."""
from __future__ import annotations

import http.client
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from realminute import backup_service, teamserver, web
from realminute.recording import RecordingServer

SECRET = "synthetic-proxy-secret-for-tests-only"


class ListenQueueTest(unittest.TestCase):
    def test_the_listen_queue_holds_fifty_simultaneous_uploads(self):
        self.assertGreaterEqual(teamserver._Server.request_queue_size, 50)


class TeamServerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dist = Path(tmp.name) / "dist"
        dist.mkdir()
        (dist / "meetings-app.js").write_text("// synthetic build", encoding="utf-8")
        (dist / "meetings-app.css").write_text("body{}", encoding="utf-8")
        (dist / "caption-processor.js").write_text("// synthetic processor", encoding="utf-8")
        (Path(tmp.name) / "outside.js").write_text("// not served", encoding="utf-8")
        for name in ("_IDENTITY", "meeting_photos", "_ACCESS", "_ACCESS_ADMINS", "_APPROVERS"):
            patch = mock.patch.object(web, name, getattr(web, name))
            patch.start()
            self.addCleanup(patch.stop)
        backend = RecordingServer("127.0.0.1", 0, Path(tmp.name) / "recordings", bind=False)
        patch = mock.patch.object(web, "_MEET_BACKEND", backend)
        patch.start()
        self.addCleanup(patch.stop)
        settings = teamserver.settings_from({"REALMINUTE_PROXY_SECRET": SECRET, "REALMINUTE_WEB_DIR": str(dist),
                                             "REALMINUTE_ADMIN_GROUPS": "admins"})
        server = teamserver.build_server(settings, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_port

    def request(self, method, path, user="seojin", *, secret=SECRET, body=None, headers=(), groups=""):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest(method, path)
        sent = [("X-Requested-With", "XMLHttpRequest")]
        if secret:
            sent.append(("X-RealMinute-Proxy-Secret", secret))
        if user:
            sent += [("X-Auth-Request-User", user), ("X-Auth-Request-Email", f"{user}@example.com")]
        if groups:
            sent.append(("X-Auth-Request-Groups", groups))
        if body is not None:
            sent.append(("Content-Length", str(len(body))))
        for name, value in [*sent, *headers]:
            conn.putheader(name, value)
        conn.endheaders(body)
        response = conn.getresponse()
        data = response.read().decode("utf-8", "replace")
        conn.close()
        return response.status, data, response.headers

    def test_nothing_is_served_without_the_proxys_secret_and_a_user(self):
        for path in ("/", "/meetings", "/api/meetings/sessions", "/api/meetings/ws", "/static/app/meetings-app.js"):
            for options in ({"secret": ""}, {"secret": "x" * 40}, {"user": ""}):
                status, raw, _ = self.request("GET", path, **options)
                self.assertEqual(status, 401, (path, options, raw))
        status, _, _ = self.request("POST", "/api/meetings/start", secret="", body=b"{}")
        self.assertEqual(status, 401)
        self.assertEqual(self.request("GET", "/healthz", user="", secret="")[0], 200)

    def test_a_repeated_identity_header_signs_nobody_in(self):
        status, _, _ = self.request("GET", "/api/meetings/sessions",
                                    headers=[("X-Auth-Request-User", "someone-else")])
        self.assertEqual(status, 401)

    def test_a_bare_carriage_return_cannot_add_an_identity_header(self):
        raw = ("GET /api/meetings/access/audit HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               f"X-RealMinute-Proxy-Secret: {SECRET}\r\nX-Auth-Request-User: yuna\r\n"
               "X-Other: a\rX-Auth-Request-Groups: admins\r\n\r\n").encode()
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as sock:
            sock.sendall(raw)
            self.assertIn(b" 400 ", sock.makefile("rb").readline())

    def test_backup_is_for_administrators_only(self):
        patch = mock.patch.object(web, "_BACKUP", backup_service.for_team_server(web._meetings_backend))
        patch.start()
        self.addCleanup(patch.stop)
        for action in ("setup", "run", "restore", "purge"):
            status, raw, _ = self.request("POST", "/api/backup", body=json.dumps({"action": action}).encode())
            self.assertEqual(status, 403, (action, raw))
        for view in ("", "snapshots", "meetings"):
            self.assertEqual(self.request("GET", f"/api/backup?view={view}")[0], 403, view)
        self.assertNotIn(" backup", self.request("GET", "/meetings")[1])
        status, raw, _ = self.request("GET", "/api/backup", groups="admins")
        self.assertEqual(status, 200, raw)
        self.assertIn(" backup", self.request("GET", "/meetings", groups="admins")[1])

    def test_page_and_built_files(self):
        status, page, headers = self.request("GET", "/meetings", user='seo"<jin')
        self.assertEqual(status, 200)
        self.assertNotIn('seo"<jin', page)
        self.assertIn("app-header accounts upload-90mb", page)
        self.assertIn("/static/app/meetings-app.js", page)
        self.assertEqual(headers["Cache-Control"], "private, no-store")
        for path, kind in (("/static/app/meetings-app.js", "text/javascript"),
                           ("/static/app/meetings-app.css", "text/css"),
                           ("/caption-processor.js", "text/javascript")):
            status, _, headers = self.request("GET", path)
            self.assertEqual((status, headers["Content-Type"]), (200, kind), path)
        for path in ("/static/app/../outside.js", "/static/app/" + quote("../outside.js", safe=""), "/outside.js"):
            self.assertEqual(self.request("GET", path)[0], 404, path)

    def test_two_accounts_keep_their_meetings_apart(self):
        status, raw, _ = self.request("POST", "/api/meetings/start", body=json.dumps(
            {"prepare": True, "title": "Demo review", "time_zone": "Asia/Seoul"}).encode())
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session_id"]
        self.assertEqual(self.request("GET", f"/api/meetings/session?id={sid}")[0], 200)
        self.assertEqual(self.request("GET", f"/api/meetings/session?id={sid}", user="yuna")[0], 404)
        self.assertEqual(self.request("GET", f"/api/meetings/photos?session_id={sid}")[0], 200)
        self.assertEqual(self.request("GET", "/api/meetings/access/audit", user="yuna")[0], 403)
        self.assertEqual(self.request("GET", "/api/meetings/access/audit", user="yuna", groups="team, admins")[0], 200)

    def test_a_page_can_ask_which_account_the_proxy_signed_in(self):
        status, body, _ = self.request("GET", "/auth/session")
        self.assertEqual((status, json.loads(body)["user"]), (200, "seojin"))
        status, body, _ = self.request("GET", "/auth/session", user="minji", headers=[("X-RealMinute-Page-User", "seojin")])
        self.assertEqual(status, 401)

    def test_the_page_policy_lets_the_proxy_sign_out_end_at_another_address(self):
        headers = self.request("GET", "/")[2]
        self.assertEqual(headers["Content-Security-Policy"], teamserver.PAGE_CSP)
        self.assertEqual(headers["Server"], "RealMinute")

    def test_sign_out_goes_to_the_proxy_only_with_the_pages_token(self):
        page = self.request("GET", "/")[1]
        token = page.split('data-logout-csrf="')[1].split('"')[0]
        form = [("Content-Type", "application/x-www-form-urlencoded")]
        status, _, headers = self.request("POST", "/logout", body=f"csrf={token}".encode(), headers=form)
        self.assertEqual((status, headers["Location"]), (303, "/oauth2/sign_out"))
        self.assertEqual(self.request("POST", "/logout", body=b"csrf=wrong", headers=form)[0], 403)
        self.assertEqual(self.request("POST", "/logout", user="yuna", body=f"csrf={token}".encode(),
                                      headers=form)[0], 403)

    def test_it_refuses_to_start_without_a_secret_or_a_web_build(self):
        for environ in ({}, {"REALMINUTE_PROXY_SECRET": "short"},
                        {"REALMINUTE_PROXY_SECRET": SECRET, "REALMINUTE_WEB_DIR": "/nonexistent-example"}):
            with self.assertRaises(ValueError):
                teamserver.settings_from(environ)


if __name__ == "__main__":
    unittest.main()
