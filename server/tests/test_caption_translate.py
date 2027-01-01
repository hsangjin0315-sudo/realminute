from __future__ import annotations

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from tempfile import TemporaryDirectory

from realminute.caption_translate import CaptionTranslator
from realminute.caption_translate import DeepLTextClient
from realminute.caption_translate import TranslationBudget
from realminute.caption_translate import TranslationBudgetError
from realminute.caption_translate import TranslationBudgetExhaustedError
from realminute.caption_translate import TranslationJob
from realminute.caption_translate import TranslationJobKey
from realminute.caption_translate import TranslationPermanentError
from realminute.caption_translate import TranslationTransientError
from realminute.caption_translate import initialize_translation_ledger
from realminute.caption_translate import normalize_target_language
from realminute.caption_translate import read_translation_ledger
from realminute.caption_translate import resolve_source_lang
from realminute.caption_translate import same_language


class FakeState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls = 0
        self.seen: list = []
        self.mode = "ok"
        self.fail_remaining = 0
        self.retry_after: str | None = None
        self.delay = 0.0
        self.gate: threading.Event | None = None
        self.gate_on_call: int | None = None


def make_handler(state: FakeState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def _send_json(self, code: int, payload: object, extra: dict | None = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if extra:
                for key, value in extra.items():
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                body = {}
            with state.lock:
                state.calls += 1
                call_no = state.calls
                state.seen.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "content_type": self.headers.get("Content-Type"),
                        "body": body,
                    }
                )
                mode = state.mode
                remaining = state.fail_remaining
                if remaining > 0:
                    state.fail_remaining = remaining - 1
                retry_after = state.retry_after
                delay = state.delay
                gate = state.gate
                gate_on = state.gate_on_call
            if gate is not None and gate_on is not None and call_no == gate_on:
                gate.wait(timeout=10.0)
            if delay > 0:
                time.sleep(delay)
            if self.path != "/v2/translate":
                self._send_json(404, {"message": "not found"})
                return
            if mode == "auth":
                self._send_json(403, {"message": "forbidden"})
                return
            if mode == "quota":
                self._send_json(456, {"message": "quota"})
                return
            if mode == "always500":
                self._send_json(500, {"message": "boom"})
                return
            if mode == "always429" or (mode == "flaky429" and remaining > 0):
                extra = {"Retry-After": retry_after} if retry_after is not None else None
                self._send_json(429, {"message": "busy"}, extra)
                return
            texts = body.get("text") if isinstance(body, dict) else None
            first = texts[0] if isinstance(texts, list) and texts else ""
            target = body.get("target_lang") if isinstance(body, dict) else ""
            if target == "KO":
                out_text = "안녕 새벼리"
                detected = "EN"
            elif target == "EN-US":
                out_text = "Hello from Saebyeori"
                detected = "KO"
            else:
                out_text = "Hi flagship demo"
                detected = "EN"
            self._send_json(
                200,
                {
                    "translations": [
                        {
                            "text": out_text,
                            "detected_source_language": detected,
                            "billed_characters": len(first) if isinstance(first, str) else 0,
                        }
                    ]
                },
            )

        def do_GET(self) -> None:  # noqa: N802
            with state.lock:
                state.calls += 1
                state.seen.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "content_type": self.headers.get("Content-Type"),
                        "body": None,
                    }
                )
            if self.path == "/v3/languages?resource=translate_text":
                self._send_json(
                    200,
                    [
                        {"language": "KO", "name": "Korean"},
                        {"language": "EN", "name": "English"},
                        {"language": "EN-US", "name": "English (American)"},
                    ],
                )
                return
            self._send_json(404, {"message": "not found"})

    return Handler


def start_fake(state: FakeState) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    return server


def base_url(server: ThreadingHTTPServer) -> str:
    return "http://127.0.0.1:%d" % server.server_port


class Collector:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.items: list = []

    def __call__(self, outcome) -> None:
        with self.lock:
            self.items.append(outcome)

    def wait_count(self, count: int, timeout: float = 10.0) -> list:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self.lock:
                if len(self.items) >= count:
                    return list(self.items)
            time.sleep(0.01)
        with self.lock:
            return list(self.items)


