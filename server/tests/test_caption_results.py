from __future__ import annotations

import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path

from realminute.caption_input import LEASE_SEC, CaptionInputReceiver
from realminute.caption_results import CURSOR_MAX
from realminute.caption_results import Active
from realminute.caption_results import Failed
from realminute.caption_results import Incarnation
from realminute.caption_results import Refused
from realminute.caption_results import RunId
from realminute.caption_results import RunKey
from realminute.caption_results import Segment
from realminute.caption_results import SegmentId
from realminute.caption_results import SegmentRevision
from realminute.caption_results import SnapshotQuery
from realminute.caption_results import CaptionResults
from realminute.recording import SessionManager

OWNER = "owner@example.com"
RATE = 48000
COUNT = 120


def pcm16(value: int, count: int = COUNT) -> bytes:
    return struct.pack("<%dh" % count, *([value] * count))


def segment(seg_id: int, revision: int, kind: str, text: str,
            first_seq: int = 0, last_seq: int = 0,
            start: int = 0, end: int = COUNT) -> Segment:
    return Segment(
        id=SegmentId(seg_id),
        revision=SegmentRevision(revision),
        kind=kind,
        text=text,
        first_seq=first_seq,
        last_seq=last_seq,
        start_sample=start,
        end_sample=end,
    )


def wait_until(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


class FakeStream:
    def __init__(self, emit, script):
        self._emit = emit
        self._script = script
        self.fed = []
        self.closed = False

    def feed(self, frame, *, deadline):
        self.fed.append(frame)
        return self._script(self._emit, frame, deadline)

    def close(self, *, deadline):
        self.closed = True


class FakeProvider:
    def __init__(self, script=None):
        self._script = script or (lambda emit, frame, deadline: None)
        self.opened = []
        self.emits = []
        self.streams = []

    def open(self, key, sample_rate, emit, *, notify, deadline, cancelled):
        self.opened.append((key, sample_rate, deadline, cancelled))
        self.emits.append(emit)
        stream = FakeStream(emit, self._script)
        self.streams.append(stream)
        return stream


class ResultsValueTest(unittest.TestCase):
    def test_key_and_rate_are_fixed_values(self):
        key = RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("r"))
        results = CaptionResults(key, RATE)
        view = results.snapshot(SnapshotQuery(run=RunId("r"), cursor=None))
        self.assertEqual((view.key.session_id, view.key.run), ("s", "r"))
        self.assertEqual(view.sample_rate, RATE)
        self.assertEqual(view.cursor, 0)
        self.assertTrue(view.reset)
        self.assertEqual(view.evicted_through, 0)
        self.assertEqual(view.finals, ())
        self.assertIsNone(view.partial)
        self.assertIsInstance(view.state, Active)
        self.assertEqual(view.state.input_gaps, 0)

    def test_result_limit_on_cursor_overflow(self):
        key = RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("r"))
        results = CaptionResults(key, RATE)
        results._cursor = CURSOR_MAX
        self.assertFalse(results.apply(segment(1, 1, "partial", "a")))
        self.assertIsInstance(results.snapshot(SnapshotQuery(RunId("r"), None)).state, Failed)
        self.assertEqual(results.snapshot(SnapshotQuery(RunId("r"), None)).state.reason, "result-limit")
        self.assertFalse(results.apply(segment(1, 1, "partial", "b")))


class ReceiverCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(Path(self.tmp.name))
        self.receivers = []

    def tearDown(self):
        for recv in self.receivers:
            try:
                recv.shutdown()
            except Exception:
                pass
        self.tmp.cleanup()

    def session(self, owner=OWNER, **kw):
        return self.mgr.create_session(title="Synthetic caption", owner=owner, **kw)

    def track(self, recv):
        self.receivers.append(recv)
        return recv

    def open_run(self, recv, session, provider_script=None):
        ok, opened = recv.open(session, OWNER, RATE)
        self.assertTrue(ok, opened)
        return opened["run"]

    def feed_sync(self, recv, session, run, seqs):
        cap = recv._caps[run]
        for seq in seqs:
            ok, reply = recv.accept(
                session, OWNER, run, seq, seq * COUNT, RATE, pcm16(seq + 1))
            self.assertTrue(ok, reply)
            self.assertTrue(wait_until(lambda: seq in cap.fed, timeout=5.0))


