import argparse
import base64
import socket
import http.client
import json
import queue
import threading
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode


def wait_for_origin(proc, timeout=20):
    pending = queue.Queue()
    reader = threading.Thread(target=lambda: pending.put(proc.stdout.readline(65)), daemon=True)
    reader.start()
    try:
        line = pending.get(timeout=timeout).rstrip(b"\r\n")
    except queue.Empty:
        raise subprocess.TimeoutExpired(proc.args, timeout) from None
    if not re.fullmatch(rb"http://127[.]0[.]0[.]1:[0-9]{1,5}", line):
        raise RuntimeError("서버 주소를 확인하지 못했습니다.")
    return line.decode()


def stop_server(proc, timeout=20):
    try:
        if proc.poll() is None:
            if proc.stdin:
                proc.stdin.close()
            else:
                proc.send_signal(signal.SIGINT)
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        if code:
            raise subprocess.CalledProcessError(code, proc.args)
    finally:
        proc.stdout.close()


def check_edit_room(port, origin, cookie, sid, version):
    def receive(stream, kind):
        for _ in range(20):
            header = stream.read(2)
            if kind == "close" and (not header or header[0] == 0x88):
                return
            op, size = header
            assert op == 0x81 and not size & 128
            if size in (126, 127):
                size = int.from_bytes(stream.read(2 if size == 126 else 8), "big")
            assert size <= 8_000_000
            event = json.loads(stream.read(size))
            assert event["t"] != "error", event
            if event["t"] == kind:
                return event
        raise AssertionError(kind)

    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock, sock.makefile("rb") as stream:
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        sock.sendall((f"GET /api/meetings/ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                      f"Origin: {origin}\r\nCookie: {cookie}\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        assert stream.readline().startswith(b"HTTP/1.1 101 ")
        http.client.parse_headers(stream)
        receive(stream, "hello")
        message = json.dumps(dict(t="edit.join", sid=sid, doc="minutes", join="demo")).encode()
        mask = secrets.token_bytes(4)
        length = bytes([128 | len(message)]) if len(message) < 126 else b"\xfe" + len(message).to_bytes(2, "big")
        sock.sendall(b"\x81" + length + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(message)))
        state = receive(stream, "edit.state")
        assert (state["sid"], state["base"], state["join"]) == (sid, version, "demo")
        assert state["room"] and state["doc"] == "minutes"
        sock.sendall(b"\x88\x80" + secrets.token_bytes(4))
        receive(stream, "close")
        print("PASS authenticated edit.join", version, flush=True)


def check(args, root):
    command = [sys.executable, "-I", str(Path(__file__).with_name("local_server.py")), "--data", root]
    desktop = getattr(args, "desktop", False)
    password = secrets.token_hex(32)
    if desktop:
        command.append("--desktop")
    else:
        subprocess.run(command + ["--init", "tester"], input=(password + "\n") * 2,
                       text=True, check=True, timeout=20, start_new_session=True, stderr=subprocess.DEVNULL)
    cookie = ""

    def request(path, body=None, status=200, mime="application/json", **headers):
        nonlocal cookie
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        if isinstance(body, dict):
            body = json.dumps(body)
        conn.request("GET" if body is None else "POST", path, body,
                     {"Origin": origin, "Content-Type": mime, "Cookie": cookie,
                      "X-Requested-With": "XMLHttpRequest", **headers})
        response = conn.getresponse()
        raw = response.read()
        assert response.status == status, (path, response.status, raw[:350])
        if response.getheader("Set-Cookie") and path in ("/login", "/launch"):
            cookie = response.getheader("Set-Cookie").split(";")[0]
        conn.close()
        content_type = response.getheader("Content-Type") or ""
        if content_type.startswith("application/json"):
            return json.loads(raw)
        if content_type == "application/wasm":
            return raw
        return raw.decode()

    form = "application/x-www-form-urlencoded"
    api = "/api/meetings/"

    def check_completed(sid):
        session = request(api + "session?finish_check=1&session_id=" + sid)["session"]
        assert session["session_id"] == sid and session["status"] == "completed", session["status"]

    def execute(sid, operation="", expected="transcript_completed"):
        options = {"operation": operation} if operation else {"force_short": True}
        options["author_choice"] = {"choice": "none", "sends_to": []}
        job = request(api + "transcribe", dict(session_id=sid, dry_run=False, **options), 202)
        for _ in range(240):
            snapshot = request(api + "job?job_id=" + job["job_id"])
            result = snapshot["job"]
            if result.get("stage") in ("failed", "review_pending", "transcript_completed", "cancelled"):
                break
            time.sleep(.5)
        assert result["stage"] == expected, str(result)[:450]
        return snapshot

    def produce(sid):
        query = "?session_id=" + sid
        execute(sid)
        transcript = request(api + "transcript" + query)["transcript"]
        first = re.split(r"(?<=[.!?。])\s+|\n+", transcript.strip())[0]
        text = f"# Festival\n\n## 회의 개요\n\n- 목적: 점검\n\n## 결정 사항\n\n- {first}\n"
        save_user_edit_version((root / "recordings" / sid).resolve(), text, {})
        request(api + "minutes/edit", dict(session_id=sid, base_version=1, minutes=text + "- 확인\n"))
        print("Transcript characters", len(transcript), flush=True)
        return transcript, request(api + "minutes" + query)["minutes"]

    port = 0
    for attempt in range(2):
        proc = subprocess.Popen(command + ["--port", str(0 if desktop else port), "--model", args.model, "--dist", args.dist],
                                stdout=subprocess.PIPE, stdin=subprocess.PIPE if desktop else None, start_new_session=True)
        try:
            if desktop:
                password = secrets.token_hex(32)
                proc.stdin.write((password + "\n").encode())
                proc.stdin.flush()
            origin = wait_for_origin(proc)
            if attempt:
                if not desktop:
                    assert origin == f"http://127.0.0.1:{port}"
                    assert cookie.startswith(f"rm_{port}=")
                port = int(origin.rsplit(":", 1)[1])
                request(api + "minutes" + query, status=401)
            port = int(origin.rsplit(":", 1)[1])
            request(api + "sessions", status=401)
            request(api + "start", {}, 401)
            request("/meetings-app.js", status=401)
            request(api + "ws", status=401)
            request("/", status=403, Host="other.example")
            request("/login", "user=tester&password=wrong", 401, form)
            if desktop:
                request("/launch", status=403, **{"X-App-Start": "bad"})
                request("/launch", status=303, **{"X-App-Start": password})
            else:
                request("/login", urlencode(dict(user="tester", password=password)), 303, form)
            page = request("/")
            csrf = re.search('data-logout-csrf="([^"]+)"', page)[1]
            for asset in ("meetings-app.js", "meetings-app.css", "caption-processor.js"):
                assert request("/" + asset).strip()
            assert request("/meetings-app.wasm").startswith(b"\x00asm")
            request(api + "start", {}, 403, Origin="https://other.example")
            request(api + "authoring-choices", {}, 403)
            if not attempt:
                audio = args.audio.read_bytes()
                request(api + "start", {"time_zone": "Invalid/Zone"}, 400)
                request(api + "upload?mime_type=audio/webm&time_zone=Invalid%2FZone", audio, 400, "audio/webm")
                route = api + "upload?title=Festival&mime_type=audio/webm&speech_language=ko-en&time_zone=Asia%2FSeoul"
                keyed = route + "&upload_key=" + secrets.token_hex(16)
                upload = request(keyed, audio, 200, "audio/webm")
                assert upload["session_id"]
                metadata = set(root.rglob("metadata.json"))
                assert len(metadata) == 1
                retry = request(keyed, audio, 200, "audio/webm")
                assert set(root.rglob("metadata.json")) == metadata
                assert retry["dedup"] and retry["session_id"] == upload["session_id"]
                request(api + "stop", dict(session_id=upload["session_id"]))
                legacy = request(route, audio, 200, "audio/webm")
                assert legacy["session_id"] != upload["session_id"]
                request(api + "stop", dict(session_id=legacy["session_id"]))
                print("PASS keyed retry and legacy upload", flush=True)
                sid = request(api + "start", {"title": "Festival", "mime_type": "audio/webm",
                                              "speech_language": "en", "time_zone": "Asia/Seoul"})["session_id"]
                query = "?session_id=" + sid
                request(api + "chunk" + query + "&seq=0", audio, 200, "audio/webm")
                request(api + "stop", dict(session_id=sid, duration_seconds=20, chunk_total=1))
                assert upload["session_id"] != sid
                sessions = (sid, upload["session_id"])
                for key in sessions:
                    check_completed(key)
                pending = request(api + "transcribe", dict(session_id=sid, dry_run=False, force_short=True), 202)
                cancelled = request(api + "cancel", dict(session_id=sid))
                assert cancelled["cancelled"] and cancelled["job_id"] == pending["job_id"]
                execute(sid, "author_only", "failed")
                sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server/src"))
                from realminute.fileio import atomic_write_text
                from realminute.job import save_user_edit_version
                originals = {key: produce(key) for key in sessions}
                assert request(api + "job?job_id=" + pending["job_id"])["job"]["stage"] == "cancelled"
                languages = sorted(request(api + "session?session_id=" + key)["session"]["speech_language"]
                                   for key in sessions)
                assert languages == ["en", "ko-en"], languages
                print("PASS cancel and languages", languages)
                check_edit_room(port, origin, cookie, sid, 2)
                edited = originals[sid][1] + "\n- 수정 확인\n"
                request(api + "minutes/edit", dict(session_id=sid, base_version=2, minutes=edited))
                saved = request(api + "minutes" + query)["minutes"]
                assert saved.strip() == edited.strip()
                other = upload["session_id"]
                refreshed = execute(other, "transcript_only", "transcript_completed")
                assert refreshed["minutes_index"]["current_version"] == 2
                assert len(refreshed["minutes_index"]["versions"]) == 2
                directory = (root / "recordings" / other).resolve()
                assert directory.parent == (root / "recordings").resolve()
                corrected = "수요일에 축제를 열기로 결정했습니다."
                full = directory / "meeting_input_bundle.md"
                atomic_write_text(full, corrected)
                assert request(api + "transcript?session_id=" + other)["transcript"] == corrected
                protected = (full, directory / "transcription_bundle.json", directory / "minutes/v2/minutes.md")
                before = [p.read_bytes() for p in protected]
                assert before[2].decode() == originals[other][1]
                execute(other, "author_only", "failed")
                assert [p.read_bytes() for p in protected] == before
                originals[other] = (corrected, originals[other][1])
                print("PASS missing transcript, transcript_only and author_only")
            assert [p.read_bytes() for p in protected] == before
            assert request(api + "minutes?session_id=" + other)["version"] == 2
            assert request(api + "session" + query)["session"]["minutes_current_version"] == 3
            for key, zone in ((sid, "Asia/Seoul"), (other, "Asia/Seoul")):
                assert request(api + "session?session_id=" + key)["session"]["time_zone"] == zone
            print("PASS recording and upload time zones")
            for key, (transcript, original) in originals.items():
                check_completed(key)
                suffix = "?session_id=" + key
                assert request(api + "transcript" + suffix)["transcript"] == transcript
                assert request(api + "minutes" + suffix)["minutes"] == (saved if key == sid else original)
            assert sid in json.dumps(request(api + "sessions"))
            check_edit_room(port, origin, cookie, sid, 3)
            assert "수정 확인" in request(api + "minutes/download" + query)
            assert request(api + "minutes" + query)["version"] == 3
            request("/logout", "csrf=bad", 403, form)
            request("/logout", urlencode(dict(csrf=csrf)), 303, form)
            request(api + "minutes/download" + query, status=401)
            if not attempt:
                request("/login", urlencode(dict(user="owner" if desktop else "tester", password=password)), 303, form)
                request(api + "sessions")
        finally:
            stop_server(proc)
        print("PASS", "restart" if attempt else "recording")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--desktop", action="store_true")
    for option in ("audio", "model", "dist"):
        parser.add_argument("--" + option, type=Path, required=True)
    with tempfile.TemporaryDirectory() as directory:
        check(parser.parse_args(), Path(directory))