def make_job(
    run: str = "run-a",
    segment: int = 1,
    revision: int = 0,
    target: str = "en",
    generation: int = 0,
    speech: str = "ko",
    text: str = "새벼리 회의 자막",
    session: str = "sess-a",
) -> TranslationJob:
    key = TranslationJobKey(
        incarnation="inc-a",
        run=run,
        segment_id=segment,
        segment_revision=revision,
        target_language=target,
        generation=generation,
    )
    return TranslationJob(
        key=key,
        session_id=session,
        speech_language=speech,
        text=text,
        enqueued_mono=time.monotonic(),
    )


class LanguageHelpersTest(unittest.TestCase):
    def test_normalize_target_language(self) -> None:
        self.assertEqual(normalize_target_language("ko"), "ko")
        self.assertEqual(normalize_target_language("en"), "en")
        self.assertEqual(normalize_target_language("ru"), "ru")
        self.assertIsNone(normalize_target_language("KO"))
        self.assertIsNone(normalize_target_language("xx"))
        self.assertIsNone(normalize_target_language(""))
        self.assertIsNone(normalize_target_language(None))
        self.assertIsNone(normalize_target_language(3))

    def test_resolve_source_lang(self) -> None:
        self.assertEqual(resolve_source_lang("ko"), "KO")
        self.assertEqual(resolve_source_lang("en"), "EN")
        self.assertEqual(resolve_source_lang("ru"), "RU")
        self.assertIsNone(resolve_source_lang("ko-en"))
        self.assertIsNone(resolve_source_lang("en-ko"))
        self.assertIsNone(resolve_source_lang("xx"))
        self.assertIsNone(resolve_source_lang(""))

    def test_same_language(self) -> None:
        self.assertTrue(same_language("KO", "ko"))
        self.assertFalse(same_language("EN", "ko"))
        self.assertTrue(same_language("EN", "en"))
        self.assertTrue(same_language("EN-US", "en"))
        self.assertTrue(same_language("EN-GB", "en"))
        self.assertTrue(same_language("en-us", "en"))
        self.assertTrue(same_language("RU", "ru"))
        self.assertFalse(same_language("KO", "en"))
        self.assertFalse(same_language(None, "ko"))
        self.assertFalse(same_language("KO", "ja"))