class MeasurementOnlyTest(ReceiverCase):
    def test_default_receiver_starts_no_threads_and_disables_snapshot(self):
        before = set(threading.enumerate())
        recv = self.track(CaptionInputReceiver())
        session = self.session()
        ok, opened = recv.open(session, OWNER, RATE)
        self.assertTrue(ok, opened)
        ok, reply = recv.accept(session, OWNER, opened["run"], 0, 0, RATE, pcm16(3))
        self.assertTrue(ok, reply)
        self.assertIsInstance(
            recv.snapshot(session, OWNER, SnapshotQuery(run=opened["run"], cursor=None)),
            Refused,
        )
        self.assertEqual(
            recv.snapshot(session, OWNER, SnapshotQuery(run=opened["run"], cursor=None)).reason,
            "disabled",
        )
        self.assertEqual(set(threading.enumerate()) - before, set())
        self.assertEqual(recv._threads, [])

    def test_provider_receiver_starts_bounded_threads_and_joins_on_shutdown(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        self.assertEqual(len(recv._threads), 3)
        self.assertTrue(all(t.daemon for t in recv._threads))
        recv.shutdown()
        self.assertTrue(all(not t.is_alive() for t in recv._threads))

    def test_take_without_work_returns_none(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.assertIsNone(recv._take(run))
        self.assertIsNone(recv._take("missing"))


class OrderingTest(ReceiverCase):
    def test_partial_final_flow_orders_revisions_and_cursors(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0, 1])
        key = recv._caps[run].key
        publish = lambda seg: recv._publish(key, seg)
        self.assertTrue(publish(segment(1, 1, "partial", "alpha")))
        first = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertTrue(first.reset)
        self.assertEqual(first.partial.text, "alpha")
        self.assertEqual(first.cursor, 1)
        self.assertTrue(publish(segment(1, 2, "partial", "alpha beta")))
        second = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=1))
        self.assertFalse(second.reset)
        self.assertEqual(second.partial.text, "alpha beta")
        self.assertEqual(second.cursor, 2)
        self.assertTrue(publish(segment(1, 2, "final", "alpha beta",
                                        first_seq=0, last_seq=1, end=2 * COUNT)))
        third = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=2))
        self.assertFalse(third.reset)
        self.assertEqual([s.text for s in third.finals], ["alpha beta"])
        self.assertIsNone(third.partial)
        before = third.cursor
        self.assertFalse(publish(segment(1, 2, "final", "alpha beta",
                                         first_seq=0, last_seq=1, end=2 * COUNT)))
        self.assertEqual(
            recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=before)).cursor, before
        )
        self.assertTrue(publish(segment(2, 1, "partial", "next")))
        fourth = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=before))
        self.assertEqual(fourth.partial.text, "next")

    def test_partial_requires_increasing_revision(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0])
        key = recv._caps[run].key
        self.assertTrue(recv._publish(key, segment(1, 1, "partial", "alpha")))
        self.assertFalse(recv._publish(key, segment(1, 1, "partial", "changed")))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(view.state, Failed)
        self.assertEqual(view.state.reason, "invalid-result")
        self.assertFalse(recv._publish(key, segment(2, 1, "partial", "late")))

    def test_final_is_immutable(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0])
        key = recv._caps[run].key
        self.assertTrue(recv._publish(key, segment(1, 1, "final", "alpha")))
        self.assertFalse(recv._publish(key, segment(1, 2, "final", "alpha changed")))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertEqual(view.state.reason, "invalid-result")
        self.assertEqual([s.text for s in view.finals], ["alpha"])

    def test_stale_id_reuse_is_rejected(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0, 1, 2])
        key = recv._caps[run].key
        self.assertTrue(recv._publish(key, segment(1, 1, "final", "one")))
        self.assertTrue(recv._publish(key, segment(2, 1, "final", "two")))
        self.assertFalse(recv._publish(key, segment(1, 2, "partial", "revived")))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertEqual(view.state.reason, "invalid-result")

    def test_window_keeps_three_finals_and_reports_eviction(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0, 1, 2, 3, 4, 5])
        key = recv._caps[run].key
        for i in range(1, 6):
            self.assertTrue(
                recv._publish(key, segment(i, 1, "final", "line %d" % i,
                                           first_seq=i, last_seq=i,
                                           start=i * COUNT, end=(i + 1) * COUNT))
            )
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertEqual([s.text for s in view.finals], ["line 3", "line 4", "line 5"])
        self.assertTrue(view.reset)
        self.assertGreater(view.evicted_through, 0)
        stale = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=0))
        self.assertTrue(stale.reset)
        self.assertEqual([s.text for s in stale.finals], ["line 3", "line 4", "line 5"])
        current = recv.snapshot(
            session, OWNER, SnapshotQuery(run=run, cursor=view.cursor)
        )
        self.assertFalse(current.reset)
        self.assertEqual(current.cursor, view.cursor)
        future = recv.snapshot(
            session, OWNER, SnapshotQuery(run=run, cursor=view.cursor + 1)
        )
        self.assertTrue(future.reset)

    def test_oversized_and_control_text_fail_closed(self):
        for text in ["", "   ", "x" * 2049, "bad\x00text", "bad\x7ftext"]:
            recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
            session = self.session()
            run = self.open_run(recv, session)
            key = recv._caps[run].key
            self.assertFalse(recv._publish(key, segment(1, 1, "partial", text)), text)
            view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
            self.assertEqual(view.state.reason, "invalid-result", text)

    def test_gap_is_mirrored_in_caption_state(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        ok, first = recv.accept(session, OWNER, run, 0, 0, RATE, pcm16(1))
        self.assertTrue(ok, first)
        ok, second = recv.accept(session, OWNER, run, 1, 4 * COUNT, RATE, pcm16(2))
        self.assertTrue(ok and second["gap"], second)
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertEqual(view.state.input_gaps, 1)


class PressureTest(ReceiverCase):
    def test_source_pressure_fails_caption_but_keeps_measurement(self):
        release = threading.Event()
        recorded = []

        def script(emit, frame, deadline):
            recorded.append(bytes(frame.pcm))
            release.wait(timeout=10.0)

        recv = self.track(CaptionInputReceiver(provider=FakeProvider(script)))
        session = self.session()
        run = self.open_run(recv, session)
        first = bytearray(pcm16(7))
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE, first)
        self.assertTrue(ok)
        self.assertTrue(wait_until(lambda: len(recorded) >= 1, timeout=5.0))
        first[:] = b"\x00" * len(first)
        for seq in range(1, 8):
            ok, _ = recv.accept(session, OWNER, run, seq, seq * COUNT, RATE, pcm16(seq))
            self.assertTrue(ok)
        self.assertTrue(
            wait_until(lambda: recv._caps[run].results.failed, timeout=5.0)
        )
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertEqual(view.state.reason, "input-pressure")
        self.assertIsNone(view.partial)
        measured = recv.measure(run)
        self.assertEqual(measured["frames"], 8)
        release.set()
        self.assertEqual(recorded[0], pcm16(7))

    def test_failed_run_is_logged_with_reason_and_gaps_but_not_the_meeting(self):
        def script(emit, frame, deadline):
            raise TimeoutError("slow")

        recv = self.track(CaptionInputReceiver(provider=FakeProvider(script)))
        session = self.session()
        run = self.open_run(recv, session)
        with self.assertLogs("realminute.caption_results", "WARNING") as logs:
            ok, _ = recv.accept(session, OWNER, run, 0, COUNT, RATE, pcm16(3))
            self.assertTrue(ok)
            self.assertTrue(wait_until(lambda: recv._caps[run].results.failed, timeout=5.0))
            recv._caps[run].results.fail("provider-failed")
        self.assertEqual(len(logs.output), 1)
        line = logs.output[0]
        self.assertIn("run=" + run[:8], line)
        self.assertNotIn(run, line)
        self.assertIn("reason=provider-timeout", line)
        self.assertIn("input_gaps=1", line)
        self.assertNotIn(session.session_id, line)
        self.assertNotIn("Synthetic caption", line)

    def test_provider_timeout_fails_closed_without_thread_growth(self):
        def script(emit, frame, deadline):
            raise TimeoutError("slow")

        recv = self.track(CaptionInputReceiver(provider=FakeProvider(script)))
        before = set(threading.enumerate())
        session = self.session()
        run = self.open_run(recv, session)
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE, pcm16(1))
        self.assertTrue(ok)
        self.assertTrue(
            wait_until(lambda: recv._caps[run].results.failed, timeout=5.0)
        )
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertEqual(view.state.reason, "provider-timeout")
        self.assertEqual(measured_frames(recv, run), 1)
        key = recv._caps[run].key
        self.assertFalse(recv._publish(key, segment(1, 1, "partial", "late")))
        time.sleep(0.3)
        self.assertEqual(set(threading.enumerate()) - before, set())

    def test_stuck_provider_holds_slots_without_growth(self):
        release = threading.Event()

        def script(emit, frame, deadline):
            release.wait(timeout=30.0)

        recv = self.track(CaptionInputReceiver(provider=FakeProvider(script)))
        first = self.session()
        second = self.mgr.create_session(title="Synthetic caption two", owner=OWNER)
        run_a = self.open_run(recv, first)
        run_b = self.open_run(recv, second)
        ok, _ = recv.accept(first, OWNER, run_a, 0, 0, RATE, pcm16(1))
        self.assertTrue(ok)
        ok, _ = recv.accept(second, OWNER, run_b, 0, 0, RATE, pcm16(2))
        self.assertTrue(ok)
        self.assertTrue(
            wait_until(lambda: feeding(recv, run_a) and feeding(recv, run_b), timeout=5.0)
        )
        before = set(threading.enumerate())
        for seq in range(1, 4):
            ok, _ = recv.accept(first, OWNER, run_a, seq, seq * COUNT, RATE, pcm16(3))
            self.assertTrue(ok)
            ok, _ = recv.accept(second, OWNER, run_b, seq, seq * COUNT, RATE, pcm16(4))
            self.assertTrue(ok)
        time.sleep(0.4)
        self.assertEqual(set(threading.enumerate()) - before, set())
        release.set()
        self.assertTrue(wait_until(lambda: not feeding(recv, run_a), timeout=5.0))


