from __future__ import annotations

import http.client
import tempfile
from unittest.mock import patch

from realminute import intake


PAYLOAD = bytes((i % 251 for i in range(256 * 1024)))


def _read_remaining(body):
    pieces = []
    while True:
        chunk = body.read(65536)
        if not chunk:
            break
        pieces.append(chunk)
    return b"".join(pieces)


class _Resp:
    status = 200
    will_close = False

    def read(self):
        return b"ok"


def _make_conn_class():
    class Conn:
        instances: list = []

        def __init__(self, *args, **kwargs):
            self.consumed = b""
            self.seen_headers: dict = {}
            self.fail_getresponse = False
            self.fail_request_after = -1
            type(self).instances.append(self)

        def request(self, method, target, body=None, headers=None):
            self.seen_headers = dict(headers or {})
            if isinstance(body, (bytes, bytearray)):
                self.consumed = bytes(body)
            elif body is None:
                self.consumed = b""
            elif hasattr(body, "read"):
                if self.fail_request_after >= 0:
                    piece = body.read(self.fail_request_after)
                    self.consumed = piece
                    raise OSError("connection broke mid-send")
                self.consumed = _read_remaining(body)
            else:
                raise AssertionError("unexpected body type in test")

        def getresponse(self):
            if self.fail_getresponse:
                self.fail_getresponse = False
                raise http.client.RemoteDisconnected("closed after send")
            return _Resp()

        def close(self):
            pass

    Conn.instances = []
    return Conn


def _primed_http(Conn, url):
    http = intake.Http()
    assert http("GET", url) == (200, b"ok")
    assert len(Conn.instances) == 1
    return http


def test_reused_failure_resends_full_file_after_complete_send():
    Conn = _make_conn_class()
    url = "http://backend.example/upload"
    with patch("http.client.HTTPConnection", Conn):
        http = _primed_http(Conn, url)
        Conn.instances[0].fail_getresponse = True
        with tempfile.TemporaryFile() as fh:
            fh.write(PAYLOAD)
            fh.seek(0)
            status, _ = http(
                "POST", url, body=fh,
                headers={"Content-Type": "audio/webm", "Content-Length": str(len(PAYLOAD))},
            )
        assert status == 200
        assert len(Conn.instances) == 2
        retried = Conn.instances[1]
        assert retried.consumed == PAYLOAD
        assert retried.seen_headers.get("Content-Length") == str(len(PAYLOAD))


def test_reused_failure_resends_full_file_after_partial_send():
    Conn = _make_conn_class()
    url = "http://backend.example/upload"
    with patch("http.client.HTTPConnection", Conn):
        http = _primed_http(Conn, url)
        Conn.instances[0].fail_request_after = 1024
        with tempfile.TemporaryFile() as fh:
            fh.write(PAYLOAD)
            fh.seek(0)
            status, _ = http(
                "POST", url, body=fh,
                headers={"Content-Type": "audio/webm", "Content-Length": str(len(PAYLOAD))},
            )
        assert status == 200
        assert len(Conn.instances) == 2
        retried = Conn.instances[1]
        assert retried.consumed == PAYLOAD
        assert retried.seen_headers.get("Content-Length") == str(len(PAYLOAD))