class LoopbackTranslateTest(unittest.TestCase):
    def test_ko_to_en_sends_source_and_auth(self) -> None:
        state = FakeState()
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        client = DeepLTextClient(api_key="test-key", base_url=base_url(server))
        response = client.translate("새벼리 회의 자막", "en", source_lang="KO")
        self.assertEqual(response.text, "Hello from Saebyeori")
        self.assertEqual(response.detected_source_lang, "KO")
        self.assertEqual(response.billed_chars, len("새벼리 회의 자막"))
        self.assertEqual(state.calls, 1)
        seen = state.seen[0]
        self.assertEqual(seen["auth"], "DeepL-Auth-Key test-key")
        self.assertEqual(seen["content_type"], "application/json")
        self.assertEqual(seen["body"]["target_lang"], "EN-US")
        self.assertEqual(seen["body"]["source_lang"], "KO")
        self.assertEqual(seen["body"]["text"], ["새벼리 회의 자막"])

    def test_en_to_ko_translation(self) -> None:
        state = FakeState()
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        client = DeepLTextClient(api_key="test-key", base_url=base_url(server))
        response = client.translate("hello demo@example.com", "ko", source_lang="EN")
        self.assertEqual(response.text, "안녕 새벼리")
        self.assertEqual(response.detected_source_lang, "EN")
        seen = state.seen[0]
        self.assertEqual(seen["body"]["target_lang"], "KO")
        self.assertEqual(seen["body"]["source_lang"], "EN")

    def test_mixed_speech_language_omits_source(self) -> None:
        state = FakeState()
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        client = DeepLTextClient(api_key="test-key", base_url=base_url(server))
        client.translate("mixed demo", "en", source_lang=resolve_source_lang("ko-en"))
        self.assertEqual(state.calls, 1)
        self.assertNotIn("source_lang", state.seen[0]["body"])

    def test_translator_end_to_end_ko_en(self) -> None:
        state = FakeState()
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        translator = CaptionTranslator(
            DeepLTextClient(api_key="test-key", base_url=base_url(server))
        )
        self.addCleanup(translator.shutdown)
        collector = Collector()
        self.assertTrue(translator.submit(make_job(), collector))
        outcomes = collector.wait_count(1)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].status, "translated")
        self.assertEqual(outcomes[0].text, "Hello from Saebyeori")
        self.assertEqual(outcomes[0].run_status, "active")
        self.assertEqual(state.seen[0]["body"]["source_lang"], "KO")

    def test_list_languages(self) -> None:
        state = FakeState()
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        client = DeepLTextClient(api_key="test-key", base_url=base_url(server))
        languages = client.list_languages()
        codes = [item.get("language") for item in languages]
        self.assertIn("KO", codes)
        self.assertIn("EN", codes)
        self.assertEqual(state.seen[0]["path"], "/v3/languages?resource=translate_text")
        self.assertEqual(state.seen[0]["auth"], "DeepL-Auth-Key test-key")

    def test_client_error_mapping(self) -> None:
        state = FakeState()
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        client = DeepLTextClient(api_key="test-key", base_url=base_url(server))
        state.mode = "always429"
        with self.assertRaises(TranslationTransientError) as ctx:
            client.translate("text", "en", source_lang="KO", timeout=2.0)
        self.assertEqual(ctx.exception.reason, "rate-limited")
        state.mode = "always500"
        with self.assertRaises(TranslationTransientError) as ctx2:
            client.translate("text", "en", source_lang="KO", timeout=2.0)
        self.assertEqual(ctx2.exception.reason, "server-error")
        state.mode = "auth"
        with self.assertRaises(TranslationPermanentError) as ctx3:
            client.translate("text", "en", source_lang="KO", timeout=2.0)
        self.assertEqual(ctx3.exception.reason, "auth-failed")
        state.mode = "quota"
        with self.assertRaises(TranslationPermanentError) as ctx4:
            client.translate("text", "en", source_lang="KO", timeout=2.0)
        self.assertEqual(ctx4.exception.reason, "quota-exhausted")
        with self.assertRaises(TranslationPermanentError):
            client.translate("text", "xx")
        with self.assertRaises(TranslationPermanentError):
            client.translate("text", "mn")
        self.assertNotIn("test-key", repr(client))


class TransientRetryTest(unittest.TestCase):
    def test_single_retry_then_success(self) -> None:
        state = FakeState()
        state.mode = "flaky429"
        state.fail_remaining = 1
        state.retry_after = "0.05"
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        translator = CaptionTranslator(
            DeepLTextClient(api_key="test-key", base_url=base_url(server)),
            max_retries=1,
        )
        self.addCleanup(translator.shutdown)
        collector = Collector()
        translator.submit(make_job(), collector)
        outcomes = collector.wait_count(1)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].status, "translated")
        self.assertEqual(outcomes[0].run_status, "active")
        self.assertEqual(state.calls, 2)
        self.assertEqual(translator.metrics()["retries"], 1)