def measured_frames(recv, run) -> int:
    return recv.measure(run)["frames"]


def feeding(recv, run) -> bool:
    cap = recv._caps.get(run)
    return bool(cap is not None and cap.feeding)


class StaleCallbackTest(ReceiverCase):
    def test_expired_run_is_retryable_before_the_sweeper_removes_it(self):
        session = self.session()
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        token = self.open_run(recv, session)
        with recv._lock:
            recv.runs[token].last_active_mono = time.monotonic() - LEASE_SEC - 1
            recv._retire_locked(recv._caps[token])
            reply = recv._snapshot_locked(session, OWNER, SnapshotQuery(run=token, cursor=None))
        self.assertEqual(reply, Refused(reason="stale-run", retryable=True))

    def publish_after(self, session, run, mutate):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        token = self.open_run(recv, session)
        self.feed_sync(recv, session, token, [0])
        key = recv._caps[token].key
        self.assertTrue(recv._publish(key, segment(1, 1, "partial", "live")))
        mutate(session, recv, token)
        self.assertFalse(recv._publish(key, segment(1, 2, "partial", "late")))
        self.assertFalse(recv._publish(key, segment(2, 1, "partial", "late")))
        reply = recv.snapshot(session, OWNER, SnapshotQuery(run=token, cursor=None))
        self.assertIsInstance(reply, Refused)
        self.assertEqual(reply.reason, "stale-run")
        return recv, token, key

    def test_close_drops_late_callbacks(self):
        session = self.session()

        def mutate(session, recv, token):
            self.assertTrue(recv.close(token, OWNER, session.session_id))

        self.publish_after(session, None, mutate)

    def test_stop_drops_late_callbacks(self):
        session = self.session()
        self.publish_after(session, None, lambda session, recv, token: session.stop())

    def test_delete_drops_late_callbacks(self):
        session = self.session()
        self.publish_after(
            session, None,
            lambda session, recv, token: self.mgr.delete_session(session.session_id),
        )

    def test_pause_drops_late_callbacks_and_stays_dead_after_resume(self):
        session = self.session()

        def mutate(session, recv, token):
            key = recv._caps[token].key
            session.paused_since = "2026-11-13T00:00:00"
            self.assertFalse(
                recv._publish(key, segment(1, 2, "partial", "paused"))
            )
            session.paused_since = None
            session.pause_ended_at = "2026-11-13T00:00:01"

        recv, token, key = self.publish_after(session, None, mutate)
        self.assertFalse(
            recv._publish(key, segment(2, 1, "partial", "resumed"))
        )

    def test_owner_change_drops_late_callbacks_and_stays_dead(self):
        session = self.session()

        def mutate(session, recv, token):
            session.owner = "other@example.com"

        recv, token, key = self.publish_after(session, None, mutate)
        session.owner = OWNER
        self.assertFalse(
            recv._publish(key, segment(2, 1, "partial", "restored"))
        )

    def test_revision_change_drops_late_callbacks_and_stays_dead(self):
        session = self.session()
        original = session.note_revision

        def mutate(session, recv, token):
            session.note_revision = "rotated-revision"

        recv, token, key = self.publish_after(session, None, mutate)
        session.note_revision = original
        self.assertFalse(
            recv._publish(key, segment(2, 1, "partial", "restored"))
        )

    def test_restore_allows_a_fresh_run_but_not_the_old_one(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        token = self.open_run(recv, session)
        self.feed_sync(recv, session, token, [0])
        key = recv._caps[token].key
        self.assertTrue(recv._publish(key, segment(1, 1, "partial", "live")))
        self.mgr.delete_session(session.session_id)
        self.assertFalse(recv._publish(key, segment(1, 2, "partial", "late")))
        restored = self.mgr.restore_session(session.session_id)
        self.assertTrue(restored.get("ok"), restored)
        fresh = self.mgr.get_session(session.session_id)
        self.assertIsNot(fresh, session)
        reply = recv.snapshot(fresh, OWNER, SnapshotQuery(run=token, cursor=None))
        self.assertIsInstance(reply, Refused)
        ok, reopened = recv.open(fresh, OWNER, RATE)
        self.assertTrue(ok, reopened)

    def test_snapshot_poll_does_not_extend_lease(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        token = self.open_run(recv, session)
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=token, cursor=None))
        self.assertFalse(view.finals)
        with recv._lock:
            recv.runs[token].last_active_mono -= 100.0
        recv.snapshot(session, OWNER, SnapshotQuery(run=token, cursor=None))
        self.assertNotIn(token, recv.run_tokens())

    def test_shutdown_disables_snapshot_and_admission(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        token = self.open_run(recv, session)
        recv.shutdown()
        self.assertEqual(
            recv.snapshot(session, OWNER, SnapshotQuery(run=token, cursor=None)).reason,
            "disabled",
        )
        ok, reply = recv.open(session, OWNER, RATE)
        self.assertEqual((ok, reply["block"]), (False, "caption-closed"))


class ExecutionSlotTest(ReceiverCase):
    def test_third_open_rejected_while_two_stuck(self):
        entered = [threading.Event(), threading.Event()]
        release = threading.Event()
        calls = []
        live = [0]
        peak = [0]
        guard = threading.Lock()
        test = self

        class SlowOpen(FakeProvider):
            def open(self, key, sample_rate, emit, *, notify, deadline, cancelled):
                with guard:
                    calls.append(key.run)
                    live[0] += 1
                    peak[0] = max(peak[0], live[0])
                    index = len(calls) - 1
                if index < 2:
                    entered[index].set()
                test.assertTrue(release.wait(timeout=10.0))
                with guard:
                    live[0] -= 1
                return FakeStream(emit, lambda emit, frame, deadline: None)

        recv = self.track(CaptionInputReceiver(provider=SlowOpen()))
        first = self.session()
        second = self.mgr.create_session(title="Synthetic caption two", owner=OWNER)
        ok, _ = recv.open(first, OWNER, RATE)
        self.assertTrue(ok)
        ok, _ = recv.open(second, OWNER, RATE)
        self.assertTrue(ok)
        self.assertTrue(entered[0].wait(timeout=5.0))
        self.assertTrue(entered[1].wait(timeout=5.0))
        with recv._lock:
            for run in recv.runs.values():
                run.last_active_mono -= 6.0
        recv._sweep_once()
        third = self.mgr.create_session(title="Synthetic caption three", owner=OWNER)
        ok, reply = recv.open(third, OWNER, RATE)
        self.assertEqual((ok, reply["block"]), (False, "caption-busy"))
        self.assertEqual(peak[0], 2)
        self.assertEqual(len(calls), 2)
        release.set()
        self.assertTrue(wait_until(lambda: recv._inflight == 0, timeout=5.0))

    def test_timeout_pins_failed_and_rejects_late_emit(self):
        entered = threading.Event()
        release = threading.Event()
        deadlines = []

        def script(emit, frame, deadline):
            deadlines.append(deadline)
            entered.set()
            release.wait(timeout=10.0)

        recv = self.track(CaptionInputReceiver(provider=FakeProvider(script)))
        session = self.session()
        run = self.open_run(recv, session)
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE, pcm16(1))
        self.assertTrue(ok)
        self.assertTrue(entered.wait(timeout=5.0))
        self.assertTrue(wait_until(lambda: recv._caps[run].results.failed, timeout=5.0))
        self.assertGreaterEqual(time.monotonic(), deadlines[0])
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(view.state, Failed)
        self.assertEqual(view.state.reason, "provider-timeout")
        key = recv._caps[run].key
        self.assertFalse(recv._publish(key, segment(1, 1, "partial", "late")))
        release.set()

    def test_shutdown_uses_single_budget_and_serializes_close(self):
        entered = threading.Event()
        release = threading.Event()
        overlap = []
        test = self

        class SerialStream:
            def __init__(self):
                self.closed = False

            def feed(self, frame, *, deadline):
                entered.set()
                release.wait(timeout=10.0)

            def close(self, *, deadline):
                overlap.append(not release.is_set())
                time.sleep(0.20)
                self.closed = True

        class SerialProvider:
            def __init__(self):
                self.stream = None

            def open(self, key, sample_rate, emit, *, notify, deadline, cancelled):
                self.stream = SerialStream()
                return self.stream

        provider = SerialProvider()
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.session()
        run = self.open_run(recv, session)
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE, pcm16(1))
        self.assertTrue(ok)
        self.assertTrue(entered.wait(timeout=5.0))
        started = time.monotonic()
        recv.shutdown()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.15)
        self.assertEqual(overlap, [])
        release.set()
        self.assertTrue(wait_until(lambda: provider.stream.closed, timeout=5.0))
        self.assertEqual(overlap, [False])

    def test_stale_open_stream_is_closed_by_worker(self):
        entered = threading.Event()
        release = threading.Event()
        closed = []
        test = self

        class SlowStream:
            def close(self, *, deadline):
                closed.append(True)

        class SlowOpen(FakeProvider):
            def open(self, key, sample_rate, emit, *, notify, deadline, cancelled):
                entered.set()
                test.assertTrue(release.wait(timeout=10.0))
                return SlowStream()

        recv = self.track(CaptionInputReceiver(provider=SlowOpen()))
        session = self.session()
        ok, opened = recv.open(session, OWNER, RATE)
        self.assertTrue(ok, opened)
        run = opened["run"]
        self.assertTrue(entered.wait(timeout=5.0))
        session.paused_since = "2026-11-13T00:00:00"
        release.set()
        self.assertTrue(wait_until(lambda: len(closed) == 1, timeout=5.0))
        reply = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(reply, Refused)
        self.assertTrue(wait_until(lambda: recv._inflight == 0, timeout=5.0))

    def test_stale_close_holds_reservation_until_close_returns(self):
        opened = [threading.Event(), threading.Event()]
        closing = [threading.Event(), threading.Event()]
        release_open = threading.Event()
        release_close = threading.Event()
        self.addCleanup(release_open.set)
        self.addCleanup(release_close.set)
        guard = threading.Lock()
        test = self

        class BlockingCloseStream:
            def __init__(self, index):
                self._index = index

            def close(self, *, deadline):
                closing[self._index].set()
                test.assertTrue(release_close.wait(timeout=10.0))

        class BlockingOpen(FakeProvider):
            def open(self, key, sample_rate, emit, *, notify, deadline, cancelled):
                with guard:
                    index = len(self.opened)
                    self.opened.append((key, sample_rate, deadline, cancelled))
                opened[index].set()
                test.assertTrue(release_open.wait(timeout=10.0))
                return BlockingCloseStream(index)

        recv = self.track(CaptionInputReceiver(provider=BlockingOpen()))
        first = self.session()
        second = self.mgr.create_session(title="Synthetic caption two", owner=OWNER)
        ok, opened_first = recv.open(first, OWNER, RATE)
        self.assertTrue(ok, opened_first)
        ok, opened_second = recv.open(second, OWNER, RATE)
        self.assertTrue(ok, opened_second)
        self.assertTrue(opened[0].wait(timeout=5.0))
        self.assertTrue(opened[1].wait(timeout=5.0))
        self.assertTrue(recv.close(opened_first["run"], OWNER, first.session_id))
        self.assertTrue(recv.close(opened_second["run"], OWNER, second.session_id))
        release_open.set()
        self.assertTrue(closing[0].wait(timeout=5.0))
        self.assertTrue(closing[1].wait(timeout=5.0))
        self.assertEqual(recv._inflight, 2)
        third = self.mgr.create_session(title="Synthetic caption three", owner=OWNER)
        ok, reply = recv.open(third, OWNER, RATE)
        self.assertEqual((ok, reply["block"]), (False, "caption-busy"))
        release_close.set()
        self.assertTrue(wait_until(lambda: recv._inflight == 0, timeout=5.0))


