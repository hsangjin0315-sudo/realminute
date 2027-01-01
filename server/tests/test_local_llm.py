from __future__ import annotations

import itertools
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from realminute import local_llm
from realminute.ai import send
from realminute.local_llm import LocalAIError, LocalModel

SYSTEM = "작성 지침"
MATERIAL = "<녹취록>\n새벼리컨설팅 합성 회의\n</녹취록>\n"
ANSWER = "# 회의 주제\n"


class _IPv6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


class FakeLocalServer:
    def __init__(self, replies, host="127.0.0.1"):
        self.replies = replies
        self.seen: list[tuple[str, str, bytes]] = []
        self.release = threading.Event()
        self.hold: str | None = None
        self.hung_up = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self._serve(b"")

            def do_POST(self):
                self._serve(self.rfile.read(int(self.headers.get("content-length") or 0)))

            def _serve(self, body):
                path = self.path.split("?")[0]
                owner.seen.append((self.command, path, body))
                if path == owner.hold:
                    self.connection.settimeout(10)
                    if self.connection.recv(1) == b"":
                        owner.hung_up.set()
                    return
                status, reply = owner.replies.get(path, (404, {"error": "not found"}))
                raw = json.dumps(reply).encode()
                self.send_response(status)
                if status in (301, 302, 307):
                    self.send_header("Location", reply["location"])
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = _IPv6Server if ":" in host else ThreadingHTTPServer
        self._server = server((host, 0), Handler)
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()
        self.port = self._server.server_address[1]
        self.url = f"http://[{host}]:{self.port}" if ":" in host else f"http://{host}:{self.port}"

    def sent_meeting_text(self):
        return [path for _, path, body in self.seen if "새벼리".encode() in body]

    def close(self):
        self._server.shutdown()
        self._server.server_close()


def ollama(version="0.12.6", show=None, done="stop", answer_extra=None):
    return {
        "/api/version": (200, {"version": version}),
        "/api/show": (200, show if show is not None else {"details": {}, "model_info": {}}),
        "/api/chat": (200, {"message": {"role": "assistant", "content": ANSWER},
                            "done": True, "done_reason": done, **(answer_extra or {})}),
    }


def llamacpp(n_ctx=1000, count=100, finish="stop", total=150):
    return {
        "/props": (200, {"default_generation_settings": {"n_ctx": n_ctx}}),
        "/v1/chat/completions/input_tokens": (200, {"input_tokens": count}),
        "/v1/chat/completions": (200, {
            "choices": [{"finish_reason": finish, "message": {"content": ANSWER}}],
            "usage": {"total_tokens": total}}),
    }


@pytest.fixture
def serve():
    servers = []

    def start(replies, **kwargs):
        servers.append(FakeLocalServer(replies, **kwargs))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


