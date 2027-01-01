"""클라우드 접수: 조각 묶음 받기(parts-data), 연결 이어 쓰기, 서버로 옮기는 진행 알림."""
from __future__ import annotations

import json
import struct
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from realminute import intake
from realminute.intake import Puller, parse_frame

from test_intake import INTAKE, FakeIntake, _Server


def frame(pairs):
    return b"".join(struct.pack(">II", seq, len(data)) + data for seq, data in pairs)


class BatchIntake(FakeIntake):
    """묶음(parts-data)을 아는 Worker. 상한(max)만큼 번호 순으로 묶어 준다."""

    def __init__(self):
        super().__init__()
        self.frame_gets = 0
        self.drop_in_frame: set[int] = set()  # 묶음에서 빠뜨릴 번호(바이트 상한에 걸린 경우를 흉내)

    def parts_data(self, item, url):
        self.frame_gets += 1
        query = dict(p.split("=") for p in url.split("?")[1].split("&"))
        after, limit = int(query["after"]), int(query["max"])
        pieces = [(i, p) for i, p in sorted(item["pieces"].items()) if i > after and i not in self.drop_in_frame]
        return 200, frame(pieces[:limit])


class _Relay(_Server):
    fake_class = BatchIntake

    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.fake = self.fake_class()
        self.puller = Puller(INTAKE, "pull-token", f"http://127.0.0.1:{self.server.server_address[1]}",
                             Path(self.state.name), http=self.fake, log=lambda _m: None)
        self.start = {"title": "Batch demo", "speech_language": "ko", "mime_type": "audio/webm"}

    def tearDown(self):
        self.state.cleanup()

    def session(self, sid):
        return self.backend.session_manager.get_session(sid)

    def pieces(self, item_id, count):
        for i in range(count):
            self.fake.piece(item_id, i, (b"RIFF" if i == 0 else b"C%d" % i) + bytes([i]) * 8)


class FrameTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_frame(frame([(3, b"ab"), (9, b"c")])), {3: b"ab", 9: b"c"})
        self.assertEqual(parse_frame(b""), {})

    def test_truncated_or_not_a_frame_is_none(self):
        self.assertIsNone(parse_frame(frame([(3, b"abcd")])[:-1]))
        self.assertIsNone(parse_frame(b'{"ok": true, "parts": []}'))
        self.assertIsNone(parse_frame(frame([(1, b"")])))  # 빈 조각은 없다


class BatchRelayTest(_Relay):
    def test_parts_arrive_in_frames_and_reach_the_server_in_order(self):
        self.fake.record("rec-0101", self.start)
        self.puller.pull_once()
        sid = self.fake.items["rec-0101"]["session"]
        self.pieces("rec-0101", 70)
        self.puller.pull_once()
        self.assertEqual(self.session(sid).chunks_received, 70)
        self.assertEqual(self.fake.part_gets, 0)       # 낱개 받기는 없었다
        self.assertEqual(self.fake.frame_gets, 3)      # 30 + 30 + 10
        seqs = [int(u.split("seq=")[1]) for u, _b in self.fake.backend_sent if "/chunk" in u]
        self.assertEqual(seqs, list(range(70)))

    def test_old_worker_falls_back_and_is_probed_again_later(self):
        self.fake = FakeIntake()  # 묶음을 모르는 Worker(405)
        self.puller.http = self.fake
        self.fake.record("rec-0102", self.start)
        self.puller.pull_once()
        sid = self.fake.items["rec-0102"]["session"]
        self.pieces("rec-0102", 5)
        self.puller.pull_once()
        self.assertEqual(self.session(sid).chunks_received, 5)
        self.assertEqual(self.fake.part_gets, 5)
        # 한동안은 묶음을 다시 묻지 않는다.
        calls = []
        orig = self.fake.parts_data
        self.fake.parts_data = lambda item, url: (calls.append(url), orig(item, url))[1]
        self.pieces("rec-0102", 8)
        self.puller.pull_once()
        self.assertEqual(calls, [])
        # 10분이 지나면 다시 시험한다.
        self.puller._batch_off_until = time.time() - 1
        self.fake.piece("rec-0102", 8, b"C9" + b"\x09" * 8)
        self.puller.pull_once()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.session(sid).chunks_received, 9)

    def test_part_missing_from_a_frame_is_fetched_alone(self):
        self.fake.record("rec-0103", self.start)
        self.puller.pull_once()
        sid = self.fake.items["rec-0103"]["session"]
        self.pieces("rec-0103", 4)
        self.fake.drop_in_frame = {2}
        self.puller.pull_once()
        self.assertEqual(self.session(sid).chunks_received, 4)
        self.assertEqual(self.fake.part_gets, 1)

    def test_broken_frame_request_does_not_lose_parts(self):
        self.fake.record("rec-0104", self.start)
        self.puller.pull_once()
        sid = self.fake.items["rec-0104"]["session"]
        self.pieces("rec-0104", 3)
        self.fake.parts_data = lambda item, url: (500, b"")
        self.puller.pull_once()
        self.assertEqual(self.session(sid).chunks_received, 3)
        self.assertEqual(self.puller._batch_off_until, 0.0)  # 일시 오류는 묶음을 끄지 않는다


