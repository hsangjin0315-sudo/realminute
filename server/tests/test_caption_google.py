from __future__ import annotations

import asyncio
import datetime
import json
import struct
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from realminute.caption_budget import initialize_ledger
from realminute.caption_budget import read_ledger
from realminute.caption_google import GoogleCaptionConfig
from realminute.caption_google import GoogleCaptionProvider
from realminute.caption_google import _Run
from realminute.caption_google import chunk_bytes_for
from realminute.caption_google import split_frame
from realminute.caption_input import CaptionInputReceiver
from realminute.caption_results import AcceptedPCM
from realminute.caption_results import Active
from realminute.caption_results import Failed
from realminute.caption_results import Incarnation
from realminute.caption_results import ProviderBoundary
from realminute.caption_results import RunId
from realminute.caption_results import RunKey
from realminute.caption_results import Segment
from realminute.caption_results import SegmentId
from realminute.caption_results import SegmentRevision
from realminute.caption_results import SnapshotQuery
from realminute.recording import SessionManager

OWNER = "owner@example.com"
RATE16 = 16000
RATE48 = 48000


def pcm16(value: int, count: int) -> bytes:
    return struct.pack("<%dh" % count, *([value] * count))


def wait_until(pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


class FakeDuration:
    def __init__(self, seconds: int = 0, nanos: int = 0) -> None:
        self.seconds = seconds
        self.nanos = nanos


class FakeAlternative:
    def __init__(self, transcript: str) -> None:
        self.transcript = transcript


class FakeResult:
    def __init__(self, transcript: str, is_final: bool,
                 end_seconds: int = 0, end_nanos: int = 0, empty: bool = False) -> None:
        self.alternatives = [] if empty else [FakeAlternative(transcript)]
        self.is_final = is_final
        self.result_end_time = FakeDuration(end_seconds, end_nanos)


class FakeResponse:
    def __init__(self, results) -> None:
        self.results = results


class ScriptedCall:
    def __init__(self, client, requests, first, first_after_chunks, after) -> None:
        self._client = client
        self._requests = requests
        self._first = list(first)
        self._first_after_chunks = first_after_chunks
        self._after = after
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True

    def _audio_count(self) -> int:
        return sum(1 for request in self._client.requests_seen if getattr(request, "audio_content", b""))

    async def _drain(self) -> None:
        async for request in self._requests:
            self._client.requests_seen.append(request)

    async def __aiter__(self):
        if self._client.hang:
            await asyncio.Future()
            return
        if self._client.immediate_error is not None:
            raise self._client.immediate_error
        drain = asyncio.create_task(self._drain())
        try:
            while self._audio_count() < self._first_after_chunks and not drain.done():
                await asyncio.sleep(0.005)
            for response in self._first:
                yield response
            await drain
        except asyncio.CancelledError:
            drain.cancel()
            raise
        outcome = self._after(list(self._client.requests_seen))
        if isinstance(outcome, Exception):
            raise outcome
        for response in outcome:
            yield response


class ScriptedGoogleClient:
    def __init__(self, first=(), first_after_chunks=1, after=None,
                 hang: bool = False, immediate_error=None) -> None:
        self.requests_seen: list = []
        self.retry_values: list = []
        self.timeout_values: list = []
        self.calls = 0
        self.hang = hang
        self.immediate_error = immediate_error
        self._first = list(first)
        self._first_after_chunks = first_after_chunks
        self._after = after or (lambda seen: [])

    async def streaming_recognize(self, requests, retry, timeout):
        self.calls += 1
        self.retry_values.append(retry)
        self.timeout_values.append(timeout)
        return ScriptedCall(self, requests, self._first, self._first_after_chunks, self._after)


def end_for(samples: int, rate: int) -> tuple:
    return samples // rate, (samples % rate) * 1_000_000_000 // rate


class TokenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        ledger = Path(self.tmp.name) / "trial.json"
        initialize_ledger(ledger)
        self.provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project", ledger_path=ledger, attempt_audio_seconds=60))
        self.built: list = []
        self.closed: list = []
        self.refreshed: list = []
        self.provider._build_client = self.build
        self.provider._refresh_token = self.refresh
        self.provider._credentials = SimpleNamespace(token="first", expiry=self.utc(minutes=5))

    def tearDown(self):
        self.provider.shutdown(deadline=time.monotonic() + 2.0)
        self.tmp.cleanup()

    @staticmethod
    def utc(minutes: int) -> datetime.datetime:
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        return now + datetime.timedelta(minutes=minutes)

    def build(self, credentials):
        client = SimpleNamespace(token=credentials.token, close=lambda: self.closed.append(client))
        self.built.append(client)
        return client

    def refresh(self):
        self.refreshed.append(self.provider._credentials.token)
        self.provider._credentials.token = "fresh-%d" % len(self.refreshed)
        self.provider._credentials.expiry = self.utc(minutes=60)

    def fresh(self):
        return asyncio.run_coroutine_threadsafe(self.provider._fresh_client(), self.provider._loop).result(timeout=5.0)

    def test_an_expiring_token_is_refreshed_into_a_new_client_and_the_old_one_closes_later(self):
        stale = self.provider._ensure_client()
        self.assertEqual(stale.token, "first")
        client = self.fresh()
        self.assertEqual(self.refreshed, ["first"])
        self.assertEqual(client.token, "fresh-1")
        self.assertIs(self.fresh(), client)
        self.assertEqual(self.refreshed, ["first"])
        self.assertEqual(self.closed, [])
        self.assertEqual([c.token for c in self.built], ["first", "fresh-1"])

    def test_a_failed_refresh_fails_the_attempt_without_building_a_client(self):
        def broken():
            raise RuntimeError("synthetic refresh failure")
        self.provider._refresh_token = broken
        with self.assertRaises(RuntimeError):
            self.fresh()
        self.assertEqual(self.built, [])


class ChunkTest(unittest.TestCase):
    def test_request_chunks_are_bounded_and_even(self):
        self.assertEqual(chunk_bytes_for(48000), 9600)
        self.assertEqual(chunk_bytes_for(16000), 3200)
        self.assertEqual(chunk_bytes_for(8000), 1600)
        for rate in (8000, 16000, 48000):
            size = chunk_bytes_for(rate)
            self.assertLessEqual(size, 20000)
            self.assertEqual(size % 2, 0)
        pieces = split_frame(pcm16(3, 24576), chunk_bytes_for(48000))
        self.assertTrue(pieces)
        self.assertTrue(all(len(part) <= 20000 and len(part) % 2 == 0 for part in pieces))
        self.assertEqual(sum(len(part) for part in pieces), 24576 * 2)
        self.assertEqual(b"".join(pieces), pcm16(3, 24576))


def direct_run(provider: GoogleCaptionProvider, rate: int = RATE16):
    key = RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("r"))
    emitted: list = []
    notified: list = []
    cancelled = threading.Event()

    def emit(segment):
        emitted.append(segment)
        return True

    def notify(event):
        notified.append(event)
        return True

    run = _Run(key, rate, emit, notify, cancelled)
    run.generation = 1
    return run, emitted, notified


class MappingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.ledger = Path(self.tmp.name) / "trial.json"
        initialize_ledger(self.ledger)
        self.provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60,
            client_factory=lambda: ScriptedGoogleClient()))
        self.addCleanup(self.provider.shutdown, deadline=time.monotonic() + 5.0)
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self):
        for run in list(self.provider._runs.values()):
            with run.lock:
                run.closed = True

    def test_sequential_finals_advance_ids(self):
        run, emitted, _ = direct_run(self.provider)
        run.spans = [(0, 0, 120), (1, 120, 240)]
        run.sent_samples = 240
        response = FakeResponse([
            FakeResult("가", True, 0, 120 * 1_000_000_000 // RATE16),
            FakeResult("나", True, 0, 240 * 1_000_000_000 // RATE16),
        ])
        self.assertEqual(self.provider._map_response(run, 1, response), "ok")
        self.assertEqual([(seg.id, seg.kind, seg.text) for seg in emitted],
                         [(1, "final", "가"), (2, "final", "나")])
        self.assertEqual(run.next_id, 3)
        self.assertEqual(run.final_end, 240)

    def test_interim_coalesces_and_final_promotes(self):
        run, emitted, _ = direct_run(self.provider)
        run.spans = [(0, 0, 120), (1, 120, 240)]
        run.sent_samples = 240
        interim = FakeResponse([
            FakeResult("가", False, 0, 120 * 1_000_000_000 // RATE16),
            FakeResult("나", False, 0, 240 * 1_000_000_000 // RATE16),
        ])
        self.assertEqual(self.provider._map_response(run, 1, interim), "ok")
        self.assertEqual(len(emitted), 1)
        self.assertEqual((emitted[0].kind, emitted[0].text), ("partial", "가나"))
        final = FakeResponse([FakeResult("가나", True, 0, 240 * 1_000_000_000 // RATE16)])
        self.assertEqual(self.provider._map_response(run, 1, final), "ok")
        self.assertEqual(emitted[-1].kind, "final")
        self.assertGreater(emitted[-1].revision, emitted[0].revision)

    def test_shorter_repeated_interim_is_allowed(self):
        run, emitted, _ = direct_run(self.provider)
        run.spans = [(0, 0, 240)]
        run.sent_samples = 240
        first = FakeResponse([FakeResult("가나", False, 0, 240 * 1_000_000_000 // RATE16)])
        second = FakeResponse([FakeResult("가", False, 0, 120 * 1_000_000_000 // RATE16)])
        self.assertEqual(self.provider._map_response(run, 1, first), "ok")
        self.assertEqual(self.provider._map_response(run, 1, second), "ok")
        self.assertEqual([seg.revision for seg in emitted], [1, 2])

    def test_duplicate_final_is_noop_and_altered_final_fails(self):
        run, emitted, notified = direct_run(self.provider)
        run.spans = [(0, 0, 120)]
        run.sent_samples = 120
        response = FakeResponse([FakeResult("확정", True, 0, 120 * 1_000_000_000 // RATE16)])
        self.assertEqual(self.provider._map_response(run, 1, response), "ok")
        self.assertEqual(self.provider._map_response(run, 1, response), "ok")
        self.assertEqual(len(emitted), 1)
        self.assertEqual(notified, [])
        run.next_id = 1
        run.rev = 0
        run.final_end = 0
        altered = FakeResponse([FakeResult("바뀜", True, 0, 120 * 1_000_000_000 // RATE16)])
        self.assertEqual(self.provider._map_response(run, 1, altered), "failed")
        self.assertTrue(run.failed)
        self.assertEqual(notified[0].reason, "invalid-result")

    def test_oversize_and_bad_spans_fail_closed(self):
        run, emitted, notified = direct_run(self.provider)
        run.spans = [(0, 0, 120)]
        run.sent_samples = 120
        big = FakeResponse([FakeResult("x" * 2049, True, 0, 120 * 1_000_000_000 // RATE16)])
        self.assertEqual(self.provider._map_response(run, 1, big), "failed")
        self.assertEqual(notified[0].reason, "result-limit")
        run2, _, notified2 = direct_run(self.provider)
        run2.spans = [(0, 0, 120)]
        run2.sent_samples = 120
        future = FakeResponse([FakeResult("가", True, 0, 240 * 1_000_000_000 // RATE16)])
        self.assertEqual(self.provider._map_response(run2, 1, future), "failed")
        self.assertEqual(notified2[0].reason, "invalid-result")
        run3, _, notified3 = direct_run(self.provider)
        run3.spans = [(0, 0, 120)]
        run3.sent_samples = 120
        backward = FakeResponse([FakeResult("가", True, 0, 0)])
        self.assertEqual(self.provider._map_response(run3, 1, backward), "failed")
        self.assertEqual(notified3[0].reason, "invalid-result")
        for bad_nanos in (240 * 1_000_000_000 // RATE16, 0, -1_000_000):
            run_i, emitted_i, notified_i = direct_run(self.provider)
            run_i.spans = [(0, 0, 120)]
            run_i.sent_samples = 120
            bad_interim = FakeResponse([FakeResult("가", False, 0, bad_nanos)])
            self.assertEqual(self.provider._map_response(run_i, 1, bad_interim), "failed")
            self.assertEqual(notified_i[0].reason, "invalid-result")
            self.assertEqual(emitted_i, [])
        self.assertEqual(emitted, [])

    def test_empty_alternatives_make_no_caption(self):
        run, emitted, notified = direct_run(self.provider)
        run.spans = [(0, 0, 120)]
        run.sent_samples = 120
        response = FakeResponse([FakeResult("", False, empty=True)])
        self.assertEqual(self.provider._map_response(run, 1, response), "ok")
        self.assertEqual((emitted, notified), ([], []))

    def test_long_sentence_span_without_window_cap(self):
        run, emitted, _ = direct_run(self.provider)
        total = 66 * 120
        run.spans = [(seq, seq * 120, (seq + 1) * 120) for seq in range(66)]
        run.sent_samples = total
        seconds, nanos = end_for(total, RATE16)
        response = FakeResponse([FakeResult("긴문장", True, seconds, nanos)])
        self.assertEqual(self.provider._map_response(run, 1, response), "ok")
        self.assertEqual((emitted[0].first_seq, emitted[0].last_seq), (0, 65))

    def test_span_table_limit(self):
        run, _, _ = direct_run(self.provider)
        for seq in range(8192):
            self.assertTrue(self.provider._register_span(run, seq, seq, seq + 1))
        self.assertFalse(self.provider._register_span(run, 8192, 8192, 8193))

    def test_emit_false_cancels_without_failure(self):
        key = RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("r"))
        calls: list = []
        notified: list = []
        run = _Run(key, RATE16, lambda seg: calls.append(seg) or False,
                   notified.append, threading.Event())
        run.generation = 1
        run.spans = [(0, 0, 120)]
        run.sent_samples = 120
        response = FakeResponse([FakeResult("가", False, 0, 120 * 1_000_000_000 // RATE16)])
        self.assertEqual(self.provider._map_response(run, 1, response), "cancelled")
        self.assertEqual(len(calls), 1)
        self.assertEqual(notified, [])
        self.assertTrue(run.emit_cancelled)
        response2 = FakeResponse([FakeResult("나", False, 0, 120 * 1_000_000_000 // RATE16)])
        self.assertEqual(self.provider._map_response(run, 1, response2), "cancelled")
        self.assertEqual(len(calls), 1)

    def test_stale_closed_run_blocks_late_result(self):
        run, emitted, notified = direct_run(self.provider)
        run.spans = [(0, 0, 120)]
        run.sent_samples = 120
        with run.lock:
            run.closed = True
        response = FakeResponse([FakeResult("가", False, 0, 120 * 1_000_000_000 // RATE16)])
        self.assertEqual(self.provider._map_response(run, 1, response), "cancelled")
        self.assertEqual((emitted, notified), ([], []))


class GoogleLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.mgr = SessionManager(Path(self.tmp.name))
        self.receivers: list = []
        self.providers: list = []

    def tearDown(self):
        for recv in self.receivers:
            try:
                recv.shutdown()
            except Exception:
                pass
        for provider in self.providers:
            try:
                provider.shutdown(deadline=time.monotonic() + 5.0)
            except Exception:
                pass
        self.tmp.cleanup()

    def make_provider(self, client, attempt: int = 60):
        ledger = Path(self.tmp.name) / ("trial-%d.json" % len(self.providers))
        initialize_ledger(ledger)
        provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=ledger, attempt_audio_seconds=attempt,
            client_factory=lambda: client))
        self.providers.append(provider)
        return provider, ledger

    def track(self, recv):
        self.receivers.append(recv)
        return recv

    def wait_stream(self, recv, run, timeout: float = 8.0):
        ok = wait_until(lambda: recv._caps[run].stream is not None, timeout=timeout)
        self.assertTrue(ok)
        return recv._caps[run].stream

    def test_recognizes_saved_meeting_languages(self):
        cases = (
            (None, "ko-KR", (), "latest_long"),
            ("en", "en-US", (), "latest_long"),
            ("mn", "mn-MN", (), "default"),
            ("ko-en-uz", "ko-KR", ("uz-UZ", "en-US"), "command_and_search"),
        )
        for selection, locale, alternatives, model in cases:
            with self.subTest(selection=selection):
                client = ScriptedGoogleClient()
                provider, _ = self.make_provider(client)
                recv = self.track(CaptionInputReceiver(provider=provider))
                session = self.mgr.create_session(title="Synthetic caption", owner=OWNER,
                                                  speech_language=selection)
                ok, opened = recv.open(session, OWNER, RATE16)
                self.assertTrue(ok, opened)
                ok, accepted = recv.accept(session, OWNER, opened["run"], 0, 0, RATE16, pcm16(1, 1600))
                self.assertTrue(ok, accepted)
                self.assertTrue(wait_until(lambda: len(client.requests_seen) >= 2))
                config = client.requests_seen[0].streaming_config.config
                self.assertEqual(config.language_code, locale)
                self.assertEqual(tuple(getattr(config, "alternative_language_codes", ())), alternatives)
                self.assertEqual(config.model, model)

    def test_unsupported_meeting_languages_do_not_start_google(self):
        client = ScriptedGoogleClient()
        provider, ledger = self.make_provider(client)
        recv = self.track(CaptionInputReceiver(provider=provider))
        for selection in ("ko-ky", "ko-en-mn-uz-ja"):
            with self.subTest(selection=selection):
                session = self.mgr.create_session(title="Synthetic caption", owner=OWNER,
                                                  speech_language=selection)
                ok, opened = recv.open(session, OWNER, RATE16)
                self.assertTrue(ok, opened)
                run = opened["run"]
                ok, accepted = recv.accept(session, OWNER, run, 0, 0, RATE16, pcm16(1, 1600))
                self.assertTrue(ok, accepted)
                query = SnapshotQuery(run=run, cursor=None)
                self.assertTrue(wait_until(lambda: isinstance(recv.snapshot(session, OWNER, query).state, Failed), 1))
                self.assertEqual(recv.snapshot(session, OWNER, query).state.reason, "unsupported-language")
                self.assertEqual(session.status, "recording")
        self.assertEqual(client.calls, 0)
        self.assertEqual(read_ledger(ledger).attempts, 0)

    def test_reader_error_without_next_feed_shows_failed(self):
        client = ScriptedGoogleClient(immediate_error=RuntimeError("synthetic"))
        provider, _ = self.make_provider(client)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        with self.assertLogs("realminute.caption_google", level="WARNING") as logs:
            ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE16, pcm16(1, 120))
            self.assertTrue(ok)
            key = recv._caps[run].key
            self.assertTrue(wait_until(lambda: recv._caps[run].results.failed, timeout=8.0))
        self.assertIn("caption-google rpc-iter type=RuntimeError detail=synthetic", "\n".join(logs.output))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(view.state, Failed)
        self.assertEqual(view.state.reason, "provider-failed")
        self.assertEqual(provider.diagnostics().get("rpc-iter"), 1)
        self.assertFalse(recv._publish(key, Segment(
            id=SegmentId(9), revision=SegmentRevision(1), kind="partial",
            text="late", first_seq=0, last_seq=0, start_sample=0, end_sample=120)))
        measured = recv.measure(run)
        self.assertEqual(measured["frames"], 1)

    def test_exhausted_budget_reports_its_own_reason(self):
        client = ScriptedGoogleClient()
        provider, ledger = self.make_provider(client)
        data = json.loads(ledger.read_text(encoding="utf-8"))
        data["reserved_microusd"] = data["spendable_microusd"]
        ledger.write_text(json.dumps(data), encoding="utf-8")
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE16, pcm16(1, 120))
        self.assertTrue(ok)
        self.assertTrue(wait_until(lambda: recv._caps[run].results.failed, timeout=8.0))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertEqual(view.state.reason, "budget-exhausted")
        self.assertEqual(client.calls, 0)

    def test_cancel_and_unknown_close_keep_resources(self):
        client = ScriptedGoogleClient()
        provider, _ = self.make_provider(client)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE16, pcm16(1, 120))
        self.assertTrue(ok)
        key = recv._caps[run].key
        stream = self.wait_stream(recv, run)
        self.assertIsNotNone(stream)
        provider._close_stream("missing-run", time.monotonic() + 1.0)
        self.assertIn(run, provider._runs)
        self.assertTrue(recv.close(run, OWNER, session.session_id))
        self.assertTrue(wait_until(lambda: run not in provider._runs, timeout=8.0))
        with self.assertRaises(RuntimeError):
            stream.feed(AcceptedPCM(
                key=key, seq=1, sample_offset=120, sample_rate=RATE16, pcm=pcm16(2, 120)),
                deadline=time.monotonic() + 1.0)

    def test_bounded_feed_times_out_on_past_deadline(self):
        client = ScriptedGoogleClient(hang=True)
        provider, _ = self.make_provider(client)
        run_id = "bounded"
        stream = provider.open(
            RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId(run_id)),
            RATE16, lambda seg: True, notify=lambda ev: True,
            deadline=time.monotonic() + 1.0, cancelled=threading.Event())
        try:
            key = provider._runs[run_id].key
            for seq in range(4):
                stream.feed(AcceptedPCM(
                    key=key, seq=seq, sample_offset=seq * 160, sample_rate=RATE16,
                    pcm=pcm16(seq, 160)), deadline=time.monotonic() + 5.0)
            self.assertEqual(len(provider._runs[run_id].queue), 4)
            with self.assertRaises(TimeoutError):
                stream.feed(AcceptedPCM(
                    key=key, seq=4, sample_offset=640, sample_rate=RATE16,
                    pcm=pcm16(4, 160)), deadline=time.monotonic() - 1.0)
            self.assertEqual(len(provider._runs[run_id].queue), 4)
            try:
                stream.close(deadline=time.monotonic() + 0.3)
            except TimeoutError:
                self.assertGreaterEqual(client.calls, 1)
                self.assertIn(run_id, provider._runs)
            else:
                self.assertEqual(client.calls, 0)
                self.assertNotIn(run_id, provider._runs)
        finally:
            provider.shutdown(deadline=time.monotonic() + 8.0)
            self.assertNotIn(run_id, provider._runs)

    def test_unconfirmed_close_retains_slot(self):
        client = ScriptedGoogleClient(hang=True)
        provider, _ = self.make_provider(client)
        stream = provider.open(
            RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("r")),
            RATE16, lambda seg: True, notify=lambda ev: True,
            deadline=time.monotonic() + 1.0, cancelled=threading.Event())
        stream.feed(AcceptedPCM(
            key=provider._runs["r"].key, seq=0, sample_offset=0,
            sample_rate=RATE16, pcm=pcm16(1, 160)), deadline=time.monotonic() + 1.0)
        ok = wait_until(lambda: client.calls >= 1, timeout=8.0)
        self.assertTrue(ok)
        with self.assertRaises(TimeoutError):
            stream.close(deadline=time.monotonic() + 0.3)
        self.assertIn("r", provider._runs)
        provider.shutdown(deadline=time.monotonic() + 8.0)
        self.assertNotIn("r", provider._runs)

    def test_unsupported_rate_isolates_caption_only(self):
        client = ScriptedGoogleClient()
        provider, ledger = self.make_provider(client)
        recv = self.track(CaptionInputReceiver(provider=provider))
        first = self.mgr.create_session(title="Synthetic caption one", owner=OWNER)
        second = self.mgr.create_session(title="Synthetic caption two", owner=OWNER)
        ok, opened = recv.open(first, OWNER, 96000)
        self.assertTrue(ok, opened)
        bad = opened["run"]
        ok, _ = recv.accept(first, OWNER, bad, 0, 0, 96000, pcm16(1, 120))
        self.assertTrue(ok)
        self.assertTrue(wait_until(lambda: recv._caps[bad].results.failed, timeout=8.0))
        view = recv.snapshot(first, OWNER, SnapshotQuery(run=bad, cursor=None))
        self.assertEqual(view.state.reason, "provider-failed")
        self.assertEqual(recv.measure(bad)["frames"], 1)
        ok, opened2 = recv.open(second, OWNER, RATE16)
        self.assertTrue(ok, opened2)
        good = opened2["run"]
        ok, _ = recv.accept(second, OWNER, good, 0, 0, RATE16, pcm16(2, 120))
        self.assertTrue(ok)
        self.assertTrue(wait_until(lambda: provider._runs.get(good) is not None, timeout=8.0))
        self.assertFalse(recv._caps[good].results.failed)
        self.assertTrue(wait_until(lambda: provider._runs[good].sent_samples > 0, timeout=8.0))
        self.assertFalse(recv._caps[good].results.failed)
        self.assertEqual(client.calls, 1)
        self.assertEqual(read_ledger(ledger).attempts, 1)

    def test_native_rates_and_request_shape(self):
        seen = {}

        def after(requests):
            seen["requests"] = list(requests)
            seen["kinds"] = ["config" if request.streaming_config else "audio"
                             for request in seen["requests"]]
            seen["audio"] = [request.audio_content for request in seen["requests"]
                             if request.audio_content]
            return []

        total = 480
        seconds, nanos = end_for(total, RATE48)
        first = [FakeResponse([FakeResult("합성자막확인", True, seconds, nanos)])]
        client = ScriptedGoogleClient(first=first, first_after_chunks=1, after=after)
        provider, _ = self.make_provider(client)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE48)
        self.assertTrue(ok, opened)
        run = opened["run"]
        frame = pcm16(4, 480)
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE48, frame)
        self.assertTrue(ok)
        self.assertTrue(wait_until(
            lambda: recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None)).finals,
            timeout=8.0))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertEqual([seg.text for seg in view.finals], ["합성자막확인"])
        self.assertEqual((view.finals[0].first_seq, view.finals[0].last_seq), (0, 0))
        self.assertEqual(client.retry_values, [None])
        self.assertEqual(client.timeout_values, [245.0])
        self.wait_stream(recv, run).close(deadline=time.monotonic() + 8.0)
        self.assertTrue(wait_until(lambda: run not in provider._runs, timeout=8.0))
        self.assertTrue(seen["kinds"])
        self.assertEqual(seen["kinds"][0], "config")
        self.assertTrue(all(kind == "audio" for kind in seen["kinds"][1:]))
        self.assertTrue(all(len(part) <= 20000 and len(part) % 2 == 0 for part in seen["audio"]))
        config = seen["requests"][0].streaming_config
        self.assertEqual(config.config.language_code, "ko-KR")
        self.assertEqual(config.config.sample_rate_hertz, RATE48)
        self.assertTrue(config.interim_results)
        self.assertTrue(all(not request.streaming_config for request in seen["requests"][1:]))

    def test_large_frame_splits_into_bounded_requests(self):
        seen = {}

        def after(requests):
            seen["audio"] = [request.audio_content for request in requests if request.audio_content]
            return []

        client = ScriptedGoogleClient(after=after)
        provider, _ = self.make_provider(client)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE48)
        self.assertTrue(ok, opened)
        run = opened["run"]
        big = pcm16(7, 24576)
        self.assertEqual(len(big), 49152)
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE48, big)
        self.assertTrue(ok)
        stream = self.wait_stream(recv, run)
        self.assertTrue(wait_until(
            lambda: provider._runs[run].sent_samples >= 24576, timeout=10.0))
        stream.close(deadline=time.monotonic() + 8.0)
        self.assertTrue(wait_until(lambda: "audio" in seen, timeout=8.0))
        self.assertGreater(len(seen["audio"]), 1)
        self.assertTrue(all(len(part) <= 20000 and len(part) % 2 == 0 for part in seen["audio"]))
        self.assertEqual(sum(len(part) for part in seen["audio"]), 49152)

    def test_gap_roll_reports_boundary_and_continues(self):
        boundaries: list = []
        calls: list = []

        def after(requests):
            calls.append(list(requests))
            return []

        client = ScriptedGoogleClient(after=after)
        provider, _ = self.make_provider(client, attempt=60)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        orig_notify = recv._provider_event

        def watching(key, event):
            result = orig_notify(key, event)
            boundaries.append(event)
            return result

        recv._provider_event = watching
        first_pcm = pcm16(1, 160)
        second_pcm = pcm16(2, 160)
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE16, first_pcm)
        self.assertTrue(ok)
        ok, _ = recv.accept(session, OWNER, run, 2, 160, RATE16, second_pcm)
        self.assertTrue(ok)
        self.assertTrue(wait_until(lambda: any(
            isinstance(event, ProviderBoundary) and event.count_loss
            for event in boundaries), timeout=10.0))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(view.state, Active)
        self.assertEqual(view.state.input_gaps, 1)
        self.assertTrue(wait_until(
            lambda: client.calls >= 2 and [
                req.audio_content for req in client.requests_seen if req.audio_content
            ] == [first_pcm, second_pcm],
            timeout=10.0))
        self.wait_stream(recv, run).close(deadline=time.monotonic() + 8.0)
        self.assertTrue(wait_until(lambda: run not in provider._runs, timeout=8.0))
        self.assertTrue(wait_until(lambda: len(calls) >= 2, timeout=10.0))
        self.assertEqual(client.calls, 2)
        self.assertEqual(
            [req.audio_content for req in client.requests_seen if req.audio_content],
            [first_pcm, second_pcm])

    def test_resuming_past_audio_lost_in_a_stall_counts_one_loss_and_keeps_captioning(self):
        sec, nanos = end_for(1600, RATE16)

        class EachCallCaptions(ScriptedGoogleClient):
            async def streaming_recognize(self, requests, retry, timeout):
                self._first_after_chunks = 1 + sum(
                    1 for request in self.requests_seen if getattr(request, "audio_content", b""))
                return await super().streaming_recognize(requests, retry, timeout)

        client = EachCallCaptions(first=[FakeResponse([FakeResult("합성 자막", True, sec, nanos)])])
        provider, _ = self.make_provider(client, attempt=60)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic stalled caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        query = SnapshotQuery(run=run, cursor=None)

        def send(seqs, skipped):
            started = time.monotonic()
            for index, seq in enumerate(seqs):
                time.sleep(max(0.0, started + index * 0.1 - time.monotonic()))
                ok, _ = recv.accept(session, OWNER, run, seq, (seq + skipped) * 1600, RATE16, pcm16(seq + 1, 1600))
                self.assertTrue(ok)

        send(range(3), 0)
        self.assertTrue(wait_until(lambda: len(recv.snapshot(session, OWNER, query).finals) == 1))
        time.sleep(1.5)
        send(range(3, 8), 15)
        self.assertTrue(wait_until(lambda: len(recv.snapshot(session, OWNER, query).finals) == 2))
        view = recv.snapshot(session, OWNER, query)
        self.assertIsInstance(view.state, Active)
        self.assertEqual(view.state.input_gaps, 1)
        self.assertTrue(wait_until(
            lambda: pcm16(8, 1600) in [req.audio_content for req in client.requests_seen]))
        self.assertEqual(client.calls, 2)
        self.assertIsInstance(recv.snapshot(session, OWNER, query).state, Active)

    def test_roll_advances_generation_without_replay(self):
        def after(requests):
            return []

        client = ScriptedGoogleClient(after=after)
        provider, ledger = self.make_provider(client, attempt=1)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        for seq in range(12):
            ok, _ = recv.accept(session, OWNER, run, seq, seq * 1600, RATE16, pcm16(3, 1600))
            self.assertTrue(ok)
            time.sleep(0.11)
        self.assertTrue(wait_until(lambda: client.calls >= 2, timeout=15.0))
        self.assertTrue(wait_until(
            lambda: sum(len(r.audio_content) for r in client.requests_seen if r.audio_content) == 12 * 3200,
            timeout=10.0))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(view.state, Active)
        self.wait_stream(recv, run).close(deadline=time.monotonic() + 8.0)
        self.assertTrue(wait_until(lambda: run not in provider._runs, timeout=8.0))
        audio = [request.audio_content for request in client.requests_seen if request.audio_content]
        self.assertEqual(sum(len(part) for part in audio), 12 * 3200)
        usage = read_ledger(ledger)
        self.assertEqual(usage.attempts, 2)
        self.assertEqual(usage.reserved_seconds, 2)
        self.assertEqual(usage.reserved_microusd, 800)

    def test_run_without_pcm_expires_without_reserving(self):
        client = ScriptedGoogleClient()
        provider, ledger = self.make_provider(client)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        self.wait_stream(recv, run)
        self.assertTrue(wait_until(
            lambda: recv.measure(run) is None and run not in provider._runs,
            timeout=7.0))
        self.assertEqual(client.calls, 0)
        self.assertEqual(read_ledger(ledger).reserved_microusd, 0)
        self.assertEqual(read_ledger(ledger).attempts, 0)

    def test_empty_result_keeps_budget_consumed(self):
        client = ScriptedGoogleClient(first=(), after=lambda seen: [])
        provider, ledger = self.make_provider(client)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE16, pcm16(1, 160))
        self.assertTrue(ok)
        self.assertTrue(wait_until(lambda: client.calls >= 1, timeout=8.0))
        view = recv.snapshot(session, OWNER, SnapshotQuery(run=run, cursor=None))
        self.assertIsInstance(view.state, Active)
        self.assertEqual(view.finals, ())
        self.wait_stream(recv, run).close(deadline=time.monotonic() + 8.0)
        self.assertTrue(wait_until(lambda: run not in provider._runs, timeout=8.0))
        self.assertEqual(read_ledger(ledger).attempts, 1)

    def test_cancel_settles_only_pcm_sent(self):
        client = ScriptedGoogleClient()
        provider, ledger = self.make_provider(client)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE16, pcm16(1, 160))
        self.assertTrue(ok)
        self.assertTrue(wait_until(
            lambda: any(req.audio_content for req in client.requests_seen), timeout=8.0))
        self.assertTrue(recv.close(run, OWNER, session.session_id))
        self.assertTrue(wait_until(lambda: run not in provider._runs, timeout=8.0))
        usage = read_ledger(ledger)
        self.assertEqual(usage.attempts, 1)
        self.assertEqual(usage.reserved_seconds, 1)
        self.assertEqual(usage.reserved_microusd, 400)

    def test_restart_keeps_ledger_without_reset(self):
        ledger = Path(self.tmp.name) / "shared-trial.json"
        initialize_ledger(ledger)
        first_client = ScriptedGoogleClient()
        first = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=ledger, attempt_audio_seconds=2,
            client_factory=lambda: first_client))
        self.providers.append(first)
        recv = self.track(CaptionInputReceiver(provider=first))
        session = self.mgr.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        ok, _ = recv.accept(session, OWNER, run, 0, 0, RATE16, pcm16(1, 160))
        self.assertTrue(ok)
        self.assertTrue(wait_until(lambda: first_client.calls >= 1, timeout=8.0))
        self.wait_stream(recv, run).close(deadline=time.monotonic() + 8.0)
        self.assertTrue(wait_until(lambda: run not in first._runs, timeout=8.0))
        self.assertEqual(read_ledger(ledger).attempts, 1)
        second_client = ScriptedGoogleClient()
        second = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=ledger, attempt_audio_seconds=2,
            client_factory=lambda: second_client))
        self.providers.append(second)
        recv2 = self.track(CaptionInputReceiver(provider=second))
        session2 = self.mgr.create_session(title="Synthetic caption two", owner=OWNER)
        ok, opened2 = recv2.open(session2, OWNER, RATE16)
        self.assertTrue(ok, opened2)
        run2 = opened2["run"]
        ok, _ = recv2.accept(session2, OWNER, run2, 0, 0, RATE16, pcm16(5, 160))
        self.assertTrue(ok)
        self.assertTrue(wait_until(lambda: second_client.calls >= 1, timeout=8.0))
        self.wait_stream(recv2, run2).close(deadline=time.monotonic() + 8.0)
        self.assertTrue(wait_until(lambda: run2 not in second._runs, timeout=8.0))
        self.assertEqual(read_ledger(ledger).attempts, 2)


class HeldCancelClient:
    def __init__(self) -> None:
        self.calls = 0
        self.cancelling = threading.Event()
        self._release = None

    async def streaming_recognize(self, requests, retry, timeout):
        self.calls += 1
        self._release = asyncio.Event()
        client = self

        async def consume() -> None:
            async for _ in requests:
                pass

        asyncio.create_task(consume())

        class Call:
            async def __aiter__(self):
                yield FakeResponse([FakeResult("x" * 2049, True, 0, 0)])

            async def cancel(self) -> None:
                client.cancelling.set()
                await client._release.wait()

        return Call()

    def release(self, provider) -> None:
        provider._loop.call_soon_threadsafe(self._release.set)


class FailureTerminationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.ledger = Path(self.tmp.name) / "trial.json"
        initialize_ledger(self.ledger)
        self.client = HeldCancelClient()
        self.provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60,
            client_factory=lambda: self.client))
        self.notified: list = []

    def tearDown(self):
        try:
            self.provider.shutdown(deadline=time.monotonic() + 5.0)
        except Exception:
            pass
        self.tmp.cleanup()

    def test_failure_keeps_slot_until_rpc_settles(self):
        stream = self.provider.open(
            RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("r")),
            RATE16, lambda seg: True, notify=lambda event: self.notified.append(event) or True,
            deadline=time.monotonic() + 1.0, cancelled=threading.Event())
        stream.feed(AcceptedPCM(
            key=self.provider._runs["r"].key, seq=0, sample_offset=0,
            sample_rate=RATE16, pcm=pcm16(1, 160)), deadline=time.monotonic() + 1.0)
        self.assertTrue(wait_until(lambda: self.client.cancelling.is_set(), timeout=8.0))
        self.assertTrue(self.notified)
        self.assertEqual(self.notified[0].reason, "result-limit")
        with self.assertRaises(TimeoutError):
            stream.close(deadline=time.monotonic() + 0.3)
        self.assertIn("r", self.provider._runs)
        self.assertTrue(wait_until(
            lambda: any(task.get_coro().__name__ == "_supervise" and not task.done()
                        for task in asyncio.all_tasks(self.provider._loop)),
            timeout=8.0))
        self.client.release(self.provider)
        self.assertTrue(wait_until(lambda: "r" not in self.provider._runs, timeout=8.0))
        stream.close(deadline=time.monotonic() + 5.0)

    def test_close_cancels_connection_await_and_responsive_call(self):
        class AwaitingClient:
            def __init__(self) -> None:
                self.entered = threading.Event()
                self.cancelled = threading.Event()

            async def streaming_recognize(self, **kwargs):
                self.entered.set()
                try:
                    await asyncio.Future()
                finally:
                    self.cancelled.set()

        awaiting = AwaitingClient()
        provider1 = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60,
            client_factory=lambda: awaiting))
        self.addCleanup(provider1.shutdown, deadline=time.monotonic() + 5.0)
        stream1 = provider1.open(
            RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("awaiting")),
            RATE16, lambda seg: True, notify=lambda ev: True,
            deadline=time.monotonic() + 1.0, cancelled=threading.Event())
        stream1.feed(AcceptedPCM(
            key=provider1._runs["awaiting"].key, seq=0, sample_offset=0,
            sample_rate=RATE16, pcm=pcm16(1, 160)), deadline=time.monotonic() + 1.0)
        self.assertTrue(awaiting.entered.wait(2.0))
        stream1.close(deadline=time.monotonic() + 0.25)
        self.assertTrue(awaiting.cancelled.is_set())
        self.assertNotIn("awaiting", provider1._runs)

        class ResponsiveCall:
            def __init__(self) -> None:
                self.entered = threading.Event()
                self.cancelled = threading.Event()
                self.release = None

            async def __aiter__(self):
                self.release = asyncio.Event()
                self.entered.set()
                await self.release.wait()
                return
                yield

            def cancel(self) -> bool:
                self.cancelled.set()
                self.release.set()
                return True

        call = ResponsiveCall()

        class ResponsiveClient:
            async def streaming_recognize(self, **kwargs):
                return call

        provider2 = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60,
            client_factory=lambda: ResponsiveClient()))
        self.addCleanup(provider2.shutdown, deadline=time.monotonic() + 5.0)
        stream2 = provider2.open(
            RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("responsive")),
            RATE16, lambda seg: True, notify=lambda ev: True,
            deadline=time.monotonic() + 1.0, cancelled=threading.Event())
        stream2.feed(AcceptedPCM(
            key=provider2._runs["responsive"].key, seq=0, sample_offset=0,
            sample_rate=RATE16, pcm=pcm16(1, 160)), deadline=time.monotonic() + 1.0)
        self.assertTrue(call.entered.wait(2.0))
        stream2.close(deadline=time.monotonic() + 0.25)
        self.assertTrue(call.cancelled.is_set())
        self.assertNotIn("responsive", provider2._runs)


class ShutdownAccountingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.ledger = Path(self.tmp.name) / "trial.json"
        initialize_ledger(self.ledger)
        self.closes: list = []

        async def close_transport() -> None:
            self.closes.append(True)

        double = SimpleNamespace(
            _client=SimpleNamespace(_transport=SimpleNamespace(close=close_transport)))
        self.provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60,
            client_factory=lambda: double))
        self.provider._client = double

    def tearDown(self):
        try:
            self.provider.shutdown(deadline=time.monotonic() + 5.0)
        except Exception:
            pass
        self.tmp.cleanup()

    def test_shutdown_reports_incomplete_then_converges(self):
        entered = threading.Event()
        release = threading.Event()

        def held() -> None:
            entered.set()
            release.wait(5.0)

        future = self.provider._acct.submit(held)
        self.assertTrue(entered.wait(2.0))
        with self.assertRaises(TimeoutError):
            self.provider.shutdown(deadline=time.monotonic() + 0.2)
        self.assertEqual(self.closes, [True])
        self.assertGreaterEqual(
            self.provider.diagnostics().get("shutdown-incomplete", 0), 1)
        self.assertTrue(any(thread.is_alive() for thread in self.provider._acct._threads))
        release.set()
        future.result(timeout=2.0)
        self.provider.shutdown(deadline=time.monotonic() + 5.0)
        self.assertEqual(self.closes, [True])
        self.assertFalse(self.provider._thread.is_alive())
        self.assertFalse(any(thread.is_alive() for thread in self.provider._acct._threads))

    def test_shutdown_during_reservation_releases_unused_budget(self):
        entered = threading.Event()
        release = threading.Event()
        reserve = self.provider._budget.reserve

        def held_reserve(attempt):
            entered.set()
            if not release.wait(5.0):
                raise TimeoutError("reservation was not released")
            return reserve(attempt)

        self.provider._budget.reserve = held_reserve
        key = RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("r"))
        stream = self.provider.open(
            key, RATE16, lambda seg: True, notify=lambda ev: True,
            deadline=time.monotonic() + 1.0, cancelled=threading.Event())
        try:
            stream.feed(AcceptedPCM(
                key=key, seq=0, sample_offset=0, sample_rate=RATE16,
                pcm=pcm16(1, 160)), deadline=time.monotonic() + 1.0)
            self.assertTrue(entered.wait(2.0))
            with self.assertRaises(TimeoutError):
                self.provider.shutdown(deadline=time.monotonic() + 0.2)
        finally:
            release.set()
        self.assertTrue(wait_until(lambda: "r" not in self.provider._runs))
        self.provider.shutdown(deadline=time.monotonic() + 5.0)
        usage = read_ledger(self.ledger)
        self.assertEqual((usage.attempts, usage.reserved_microusd), (1, 0))

    def test_delayed_and_raising_transport_close_convergence(self):
        entered = threading.Event()
        released = threading.Event()
        completed = threading.Event()
        calls: list = []

        async def delayed_close() -> None:
            calls.append(True)
            entered.set()
            while not released.is_set():
                await asyncio.sleep(0.005)
            completed.set()

        delayed_client = SimpleNamespace(
            _client=SimpleNamespace(_transport=SimpleNamespace(close=delayed_close)))
        provider1 = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60,
            client_factory=lambda: delayed_client))
        provider1._client = delayed_client
        with self.assertRaises(TimeoutError):
            provider1.shutdown(deadline=time.monotonic() + 0.1)
        self.assertTrue(entered.is_set())
        self.assertFalse(provider1._client_closed)
        self.assertTrue(provider1._thread.is_alive())
        released.set()
        provider1.shutdown(deadline=time.monotonic() + 1.0)
        self.assertTrue(completed.is_set())
        self.assertEqual(len(calls), 1)
        self.assertTrue(provider1._client_closed)
        self.assertFalse(provider1._thread.is_alive())
        self.assertEqual(len(asyncio.all_tasks(provider1._loop)), 0)

        async def failed_close() -> None:
            raise RuntimeError("synthetic close failure")

        failed_client = SimpleNamespace(
            _client=SimpleNamespace(_transport=SimpleNamespace(close=failed_close)))
        provider2 = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60,
            client_factory=lambda: failed_client))
        provider2._client = failed_client
        try:
            with self.assertRaises(TimeoutError):
                provider2.shutdown(deadline=time.monotonic() + 1.0)
            self.assertFalse(provider2._client_closed)
            self.assertEqual(provider2.diagnostics().get("shutdown-incomplete"), 1)
        finally:
            provider2._client = None
            provider2.shutdown(deadline=time.monotonic() + 1.0)


