from __future__ import annotations

import json
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from realminute import web
from realminute.caption_input import CaptionInputReceiver
from realminute.recording import RecordingServer

STRICT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; media-src 'self' blob:; font-src 'self'; connect-src 'self'; "
    "frame-ancestors 'none'; form-action 'self'; base-uri 'self'; object-src 'none'"
)
BUILT_DIR = Path(sys.argv[1])
PROBE_BYTES = (BUILT_DIR / "probe.js").read_bytes()
WORKLET_BYTES = (BUILT_DIR / "caption-processor.js").read_bytes()


class Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    frames = []
    opens = 0
    worklets = 0
    drops = {0, 2}
    stall = False
    open_delay = 0
    frame_delay = 0
    control_lock = threading.Lock()

    def log_message(self, *args):
        pass

    def _write(self, status, body, content_type, **_kw):
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _write_json(self, status, value):
        self._write(status, json.dumps(value).encode(), "application/json")

    def _write_html(self, status, value, **_kw):
        body = value.encode()
        self.send_response(int(status))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", STRICT_CSP)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        route = urlparse(self.path).path
        backend = web._MEET_BACKEND
        if route == "/":
            self._write_html(200, '<button id="start" disabled>합성 입력 시작</button><script type="module" src="/static/probe.js"></script>')
        elif route in ("/probe.js", "/static/probe.js"):
            self._write(200, PROBE_BYTES, "application/javascript")
        elif route == "/static/caption-processor.js":
            self.__class__.worklets += 1
            self._write(200, WORKLET_BYTES, "application/javascript")
        elif route == "/state":
            receiver = backend.caption_input
            with self.control_lock:
                frames = list(self.frames)
                opens = self.opens
                worklets = self.worklets
            runs = []
            for token in receiver.run_tokens():
                measured = receiver.measure(token)
                if measured is not None:
                    runs.append(dict(measured, run=token))
            self._write_json(200, {"runs": runs,
                                   "frames": frames, "opens": opens, "worklets": worklets})
        else:
            self._write_json(404, {"ok": False})

    def do_POST(self):
        route = urlparse(self.path)
        backend = web._MEET_BACKEND
        if route.path == "/new":
            session = backend.session_manager.create_session(title="Synthetic native input", owner="owner@example.com")
            backend.note_record_press(session.session_id, {"sends_to": ["google"]})
            self._write_json(200, {"sid": session.session_id})
            return
        if route.path == "/control":
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with self.control_lock:
                if "drops" in data:
                    self.__class__.drops = set(data["drops"])
                if "stall" in data:
                    self.__class__.stall = data["stall"]
                if "open_delay" in data:
                    self.__class__.open_delay = data["open_delay"]
                if "frame_delay" in data:
                    self.__class__.frame_delay = data["frame_delay"]
            self._write_json(200, {"ok": True})
            return
        if route.path == "/verify":
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            session = backend.session_manager.get_session(data["sid"])
            decoded = subprocess.run(["ffmpeg", "-v", "error", "-i", str(session.audio_path),
                                      "-f", "s16le", "-ar", "16000", "-ac", "1", "pipe:1"],
                                     capture_output=True, timeout=10, check=True).stdout
            values = struct.unpack(f"<{len(decoded) // 2}h", decoded)
            self._write_json(200, {"seconds": len(values) / 16000,
                                   "peak": max(abs(v) for v in values),
                                   "chunks": session.chunks_received,
                                   "status": session.status})
            return
        if route.path == "/api/meetings/caption-input/open":
            with self.control_lock:
                self.__class__.opens += 1
                delay = self.open_delay
            if delay:
                time.sleep(delay)
        if route.path == "/api/meetings/caption-input/frame":
            if self.frame_delay:
                time.sleep(self.frame_delay)
            seq = int(parse_qs(route.query)["seq"][0])
            with self.control_lock:
                self.frames.append(seq)
                self.frames[:] = self.frames[-256:]
                drop, stall = seq in self.drops, self.stall
                self.__class__.stall = False
            if drop:
                self.close_connection = True
                self._write_json(503, {"ok": False, "block": "synthetic-transient"})
                return
            if stall:
                time.sleep(1.4)
        if not self._route_meetings_post(route):
            self._write_json(404, {"ok": False})


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="caption-native-recordings-") as directory:
        backend = RecordingServer("127.0.0.1", 0, Path(directory), bind=False)
        backend.caption_input = CaptionInputReceiver()
        web._MEET_BACKEND = backend
        web._IDENTITY = lambda _handler: {"id": "owner@example.com"}
        server = ThreadingHTTPServer(("127.0.0.1", 0), Host)
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
        print(json.dumps({"port": server.server_address[1]}), flush=True)
        try:
            server.serve_forever()
        finally:
            server.server_close()
            backend.shutdown()
