from __future__ import annotations

import contextlib
import http.client
import io
import itertools
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from realminute import teamserver, web
from realminute.recording import RecordingServer, config

SECRET = "synthetic-proxy-secret-for-tests-only"


class _Served(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dist = self.root / "dist"
        self.dist.mkdir()
        (self.dist / "meetings-app.js").write_text("// synthetic build", encoding="utf-8")
        for name in ("_IDENTITY", "meeting_photos", "_ACCESS", "_ACCESS_ADMINS", "_APPROVERS", "_DEVELOPER"):
            patch = mock.patch.object(web, name, getattr(web, name))
            patch.start()
            self.addCleanup(patch.stop)
        backend = RecordingServer("127.0.0.1", 0, self.root / "recordings", bind=False)
        patch = mock.patch.object(web, "_MEET_BACKEND", backend)
        patch.start()
        self.addCleanup(patch.stop)

    def serve(self, settings):
        server = teamserver.build_server(settings, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_port

    def request(self, method, path, headers, body=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest(method, path, skip_host=True)
        conn.putheader("Host", host or f"127.0.0.1:{self.port}")
        for name, value in headers:
            conn.putheader(name, value)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        response = conn.getresponse()
        data = response.read().decode("utf-8", "replace")
        conn.close()
        return response.status, data


class DeveloperQueryTest(_Served):
    def start_server(self, developer):
        env = {"REALMINUTE_PROXY_SECRET": SECRET, "REALMINUTE_WEB_DIR": str(self.dist),
               "REALMINUTE_ADMIN_GROUPS": "admins"}
        if developer:
            env["REALMINUTE_DEVELOPER"] = "1"
        self.serve(teamserver.settings_from(env))

    def as_user(self, method, path, groups="", body=None):
        headers = [("X-Requested-With", "XMLHttpRequest"), ("X-RealMinute-Proxy-Secret", SECRET),
                   ("X-Auth-Request-User", "seojin")]
        if groups:
            headers.append(("X-Auth-Request-Groups", groups))
        return self.request(method, path, headers, body)

    def meeting(self, groups=""):
        status, raw = self.as_user("POST", "/api/meetings/start", groups, json.dumps(
            {"prepare": True, "title": "Demo review", "time_zone": "Asia/Seoul"}).encode())
        self.assertEqual(status, 200, raw)
        return json.loads(raw)["session_id"]

    def test_off_by_default_even_for_an_admin(self):
        self.start_server(developer=False)
        sid = self.meeting("admins")
        self.assertEqual(self.as_user("GET", f"/api/meetings/developer?session_id={sid}", "admins")[0], 404)
        self.assertNotIn("data-developer", self.as_user("GET", "/", "admins")[1])

    def test_an_ordinary_account_gets_nothing_and_no_paths(self):
        self.start_server(developer=True)
        sid = self.meeting()
        self.assertEqual(self.as_user("GET", f"/api/meetings/developer?session_id={sid}")[0], 404)
        self.assertNotIn("data-developer", self.as_user("GET", "/")[1])
        self.assertNotIn(str(self.root), self.as_user("GET", f"/api/meetings/session?id={sid}")[1])

    def test_an_admin_sees_paths_commands_and_counts(self):
        self.start_server(developer=True)
        sid = self.meeting("admins")
        status, raw = self.as_user("GET", f"/api/meetings/developer?session_id={sid}", "admins")
        self.assertEqual(status, 200, raw)
        info = json.loads(raw)
        self.assertIn(str(self.root), info["paths"]["audio"])
        self.assertIn(str(self.root), info["commands"]["transcribe_dry_run"])
        self.assertIn("--dry-run", info["commands"]["transcribe_dry_run"])
        self.assertEqual((info["chunks_received"], info["bytes_written"], info["job"]), (0, 0, None))
        self.assertIn('data-developer="1"', self.as_user("GET", "/", "admins")[1])

    def test_other_replies_keep_hiding_server_paths_from_an_admin(self):
        self.start_server(developer=True)
        sid = self.meeting("admins")
        self.assertNotIn(str(self.root), self.as_user("GET", f"/api/meetings/session?id={sid}", "admins")[1])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe") and shutil.which("whisper-cli"),
                     "media tools required")
class DesktopDeveloperTest(unittest.TestCase):
    def test_the_desktop_app_reads_the_setting_before_it_clears_the_environment(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        work = Path(folder.name).resolve()
        (work / "dist").mkdir()
        for name in ("meetings-app.js", "meetings-app.css", "meetings-app.wasm", "caption-processor.js"):
            (work / "dist" / name).write_text("x")
        (work / "model.bin").write_text("x")
        secret = secrets.token_hex(32)
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve().parents[2] / "scripts/local_server.py"),
             "--data", str(work / "data"), "--desktop", "--port", "0", "--model", str(work / "model.bin"),
             "--dist", str(work / "dist"), "--no-phone-qr"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "REALMINUTE_DEVELOPER": "1"})
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, 30)
        self.addCleanup(process.stdin.close)
        process.stdin.write(secret + "\n")
        process.stdin.flush()
        connection = http.client.HTTPConnection(process.stdout.readline().strip().removeprefix("http://"), timeout=30)
        self.addCleanup(connection.close)

        def send(path, headers):
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            return response, response.read().decode()

        launched, _ = send("/launch", {"X-App-Start": secret})
        cookie = {"Cookie": launched.getheader("Set-Cookie").split(";")[0]}
        self.assertIn('data-developer="1"', send("/meetings", cookie)[1])
        response, raw = send("/api/meetings/developer?session_id=20260101_000000_none", cookie)
        self.assertEqual(response.status, 404, raw)
        self.assertIn("세션", json.loads(raw)["error"])


