from __future__ import annotations

import asyncio
import importlib.util
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from realminute.caption_budget import initialize_ledger
from realminute.caption_google import GoogleCaptionConfig
from realminute.caption_google import GoogleCaptionProvider
from realminute.caption_google import _Run
from realminute.caption_results import AcceptedPCM
from realminute.caption_results import Incarnation
from realminute.caption_results import RunId
from realminute.caption_results import RunKey


def sdk_present() -> bool:
    try:
        return importlib.util.find_spec("google.cloud.speech_v1") is not None
    except Exception:
        return False


def pcm16(count: int) -> bytes:
    return b"\0\0" * count


def wait_until(pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


def direct_run(provider: GoogleCaptionProvider, rate: int = 16000):
    key = RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("r"))
    emitted: list = []
    notified: list = []

    def emit(segment):
        emitted.append(segment)
        return True

    def notify(event):
        notified.append(event)
        return True

    run = _Run(key, rate, emit, notify, threading.Event())
    run.generation = 1
    return run, emitted, notified


class CapturingClient:
    def __init__(self, after=None) -> None:
        self.requests_seen: list = []
        self.call_audio: list = []
        self.audio_samples = 0
        self.retry_values: list = []
        self.timeout_values: list = []
        self.calls = 0
        self._after = after or (lambda seen: [])

    async def streaming_recognize(self, requests, retry, timeout):
        self.calls += 1
        self.retry_values.append(retry)
        self.timeout_values.append(timeout)
        seen: list = []
        try:
            async for request in requests:
                seen.append(request)
                if request.audio_content:
                    self.audio_samples += len(request.audio_content) // 2
        except Exception as exc:
            raise exc
        self.requests_seen.extend(seen)
        self.call_audio.append(sum(len(request.audio_content) // 2 for request in seen
                                   if request.audio_content))
        outcome = self._after(list(seen))
        if isinstance(outcome, Exception):
            raise outcome

        class Call:
            async def __aiter__(self):
                for response in outcome:
                    yield response

            async def cancel(self) -> None:
                return None

        return Call()


