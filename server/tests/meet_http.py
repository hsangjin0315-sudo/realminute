from __future__ import annotations

import contextlib
import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from unittest import mock

from realminute import web
from test_web import _Host


@contextlib.contextmanager
def meet_http(backend):
    """Yield `call(method, path, body) -> (status, payload)`; `bytes` bodies go as they are."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def call(method, path, body=None):
        headers = {"X-Requested-With": "XMLHttpRequest"}
        if isinstance(body, dict):
            body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif body is not None:
            headers["Content-Type"] = "application/octet-stream"
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        finally:
            conn.close()
        if response.getheader("Content-Type", "").startswith("application/json"):
            return response.status, json.loads(raw)
        return response.status, raw

    try:
        with mock.patch.object(web, "_MEET_BACKEND", backend):
            yield call
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