class AdmissionOrderTest(ReceiverCase):
    def test_measure_and_queue_share_one_section(self):
        entered = threading.Event()
        release = threading.Event()
        fed = []

        def script(emit, frame, deadline):
            fed.append(frame.seq)
            if frame.seq == 0:
                entered.set()
                release.wait(timeout=10.0)

        recv = self.track(CaptionInputReceiver(provider=FakeProvider(script)))
        session = self.session()
        run = self.open_run(recv, session)
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE, pcm16(1))
        self.assertTrue(ok)
        self.assertTrue(entered.wait(timeout=5.0))
        ok, _ = recv.accept(session, OWNER, run, 1, COUNT, RATE, pcm16(2))
        self.assertTrue(ok)
        release.set()
        self.assertTrue(wait_until(lambda: len(fed) == 2, timeout=5.0))
        self.assertEqual(fed, [0, 1])


class PauseDequeueTest(ReceiverCase):
    def test_pause_purges_queued_frames(self):
        entered = threading.Event()
        release = threading.Event()
        fed = []

        def script(emit, frame, deadline):
            fed.append(frame.seq)
            if frame.seq == 0:
                entered.set()
                release.wait(timeout=10.0)

        recv = self.track(CaptionInputReceiver(provider=FakeProvider(script)))
        session = self.session()
        run = self.open_run(recv, session)
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE, pcm16(1))
        self.assertTrue(ok)
        self.assertTrue(entered.wait(timeout=5.0))
        ok, _ = recv.accept(session, OWNER, run, 1, COUNT, RATE, pcm16(2))
        self.assertTrue(ok)
        session.paused_since = "2026-11-13T00:00:00"
        release.set()
        self.assertTrue(wait_until(lambda: recv._caps[run].dead, timeout=5.0))
        time.sleep(0.3)
        self.assertEqual(fed, [0])
        reply = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(reply, Refused)


