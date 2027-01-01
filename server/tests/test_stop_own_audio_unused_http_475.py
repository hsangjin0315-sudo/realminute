"""Issue #475: complete stop receipts must survive the real HTTP JSON boundary."""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import socket
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from realminute import web
from realminute.recording import RecordingServer
from realminute.recording.config import CHUNK_SEQ_HARD_MAX
from test_web import _Host


HEADERS = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
WARNING = "이 기기 녹음은 쓰이지 않았습니다(다른 기기의 녹음이 쓰였습니다)."
AUDIO_A = b"A" * 64
AUDIO_B = b"B" * 64


def _receipts(total):
    digest = hashlib.sha256(AUDIO_B).hexdigest()
    return [{"seq": seq, "sha": digest, "len": len(AUDIO_B)} for seq in range(total)]


def _reader(raw, *, path="/api/meetings/stop", command="POST", length=None):
    handler = object.__new__(_Host)
    handler.command = command
    handler.path = path
    handler.headers = {"Content-Length": str(len(raw) if length is None else length)}
    handler.rfile = io.BytesIO(raw)
    return handler


class StopOwnAudioHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls.saved_backend = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        web._MEET_BACKEND = cls.saved_backend
        cls.tmp.cleanup()

    def request(self, path, body, *, content_length=None, incomplete=False):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        headers = dict(HEADERS)
        if content_length is not None:
            headers["Content-Length"] = str(content_length)
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            conn.request("POST", path, body=raw, headers=headers)
            if incomplete:
                conn.sock.shutdown(socket.SHUT_WR)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def contended(self, total, *, accepted_by_b=0):
        session = self.backend.session_manager.create_session(title="Demo stop receipt transport")
        for seq in range(total):
            data = AUDIO_B if seq < accepted_by_b else AUDIO_A
            result = session.append_chunk_checked(data, seq=seq)
            self.assertFalse(result.get("conflict"), result)
            self.assertFalse(result.get("rejected"), result)
        receipts = _receipts(total)[accepted_by_b:]
        for receipt in receipts:
            result = session.append_chunk_checked(AUDIO_B, seq=receipt["seq"])
            self.assertTrue(result.get("conflict"), result)
        return session, receipts

    def assert_no_unused_warning(self, payload):
        self.assertNotIn("own_audio_unused", payload)
        self.assertNotIn(WARNING, json.dumps(payload, ensure_ascii=False))

    def test_thousand_losing_receipts_complete_over_http_and_on_retry(self):
        session, receipts = self.contended(1000)
        body = {"session_id": session.session_id, "chunk_total": 1000,
                "chunk_produced": 1000, "own_chunk_total": 1000,
                "own_conflicted_chunks": receipts, "duration_seconds": 120.0}
        raw = json.dumps(body).encode("utf-8")
        self.assertGreater(len(raw), 65536)
        for path in ("/api/meetings/stop", "/api/meetings/stop?retry=1"):
            with self.subTest(path=path):
                before_stop = session.stopped_at
                status, payload = self.request(path, raw)
                self.assertEqual(status, 200, payload)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["session"]["status"], "completed")
                self.assertTrue(payload["own_audio_unused"])
                self.assertEqual(payload["warning"], WARNING)
                self.assertEqual(session.status, "completed")
                self.assertTrue(session.client_finalized)
                self.assertEqual(session.expected_chunks, 1000)
                self.assertEqual(len(session.chunk_index), 1000)
                self.assertEqual(session.audio_path.read_bytes(), AUDIO_A * 1000)
                if before_stop is not None:
                    self.assertEqual(session.stopped_at, before_stop)

    def test_winner_partial_and_unattributed_callers_have_no_unused_warning(self):
        for caller in ("winner", "partial", "unattributed", "matching"):
            with self.subTest(caller=caller):
                session, receipts = self.contended(4, accepted_by_b=1 if caller == "partial" else 0)
                body = {"session_id": session.session_id, "chunk_total": 4}
                if caller != "unattributed":
                    body.update(own_chunk_total=4, own_conflicted_chunks=[])
                if caller == "partial":
                    body["own_conflicted_chunks"] = receipts
                elif caller == "matching":
                    body["own_conflicted_chunks"] = [
                        {**receipt, "sha": hashlib.sha256(AUDIO_A).hexdigest()}
                        for receipt in receipts]
                status, payload = self.request("/api/meetings/stop", body)
                self.assertEqual(status, 200, payload)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["session"]["status"], "completed")
                self.assert_no_unused_warning(payload)
                expected = AUDIO_B + AUDIO_A * 3 if caller == "partial" else AUDIO_A * 4
                self.assertEqual(session.audio_path.read_bytes(), expected)

    def test_invalid_content_lengths_reject_without_waiting_for_body_or_mutating(self):
        session, _ = self.contended(1)
        metadata = session.meta_path.read_bytes()
        for length in (web._MEET_STOP_JSON_BODY_MAX + 1, -1, 10 ** 80, "invalid"):
            with self.subTest(length=length):
                # Send no body and keep the write side open: an attempted read
                # would block instead of returning this error response.
                status, payload = self.request("/api/meetings/stop", b"", content_length=length)
                self.assertEqual(status, 400, payload)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"], "요청 형식이 올바르지 않습니다.")
                self.assertEqual(session.status, "recording")
                self.assertEqual(session.meta_path.read_bytes(), metadata)
                self.assertEqual(session.audio_path.read_bytes(), AUDIO_A)

    def test_unrelated_json_route_stays_bounded_at_64_kib(self):
        raw = json.dumps({"title": "Demo bounded start", "padding": "x" * 65536}).encode()
        before = set(self.backend.session_manager.sessions)
        status, payload = self.request("/api/meetings/start", raw)
        self.assertEqual(status, 400, payload)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "요청 형식이 올바르지 않습니다.")
        self.assertEqual(set(self.backend.session_manager.sessions), before)

    def test_invalid_json_and_incomplete_stop_bodies_do_not_mutate(self):
        session, _ = self.contended(1)
        metadata = session.meta_path.read_bytes()
        for raw in (b" " * 65536 + b"{", b"[]", b"\xff"):
            with self.subTest(raw_length=len(raw)):
                status, payload = self.request("/api/meetings/stop", raw)
                self.assertEqual(status, 400, payload)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"], "요청 형식이 올바르지 않습니다.")
        raw = json.dumps({"session_id": session.session_id, "chunk_total": 1}).encode()
        status, payload = self.request("/api/meetings/stop", raw,
                                       content_length=len(raw) + 1, incomplete=True)
        self.assertEqual(status, 400, payload)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "요청 형식이 올바르지 않습니다.")
        self.assertEqual(session.status, "recording")
        self.assertEqual(session.meta_path.read_bytes(), metadata)
        self.assertEqual(session.audio_path.read_bytes(), AUDIO_A)

    def test_malformed_evidence_still_rejects_before_session_mutation(self):
        session, _ = self.contended(1)
        metadata = session.meta_path.read_bytes()
        receipts = _receipts(1000)
        receipts[-1]["len"] = -1
        cases = [
            {"own_chunk_total": True, "own_conflicted_chunks": []},
            {"own_chunk_total": -1, "own_conflicted_chunks": []},
            {"own_chunk_total": CHUNK_SEQ_HARD_MAX + 1, "own_conflicted_chunks": []},
            {"own_chunk_total": 1, "own_conflicted_chunks": {}},
            {"own_chunk_total": 1, "own_conflicted_chunks": [{"seq": 0, "sha": "zz"}]},
            {"own_chunk_total": 1000, "own_conflicted_chunks": receipts},
        ]
        for evidence in cases:
            with self.subTest(total=evidence["own_chunk_total"]):
                body = {"session_id": session.session_id, "chunk_total": 1, **evidence}
                status, payload = self.request("/api/meetings/stop", body)
                self.assertEqual(status, 400, payload)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"], "거절: 멈춘 기기의 조각 근거가 올바르지 않습니다.")
                self.assertEqual(session.status, "recording")
                self.assertEqual(session.meta_path.read_bytes(), metadata)
                self.assertEqual(session.audio_path.read_bytes(), AUDIO_A)

    def test_large_evidence_does_not_bypass_final_count_or_gap_gates(self):
        for counts, expected_status, block in (
            ({}, 409, "chunk-total-missing"),
            ({"chunk_total": 1}, 400, "chunk-total-short"),
            ({"chunk_total": 3}, 409, "chunk-gap"),
            ({"chunk_total": 2, "chunk_produced": 3}, 409, "excluded-unaccepted"),
        ):
            with self.subTest(block=block):
                session, _ = self.contended(2)
                body = {"session_id": session.session_id, "own_chunk_total": 1000,
                        "own_conflicted_chunks": _receipts(1000), **counts}
                raw = json.dumps(body).encode()
                self.assertGreater(len(raw), 65536)
                status, payload = self.request("/api/meetings/stop", raw)
                self.assertEqual(status, expected_status, payload)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["block"], block)
                self.assert_no_unused_warning(payload)
                self.assertEqual(session.status, "recording")
                self.assertEqual(session.audio_path.read_bytes(), AUDIO_A * 2)


