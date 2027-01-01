"""클라우드 녹음 옮기기 속도: 조각을 함께 받고, 동시에 녹음된 회의들을 번갈아 옮긴다.
서버에는 여전히 번호 순서대로 넣는다."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from realminute import intake
from realminute.intake import Puller
from test_intake import FakeIntake, _Server


class RelaySpeedTest(_Server):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.fake = FakeIntake()
        self.puller = Puller("https://intake.example", "pull-token", f"http://127.0.0.1:{self.server.server_address[1]}",
                             Path(self.state.name), http=self.fake, log=lambda _m: None, owner_header="X-Meetings-User")
        self.start = {"title": "Relay demo", "speech_language": "ko", "mime_type": "audio/webm"}

    def tearDown(self):
        self.state.cleanup()

    def session(self, item_id):
        return self.backend.session_manager.get_session(self.fake.items[item_id]["session"])

    def chunk(self, n: int) -> bytes:
        return (b"RIFF" if n == 0 else b"C%d" % n) + bytes([n % 256]) * 20

    def test_two_recordings_take_turns_instead_of_one_waiting_for_the_other(self):
        for item in ("rec-a-0001", "rec-b-0001"):
            self.fake.record(item, self.start)
            for n in range(10):
                self.fake.piece(item, n, self.chunk(n))
        with mock.patch.object(intake, "RELAY_PER_ROUND", 4):
            self.puller.pull_once()
            self.assertEqual([self.session(i).chunks_received for i in ("rec-a-0001", "rec-b-0001")], [4, 4])
            self.puller.pull_once()
            self.puller.pull_once()
            self.assertEqual([self.session(i).chunks_received for i in ("rec-a-0001", "rec-b-0001")], [10, 10])
            for item in ("rec-a-0001", "rec-b-0001"):
                self.fake.seal_recording(item, {"after": "stop", "duration_seconds": 10.0})
            results = {r["id"]: r["outcome"] for r in self.puller.pull_once()}
        self.assertEqual(results, {"rec-a-0001": "done", "rec-b-0001": "done"})

    def test_parts_are_fetched_together_and_put_in_order(self):
        self.fake.record("rec-c-0001", self.start)
        self.fake.piece("rec-c-0001", 0, self.chunk(0))
        self.puller.pull_once()  # opens the session
        for n in range(1, 24):
            self.fake.piece("rec-c-0001", n, self.chunk(n))
        lock, active, peak = threading.Lock(), [0], [0]
        real = self.fake.__call__

        def slow(method, url, body=None, headers=None):
            if method == "GET" and "/parts/" in url:
                with lock:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                time.sleep(0.02)
                with lock:
                    active[0] -= 1
            return real(method, url, body, headers)
        self.puller.http = slow
        self.puller.pull_once()
        self.assertGreater(peak[0], 1)
        seqs = [int(u.split("seq=")[1]) for u, _ in self.fake.backend_sent if "/chunk?" in u]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(self.session("rec-c-0001").audio_path.read_bytes(), b"".join(self.chunk(n) for n in range(24)))

    def test_a_part_that_fails_to_download_is_fetched_again_next_round(self):
        self.fake.record("rec-d-0001", self.start)
        for n in range(6):
            self.fake.piece("rec-d-0001", n, self.chunk(n))
        self.puller.pull_once()
        self.assertEqual(self.session("rec-d-0001").chunks_received, 6)
        for n in range(6, 12):
            self.fake.piece("rec-d-0001", n, self.chunk(n))
        real = self.fake.__call__
        self.puller.http = lambda m, u, body=None, headers=None: (0, b"") if u.endswith("/parts/8") else real(m, u, body, headers)
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "retry")
        self.assertEqual(self.session("rec-d-0001").chunks_received, 8)  # 6 and 7, then it stopped before 8
        self.puller.http = real
        self.puller.pull_once()
        self.assertEqual(self.session("rec-d-0001").audio_path.read_bytes(), b"".join(self.chunk(n) for n in range(12)))


if __name__ == "__main__":
    unittest.main()