class DegradedStillTranslatesTest(unittest.TestCase):
    def test_persistent_429_degrades_then_next_segment_translates(self) -> None:
        state = FakeState()
        state.mode = "always429"
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        translator = CaptionTranslator(
            DeepLTextClient(api_key="test-key", base_url=base_url(server)),
            max_retries=1,
        )
        self.addCleanup(translator.shutdown)
        collector = Collector()
        translator.submit(make_job(segment=1), collector)
        outcomes = collector.wait_count(1)
        self.assertEqual(outcomes[0].status, "unavailable")
        self.assertEqual(outcomes[0].reason, "rate-limited")
        self.assertEqual(outcomes[0].run_status, "degraded")
        self.assertEqual(outcomes[0].run_reason, "rate-limited")
        state.mode = "ok"
        translator.submit(make_job(segment=2), collector)
        outcomes = collector.wait_count(2)
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(outcomes[1].status, "translated")
        self.assertEqual(outcomes[1].text, "Hello from Saebyeori")
        self.assertEqual(translator.metrics()["halted_runs"], 0)

    def test_slow_server_timeout_degrades_then_recovers(self) -> None:
        state = FakeState()
        state.mode = "ok"
        state.delay = 2.5
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        translator = CaptionTranslator(
            DeepLTextClient(api_key="test-key", base_url=base_url(server)),
            job_deadline_sec=1.8,
            max_retries=1,
        )
        self.addCleanup(translator.shutdown)
        collector = Collector()
        translator.submit(make_job(segment=1), collector)
        outcomes = collector.wait_count(1, timeout=15.0)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].status, "unavailable")
        self.assertEqual(outcomes[0].reason, "timeout")
        self.assertEqual(outcomes[0].run_status, "degraded")
        state.delay = 0.0
        translator.submit(make_job(segment=2), collector)
        outcomes = collector.wait_count(2, timeout=15.0)
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(outcomes[1].status, "translated")
        self.assertEqual(translator.metrics()["halted_runs"], 0)


class PermanentHaltTest(unittest.TestCase):
    def test_auth_failure_halts_run(self) -> None:
        state = FakeState()
        state.mode = "auth"
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        translator = CaptionTranslator(
            DeepLTextClient(api_key="test-key", base_url=base_url(server))
        )
        self.addCleanup(translator.shutdown)
        collector = Collector()
        translator.submit(make_job(run="run-halt", segment=1), collector)
        outcomes = collector.wait_count(1)
        self.assertEqual(outcomes[0].status, "unavailable")
        self.assertEqual(outcomes[0].reason, "auth-failed")
        self.assertEqual(outcomes[0].run_status, "halted")
        self.assertEqual(outcomes[0].run_reason, "auth-failed")
        self.assertEqual(state.calls, 1)
        self.assertEqual(translator.metrics()["halted_runs"], 1)
        translator.submit(make_job(run="run-halt", segment=2), collector)
        time.sleep(0.4)
        self.assertEqual(state.calls, 1)

    def test_quota_failure_halts_run(self) -> None:
        state = FakeState()
        state.mode = "quota"
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        translator = CaptionTranslator(
            DeepLTextClient(api_key="test-key", base_url=base_url(server))
        )
        self.addCleanup(translator.shutdown)
        collector = Collector()
        translator.submit(make_job(run="run-quota", segment=1), collector)
        outcomes = collector.wait_count(1)
        self.assertEqual(outcomes[0].reason, "quota-exhausted")
        self.assertEqual(outcomes[0].run_status, "halted")
        translator.submit(make_job(run="run-quota", segment=2), collector)
        time.sleep(0.4)
        self.assertEqual(state.calls, 1)


