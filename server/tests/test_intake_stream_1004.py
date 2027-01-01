from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

from realminute.intake import Puller


PART_LEN = 256 * 1024
PARTS = 8
DATA = bytes(((i * 2654435761) & 0xFF for i in range(PART_LEN)))


class StreamingFakeHttp:
    def __init__(self, kind="upload"):
        self.posts = []
        self.kind = kind
        digest = hashlib.sha256()
        for _ in range(PARTS):
            digest.update(DATA)
        self.sha = digest.hexdigest()

    def seal(self):
        if self.kind == "upload":
            return {"parts": PARTS, "bytes": PARTS * PART_LEN, "sha256": self.sha,
                    "meta": {"kind": "upload", "upload_query": "title=demo",
                             "mime_type": "audio/webm"}}
        return {"parts": PARTS, "bytes": PARTS * PART_LEN, "sha256": self.sha,
                "meta": {"kind": "attachment", "filename": "demo.pdf",
                         "session_id": "sess-demo",
                         "mime_type": "application/octet-stream"}}

    def __call__(self, method, url, body=None, headers=None):
        if method == "GET" and "/parts/" in url:
            return 200, DATA
        if method == "POST" and ("/api/meetings/upload?" in url or "/api/meetings/attachment?" in url):
            self.posts.append((url, body, dict(headers or {})))
            streamed = b"".join(self._chunks(body))
            assert streamed == DATA * PARTS
            if "/api/meetings/upload?" in url:
                return 200, json.dumps({"session_id": "sid-1"}).encode()
            return 200, b'{"ok": true}'
        raise AssertionError(f"unexpected call {method} {url}")

    @staticmethod
    def _chunks(body):
        if isinstance(body, (bytes, bytearray)):
            yield bytes(body)
            return
        while True:
            piece = body.read(64 * 1024)
            if not piece:
                break
            yield piece


def _puller(fake, tmp):
    return Puller("https://intake.example", "tok", "http://backend:9999",
                  Path(tmp) / "state", http=fake, log=lambda m: None)


def test_upload_body_streams_from_disk():
    fake = StreamingFakeHttp(kind="upload")
    with tempfile.TemporaryDirectory() as tmp:
        out = _puller(fake, tmp)._upload("item1", fake.seal())
    assert out.get("outcome") == "uploaded"
    assert len(fake.posts) == 1
    _, body, headers = fake.posts[0]
    assert not isinstance(body, (bytes, bytearray))
    assert hasattr(body, "read")
    assert headers.get("Content-Length") == str(PARTS * PART_LEN)


def test_attachment_body_streams_from_disk():
    fake = StreamingFakeHttp(kind="attachment")
    with tempfile.TemporaryDirectory() as tmp:
        out = _puller(fake, tmp)._put_file("item1", fake.seal())
    assert out.get("outcome") == "uploaded"
    assert len(fake.posts) == 1
    _, body, headers = fake.posts[0]
    assert not isinstance(body, (bytes, bytearray))
    assert hasattr(body, "read")
    assert headers.get("Content-Length") == str(PARTS * PART_LEN)


def test_part_failure_stays_retryable():
    fake = StreamingFakeHttp(kind="upload")

    def failing(method, url, body=None, headers=None):
        if method == "GET" and url.endswith("/parts/3"):
            return 500, b""
        return fake(method, url, body=body, headers=headers)

    with tempfile.TemporaryDirectory() as tmp:
        out = _puller(failing, tmp)._upload("item1", fake.seal())
    assert out.get("outcome") == "retry"