class StopJsonBudgetTest(unittest.TestCase):
    def test_maximum_count_full_receipts_fit_and_decode_without_disk_chunks(self):
        total = CHUNK_SEQ_HARD_MAX
        worst = {"seq": total, "sha": "f" * 64, "len": web._MEET_CHUNK_MAX}
        self.assertLessEqual(len(json.dumps(worst).encode()) + len(b", "), 109)
        body = {"session_id": "s475max", "chunk_total": total, "chunk_produced": total,
                "own_chunk_total": total, "own_conflicted_chunks": [
                    {**worst, "seq": seq} for seq in range(total)],
                "duration_seconds": 86400, "memo_text": "m" * 20000,
                "participants_text": "p" * 2000, "speaker_mapping": "s" * 2000,
                "memo_blocks": [{"id": f"m{seq}", "text": "m" * 40} for seq in range(500)],
                "mic_events": [{"kind": "end", "sec": 86400} for _ in range(30)],
                "send_failures": list(range(total)), "unrecoverable_chunks": list(range(total))}
        raw = json.dumps(body).encode("utf-8")
        self.assertGreater(len(raw), 10 * 1024 * 1024)
        self.assertLess(len(raw), web._MEET_STOP_JSON_BODY_MAX)
        decoded = _reader(raw)._meet_read_json()
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded["own_chunk_total"], total)
        self.assertEqual(len(decoded["own_conflicted_chunks"]), total)
        self.assertEqual(decoded["own_conflicted_chunks"][0], {**worst, "seq": 0})
        self.assertEqual(decoded["own_conflicted_chunks"][-1], {**worst, "seq": total - 1})

    def test_default_budget_is_selected_per_method_and_parsed_path(self):
        raw = json.dumps({"padding": "x" * 65536}).encode()
        handler = _reader(raw)
        for command, path, allowed in (
            ("POST", "/api/meetings/stop", True),
            ("POST", "/api/meetings/stop?retry=1", True),
            ("POST", "/api/meetings/start", False),
            ("POST", "/api/meetings/stop-stalled", False),
            ("POST", "/api/meetings/stop/extra", False),
            ("GET", "/api/meetings/stop", False),
        ):
            with self.subTest(command=command, path=path):
                handler.command, handler.path = command, path
                handler.rfile = io.BytesIO(raw)
                self.assertEqual(handler._meet_read_json() is not None, allowed)
                if not allowed:
                    self.assertEqual(handler.rfile.tell(), 0)
        del handler.command
        del handler.path
        handler.rfile = io.BytesIO(raw)
        self.assertIsNone(handler._meet_read_json())
        self.assertEqual(handler.rfile.tell(), 0)
        handler = _reader(b"{}")
        del handler.command
        del handler.path
        self.assertEqual(handler._meet_read_json(), {})

    def test_explicit_limits_and_exact_boundaries_are_preserved(self):
        for size in (web._MEET_JSON_BODY_MAX, web._MEET_STOP_JSON_BODY_MAX):
            raw = b"{}" + b" " * (size - 2)
            handler = _reader(raw)
            self.assertEqual(handler._meet_read_json(limit=size), {})
            handler.rfile = io.BytesIO(raw + b" ")
            handler.headers["Content-Length"] = str(size + 1)
            self.assertIsNone(handler._meet_read_json(limit=size))
            self.assertEqual(handler.rfile.tell(), 0)
        raw = json.dumps({"padding": "x" * 65536}).encode()
        self.assertIsNone(_reader(raw)._meet_read_json(limit=web._MEET_JSON_BODY_MAX))
        self.assertIsNone(_reader(b"{}")._meet_read_json(limit=0))
        self.assertIsNone(_reader(b"{}")._meet_read_json(limit=-1))
        self.assertIsNotNone(_reader(raw, path="/api/meetings/start")._meet_read_json(limit=len(raw)))

    def test_invalid_lengths_are_rejected_before_reading_and_cut_bodies_detected(self):
        for length in (-1, web._MEET_STOP_JSON_BODY_MAX + 1, 10 ** 80, "invalid"):
            with self.subTest(length=length):
                handler = _reader(b"", length=length)
                handler.rfile = mock.Mock()
                handler.rfile.read.side_effect = AssertionError("must reject before reading")
                self.assertIsNone(handler._meet_read_json())
                handler.rfile.read.assert_not_called()
        handler = _reader(b"{}", length=3)
        self.assertIsNone(handler._meet_read_json())
        self.assertTrue(handler._meet_body_cut)
