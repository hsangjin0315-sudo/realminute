#!/usr/bin/env python3
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import http.client
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
from unittest import mock

IOS = Path(__file__).resolve().parents[1]
ROOT = IOS.parents[1]
sys.path.insert(0, str(ROOT / "server" / "src"))
sys.path.insert(0, str(ROOT / "server" / "tests"))

from realminute import live, teamserver, web
from realminute.recording import RecordingServer
from test_web import _Host


FAKE_USER = "synthetic-user@example.com"
FAKE_COOKIE = "rm_synth_session=fake-token-0001"


def make_self_signed_cert(work: Path) -> tuple[Path, Path]:
    cert = work / "cert.pem"
    key = work / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-keyout", str(key), "-out", str(cert),
            "-days", "1", "-nodes",
            "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return cert, key


def build_check(work: Path) -> Path:
    binary = work / "server_segment_check"
    sources = ["Bridge", "Contract", "PersonalPCTrust", "LinkReconnectAdapter", "Vault",
               "SegmentUploader", "ServerSegmentTransport", "Tests/server_segment_check"]
    subprocess.run(["swiftc", "-o", str(binary), *[str(IOS / f"{name}.swift") for name in sources]], check=True)
    return binary


@contextmanager
def serving_tls(server, cert: Path, key: Path):
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certfile=str(cert), keyfile=str(key))
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()


def run_check(binary: Path, port: int, backend: RecordingServer, cookie: str, *more_cookies: str) -> None:
    origin = f"https://127.0.0.1:{port}"
    conn = http.client.HTTPSConnection("127.0.0.1", port, context=ssl._create_unverified_context(), timeout=10)
    conn.request("GET", "/api/meetings/device-profile", headers={
        "Cookie": cookie,
        "Origin": origin,
        "X-Requested-With": "XMLHttpRequest",
    })
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    assert resp.status == 200, f"device-profile status={resp.status} body={body!r}"
    principal = json.loads(body.decode("utf-8"))["principal"]

    proc = subprocess.run([str(binary), origin, principal, cookie, *more_cookies], capture_output=True, text=True)
    assert proc.returncode == 0, f"server_segment_check failed: {proc.stderr}"
    out = proc.stdout.strip()
    print(out)
    tokens = dict(part.split("=", 1) for part in out.split() if "=" in part)
    sid = tokens["sid"]
    expected_sha = tokens["pcm_sha256"]
    session = backend.session_manager.get_session(sid)
    assert session is not None, f"session {sid} not found on server"
    audio_bytes = session.audio_path.read_bytes()
    assert audio_bytes[:4] == b"RIFF", "server audio is not WAV"
    server_pcm_sha = hashlib.sha256(audio_bytes[44:]).hexdigest()
    assert server_pcm_sha == expected_sha, f"PCM mismatch: server={server_pcm_sha} local={expected_sha}"
    trashed = tokens["trashed"]
    assert backend.session_manager.get_session(trashed) is None, "cancelled meeting is still listed"
    kept = [path for path in (Path(backend.session_manager.base_dir) / "_trash").rglob("*.wav")
            if trashed in str(path) and hashlib.sha256(path.read_bytes()[44:]).hexdigest() == expected_sha]
    assert kept, f"cancelled meeting's full audio is not in the trash: {trashed}"
    expected_sessions = 2 if more_cookies else 1
    assert len(backend.session_manager.sessions) == expected_sessions, (
        f"expected {expected_sessions} sessions, got {len(backend.session_manager.sessions)}"
    )
    print(f"VERIFIED server_audio_bytes={len(audio_bytes)} server_pcm_sha256={server_pcm_sha}")


def check_host_identity(binary: Path, work: Path, cert: Path, key: Path) -> None:
    backend = RecordingServer("127.0.0.1", 0, work / "recordings", bind=False)

    def fake_identity(handler):
        cookie = handler.headers.get("Cookie", "")
        if FAKE_COOKIE in cookie:
            return {"id": FAKE_USER}
        return {"id": ""}

    with (
        mock.patch.object(live, "HUB", live.Hub()),
        mock.patch.object(web, "_MEET_BACKEND", backend),
        mock.patch.object(web, "_IDENTITY", fake_identity),
        mock.patch.object(web, "_NOTE_EDIT_ALLOWED", None),
    ):
        try:
            with serving_tls(ThreadingHTTPServer(("127.0.0.1", 0), _Host), cert, key) as port:
                run_check(binary, port, backend, FAKE_COOKIE)
        finally:
            backend.server_close()


def check_local_accounts(binary: Path, work: Path, cert: Path, key: Path) -> None:
    recordings = work / "local-recordings"
    dist = work / "dist"
    dist.mkdir()
    for name in ("meetings-app.js", "meetings-app.css", "caption-processor.js"):
        (dist / name).write_text("", encoding="utf-8")
    backend = RecordingServer("127.0.0.1", 0, recordings, bind=False)
    patched = ("_IDENTITY", "meeting_photos", "_ACCESS", "_ACCESS_ADMINS", "_APPROVERS")
    with (
        mock.patch.object(live, "HUB", live.Hub()),
        mock.patch.object(web, "_MEET_BACKEND", backend),
        mock.patch.multiple(web, **{name: getattr(web, name) for name in patched}),
    ):
        settings = teamserver.settings_from({
            "REALMINUTE_AUTH_MODE": "local",
            "MINUTES_RECORDINGS_DIR": str(recordings),
            "REALMINUTE_WEB_DIR": str(dist),
        })
        server = teamserver.build_server(settings, "127.0.0.1", 0)
        store = server.account_store
        try:
            password = "synthetic-passphrase-0001"
            owner = store.bootstrap_admin(FAKE_USER, "Synthetic Owner", password)
            _, invite = store.create_invite(owner["id"])
            other = store.signup_with_invite(invite, "other-user@example.com", "Synthetic Other", password)
            cookies = [f"{teamserver.HTTPS_COOKIE}={store.create_session(user)[1]}"
                       for user in (owner, owner, other)]
            with serving_tls(server, cert, key) as port:
                run_check(binary, port, backend, *cookies)
        finally:
            store.close()
            backend.server_close()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="rm-server-seg-") as tmp:
        work = Path(tmp)
        cert, key = make_self_signed_cert(work)
        binary = build_check(work)
        check_host_identity(binary, work, cert, key)
        check_local_accounts(binary, work, cert, key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