class SpanCoverageTest(ReceiverCase):
    def test_unfed_span_is_rejected(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        key = recv._caps[run].key
        self.assertFalse(recv._publish(key, segment(1, 1, "partial", "voice")))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertEqual(view.state.reason, "invalid-result")
        self.assertIsNone(view.partial)

    def test_gap_spanning_segment_is_rejected(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0])
        ok, reply = recv.accept(session, OWNER, run, 2, 2 * COUNT, RATE, pcm16(3))
        self.assertTrue(ok, reply)
        self.assertTrue(reply["gap"])
        cap = recv._caps[run]
        self.assertTrue(wait_until(lambda: 2 in cap.fed, timeout=5.0))
        key = cap.key
        self.assertFalse(recv._publish(
            key, segment(1, 1, "partial", "voice", first_seq=0, last_seq=2,
                         start=0, end=3 * COUNT)))
        self.assertEqual(
            recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None)).state.reason,
            "invalid-result")

    def test_handed_off_span_is_accepted(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0, 1])
        key = recv._caps[run].key
        self.assertTrue(recv._publish(key, segment(1, 1, "partial", "voice")))

    def test_long_continuous_sentence_is_accepted(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, range(66))
        key = recv._caps[run].key
        self.assertTrue(recv._publish(
            key, segment(1, 1, "partial", "first",
                         first_seq=0, last_seq=0, start=0, end=COUNT)))
        self.assertTrue(recv._publish(
            key, segment(1, 2, "partial", "first expanded",
                         first_seq=0, last_seq=63, start=0, end=64 * COUNT)))
        self.assertTrue(recv._publish(
            key, segment(1, 3, "partial", "first expanded again",
                         first_seq=0, last_seq=65, start=0, end=66 * COUNT)))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(view.state, Active)
        self.assertEqual(view.partial.revision, 3)

    def test_retained_final_resend_after_more_frames_is_noop(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0])
        key = recv._caps[run].key
        final = segment(1, 1, "final", "held",
                        first_seq=0, last_seq=0, start=0, end=COUNT)
        self.assertTrue(recv._publish(key, final))
        before = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(before.state, Active)
        self.feed_sync(recv, session, run, range(1, 66))
        self.assertFalse(recv._publish(key, final))
        after = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(after.state, Active)
        self.assertEqual(after.cursor, before.cursor)
        self.assertEqual([item.text for item in after.finals], ["held"])

    def test_covered_sample_subspan_is_accepted(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0, 1])
        key = recv._caps[run].key
        self.assertTrue(recv._publish(
            key, segment(1, 1, "partial", "voice",
                         first_seq=0, last_seq=1, start=30, end=200)))

    def test_future_span_is_rejected(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0])
        key = recv._caps[run].key
        self.assertFalse(recv._publish(
            key, segment(1, 1, "partial", "voice",
                         first_seq=0, last_seq=1, start=0, end=2 * COUNT)))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertEqual(view.state.reason, "invalid-result")


