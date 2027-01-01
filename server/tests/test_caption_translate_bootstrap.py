from __future__ import annotations

import io
import json
import os
import unittest
import urllib.error
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from realminute.caption_budget import initialize_ledger
from realminute.caption_translate import DEFAULT_GEMINI_BASE_URL
from realminute.caption_translate import DEFAULT_GEMINI_TRANSLATE_MODEL
from realminute.caption_translate import DeepLTextClient
from realminute.caption_translate import GeminiTextClient
from realminute.caption_translate import TranslationPermanentError
from realminute.caption_translate import TranslationTransientError
from realminute.caption_translate import initialize_translation_ledger
from realminute.recording import RecordingServer


def close_server(server) -> None:
    try:
        server.shutdown()
    except Exception:
        pass
    try:
        server.server_close()
    except Exception:
        pass


class CaptionTranslateBootstrapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.servers: list = []
        self.caption_ledger = Path(self.tmp.name) / "caption.json"
        self.translate_ledger = Path(self.tmp.name) / "translate.json"
        initialize_ledger(self.caption_ledger)
        initialize_translation_ledger(
            self.translate_ledger,
            cap_chars=100_000,
            per_meeting_cap_chars=20_000,
        )

    def tearDown(self):
        for server in self.servers:
            close_server(server)
        self.tmp.cleanup()

    def _boot(self, extra_env: dict[str, str]) -> RecordingServer:
        env = {
            "REALMINUTE_CAPTION_PROVIDER": "google-v1",
            "REALMINUTE_CAPTION_QUOTA_PROJECT": "example-caption-project",
            "REALMINUTE_CAPTION_LEDGER": str(self.caption_ledger),
            "REALMINUTE_CAPTION_ATTEMPT_SECONDS": "30",
            **extra_env,
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("importlib.util.find_spec", return_value=object()):
                with mock.patch("realminute.caption_google.GoogleCaptionProvider.warm", autospec=True):
                    server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
        self.servers.append(server)
        return server

    def test_unset_provider_keeps_translator_disabled(self):
        server = self._boot({})
        self.assertIsNotNone(server.caption_input)
        self.assertIsNone(server.caption_input.translator)
        self.assertIsNone(server._owned_caption_translator)
        self.assertIsNone(server._caption_translate_error)

    def test_fx_key_wires_free_endpoint_and_budget(self):
        server = self._boot({
            "REALMINUTE_CAPTION_TRANSLATE_PROVIDER": "deepl",
            "DEEPL_API_KEY": "synthetic-dev-key:fx",
            "REALMINUTE_CAPTION_TRANSLATE_LEDGER": str(self.translate_ledger),
        })
        self.assertIsNotNone(server.caption_input)
        self.assertIsNone(server._caption_translate_error)
        translator = server.caption_input.translator
        self.assertIsNotNone(translator)
        self.assertIs(translator, server._owned_caption_translator)
        self.assertEqual(translator._client._base_url, "https://api-free.deepl.com")
        self.assertEqual(translator._budget.path, self.translate_ledger)

    def test_pro_key_wires_pro_endpoint_and_override_wins(self):
        server = self._boot({
            "REALMINUTE_CAPTION_TRANSLATE_PROVIDER": "deepl",
            "DEEPL_API_KEY": "synthetic-pro-key",
            "REALMINUTE_CAPTION_TRANSLATE_LEDGER": str(self.translate_ledger),
        })
        self.assertEqual(server.caption_input.translator._client._base_url, "https://api.deepl.com")

        server_override = self._boot({
            "REALMINUTE_CAPTION_TRANSLATE_PROVIDER": "deepl",
            "DEEPL_API_KEY": "synthetic-dev-key:fx",
            "REALMINUTE_CAPTION_TRANSLATE_LEDGER": str(self.translate_ledger),
            "REALMINUTE_CAPTION_TRANSLATE_BASE_URL": "http://127.0.0.1:29999/",
        })
        self.assertEqual(
            server_override.caption_input.translator._client._base_url,
            "http://127.0.0.1:29999",
        )

    def test_missing_key_or_ledger_fails_open_keeping_source_captions(self):
        server_no_key = self._boot({
            "REALMINUTE_CAPTION_TRANSLATE_PROVIDER": "deepl",
            "REALMINUTE_CAPTION_TRANSLATE_LEDGER": str(self.translate_ledger),
        })
        self.assertIsNotNone(server_no_key.caption_input)
        self.assertIsNone(server_no_key.caption_input.translator)
        self.assertEqual(server_no_key._caption_translate_error, "caption-translate-missing-key")

        missing_ledger = Path(self.tmp.name) / "absent-translate.json"
        server_no_ledger = self._boot({
            "REALMINUTE_CAPTION_TRANSLATE_PROVIDER": "deepl",
            "DEEPL_API_KEY": "synthetic-dev-key:fx",
            "REALMINUTE_CAPTION_TRANSLATE_LEDGER": str(missing_ledger),
        })
        self.assertIsNotNone(server_no_ledger.caption_input)
        self.assertIsNone(server_no_ledger.caption_input.translator)
        self.assertEqual(server_no_ledger._caption_translate_error, "caption-translate-budget-error")
        self.assertFalse(missing_ledger.exists())

    def test_unknown_provider_fails_open(self):
        server = self._boot({
            "REALMINUTE_CAPTION_TRANSLATE_PROVIDER": "other-v9",
            "DEEPL_API_KEY": "synthetic-dev-key:fx",
            "REALMINUTE_CAPTION_TRANSLATE_LEDGER": str(self.translate_ledger),
        })
        self.assertIsNotNone(server.caption_input)
        self.assertIsNone(server.caption_input.translator)
        self.assertEqual(server._caption_translate_error, "caption-translate-unknown-provider")

    def test_gemini_provider_wires_default_and_custom_model_keeping_deepl_option(self):
        server = self._boot({
            "REALMINUTE_CAPTION_TRANSLATE_PROVIDER": "gemini",
            "GEMINI_API_KEY": "synthetic-gemini-key",
            "REALMINUTE_CAPTION_TRANSLATE_LEDGER": str(self.translate_ledger),
        })
        self.assertIsNone(server._caption_translate_error)
        client = server.caption_input.translator._client
        self.assertIsInstance(client, GeminiTextClient)
        self.assertEqual(client._model, DEFAULT_GEMINI_TRANSLATE_MODEL)
        self.assertEqual(client._base_url, DEFAULT_GEMINI_BASE_URL)
        self.assertNotIn("synthetic-gemini-key", repr(client))

        server_custom = self._boot({
            "REALMINUTE_CAPTION_TRANSLATE_PROVIDER": "gemini",
            "GOOGLE_API_KEY": "synthetic-google-fallback",
            "REALMINUTE_CAPTION_TRANSLATE_MODEL": "gemini-3.1-flash-lite",
            "REALMINUTE_CAPTION_TRANSLATE_BASE_URL": "http://127.0.0.1:29998/",
            "REALMINUTE_CAPTION_TRANSLATE_LEDGER": str(self.translate_ledger),
        })
        custom_client = server_custom.caption_input.translator._client
        self.assertIsInstance(custom_client, GeminiTextClient)
        self.assertEqual(custom_client._model, "gemini-3.1-flash-lite")
        self.assertEqual(custom_client._base_url, "http://127.0.0.1:29998")

        server_deepl = self._boot({
            "REALMINUTE_CAPTION_TRANSLATE_PROVIDER": "deepl",
            "DEEPL_API_KEY": "synthetic-dev-key:fx",
            "REALMINUTE_CAPTION_TRANSLATE_LEDGER": str(self.translate_ledger),
        })
        self.assertIsInstance(server_deepl.caption_input.translator._client, DeepLTextClient)

    def test_gemini_missing_key_fails_open(self):
        server = self._boot({
            "REALMINUTE_CAPTION_TRANSLATE_PROVIDER": "gemini",
            "REALMINUTE_CAPTION_TRANSLATE_LEDGER": str(self.translate_ledger),
        })
        self.assertIsNotNone(server.caption_input)
        self.assertIsNone(server.caption_input.translator)
        self.assertEqual(server._caption_translate_error, "caption-translate-missing-key")


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self, n: int = -1) -> bytes:
        return self._body[:n] if n >= 0 else self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class GeminiTextClientTest(unittest.TestCase):
    def test_translate_sends_header_key_and_parses_candidate_text(self):
        seen: dict = {}

        def fake_opener(request, timeout=None):
            seen["url"] = request.full_url
            seen["key"] = request.get_header("X-goog-api-key")
            seen["payload"] = json.loads(request.data.decode("utf-8"))
            seen["timeout"] = timeout
            reply = {"candidates": [{"content": {"parts": [{"text": "  Budget rises 15%.  "}]}, "finishReason": "STOP"}]}
            return _FakeHTTPResponse(json.dumps(reply).encode("utf-8"))

        client = GeminiTextClient(
            "synthetic-gemini-key",
            model="gemini-3.5-flash-lite",
            base_url="https://example.invalid",
            opener=fake_opener,
        )
        res = client.translate("예산이 15% 오릅니다.", "en", timeout=1.2)
        self.assertEqual(res.text, "Budget rises 15%.")
        self.assertEqual(res.billed_chars, len("예산이 15% 오릅니다."))
        self.assertEqual(
            seen["url"],
            "https://example.invalid/v1beta/models/gemini-3.5-flash-lite:generateContent",
        )
        self.assertEqual(seen["key"], "synthetic-gemini-key")
        self.assertNotIn("synthetic-gemini-key", seen["url"])
        self.assertEqual(seen["payload"]["contents"][0]["parts"][0]["text"], "예산이 15% 오릅니다.")

    def test_translate_maps_auth_rate_limit_and_invalid_responses(self):
        def err_opener(code: int):
            def _open(request, timeout=None):
                raise urllib.error.HTTPError(request.full_url, code, "err", {}, io.BytesIO(b"{}"))
            return _open

        auth_client = GeminiTextClient("k", opener=err_opener(403))
        with self.assertRaises(TranslationPermanentError) as auth_ctx:
            auth_client.translate("안녕", "en")
        self.assertEqual(auth_ctx.exception.reason, "auth-failed")

        rate_client = GeminiTextClient("k", opener=err_opener(429))
        with self.assertRaises(TranslationTransientError) as rate_ctx:
            rate_client.translate("안녕", "en")
        self.assertEqual(rate_ctx.exception.reason, "rate-limited")

        empty_client = GeminiTextClient(
            "k",
            opener=lambda req, timeout=None: _FakeHTTPResponse(b'{"candidates": []}'),
        )
        with self.assertRaises(TranslationPermanentError) as empty_ctx:
            empty_client.translate("안녕", "en")
        self.assertEqual(empty_ctx.exception.reason, "invalid-response")

    def test_reply_that_did_not_stop_fails_without_retry_or_halting(self):
        for reason in ("MAX_TOKENS", "SAFETY", None):
            with self.subTest(reason=reason):
                reply = {"candidates": [{"content": {"parts": [{"text": "half a sen"}]}, "finishReason": reason}]}
                client = GeminiTextClient(
                    "k", opener=lambda req, timeout=None: _FakeHTTPResponse(json.dumps(reply).encode("utf-8")))
                with self.assertRaises(TranslationTransientError) as ctx:
                    client.translate("안녕", "en")
                self.assertFalse(ctx.exception.retryable)


if __name__ == "__main__":
    unittest.main()
