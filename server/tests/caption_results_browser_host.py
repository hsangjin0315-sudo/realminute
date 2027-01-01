from __future__ import annotations

import json
import re
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from realminute import live as live_mod
from realminute import web
from realminute.caption_input import CaptionInputReceiver
from realminute.caption_results import ProviderFailure, Segment, SegmentId, SegmentRevision
from realminute.live import SUMMARY_KEYS
from realminute.recording import RecordingServer

OWNER = "caption-synth@example.com"
VIEWER = "caption-viewer@example.com"
MARKER = "합성자막"
STRICT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; media-src 'self' blob:; font-src 'self'; connect-src 'self'; "
    "frame-ancestors 'none'; form-action 'self'; base-uri 'self'; object-src 'none'"
)

HELPER_PATH = Path(__file__).resolve().parent.parent.parent / "apps" / "web" / "tests" / "caption-preview-synth.cjs"
DIST_DIR = Path(sys.argv[1])


def _synth_script() -> str:
    text = HELPER_PATH.read_text(encoding="utf-8")
    marker = "const SYNTH_SCRIPT = `"
    start = text.index(marker) + len(marker)
    end = text.rindex("`;")
    return text[start:end]


SYNTH_SCRIPT = _synth_script()

FAIL_WRAPPER = """window.__captionFailArmed = false;
window.__captionFailCount = 0;
(function () {
  var RealAC = window.AudioContext;
  if (!RealAC) return;
  window.AudioContext = new Proxy(RealAC, {
    construct: function (target, args) {
      if (window.__captionFailArmed && args && args.length > 0) {
        window.__captionFailArmed = false;
        window.__captionFailCount += 1;
        throw new Error("synthetic caption context denied");
      }
      return Reflect.construct(target, args);
    },
  });
})();
"""