@unittest.skipUnless(sdk_present(), "google-cloud-speech not installed")
class SdkShapeTest(unittest.TestCase):
    def setUp(self):
        from google.cloud import speech_v1

        self.speech = speech_v1
        self.tmp = TemporaryDirectory()
        self.ledger = Path(self.tmp.name) / "trial.json"
        initialize_ledger(self.ledger)
        self.provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60,
            client_factory=lambda: CapturingClient()))
        self.addCleanup(self.provider.shutdown, deadline=time.monotonic() + 5.0)
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self):
        for run in list(self.provider._runs.values()):
            with run.lock:
                run.closed = True

    def test_requests_use_sdk_types_and_serialize(self):
        speech = self.speech
        config = self.provider._request_config(16000)
        audio = self.provider._request_audio(b"\0\0" * 1600)
        self.assertIsInstance(config, speech.StreamingRecognizeRequest)
        self.assertIsInstance(audio, speech.StreamingRecognizeRequest)
        self.assertTrue(config.streaming_config)
        self.assertFalse(config.audio_content)
        self.assertFalse(audio.streaming_config)
        self.assertEqual(audio.audio_content, b"\0\0" * 1600)
        for request in (config, audio):
            data = speech.StreamingRecognizeRequest.serialize(request)
            back = speech.StreamingRecognizeRequest.deserialize(data)
            self.assertEqual(back, request)
        self.assertEqual(config.streaming_config.config.language_code, "ko-KR")
        self.assertEqual(config.streaming_config.config.sample_rate_hertz, 16000)
        self.assertTrue(config.streaming_config.interim_results)

    def test_final_and_interim_use_real_duration(self):
        speech = self.speech
        run, emitted, notified = direct_run(self.provider)
        run.spans = [(0, 0, 8000)]
        run.sent_samples = 8000
        response = speech.StreamingRecognizeResponse(results=[
            speech.StreamingRecognitionResult(
                alternatives=[speech.SpeechRecognitionAlternative(transcript="합성")],
                is_final=True, result_end_time={"nanos": 500000000}),
        ])
        self.assertEqual(type(response.results[0].result_end_time).__name__, "timedelta")
        self.assertEqual(self.provider._nanos(response.results[0].result_end_time), 500000000)
        self.assertEqual(self.provider._map_response(run, 1, response), "ok")
        self.assertEqual([(seg.id, seg.kind, seg.text) for seg in emitted], [(1, "final", "합성")])
        self.assertEqual(emitted[0].end_sample, 8000)
        self.assertEqual(notified, [])

    def test_one_sample_rounding_clamps_and_two_samples_fail(self):
        speech = self.speech

        def final_at(nanos: int):
            return speech.StreamingRecognizeResponse(results=[
                speech.StreamingRecognitionResult(
                    alternatives=[speech.SpeechRecognitionAlternative(transcript="합성")],
                    is_final=True, result_end_time={"nanos": nanos}),
            ])

        run, emitted, _ = direct_run(self.provider)
        run.spans = [(0, 0, 8000)]
        run.sent_samples = 8000
        self.assertEqual(self.provider._map_response(run, 1, final_at(500062500)), "ok")
        self.assertEqual(emitted[0].end_sample, 8000)
        run1, emitted1, notified1 = direct_run(self.provider)
        run1.spans = [(0, 0, 8000)]
        run1.sent_samples = 8000
        resp_8001 = final_at(500063000)
        self.assertEqual(
            (self.provider._nanos(resp_8001.results[0].result_end_time) * 16000) // 1_000_000_000,
            8001,
        )
        self.assertEqual(self.provider._map_response(run1, 1, resp_8001), "ok")
        self.assertEqual(emitted1[0].end_sample, 8000)
        self.assertEqual(notified1, [])
        run2, _, notified2 = direct_run(self.provider)
        run2.spans = [(0, 0, 8000)]
        run2.sent_samples = 8000
        self.assertEqual(self.provider._map_response(run2, 1, final_at(500125000)), "failed")
        self.assertEqual(notified2[0].reason, "invalid-result")

    def test_interim_end_maps_inside_sent_window(self):
        speech = self.speech

        def interim_at(nanos: int):
            return speech.StreamingRecognizeResponse(results=[
                speech.StreamingRecognitionResult(
                    alternatives=[speech.SpeechRecognitionAlternative(transcript="합성중")],
                    is_final=False, result_end_time={"nanos": nanos}),
            ])

        run, emitted, _ = direct_run(self.provider)
        run.spans = [(0, 0, 8000)]
        run.sent_samples = 8000
        self.assertEqual(self.provider._map_response(run, 1, interim_at(250000000)), "ok")
        self.assertEqual(emitted[0].kind, "partial")
        self.assertEqual((emitted[0].start_sample, emitted[0].end_sample), (0, 4000))
        run_clamp, emitted_clamp, notified_clamp = direct_run(self.provider)
        run_clamp.spans = [(0, 0, 8000)]
        run_clamp.sent_samples = 8000
        self.assertEqual(self.provider._map_response(run_clamp, 1, interim_at(500063000)), "ok")
        self.assertEqual(emitted_clamp[0].kind, "partial")
        self.assertEqual((emitted_clamp[0].start_sample, emitted_clamp[0].end_sample), (0, 8000))
        self.assertEqual(notified_clamp, [])
        for bad_nanos in (500125000, -1000000, 0):
            run_bad, emitted_bad, notified_bad = direct_run(self.provider)
            run_bad.spans = [(0, 0, 8000)]
            run_bad.sent_samples = 8000
            self.assertEqual(self.provider._map_response(run_bad, 1, interim_at(bad_nanos)), "failed")
            self.assertEqual(emitted_bad, [])
            self.assertEqual(notified_bad[0].reason, "invalid-result")

    def test_audio_cap_trims_before_limit_and_carries_suffix(self):
        client = CapturingClient()
        first_wall_start = iter((time.monotonic() + 30.0,))
        provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=1,
            client_factory=lambda: client,
            clock=lambda: next(first_wall_start, time.monotonic())))
        self.addCleanup(provider.shutdown, deadline=time.monotonic() + 5.0)
        key = RunKey(session_id="s", incarnation=Incarnation("i"), run=RunId("limit"))
        stream = provider.open(key, 16000, lambda seg: True,
                               notify=lambda event: True,
                               deadline=time.monotonic() + 1.0,
                               cancelled=threading.Event())
        stream.feed(AcceptedPCM(key=key, seq=0, sample_offset=0, sample_rate=16000,
                                pcm=pcm16(15200)), deadline=time.monotonic() + 5.0)
        stream.feed(AcceptedPCM(key=key, seq=1, sample_offset=15200, sample_rate=16000,
                                pcm=pcm16(1600)), deadline=time.monotonic() + 5.0)
        self.assertTrue(wait_until(lambda: client.calls >= 2, timeout=10.0))
        self.assertTrue(wait_until(lambda: client.audio_samples >= 16800, timeout=10.0))
        self.assertEqual(client.call_audio[0], 16000)
        stream.close(deadline=time.monotonic() + 8.0)
        self.assertTrue(wait_until(lambda: "limit" not in provider._runs, timeout=8.0))
        self.assertEqual(client.call_audio, [16000, 800])
        self.assertEqual(client.retry_values, [None, None])
        self.assertEqual(client.timeout_values, [245.0, 245.0])

    def test_generated_transport_disables_retries(self):
        from google.api_core import grpc_helpers_async
        from google.auth.credentials import AnonymousCredentials

        seen: dict = {}
        real = grpc_helpers_async.create_channel

        def spy(target, *args, **kwargs):
            seen.update(kwargs)
            return real(target, *args, **kwargs)

        provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60,
            client_factory=lambda: CapturingClient()))
        self.addCleanup(provider.shutdown, deadline=time.monotonic() + 5.0)

        async def build_and_close() -> None:
            with mock.patch.object(grpc_helpers_async, "create_channel", spy):
                client = provider._build_client(AnonymousCredentials())
            try:
                options = seen.get("options", [])
                self.assertIn(("grpc.enable_retries", 0), list(options))
                self.assertIsNotNone(client._client._transport)
            finally:
                await client._client._transport.close()

        asyncio.run(build_and_close())

    def test_sdk_transport_close_delay_and_failure(self):
        speech = self.speech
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

        delayed_client = speech.SpeechAsyncClient.__new__(speech.SpeechAsyncClient)
        delayed_client._client = SimpleNamespace(
            _transport=SimpleNamespace(close=delayed_close))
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

        failed_client = speech.SpeechAsyncClient.__new__(speech.SpeechAsyncClient)
        failed_client._client = SimpleNamespace(
            _transport=SimpleNamespace(close=failed_close))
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

    def test_warm_refreshes_sdk_credentials_and_awaits_channel_ready_before_rpc(self):
        import json
        import google.auth
        import google.auth.transport.requests
        import google.oauth2.credentials
        from google.api_core import grpc_helpers
        from google.api_core import grpc_helpers_async

        refresh_calls = 0
        channel_ready_calls = 0
        captured_plugins: list = []

        class LocalTokenRequest:
            def __init__(self, *args, **kwargs) -> None:
                self.session = SimpleNamespace(close=lambda: None)

            def __call__(self, *args, **kwargs):
                nonlocal refresh_calls
                refresh_calls += 1
                return SimpleNamespace(
                    status=200,
                    data=json.dumps(
                        {"access_token": "synthetic-oauth-token", "expires_in": 3600}
                    ).encode("utf-8"),
                )

        creds = google.oauth2.credentials.Credentials(
            token=None,
            refresh_token="synthetic-refresh",
            token_uri="https://oauth2.example/token",
            client_id="synthetic-cid",
            client_secret="synthetic-secret",
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
            quota_project_id="example-caption-project",
        )
        self.assertFalse(creds.valid)

        orig_meta = grpc_helpers.grpc.metadata_call_credentials

        def spy_meta(plugin):
            captured_plugins.append(plugin)
            return orig_meta(plugin)

        real_create_channel = grpc_helpers_async.create_channel

        def spy_create_channel(target, *args, **kwargs):
            ch = real_create_channel(target, *args, **kwargs)

            async def fake_ready() -> None:
                nonlocal channel_ready_calls
                channel_ready_calls += 1

            ch.channel_ready = fake_ready
            return ch

        provider = GoogleCaptionProvider(GoogleCaptionConfig(quota_project="example-caption-project",
            ledger_path=self.ledger, attempt_audio_seconds=60))
        self.addCleanup(provider.shutdown, deadline=time.monotonic() + 5.0)

        with mock.patch.object(google.auth, "default", return_value=(creds, "example-caption-project")):
            with mock.patch.object(google.auth.transport.requests, "Request", LocalTokenRequest):
                with mock.patch.object(grpc_helpers.grpc, "metadata_call_credentials", spy_meta):
                    with mock.patch.object(grpc_helpers_async, "create_channel", spy_create_channel):
                        provider.warm(deadline=time.monotonic() + 2.0)
                        self.assertEqual(refresh_calls, 1)
                        self.assertEqual(channel_ready_calls, 1)
                        self.assertTrue(creds.valid)
                        self.assertEqual(len(captured_plugins), 1)
                        ctx = SimpleNamespace(
                            method_name="StreamingRecognize",
                            service_url="https://speech.googleapis.com",
                        )
                        out: list = []
                        captured_plugins[0](ctx, lambda md, err: out.append((dict(md), err)))
                        self.assertEqual(refresh_calls, 1)
                        self.assertIsNone(out[0][1])
                        self.assertEqual(
                            sorted(out[0][0].keys()),
                            ["authorization", "x-goog-user-project"],
                        )


if __name__ == "__main__":
    unittest.main()