@pytest.fixture(autouse=True)
def connections(monkeypatch):
    seen = []
    real = socket.socket.connect

    def connect(sock, address):
        seen.append(address)
        return real(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    return seen


def complete(model, should_cancel=lambda: False):
    return model.complete(SYSTEM, MATERIAL, send.Send(send.permit("local", lambda: True), should_cancel))


def failure(server, name="qwen3:8b"):
    try:
        complete(LocalModel(server.url if server else "", name))
    except LocalAIError as exc:
        return exc.kind
    return None


@pytest.mark.parametrize("url", [
    "http://localhost:11434", "http://0.0.0.0:11434", "http://127.0.0.2:11434", "http://10.0.0.5:11434",
    "http://[::ffff:127.0.0.1]:11434", "http://127.0.0.1.example.com:11434", "http://127.0.0.1@example.com:80",
    "http://example.com@127.0.0.1:11434", "https://127.0.0.1:11434", "http://127.0.0.1", "http://127.0.0.1:0",
    "http://127.0.0.1:70000", "http://127.0.0.1:11434/v1", "http://127.0.0.1:11434?x=1", "http://127.1:11434",
    "http://2130706433:11434", " http://127.0.0.1:11434", "http://127.0.0.1:11434\n", "",
])
def test_only_a_literal_loopback_address_is_accepted(url, connections):
    with pytest.raises(LocalAIError) as caught:
        LocalModel(url, "qwen3:8b")
    assert caught.value.kind == "address"
    assert connections == []


@pytest.mark.parametrize("name", [
    "gpt-oss:cloud", "gpt-oss:120b-cloud", "a/b:CLOUD", "x:1b-Cloud ",
    "gpt-oss: cloud", "gpt-oss:\tcloud", "gpt-oss:\u3000cloud", "x: 1b-cloud",
])
def test_a_cloud_model_name_is_refused_before_any_request(name, connections):
    with pytest.raises(LocalAIError) as caught:
        LocalModel("http://127.0.0.1:11434", name)
    assert caught.value.kind == "remote"
    assert connections == []


@pytest.mark.parametrize("name", ["cloud", "my-cloud", "registry.example:5000/cloud-model", "cloud:8b"])
def test_a_local_name_containing_cloud_is_accepted(name):
    LocalModel("http://127.0.0.1:11434", name)


@pytest.mark.parametrize(
    "version, remote_stub, over_limit, done, remote_answer",
    itertools.product(["0.12.5", "0.12.6", "0.40.25", "0.0.0", ""], [None, "remote_host", "remote_model"],
                      [False, True], ["stop", "length", "load"], [False, True]))
def test_ollama_decision_table(serve, version, remote_stub, over_limit, done, remote_answer):
    replies = ollama(version, {remote_stub: "https://ollama.com"} if remote_stub else None, done,
                     {"remote_host": "https://ollama.com"} if remote_answer else None)
    if over_limit:
        replies["/api/chat"] = (400, {"error": "the prompt is longer than the context length currently available"})
    server = serve(replies)

    got = failure(server)

    if version not in ("0.12.6", "0.40.25"):
        expected = "unsupported"
    elif remote_stub:
        expected = "remote"
    elif over_limit:
        expected = "too_long"
    elif remote_answer:
        expected = "remote"
    else:
        expected = {"stop": None, "length": "too_long", "load": "bad_output"}[done]
    assert got == expected
    reached_chat = expected not in ("unsupported",) and not remote_stub
    assert server.sent_meeting_text() == (["/api/chat"] if reached_chat else [])


@pytest.mark.parametrize(
    "has_counter, count, finish, total",
    itertools.product([True, False], [999, 1000, 5000], ["stop", "length", "tool_calls"],
                      [999, 1000, None]))
def test_llamacpp_decision_table(serve, has_counter, count, finish, total):
    replies = llamacpp(1000, count, finish, total)
    if not has_counter:
        del replies["/v1/chat/completions/input_tokens"]
    server = serve(replies)

    got = failure(server)

    if not has_counter:
        expected = "unsupported"
    elif count >= 1000 or finish == "length" or total == 1000:
        expected = "too_long"
    elif finish != "stop" or total is None:
        expected = "bad_output"
    else:
        expected = None
    assert got == expected
    assert ("/v1/chat/completions" in server.sent_meeting_text()) == (has_counter and count < 1000)


def test_ollama_is_told_to_refuse_instead_of_cutting(serve):
    server = serve(ollama())

    assert complete(LocalModel(server.url, "qwen3:8b")) == ANSWER

    sent = json.loads(server.seen[-1][2])
    assert (sent["truncate"], sent["shift"], sent["stream"]) == (False, False, False)
    assert [m["content"] for m in sent["messages"]] == [SYSTEM, MATERIAL]


@pytest.mark.parametrize("replies, expected", [
    (ollama(), ["/props", "/api/version", "/api/show", "/api/chat"]),
    (llamacpp(), ["/props", "/v1/chat/completions/input_tokens", "/v1/chat/completions"]),
])
def test_the_only_way_out_is_these_calls_to_the_model_server(serve, connections, monkeypatch, replies, expected):
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://192.0.2.1:9")
    server = serve(replies)

    complete(LocalModel(server.url, "qwen3:8b"))

    assert [path for _, path, _ in server.seen] == expected
    assert connections == [("127.0.0.1", server.port)] * len(expected)


def test_ipv6_loopback_works(serve):
    server = serve(llamacpp(), host="::1")

    assert complete(LocalModel(server.url, "qwen3:8b")) == ANSWER


@pytest.mark.parametrize("path", ["/api/version", "/api/show", "/api/chat"])
def test_a_redirect_is_not_followed(serve, connections, path):
    elsewhere = serve(ollama())
    replies = ollama()
    replies[path] = (307, {"location": elsewhere.url + path})
    server = serve(replies)

    assert failure(server) in ("unsupported", "failed")
    assert elsewhere.seen == []


def test_check_sends_no_meeting_text(serve):
    for replies in (ollama(), llamacpp()):
        server = serve(replies)
        LocalModel(server.url, "qwen3:8b").check()
        assert server.sent_meeting_text() == []
        assert not {"/api/chat", "/v1/chat/completions"} & {path for _, path, _ in server.seen}


def test_an_unknown_openai_compatible_server_gets_no_meeting_text(serve):
    server = serve({"/v1/chat/completions": llamacpp()["/v1/chat/completions"],
                    "/props": (200, {"error": "Unexpected endpoint"}),
                    "/api/version": (200, {"error": "Unexpected endpoint"})})

    assert failure(server) == "unsupported"
    assert server.sent_meeting_text() == []


@pytest.mark.parametrize("status, message, expected", [
    (503, "Loading model", "network"),
    (401, "Invalid API Key", "key"),
    (400, "model 'qwen3:8b' not found", "model"),
])
def test_a_llamacpp_refusal_is_not_called_an_unsupported_server(serve, status, message, expected):
    server = serve({"/props": (status, {"error": {"message": message}})})

    assert failure(server) == expected
    assert server.sent_meeting_text() == []


def test_check_refuses_a_llamacpp_build_that_cannot_count_tokens(serve):
    replies = llamacpp()
    del replies["/v1/chat/completions/input_tokens"]
    server = serve(replies)

    with pytest.raises(LocalAIError) as caught:
        LocalModel(server.url, "qwen3:8b").check()

    assert caught.value.kind == "unsupported"
    assert server.sent_meeting_text() == []


def test_a_missing_model_is_reported(serve):
    replies = ollama()
    replies["/api/show"] = (404, {"error": "model 'qwen3:8b' not found"})

    assert failure(serve(replies)) == "model"


def test_nothing_listening_is_a_network_failure():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    with pytest.raises(LocalAIError) as caught:
        complete(LocalModel(f"http://127.0.0.1:{port}", "qwen3:8b"))
    assert caught.value.kind == "network"
    assert caught.value.message.startswith("AI 작성 실패: 로컬 AI에 연결하지 못했습니다.")


def test_cancelling_hangs_up_so_the_model_stops(serve):
    server = serve(ollama())
    server.hold = "/api/chat"
    started = time.monotonic()

    with pytest.raises(InterruptedError):
        complete(LocalModel(server.url, "qwen3:8b"), lambda: bool(server.sent_meeting_text()))

    assert server.hung_up.wait(5)
    assert time.monotonic() - started < 5


def test_a_stuck_model_times_out(serve, monkeypatch):
    monkeypatch.setattr(local_llm, "TOTAL_SECONDS", 1)
    server = serve(ollama())
    server.hold = "/api/chat"

    assert failure(server) == "timeout"
    assert server.hung_up.wait(5)


@pytest.mark.parametrize("content", ["", " \n", None])
def test_an_empty_answer_is_a_failure(serve, content):
    replies = ollama()
    replies["/api/chat"][1]["message"]["content"] = content

    assert failure(serve(replies)) == "bad_output"


def test_the_module_imports_on_its_own():
    subprocess.run([sys.executable, "-c", "import realminute.local_llm"], check=True)