APP_HTML = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>caption test</title>
<link rel="stylesheet" href="/static/meetings-app.css">
</head>
<body>
<div id="app" data-caption-input="1" data-product="RealMinute"></div>
<script src="/caption-synth.js"></script>
<script src="/caption-fail-wrapper.js"></script>
<script type="module" src="/static/meetings-app.js"></script>
</body>
</html>
"""


class Script:
    def __init__(self) -> None:
        self.next_id = 1
        self.rev = 0
        self.lock = threading.Lock()

    def __call__(self, emit, frame, deadline):
        with self.lock:
            ident = self.next_id
            self.rev += 1
            rev = self.rev
        span = max(1, len(frame.pcm) // 2)
        start = frame.sample_offset
        text = f"{MARKER}진행-{ident}-{rev}"
        emit(Segment(id=SegmentId(ident), revision=SegmentRevision(rev), kind="partial",
                     text=text, first_seq=frame.seq, last_seq=frame.seq,
                     start_sample=start, end_sample=start + span))
        if frame.seq % 4 == 3:
            with self.lock:
                if ident == self.next_id:
                    self.next_id += 1
                    self.rev = 0
            emit(Segment(id=SegmentId(ident), revision=SegmentRevision(rev), kind="final",
                         text=f"{MARKER}확정-{ident}", first_seq=frame.seq,
                         last_seq=frame.seq, start_sample=start, end_sample=start + span))
        return True


class FailingScript:
    def __call__(self, emit, frame, deadline):
        emit(Segment(id=SegmentId(999999), revision=SegmentRevision(1), kind="final",
                     text="   ", first_seq=frame.seq, last_seq=frame.seq,
                     start_sample=frame.sample_offset,
                     end_sample=frame.sample_offset + max(1, len(frame.pcm) // 2)))
        return True


class FakeStream:
    def __init__(self, emit, script):
        self._emit = emit
        self._script = script

    def feed(self, frame, *, deadline):
        return self._script(self._emit, frame, deadline)

    def close(self, *, deadline):
        return None


class FakeProvider:
    def __init__(self, make_script):
        self._make_script = make_script
        self.emits = 0
        self.lock = threading.Lock()

    def open(self, key, sample_rate, emit, *, notify, deadline, cancelled):
        def counting(segment):
            with self.lock:
                self.emits += 1
            return emit(segment)

        return FakeStream(counting, self._make_script())


class BudgetProvider(FakeProvider):
    def open(self, key, sample_rate, emit, *, notify, deadline, cancelled):
        def refuse(emit_unused, frame, deadline_unused):
            notify(ProviderFailure(reason="budget-exhausted"))
            return True

        return FakeStream(emit, refuse)


class Host(web.MeetingsHandlerMixin, BaseHTTPRequestHandler):
    frames = []
    chunks = 0
    opens = 0
    worklets = 0
    drops = set()
    stall = False
    open_delay = 0
    snapshot_429 = 0
    snapshot_malformed_once = False
    snapshot_oversize_once = False
    snapshot_delay = 0.0
    pause_delay = 0.0
    fail_provider = False
    fail_budget = False
    control_lock = threading.Lock()

    def log_message(self, *args):
        pass

    def _write(self, status, body, content_type, **_kw):
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _write_json(self, status, value):
        self._write(status, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8")

    def _write_html(self, status, value, **_kw):
        body = value.encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", STRICT_CSP)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _spoof_session(self, spec):
        backend = web._MEET_BACKEND
        sid = str(spec.get("sid") or "")
        if not sid:
            self._write_json(400, {"ok": False})
            return
        session = backend.session_manager.get_session(sid)
        base = session.to_dict() if session is not None else {"session_id": sid, "status": "recording"}
        summary = {key: spec.get(key, base.get(key)) for key in SUMMARY_KEYS}
        summary["session_id"] = sid
        live_mod.HUB.session_changed(summary)
        self._write_json(200, {"ok": True})

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        if route == "/":
            self._write_html(200, APP_HTML)
            return
        if route == "/caption-synth.js":
            self._write(200, SYNTH_SCRIPT.encode("utf-8"), "application/javascript")
            return
        if route == "/caption-fail-wrapper.js":
            self._write(200, FAIL_WRAPPER.encode("utf-8"), "application/javascript")
            return
        if route in ("/meetings-app.js", "/static/meetings-app.js"):
            self._write(200, (DIST_DIR / "meetings-app.js").read_bytes(), "application/javascript")
            return
        if route in ("/meetings-app.css", "/static/meetings-app.css"):
            self._write(200, (DIST_DIR / "meetings-app.css").read_bytes(), "text/css")
            return
        if route == "/static/caption-processor.js":
            self.__class__.worklets += 1
            self._write(200, (DIST_DIR / "caption-processor.js").read_bytes(), "application/javascript")
            return
        if route == "/state":
            backend = web._MEET_BACKEND
            receiver = backend.caption_input
            with self.control_lock:
                frames = list(self.frames)
                chunks = self.chunks
                opens = self.opens
                worklets = self.worklets
            provider = receiver.provider if receiver is not None else None
            emits = provider.emits if provider is not None else 0
            runs = receiver.run_tokens() if receiver is not None else []
            measured = [receiver.measure(t) for t in runs] if receiver is not None else []
            try:
                sockets = sum(1 for c in live_mod.HUB.conns if not c.closed)
            except Exception:
                sockets = 0
            self._write_json(200, {"runs": measured, "frames": frames, "chunks": chunks, "opens": opens,
                                   "worklets": worklets, "emits": emits, "sockets": sockets})
            return
        if route.startswith("/api/meetings/"):
            if self._route_meetings_get(route, parse_qs(parsed.query), parsed):
                return
        self._write_json(404, {"ok": False})

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/meetings/"):
            if self._route_meetings_delete(parsed):
                return
        self._write_json(404, {"ok": False})

    def do_POST(self):
        parsed = urlparse(self.path)
        route = parsed
        if route.path == "/control":
            length = int(self.headers.get("Content-Length", "0") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
            with self.control_lock:
                if "drops" in data:
                    self.__class__.drops = set(data["drops"])
                if "stall" in data:
                    self.__class__.stall = data["stall"]
                if "open_delay" in data:
                    self.__class__.open_delay = data["open_delay"]
                if "snapshot_429" in data:
                    self.__class__.snapshot_429 = int(data["snapshot_429"])
                if "snapshot_malformed_once" in data:
                    self.__class__.snapshot_malformed_once = bool(data["snapshot_malformed_once"])
                if "snapshot_oversize_once" in data:
                    self.__class__.snapshot_oversize_once = bool(data["snapshot_oversize_once"])
                if "snapshot_delay" in data:
                    self.__class__.snapshot_delay = float(data["snapshot_delay"])
                if "pause_delay" in data:
                    self.__class__.pause_delay = float(data["pause_delay"])
                if "fail_provider" in data:
                    self.__class__.fail_provider = bool(data["fail_provider"])
                    backend = web._MEET_BACKEND
                    receiver = backend.caption_input
                    if receiver is not None:
                        make_script = FailingScript if data["fail_provider"] else Script
                        backend.caption_input = CaptionInputReceiver(provider=FakeProvider(make_script))
                        try:
                            receiver.shutdown()
                        except Exception:
                            pass
            if "fail_budget" in data:
                self.__class__.fail_budget = bool(data["fail_budget"])
                backend = web._MEET_BACKEND
                receiver = backend.caption_input
                if receiver is not None:
                    provider = BudgetProvider(Script) if data["fail_budget"] else FakeProvider(Script)
                    backend.caption_input = CaptionInputReceiver(provider=provider)
                    try:
                        receiver.shutdown()
                    except Exception:
                        pass
            if "spoof_session" in data:
                self._spoof_session(data["spoof_session"] or {})
                return
            self._write_json(200, {"ok": True})
            return
        if route.path == "/verify":
            length = int(self.headers.get("Content-Length", "0") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
            session = web._MEET_BACKEND.session_manager.get_session(data["sid"])
            decoded = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(session.audio_path),
                 "-f", "s16le", "-ar", "16000", "-ac", "1", "pipe:1"],
                capture_output=True, timeout=20, check=True).stdout
            values = struct.unpack(f"<{len(decoded) // 2}h", decoded)
            marker = MARKER.encode("utf-8")
            leftovers = []
            transcripts = []
            for path in sorted(session.session_dir.rglob("*")):
                if path.is_file():
                    name = path.name
                    if re.search(r"transcript|minutes", name, re.IGNORECASE):
                        transcripts.append(name)
                    try:
                        if marker in path.read_bytes():
                            leftovers.append(name)
                    except OSError:
                        pass
            self._write_json(200, {"seconds": len(values) / 16000,
                                   "peak": max([abs(v) for v in values] or [0]),
                                   "chunks": session.chunks_received,
                                   "status": session.status,
                                   "leftovers": leftovers,
                                   "transcripts": transcripts})
            return
        if route.path == "/api/meetings/transcribe":
            self._write_json(400, {"ok": False, "block": "test-blocked",
                                   "error": "test host blocks transcription"})
            return
        if route.path == "/api/meetings/captions/snapshot":
            with self.control_lock:
                pending_429 = self.snapshot_429
                malformed = self.snapshot_malformed_once
                oversize = self.snapshot_oversize_once
                delay = self.snapshot_delay
                if pending_429 > 0:
                    self.__class__.snapshot_429 = pending_429 - 1
                if malformed:
                    self.__class__.snapshot_malformed_once = False
                if oversize:
                    self.__class__.snapshot_oversize_once = False
            if pending_429 > 0 or malformed or oversize:
                try:
                    length = int(self.headers.get("Content-Length", "0") or 0)
                    if length > 0:
                        self.rfile.read(min(length, 8192))
                except (OSError, ValueError):
                    pass
            if pending_429 > 0:
                self._write_json(429, {"ok": False, "block": "caption-busy",
                                       "retryable": True,
                                       "error": "자막 요청이 많습니다. 잠시 뒤 다시 시도하세요."})
                return
            if malformed:
                self._write(200, b"not json", "application/json")
                return
            if oversize:
                self._write(200, b" " * 70000, "application/json")
                return
            if delay:
                time.sleep(delay)
        if route.path == "/api/meetings/caption-input/open":
            with self.control_lock:
                self.__class__.opens += 1
                delay = self.open_delay
            if delay:
                time.sleep(delay)
        if route.path == "/api/meetings/caption-input/frame":
            query = parse_qs(route.query)
            try:
                seq = int(query["seq"][0])
            except (KeyError, ValueError, IndexError):
                seq = -1
            with self.control_lock:
                self.frames.append(seq)
                self.frames[:] = self.frames[-512:]
                drop, stall = seq in self.drops, self.stall
                self.__class__.stall = False
            if drop:
                self.close_connection = True
                self._write_json(503, {"ok": False, "block": "synthetic-transient"})
                return
            if stall:
                time.sleep(1.4)
        if route.path == "/api/meetings/chunk":
            with self.control_lock:
                self.__class__.chunks += 1
        if route.path == "/api/meetings/pause":
            with self.control_lock:
                delay = self.pause_delay
            if delay:
                time.sleep(delay)
        if not self._route_meetings_post(route):
            self._write_json(404, {"ok": False})


def test_identity(handler):
    identity = handler.headers.get("X-Synthetic-Identity", OWNER)
    return {"id": identity, "name": "Caption Synth"} if identity in (OWNER, VIEWER) else {}


class _Server(ThreadingHTTPServer):
    request_queue_size = 64


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="caption-panel-") as directory:
        backend = RecordingServer("127.0.0.1", 0, Path(directory) / "rec", bind=False)
        backend.caption_input = CaptionInputReceiver(provider=FakeProvider(Script))
        web._MEET_BACKEND = backend
        web.configure(identity=test_identity, photos=SimpleNamespace(list_photos=lambda _directory: []))
        server = _Server(("127.0.0.1", 0), Host)
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(
            target=server.shutdown, daemon=True).start())
        print(json.dumps({"port": server.server_address[1]}), flush=True)
        try:
            server.serve_forever()
        finally:
            server.server_close()
            backend.shutdown()
