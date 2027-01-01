import json
import subprocess
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import pytest

from realminute import transcribe
from realminute.recording.transcribing import _run_cancellable


def _run(tmp_path, method, *, state="ACTIVE", poll="ACTIVE", generate=None, delete_fails=False):
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"synthetic")
    deleted = []

    def urlopen(request, timeout=None):
        url = request.full_url
        reply = mock.MagicMock()
        reply.__enter__.return_value = reply
        reply.headers = {"X-Goog-Upload-URL": "https://upload-target.example"}
        body = {"state": poll, "name": "files/x", "uri": "u"}
        if request.get_method() == "DELETE":
            deleted.append(url)
            if delete_fails:
                raise urllib.error.URLError("synthetic")
        elif "upload-target" in url:
            body = {"file": {"name": "files/x", "uri": "u", "state": state}}
        elif url.endswith(":generateContent"):
            if generate:
                raise generate
            body = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "[00:01] A: hi"}]}}]}
        reply.read.return_value = json.dumps(body).encode()
        return reply

    client = transcribe.GeminiTranscribeClient(api_key="synthetic")
    with mock.patch("urllib.request.urlopen", urlopen), mock.patch("time.sleep"), \
            mock.patch.object(transcribe, "get_audio_duration_sec", return_value=2.0):
        try:
            result = getattr(client, method)(audio)
        except (RuntimeError, TimeoutError) as exc:
            result = exc
        transcribe._wait_for_deletes()
        return result, deleted


GONE = [transcribe.GeminiTranscribeClient.BASE_URL + "/v1beta/files/x"]


@pytest.mark.parametrize("method", ["transcribe", "transcribe_llm"])
@pytest.mark.parametrize("delete_fails", [False, True])
def test_deleted_after_success_and_a_failed_delete_keeps_the_result(tmp_path, method, delete_fails):
    result, deleted = _run(tmp_path, method, delete_fails=delete_fails)
    assert "segments" in result and deleted == GONE


@pytest.mark.parametrize("method", ["transcribe", "transcribe_llm"])
@pytest.mark.parametrize("failure, message", [
    ({"generate": urllib.error.HTTPError("u", 503, "x", {}, mock.MagicMock(read=lambda: b"{}"))}, "503"),
    ({"generate": TimeoutError("lost reply")}, "lost reply"),
    ({"state": "PROCESSING", "poll": "FAILED"}, "파일 처리 실패"),
    ({"state": "PROCESSING", "poll": "PROCESSING"}, "준비가 늦어"),
])
def test_deleted_after_failure_and_the_failure_is_unchanged(tmp_path, method, failure, message):
    error, deleted = _run(tmp_path, method, delete_fails=True, **failure)
    assert message in str(error) and deleted == GONE


CHILD = """
import sys
from pathlib import Path
from realminute import transcribe
client = transcribe.GeminiTranscribeClient(api_key="synthetic")
client.BASE_URL = sys.argv[1]
client.UPLOAD_URL = sys.argv[1] + "/upload"
transcribe.get_audio_duration_sec = lambda _: 2.0
for _ in range(int(sys.argv[4])):
    try:
        print(len(getattr(client, sys.argv[2])(Path(sys.argv[3]))["segments"]), flush=True)
    except RuntimeError:
        print("failed", flush=True)
"""


@pytest.fixture
def silent_delete_api():
    release, deletes = threading.Event(), []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, status, body, headers=()):
            data = json.dumps(body).encode()
            self.send_response(status)
            for name, value in (*headers, ("Content-Length", str(len(data)))):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/upload":
                self._reply(200, {}, [("X-Goog-Upload-URL", base + "/bytes")])
            elif self.path == "/bytes":
                self._reply(200, {"file": {"name": "files/x", "uri": "u", "state": "ACTIVE"}})
            elif server.generate_status == 200:
                self._reply(200, {"candidates": [{"finishReason": "STOP", "content": {
                    "parts": [{"text": "[00:01] A: hi"}]}}]})
            else:
                self._reply(server.generate_status, {})

        def do_DELETE(self):
            deletes.append(self.path)
            release.wait(90)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.generate_status = 200
    server.deletes = deletes
    base = server.base = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    release.set()
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("method", ["transcribe", "transcribe_llm"])
@pytest.mark.parametrize("status", [200, 503])
def test_unanswered_delete_holds_neither_the_result_nor_the_job_limit(tmp_path, silent_delete_api, method, status):
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"synthetic")
    silent_delete_api.generate_status = status
    started = time.monotonic()
    done = _run_cancellable(
        [sys.executable, "-c", CHILD, silent_delete_api.base, method, str(audio), "3"],
        timeout=20, poll=0.1)
    assert time.monotonic() - started < 15
    assert done.returncode == 0, done.stderr
    segments = done.stdout.split()
    assert len(segments) == 3 and (segments[0] == "failed") == (status != 200)
    assert silent_delete_api.deletes == ["/v1beta/files/x"] * 3
    assert audio.read_bytes() == b"synthetic"