class DelayedColdStartClient:
    def __init__(self, auth_delay: float = 0.55, channel_delay: float = 0.55,
                 first=(), first_after_chunks: int = 1, after=None) -> None:
        self.auth_delay = auth_delay
        self.channel_delay = channel_delay
        self.requests_seen: list = []
        self.retry_values: list = []
        self.timeout_values: list = []
        self.calls = 0
        self.hang = False
        self.immediate_error = None
        self._first = list(first)
        self._first_after_chunks = first_after_chunks
        self._after = after or (lambda seen: [])
        self.auth_calls = 0
        self.channel_calls = 0
        outer = self

        class FakeCreds:
            def __init__(self) -> None:
                self.valid = False

            def before_request(self, request, method, url, headers) -> None:
                outer.auth_calls += 1
                if not self.valid:
                    time.sleep(outer.auth_delay)
                    self.valid = True
                headers["authorization"] = "Bearer synthetic-secret-token"

        class FakeChannel:
            def __init__(self) -> None:
                self.ready = False

            async def channel_ready(self) -> None:
                outer.channel_calls += 1
                if not self.ready:
                    await asyncio.sleep(outer.channel_delay)
                    self.ready = True

        self.credentials = FakeCreds()
        self.channel = FakeChannel()
        self._client = SimpleNamespace(
            _transport=SimpleNamespace(
                _credentials=self.credentials,
                grpc_channel=self.channel,
                close=self._close_transport,
            )
        )

    async def _close_transport(self) -> None:
        return None

    async def streaming_recognize(self, requests, retry, timeout):
        self.calls += 1
        self.retry_values.append(retry)
        self.timeout_values.append(timeout)
        if not self.credentials.valid:
            await asyncio.sleep(self.auth_delay)
            self.credentials.valid = True
        if not self.channel.ready:
            await asyncio.sleep(self.channel_delay)
            self.channel.ready = True
        return ScriptedCall(self, requests, self._first, self._first_after_chunks, self._after)


class ColdStartWarmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.mgr = SessionManager(Path(self.tmp.name))
        self.receivers: list = []
        self.providers: list = []

    def tearDown(self):
        for recv in self.receivers:
            try:
                recv.shutdown()
            except Exception:
                pass
        for provider in self.providers:
            try:
                provider.shutdown(deadline=time.monotonic() + 5.0)
            except Exception:
                pass
        self.tmp.cleanup()

    def make_provider(self, client, attempt: int = 30):
        ledger = Path(self.tmp.name) / ("warm-trial-%d.json" % len(self.providers))
        initialize_ledger(ledger)
        provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=ledger, attempt_audio_seconds=attempt,
            client_factory=lambda: client))
        self.providers.append(provider)
        return provider, ledger

    def track(self, recv):
        self.receivers.append(recv)
        return recv

    def test_first_pcm_wait_does_not_count_as_streaming_pressure(self):
        sec, nanos = end_for(3200, RATE16)
        client = ScriptedGoogleClient(
            first=[FakeResponse([FakeResult("합성 자막", True, sec, nanos)])],
            first_after_chunks=2,
        )
        provider, ledger = self.make_provider(client)
        recv = self.track(CaptionInputReceiver(provider=provider))
        session = self.mgr.create_session(title="Synthetic delayed first input", owner=OWNER)
        ok, opened = recv.open(session, OWNER, RATE16)
        self.assertTrue(ok, opened)
        run = opened["run"]
        self.assertTrue(wait_until(lambda: run in provider._runs))
        time.sleep(1.3)
        self.assertEqual(client.calls, 0)
        self.assertEqual(read_ledger(ledger).reserved_microusd, 0)
        for seq in range(2):
            ok, _ = recv.accept(session, OWNER, run, seq, seq * 1600, RATE16, pcm16(2, 1600))
            self.assertTrue(ok)
            time.sleep(0.1)
        query = SnapshotQuery(run=run, cursor=None)
        self.assertTrue(wait_until(lambda: bool(recv.snapshot(session, OWNER, query).finals)))
        self.assertIsInstance(recv.snapshot(session, OWNER, query).state, Active)
        self.assertEqual(read_ledger(ledger).attempts, 1)

    def test_delayed_auth_and_channel_warm_prevents_first_utterance_queue_fill(self):
        sec1, nan1 = end_for(1600, RATE16)
        sec2, nan2 = end_for(3200, RATE16)
        first = [
            FakeResponse([FakeResult("회의", False, sec1, nan1)]),
            FakeResponse([FakeResult("오늘 회의 예산", True, sec2, nan2)]),
        ]
        cold_client = DelayedColdStartClient(
            auth_delay=0.55, channel_delay=0.55, first=first, first_after_chunks=2
        )
        cold_provider, cold_ledger = self.make_provider(cold_client, attempt=30)
        cold_recv = self.track(CaptionInputReceiver(provider=cold_provider))
        cold_session = self.mgr.create_session(title="Cold synthetic", owner=OWNER)
        ok, opened_cold = cold_recv.open(cold_session, OWNER, RATE16)
        self.assertTrue(ok, opened_cold)
        cold_run = opened_cold["run"]
        started = time.monotonic()
        cold_failure = None
        for seq in range(10):
            time.sleep(max(0.0, started + seq * 0.1 - time.monotonic()))
            ok, _ = cold_recv.accept(
                cold_session, OWNER, cold_run, seq, seq * 1600, RATE16, pcm16(2, 1600)
            )
            self.assertTrue(ok)
            snap = cold_recv.snapshot(
                cold_session, OWNER, SnapshotQuery(run=cold_run, cursor=None)
            )
            if isinstance(snap.state, Failed):
                cold_failure = snap.state.reason
                break
        self.assertEqual(cold_failure, "input-pressure")
        self.assertEqual(cold_provider.diagnostics(), {})
        self.assertEqual(read_ledger(cold_ledger).attempts, 1)

        warm_client = DelayedColdStartClient(
            auth_delay=0.55, channel_delay=0.55, first=first, first_after_chunks=2
        )
        warm_provider, warm_ledger = self.make_provider(warm_client, attempt=30)
        asyncio.run(warm_client.channel.channel_ready())
        self.assertTrue(warm_client.channel.ready)
        self.assertFalse(warm_client.credentials.valid)
        warm_client.channel.ready = False
        warm_client.channel_calls = 0

        warm_provider.warm(deadline=time.monotonic() + 3.0)
        self.assertTrue(warm_client.credentials.valid)
        self.assertTrue(warm_client.channel.ready)
        self.assertEqual(warm_client.auth_calls, 1)
        self.assertEqual(warm_client.channel_calls, 1)
        self.assertEqual(warm_client.calls, 0)
        self.assertEqual(read_ledger(warm_ledger).attempts, 0)
        self.assertEqual(read_ledger(warm_ledger).reserved_microusd, 0)

        warm_recv = self.track(CaptionInputReceiver(provider=warm_provider))
        warm_session = self.mgr.create_session(title="Warm synthetic", owner=OWNER)
        ok, opened_warm = warm_recv.open(warm_session, OWNER, RATE16)
        self.assertTrue(ok, opened_warm)
        warm_run = opened_warm["run"]
        started_warm = time.monotonic()
        max_recv_q = 0
        max_prov_q = 0
        for seq in range(10):
            time.sleep(max(0.0, started_warm + seq * 0.1 - time.monotonic()))
            ok, _ = warm_recv.accept(
                warm_session, OWNER, warm_run, seq, seq * 1600, RATE16, pcm16(3, 1600)
            )
            self.assertTrue(ok)
            with warm_recv._lock:
                cap = warm_recv._caps.get(warm_run)
                if cap is not None:
                    max_recv_q = max(max_recv_q, len(cap.queue))
            prun = warm_provider._runs.get(warm_run)
            if prun is not None:
                with prun.lock:
                    max_prov_q = max(max_prov_q, len(prun.queue))
            snap = warm_recv.snapshot(
                warm_session, OWNER, SnapshotQuery(run=warm_run, cursor=None)
            )
            self.assertIsInstance(snap.state, Active)
        self.assertLess(max_recv_q, 4)
        self.assertLess(max_prov_q, 4)
        self.assertTrue(wait_until(
            lambda: warm_recv.snapshot(
                warm_session, OWNER, SnapshotQuery(run=warm_run, cursor=None)
            ).finals,
            timeout=5.0,
        ))
        final_snap = warm_recv.snapshot(
            warm_session, OWNER, SnapshotQuery(run=warm_run, cursor=None)
        )
        self.assertIsInstance(final_snap.state, Active)
        self.assertEqual([seg.text for seg in final_snap.finals], ["오늘 회의 예산"])
        self.assertEqual(read_ledger(warm_ledger).attempts, 1)

    def test_warm_distinguishes_auth_failure_and_timeout_without_leaking_secret(self):
        class FailingAuthCreds:
            valid = False

            def before_request(self, request, method, url, headers) -> None:
                raise RuntimeError("secret-token-value-123")

        class ReadyChannel:
            async def channel_ready(self) -> None:
                return None

        bad_auth_client = SimpleNamespace(
            _client=SimpleNamespace(
                _transport=SimpleNamespace(
                    _credentials=FailingAuthCreds(),
                    grpc_channel=ReadyChannel(),
                )
            )
        )
        provider1, _ = self.make_provider(bad_auth_client)
        with self.assertRaises(RuntimeError) as ctx:
            provider1.warm(deadline=time.monotonic() + 1.0)
        self.assertNotIn("secret-token-value-123", str(ctx.exception))
        self.assertNotIn("secret-token-value-123", repr(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertEqual(provider1.diagnostics().get("warm-failed"), 1)

        slow_client = DelayedColdStartClient(auth_delay=0.0, channel_delay=0.5)
        provider2, _ = self.make_provider(slow_client)
        with self.assertRaises(TimeoutError):
            provider2.warm(deadline=time.monotonic() + 0.05)
        self.assertEqual(provider2.diagnostics().get("warm-timeout"), 1)


if __name__ == "__main__":
    unittest.main()