class NoLoginRunTest(_Served):
    def env(self, **extra):
        return {"REALMINUTE_WEB_DIR": str(self.dist), "REALMINUTE_DEVELOPER": "1", **extra}

    def test_refused_without_the_developer_setting_or_off_loopback(self):
        with self.assertRaisesRegex(ValueError, "REALMINUTE_DEVELOPER"):
            teamserver.settings_from({"REALMINUTE_WEB_DIR": str(self.dist)}, no_login_data=self.root)
        for env in (self.env(), self.env(REALMINUTE_ALLOW_PLAIN_HTTP="1")):
            with self.assertRaisesRegex(ValueError, "loopback"):
                teamserver.build_server(teamserver.settings_from(env, no_login_data=self.root), "0.0.0.0", 0)

    def test_serves_and_records_on_loopback_without_an_account(self):
        self.serve(teamserver.settings_from(self.env(), no_login_data=self.root / "recordings"))
        ajax = [("X-Requested-With", "XMLHttpRequest")]
        status, page = self.request("GET", "/", [])
        self.assertEqual(status, 200)
        self.assertIn('data-developer="1"', page)
        self.assertIn('data-logout="none"', page)
        status, raw = self.request("POST", "/api/meetings/start", ajax, json.dumps(
            {"title": "Demo review", "time_zone": "Asia/Seoul"}).encode())
        self.assertEqual(status, 200, raw)
        sid = json.loads(raw)["session_id"]
        self.assertEqual(self.request("GET", f"/api/meetings/developer?session_id={sid}", [])[0], 200)
        self.assertEqual(self.request("GET", "/", [], host=f"localhost:{self.port}")[0], 200)
        self.assertFalse((self.root / "recordings" / "_auth").exists())

    def test_a_name_that_only_resolves_here_or_a_proxy_is_refused(self):
        self.serve(teamserver.settings_from(self.env(), no_login_data=self.root / "recordings"))
        for options in ({"host": f"rebound.example:{self.port}"}, {"host": "127.0.0.1:1"}):
            self.assertEqual(self.request("GET", "/", [], **options)[0], 403, options)
        for header in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP"):
            self.assertEqual(self.request("GET", "/", [(header, "203.0.113.9")])[0], 403, header)


class NoLoginArgumentsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "dist").mkdir()
        (self.root / "dist" / "meetings-app.js").write_text("// synthetic build", encoding="utf-8")
        for name in ("_IDENTITY", "meeting_photos", "_ACCESS", "_ACCESS_ADMINS", "_APPROVERS", "_DEVELOPER",
                     "_MEET_BACKEND"):
            patch = mock.patch.object(web, name, getattr(web, name))
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(config, "_recordings_root_hook", config._recordings_root_hook)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(os.chdir, os.getcwd())

    def serve_once(self, argv, developer):
        env = {"REALMINUTE_WEB_DIR": str(self.root / "dist"), "REALMINUTE_PROXY_SECRET": SECRET}
        if developer:
            env["REALMINUTE_DEVELOPER"] = "1"
        web._MEET_BACKEND = mock.Mock(recordings_dir=str(self.root / "unused"))
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(teamserver.signal, "signal"), \
                mock.patch.object(teamserver._Server, "serve_forever", side_effect=KeyboardInterrupt) as serve, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                code = teamserver.main(argv)
            except SystemExit as exc:
                code = exc.code
        return serve.called, code

    def test_only_an_accepted_run_opens_or_creates_the_data_folder(self):
        table = itertools.product((True, False), (None, "", "  ", "new/meetings"), (True, False),
                                  ("127.0.0.1", "0.0.0.0"), (False, True))
        for number, (no_login, data, developer, host, init_admin) in enumerate(table):
            with self.subTest(no_login=no_login, data=data, developer=developer, host=host, init_admin=init_admin):
                cwd = self.root / f"cwd{number}"
                cwd.mkdir()
                os.chdir(cwd)
                argv = ["--port", "0", "--host", host]
                argv += ["--no-login"] if no_login else []
                argv += [] if data is None else ["--data", data]
                argv += ["--init-admin"] if init_admin else []
                accepted = (no_login and data == "new/meetings" and developer and host == "127.0.0.1"
                            and not init_admin)
                signed_in_server = not no_login and data is None and not init_admin
                served = accepted or signed_in_server
                self.assertEqual(self.serve_once(argv, developer), (served, 0 if served else 2))
                self.assertEqual([path.relative_to(cwd).as_posix() for path in sorted(cwd.rglob("*"))],
                                 ["new", "new/meetings"] if accepted else [])

    def test_a_taken_port_creates_nothing(self):
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            served = self.serve_once(["--no-login", "--data", str(self.root / "meetings"),
                                    "--port", str(taken.getsockname()[1])], True)
        self.assertEqual(served, (False, 2))
        self.assertFalse((self.root / "meetings").exists())


if __name__ == "__main__":
    unittest.main()
