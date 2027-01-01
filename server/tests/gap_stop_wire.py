"""Produce portal stop wire from the real handler for the browser flow test.

The caller provides synthetic receipts and the unchanged browser stop body.
No HTTP listener, background worker, or provider is created.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "server/src"), str(ROOT / "connect/src")]

from realminute.recording import RecordingSession
from realminute.web import MeetingsHandlerMixin
from synthetic_gap_audio import synthetic_webm_chunks


def stop_wire(request):
    with tempfile.TemporaryDirectory() as tmp:
        body = request["body"]
        session = RecordingSession(body["session_id"], Path(tmp), title="Demo gap wire", project="demo")
        session.schedule_playback_copy = lambda: False
        chunks = synthetic_webm_chunks(body["chunk_produced"])
        for seq in request["received"]:
            session.append_chunk_checked(chunks[seq], seq=seq)
            if seq in request.get("damaged", []):
                session._chunk_part_path(seq).write_bytes(b"damaged")

        class Handler(MeetingsHandlerMixin):
            def _meet_backend_or_503(self):
                return SimpleNamespace()

            def _meet_read_json(self):
                return body

            def _meet_session(self, backend, sid):
                assert sid == session.session_id
                return session

            def _write_json(self, status, payload):
                self.reply = {"status": int(status), "payload": payload}

            def _err(self, status, error):
                self._write_json(status, {"ok": False, "error": error})

        handler = Handler()
        handler._handle_meet_stop()
        return handler.reply


if __name__ == "__main__":
    print(json.dumps(stop_wire(json.load(sys.stdin))))