class RelayProgressTest(_Relay):
    def test_progress_is_reported_and_exposed(self):
        self.fake.record("rec-0111", self.start)
        self.puller.pull_once()
        sid = self.fake.items["rec-0111"]["session"]
        info = self.session(sid).to_dict()
        self.assertEqual((info["relay_behind_parts"], info["relay_sealed"]), (0, False))
        self.assertIn("relay_seen_at", info)
        with patch.object(intake, "RELAY_PER_ROUND", 4):
            self.pieces("rec-0111", 10)
            self.puller.pull_once()
            info = self.session(sid).to_dict()
            self.assertEqual((info["relay_behind_parts"], info["relay_sealed"]), (6, False))
            # 기기가 마침을 눌렀지만 아직 밀려 있다: sealed인데 behind가 남는다.
            self.fake.seal_recording("rec-0111", {"after": "stop", "duration_seconds": 10.0})
            result = self.puller.pull_once()[0]
            self.assertEqual(result["outcome"], "relaying", result)
            info = self.session(sid).to_dict()
            self.assertEqual((info["relay_behind_parts"], info["relay_sealed"]), (2, True))
            self.assertEqual(self.session(sid).status, "recording")
            self.assertEqual(self.puller.pull_once()[0]["outcome"], "done")
        info = self.session(sid).to_dict()
        self.assertEqual((info["relay_behind_parts"], info["relay_sealed"]), (0, True))

    def test_stalled_judgement_still_works_with_progress(self):
        self.fake.record("rec-0112", self.start)
        self.puller.pull_once()
        sid = self.fake.items["rec-0112"]["session"]
        self.pieces("rec-0112", 1)
        self.puller.pull_once()
        path = Path(self.state.name) / "rec-0112.json"
        state = json.loads(path.read_text())
        state["last_new_at"] -= 200
        path.write_text(json.dumps(state))
        self.puller.pull_once()
        self.assertTrue(self.session(sid).recording_stalled())

    def test_quiet_only_report_from_an_old_puller_still_works(self):
        self.fake.record("rec-0113", self.start)
        self.puller.pull_once()
        sid = self.fake.items["rec-0113"]["session"]
        session = self.session(sid)
        session.relay_progress = None
        session.note_relay(5.0)  # 옛 가져오기: 진행 값 없이 quiet만
        self.assertNotIn("relay_behind_parts", session.to_dict())
        port = self.server.server_address[1]
        status, _ = intake.Http()("POST", f"http://127.0.0.1:{port}/api/meetings/relay-seen",
                                  json.dumps({"session_id": sid, "quiet_sec": 3}).encode(),
                                  {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(status, 200)
        for bad in ({"behind_parts": -1}, {"behind_parts": "3"}, {"behind_parts": True}, {"sealed": "yes"}):
            status, _ = intake.Http()("POST", f"http://127.0.0.1:{port}/api/meetings/relay-seen",
                                      json.dumps({"session_id": sid, "quiet_sec": 3, **bad}).encode(),
                                      {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"})
            self.assertEqual(status, 400, bad)

    def test_session_not_relayed_has_no_relay_fields(self):
        self.fake.record("rec-0114", self.start)
        self.puller.pull_once()
        session = self.session(self.fake.items["rec-0114"]["session"])
        session.recording_relay = ""
        self.assertNotIn("relay_behind_parts", session.to_dict())


class KeepAliveTest(unittest.TestCase):
    def setUp(self):
        outer = self
        self.connections = 0
        self.close_next = False

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                outer.connections += 1

            def do_GET(self):
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                if outer.close_next:
                    outer.close_next = False
                    self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            do_POST = do_GET

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/x?a=1"

    def tearDown(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()

    def test_connection_is_reused(self):
        http = intake.Http()
        for _ in range(3):
            self.assertEqual(http("GET", self.url), (200, b"ok"))
        self.assertEqual(self.connections, 1)

    def test_closed_connection_is_reopened(self):
        http = intake.Http()
        self.close_next = True
        self.assertEqual(http("GET", self.url), (200, b"ok"))
        self.assertEqual(http("GET", self.url), (200, b"ok"))
        self.assertEqual(self.connections, 2)

    def test_stale_connection_is_retried_once_on_a_new_one(self):
        http = intake.Http()
        http("GET", self.url)
        # 서버가 쉬는 연결을 닫아 버린 경우: 이어 쓰던 연결이 깨졌으니 새로 맺어 다시 한다.
        conn = http._local.conns[("http", f"127.0.0.1:{self.httpd.server_address[1]}")]
        conn.sock.close()
        self.assertEqual(http("POST", self.url, b"x"), (200, b"ok"))
        self.assertEqual(self.connections, 2)

    def test_dead_host_is_status_zero(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.assertEqual(intake.Http(timeout=2)("GET", self.url), (0, b""))
        self.httpd = None

    def test_threads_have_their_own_connections(self):
        http = intake.Http()
        http("GET", self.url)
        results = []
        worker = threading.Thread(target=lambda: results.append(http("GET", self.url)))
        worker.start()
        worker.join()
        self.assertEqual(results, [(200, b"ok")])
        self.assertEqual(self.connections, 2)


if __name__ == "__main__":
    unittest.main()
