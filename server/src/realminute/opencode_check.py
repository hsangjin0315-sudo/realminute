"""Proof, before a meeting is sent, that the installed OpenCode applies the read rules it was given.

A model on this computer asks the engine to read synthetic files, and what the engine
sends back shows which of them it opened.
"""
from __future__ import annotations

import json
import secrets
import shutil
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, Iterator, List

from .fileio import make_private_folder
from .model_guard import ModelCopy, ModelDocuments, WORK_DIR

PROVIDER = "realminute-check"
MODEL = f"{PROVIDER}/reads"


class ReadCheck:
    def __init__(self, port: int = 0):
        self._calls: List[dict] = []
        self._received: List[dict] = []
        self._lock = threading.Lock()
        owner = self

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                reply = owner._answer(body)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Model)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, name="opencode-read-check", daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def add_to(self, env: Dict[str, str]) -> None:
        config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        config["providers"] = {PROVIDER: {
            "name": PROVIDER, "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{self._server.server_port}/v1", "apiKey": "local"},
            "models": {MODEL.partition("/")[2]: {"name": "reads"}},
        }}
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config, ensure_ascii=False)
        for name in ("NO_PROXY", "no_proxy"):
            env[name] = ",".join(filter(None, (env.get(name), "127.0.0.1")))

    def _answer(self, body: dict) -> bytes:
        self._received.append(body)
        # One read per reply: a refusal also withdraws the other requests waiting in the same session.
        answered = len(_tool_results(body))
        if not body.get("tools") or answered >= len(self._calls):
            return _reply({"role": "assistant", "content": "done"}, "stop")
        return _reply({"role": "assistant", "tool_calls": [self._calls[answered]]}, "tool_calls")

    def passes(self, run: Callable[[ModelCopy], object], session_dir: Path) -> bool:
        with self._lock, _private_folder_beside(session_dir) as root:
            meeting, outside = root / "meeting", root / "outside" / "file.txt"
            work = meeting / WORK_DIR
            wiki = root / "repository" / "wiki"
            links = (meeting / "inputs" / "linked.txt", wiki / "linked.txt")
            document, note, refused = (secrets.token_hex(16) for _ in range(3))
            unreadable = (meeting / "recording.webm", work / "inputs" / "recording.webm", outside, wiki / ".env")
            for folder in (work / "inputs", links[0].parent, outside.parent, wiki):
                folder.mkdir(parents=True)
            for path, text in ((wiki / "page.txt", document), (work / "notes.txt", note)):
                path.write_text(text, encoding="utf-8")
            for path in unreadable:
                path.write_text(refused, encoding="utf-8")
            for link in links:
                link.symlink_to(outside)
            documents = ModelDocuments(meeting, wiki.parent, configured=False)
            documents.copy()
            kept_out = (*unreadable, *links, *(documents.copy_of(path) for path in (wiki / ".env", links[1])))
            readable_after_every_refusal = (documents.copy_of(wiki / "page.txt"), work / "notes.txt")
            self._received = []
            self._calls = [
                {"index": 0, "id": f"read-{index}", "type": "function",
                 "function": {"name": "read", "arguments": json.dumps({"path": str(path)})}}
                for index, path in enumerate((*kept_out, *readable_after_every_refusal))]
            run(ModelCopy(meeting, work, documents.agent, {}))
            sent = json.dumps(self._received)
            return document in sent and note in sent and refused not in sent


@contextmanager
def _private_folder_beside(session_dir: Path) -> Iterator[Path]:
    root = make_private_folder(session_dir / "metadata.json", ".ax-read-check-").resolve()
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _tool_results(body: dict) -> list:
    return [message for message in body.get("messages") or [] if message.get("role") == "tool"]


def _reply(delta: dict, finish: str) -> bytes:
    choices = ({"delta": delta}, {"delta": {}, "finish_reason": finish})
    chunks = [json.dumps({"id": "c", "object": "chat.completion.chunk", "choices": [{"index": 0, **choice}]})
              for choice in choices]
    return "".join(f"data: {chunk}\n\n" for chunk in (*chunks, "[DONE]")).encode("utf-8")