class CharBoundTest(ReceiverCase):
    def test_full_window_replace_promote_and_resend(self):
        recv = self.track(CaptionInputReceiver(provider=FakeProvider()))
        session = self.session()
        run = self.open_run(recv, session)
        self.feed_sync(recv, session, run, [0, 1, 2, 3])
        key = recv._caps[run].key
        for i in range(1, 4):
            self.assertTrue(recv._publish(
                key, segment(i, 1, "final", "x" * 2048, first_seq=i - 1,
                             last_seq=i - 1, start=(i - 1) * COUNT, end=i * COUNT)))
        self.assertTrue(recv._publish(key, segment(4, 1, "partial", "x" * 2048,
                                                   first_seq=3, last_seq=3,
                                                   start=3 * COUNT, end=4 * COUNT)))
        self.assertTrue(recv._publish(key, segment(4, 2, "partial", "y" * 2048,
                                                   first_seq=3, last_seq=3,
                                                   start=3 * COUNT, end=4 * COUNT)))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(view.state, Active)
        retained = sum(len(item.text) for item in view.finals) + len(view.partial.text)
        self.assertEqual(retained, 8192)
        self.assertTrue(recv._publish(key, segment(4, 2, "final", "y" * 2048,
                                                   first_seq=3, last_seq=3,
                                                   start=3 * COUNT, end=4 * COUNT)))
        promoted = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(promoted.state, Active)
        self.assertIsNone(promoted.partial)
        self.assertEqual(len(promoted.finals), 3)
        before = promoted.cursor
        self.assertFalse(recv._publish(key, segment(4, 2, "final", "y" * 2048,
                                                    first_seq=3, last_seq=3,
                                                    start=3 * COUNT, end=4 * COUNT)))
        self.assertEqual(
            recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=before)).cursor,
            before)


if __name__ == "__main__":
    unittest.main()