class TranslationBudgetTest(unittest.TestCase):
    def test_reserve_tracks_counts_and_caps(self) -> None:
        with TemporaryDirectory() as tmp:
            path = tmp + "/ledger.json"
            view = initialize_translation_ledger(path, cap_chars=10, per_meeting_cap_chars=6)
            self.assertEqual((view.cap_chars, view.reserved_chars), (10, 0))
            budget = TranslationBudget(path)
            self.assertEqual(budget.reserve("sess-a", 4), 4)
            with self.assertRaises(TranslationBudgetExhaustedError):
                budget.reserve("sess-a", 3)
            self.assertEqual(budget.reserve("sess-b", 6), 6)
            with self.assertRaises(TranslationBudgetExhaustedError):
                budget.reserve("sess-b", 1)
            seen = read_translation_ledger(path)
            self.assertEqual((seen.reserved_chars, seen.requests, seen.retries), (10, 2, 0))
            self.assertEqual(seen.meetings, {"sess-a": 4, "sess-b": 6})

    def test_retry_flag_counts_retries(self) -> None:
        with TemporaryDirectory() as tmp:
            path = tmp + "/ledger.json"
            initialize_translation_ledger(path, cap_chars=100)
            budget = TranslationBudget(path)
            budget.reserve("sess-a", 5)
            budget.reserve("sess-a", 5, retry=True)
            seen = read_translation_ledger(path)
            self.assertEqual((seen.requests, seen.retries), (2, 1))

    def test_invalid_inputs_rejected(self) -> None:
        with TemporaryDirectory() as tmp:
            path = tmp + "/ledger.json"
            initialize_translation_ledger(path, cap_chars=100)
            budget = TranslationBudget(path)
            for bad in (0, -1, "5", 1.5, True):
                with self.assertRaises(TranslationBudgetError):
                    budget.reserve("sess-a", bad)
            with self.assertRaises(TranslationBudgetError):
                budget.reserve("", 5)
            with self.assertRaises(TranslationBudgetError):
                initialize_translation_ledger(tmp + "/other.json", cap_chars=0)

    def test_missing_ledger_fails_closed(self) -> None:
        with TemporaryDirectory() as tmp:
            path = tmp + "/missing.json"
            with self.assertRaises(TranslationBudgetError):
                TranslationBudget(path).reserve("sess-a", 5)
            with self.assertRaises(TranslationBudgetError):
                read_translation_ledger(path)

    def test_corrupt_ledger_fails_closed(self) -> None:
        with TemporaryDirectory() as tmp:
            path = tmp + "/ledger.json"
            initialize_translation_ledger(path, cap_chars=100)
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("{broken")
            with self.assertRaises(TranslationBudgetError):
                TranslationBudget(path).reserve("sess-a", 5)
            with self.assertRaises(TranslationBudgetError):
                read_translation_ledger(path)
            with self.assertRaises(TranslationBudgetError):
                initialize_translation_ledger(path, cap_chars=100)

    def test_symlink_refused(self) -> None:
        import os

        with TemporaryDirectory() as tmp:
            real = tmp + "/real.json"
            initialize_translation_ledger(real, cap_chars=100)
            link = tmp + "/link.json"
            os.symlink(real, link)
            with self.assertRaises(TranslationBudgetError):
                TranslationBudget(link).reserve("sess-a", 5)
            with self.assertRaises(TranslationBudgetError):
                read_translation_ledger(link)
            with self.assertRaises(TranslationBudgetError):
                initialize_translation_ledger(link, cap_chars=100)

    def test_ledger_holds_no_caption_text(self) -> None:
        caption = "새벼리 분기 회의 자막 예시"
        with TemporaryDirectory() as tmp:
            path = tmp + "/ledger.json"
            initialize_translation_ledger(path, cap_chars=1000)
            TranslationBudget(path).reserve("sess-saebyeori", len(caption))
            with open(path, encoding="utf-8") as stream:
                raw = stream.read()
            data = json.loads(raw)
            self.assertTrue(all(isinstance(value, int) for value in data["meetings"].values()))
            self.assertNotIn(caption, raw)
            self.assertNotIn("Hello from Saebyeori", raw)

    def test_budget_exhaustion_halts_run(self) -> None:
        caption = "새벼리"
        state = FakeState()
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        with TemporaryDirectory() as tmp:
            path = tmp + "/ledger.json"
            initialize_translation_ledger(path, cap_chars=len(caption))
            budget = TranslationBudget(path)
            translator = CaptionTranslator(
                DeepLTextClient(api_key="test-key", base_url=base_url(server)),
                budget=budget,
            )
            self.addCleanup(translator.shutdown)
            collector = Collector()
            translator.submit(make_job(run="run-funds", segment=1, text=caption), collector)
            outcomes = collector.wait_count(1)
            self.assertEqual(outcomes[0].status, "translated")
            translator.submit(make_job(run="run-funds", segment=2, text=caption), collector)
            outcomes = collector.wait_count(2)
            self.assertEqual(outcomes[1].status, "unavailable")
            self.assertEqual(outcomes[1].reason, "budget-exhausted")
            self.assertEqual(outcomes[1].run_status, "halted")
            self.assertEqual(state.calls, 1)


