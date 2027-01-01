from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from realminute import caption_google
from realminute.caption_budget import initialize_ledger
from realminute.caption_budget import read_ledger
from realminute.caption_google import GoogleCaptionConfig
from realminute.caption_google import GoogleCaptionProvider
from realminute.caption_input import CaptionInputReceiver
from realminute.caption_results import Active
from realminute.caption_results import Failed
from realminute.caption_results import SnapshotQuery
from realminute.recording import SessionManager

from test_caption_google import OWNER
from test_caption_google import RATE16
from test_caption_google import FakeResponse
from test_caption_google import FakeResult
from test_caption_google import ScriptedGoogleClient
from test_caption_google import end_for
from test_caption_google import pcm16
from test_caption_google import wait_until

FRAME = RATE16 // 2
PIECE = 1600
CADENCE = FRAME / RATE16


class CaptionsEveryCall(ScriptedGoogleClient):
    def __init__(self) -> None:
        sec, nanos = end_for(PIECE, RATE16)
        super().__init__(first=[FakeResponse([FakeResult("합성 자막", True, sec, nanos)])])

    async def streaming_recognize(self, requests, retry, timeout):
        self._first_after_chunks = 1 + sum(
            1 for request in self.requests_seen if getattr(request, "audio_content", b""))
        return await super().streaming_recognize(requests, retry, timeout)


class LateCaptionInputTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client = CaptionsEveryCall()
        self.ledger = Path(tmp.name) / "trial.json"
        initialize_ledger(self.ledger)
        provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60, client_factory=lambda: self.client))
        self.addCleanup(lambda: provider.shutdown(deadline=time.monotonic() + 5.0))
        self.recv = CaptionInputReceiver(provider=provider)
        self.addCleanup(self.recv.shutdown)
        self.session = SessionManager(Path(tmp.name)).create_session(
            title="Synthetic late caption", owner=OWNER)
        ok, opened = self.recv.open(self.session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        self.run_id = opened["run"]
        self.stream = object()
        self.assertNotIn("block", self.recv.bind_stream(self.session, OWNER, self.run_id, self.stream))
        self.query = SnapshotQuery(run=self.run_id, cursor=None)
        self.start = time.monotonic()

    def send(self, seq: int) -> None:
        ok, reply = self.recv.accept(self.session, OWNER, self.run_id, seq, seq * FRAME, RATE16,
                                     pcm16(seq + 1, FRAME), stream=self.stream)
        self.assertTrue(ok, reply)

    def live(self, seqs, delay: float = 0.0) -> None:
        for seq in seqs:
            time.sleep(max(0.0, self.start + delay + seq * CADENCE - time.monotonic()))
            self.send(seq)

    def flush_held(self, first: int) -> int:
        held = range(first, int((time.monotonic() - self.start) / CADENCE) + 1)
        for seq in held:
            self.send(seq)
        return held[-1]

    def view(self):
        return self.recv.snapshot(self.session, OWNER, self.query)

    def reached_google(self, seq: int) -> bool:
        return pcm16(seq + 1, PIECE) in [request.audio_content for request in self.client.requests_seen]

    def assert_caught_up_with_one_gap(self, newest: int) -> None:
        tail = range(newest + 1, newest + 5)
        self.live(tail)
        self.assertTrue(wait_until(lambda: self.reached_google(tail[-1]), timeout=1.5))
        self.assertTrue(wait_until(lambda: len(self.view().finals) >= 2))
        view = self.view()
        self.assertIsInstance(view.state, Active)
        self.assertEqual(view.state.input_gaps, 1)
        self.assertGreaterEqual(self.client.calls, 2)
        self.assertEqual(read_ledger(self.ledger).attempts, self.client.calls)

    def check_socket_stall(self, stall: float) -> None:
        self.live(range(3))
        self.assertTrue(wait_until(lambda: len(self.view().finals) == 1))
        time.sleep(max(0.0, self.start + 2 * CADENCE + stall - time.monotonic()))
        newest = self.flush_held(3)
        self.assert_caught_up_with_one_gap(newest)
        self.assertFalse(self.reached_google(3))

    def test_a_two_second_stall_flushed_without_reconnect_costs_one_gap(self):
        self.check_socket_stall(2.0)

    def test_a_four_second_stall_flushed_without_reconnect_costs_one_gap(self):
        self.check_socket_stall(4.0)

    def test_a_session_held_by_another_request_delays_input_but_costs_only_one_gap(self):
        self.live(range(3))
        self.assertTrue(wait_until(lambda: len(self.view().finals) == 1))
        holding = threading.Event()

        def hold_session() -> None:
            with self.session._lock:
                holding.set()
                time.sleep(2.0)

        holder = threading.Thread(target=hold_session)
        holder.start()
        self.addCleanup(holder.join)
        self.assertTrue(holding.wait(1.0))
        self.live(range(3, 7))
        holder.join()
        self.assert_caught_up_with_one_gap(6)
        self.assertFalse(self.reached_google(3))

    def test_input_that_falls_behind_without_a_backlog_keeps_every_frame_and_stream(self):
        self.live(range(3))
        self.assertTrue(wait_until(lambda: len(self.view().finals) == 1))
        self.live(range(3, 9), delay=1.5)
        self.assertTrue(wait_until(lambda: self.reached_google(8), timeout=1.5))
        view = self.view()
        self.assertIsInstance(view.state, Active)
        self.assertEqual(view.state.input_gaps, 0)
        self.assertEqual(self.client.calls, 1)
        self.assertTrue(all(self.reached_google(seq) for seq in range(9)))

    def test_a_burst_late_by_just_over_a_second_is_sent_whole_on_one_stream(self):
        self.live(range(3))
        self.assertTrue(wait_until(lambda: len(self.view().finals) == 1))
        time.sleep(max(0.0, self.start + 3 * CADENCE + 1.05 - time.monotonic()))
        newest = self.flush_held(3)
        self.live(range(newest + 1, newest + 5))
        self.assertTrue(wait_until(lambda: self.reached_google(newest + 4), timeout=1.5))
        view = self.view()
        self.assertIsInstance(view.state, Active)
        self.assertEqual(view.state.input_gaps, 0)
        self.assertEqual(self.client.calls, 1)
        self.assertTrue(all(self.reached_google(seq) for seq in range(newest + 5)))

    def test_backlogs_that_keep_coming_back_end_the_run_as_input_pressure(self):
        with mock.patch.object(caption_google, "LATE_ROLLS_MAX", 1, create=True):
            self.live(range(3))
            self.assertTrue(wait_until(lambda: len(self.view().finals) == 1))
            time.sleep(max(0.0, self.start + 2 * CADENCE + 2.0 - time.monotonic()))
            newest = self.flush_held(3)
            self.live(range(newest + 1, newest + 3))
            self.assertTrue(wait_until(lambda: self.client.calls >= 2))
            self.assertIsInstance(self.view().state, Active)
            stalled_from = newest + 3
            time.sleep(max(0.0, self.start + (stalled_from - 1) * CADENCE + 2.0 - time.monotonic()))
            newest = self.flush_held(stalled_from)
            self.live(range(newest + 1, newest + 3))
            self.assertTrue(wait_until(lambda: isinstance(self.view().state, Failed)))
        view = self.view()
        self.assertEqual(view.state.reason, "input-pressure")
        self.assertEqual(view.state.input_gaps, 1)

    def test_slow_session_save_does_not_stall_caption_input_or_count_a_gap(self):
        self.live(range(3))
        self.assertTrue(wait_until(lambda: len(self.view().finals) == 1))
        holding = threading.Event()

        def hold_save_lock() -> None:
            with self.session._save_lock:
                holding.set()
                time.sleep(2.0)

        holder = threading.Thread(target=hold_save_lock)
        holder.start()
        self.addCleanup(holder.join)
        self.assertTrue(holding.wait(1.0))
        self.live(range(3, 8))
        holder.join()
        self.assertTrue(wait_until(lambda: self.reached_google(7), timeout=1.5))
        view = self.view()
        self.assertIsInstance(view.state, Active)
        self.assertEqual(view.state.input_gaps, 0)
        self.assertEqual(self.client.calls, 1)
        self.assertTrue(all(self.reached_google(seq) for seq in range(8)))

    def test_gap_logging_distinguishes_offset_gap_and_provider_boundary(self):
        self.live(range(2))
        with self.assertLogs("realminute.caption_input", level="WARNING") as logs:
            ok, reply = self.recv.accept(
                self.session, OWNER, self.run_id, 4, 4 * FRAME, RATE16,
                pcm16(5, FRAME), stream=self.stream,
            )
            self.assertTrue(ok, reply)
            self.assertTrue(reply["gap"])
        self.assertTrue(any("source=offset-gap" in line and f"run={self.run_id[:8]}" in line for line in logs.output), logs.output)

        with self.assertLogs("realminute.caption_input", level="WARNING") as logs:
            self.assertTrue(wait_until(lambda: self.reached_google(4), timeout=1.5))
            time.sleep(2.0)
            for seq in range(5, 9):
                self.send(seq)
            self.assertTrue(wait_until(
                lambda: self.view().state.input_gaps >= 2 and any(
                    "source=provider-boundary" in line and f"run={self.run_id[:8]}" in line
                    for line in logs.output
                ),
                timeout=2.0,
            ))


if __name__ == "__main__":
    unittest.main()