class DedupTest(unittest.TestCase):
    def test_same_key_submitted_five_times_calls_once(self) -> None:
        state = FakeState()
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        translator = CaptionTranslator(
            DeepLTextClient(api_key="test-key", base_url=base_url(server))
        )
        self.addCleanup(translator.shutdown)
        collector = Collector()
        job = make_job(segment=7)
        for _ in range(5):
            self.assertTrue(translator.submit(job, collector))
        outcomes = collector.wait_count(1)
        self.assertEqual(len(outcomes), 1)
        time.sleep(0.4)
        self.assertEqual(len(collector.items), 1)
        self.assertEqual(state.calls, 1)
        self.assertEqual(outcomes[0].status, "translated")


class QueueOverflowTest(unittest.TestCase):
    def test_oldest_dropped_newest_kept(self) -> None:
        state = FakeState()
        state.gate = threading.Event()
        state.gate_on_call = 1
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        translator = CaptionTranslator(
            DeepLTextClient(api_key="test-key", base_url=base_url(server)),
            queue_max=4,
        )
        self.addCleanup(translator.shutdown)
        collector = Collector()
        translator.submit(make_job(segment=0), collector)
        end = time.monotonic() + 10.0
        while time.monotonic() < end:
            with state.lock:
                if state.calls >= 1:
                    break
            time.sleep(0.01)
        for segment in (1, 2, 3, 4, 5):
            translator.submit(make_job(segment=segment), collector)
        state.gate.set()
        outcomes = collector.wait_count(6, timeout=15.0)
        self.assertEqual(len(outcomes), 6)
        by_segment = {item.key.segment_id: item for item in outcomes}
        self.assertEqual(by_segment[1].status, "unavailable")
        self.assertEqual(by_segment[1].reason, "queue-overflow")
        for segment in (0, 2, 3, 4, 5):
            self.assertEqual(by_segment[segment].status, "translated")
        self.assertEqual(state.calls, 5)
        self.assertEqual(translator.metrics()["dropped"], 1)

    def test_cancel_before_generation_drops_stale(self) -> None:
        state = FakeState()
        state.gate = threading.Event()
        state.gate_on_call = 1
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        translator = CaptionTranslator(
            DeepLTextClient(api_key="test-key", base_url=base_url(server)),
            queue_max=4,
        )
        self.addCleanup(translator.shutdown)
        collector = Collector()
        run = "run-cancel"
        translator.submit(make_job(run=run, segment=0, generation=1), collector)
        end = time.monotonic() + 10.0
        while time.monotonic() < end:
            with state.lock:
                if state.calls >= 1:
                    break
            time.sleep(0.01)
        translator.submit(make_job(run=run, segment=1, generation=1), collector)
        translator.submit(make_job(run=run, segment=2, generation=1), collector)
        translator.cancel_run(run, before_generation=2)
        translator.submit(make_job(run=run, segment=3, generation=2), collector)
        state.gate.set()
        outcomes = collector.wait_count(2, timeout=15.0)
        self.assertEqual(len(outcomes), 2)
        segments = sorted(item.key.segment_id for item in outcomes)
        self.assertEqual(segments, [0, 3])
        self.assertEqual(state.calls, 2)
        time.sleep(0.4)
        self.assertEqual(len(collector.items), 2)


class PerfProbeTest(unittest.TestCase):
    def test_ten_fast_translations_low_overhead(self) -> None:
        state = FakeState()
        server = start_fake(state)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        translator = CaptionTranslator(
            DeepLTextClient(api_key="test-key", base_url=base_url(server)),
            queue_max=10,
        )
        collector = Collector()
        for segment in range(10):
            translator.submit(make_job(run="run-perf", segment=segment), collector)
        outcomes = collector.wait_count(10, timeout=15.0)
        self.assertEqual(len(outcomes), 10)
        self.assertTrue(all(item.status == "translated" for item in outcomes))
        latencies = sorted(item.latency_ms for item in outcomes)
        p50 = latencies[len(latencies) // 2]
        p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))]
        print("translate-overhead-ms p50=%.2f p95=%.2f" % (p50, p95))
        self.assertLess(p95, 50.0)
        translator.shutdown(deadline=time.monotonic() + 5.0)
        self.assertFalse(translator._thread.is_alive())
        live = [t.name for t in threading.enumerate() if t.name == "caption-translate"]
        self.assertEqual(live, [])


if __name__ == "__main__":
    unittest.main()
