from __future__ import annotations

import unittest

from realminute.caption_translate import DEFAULT_GEMINI_BASE_URL
from realminute.caption_translate import DEFAULT_GEMINI_TRANSLATE_MODEL
from realminute.caption_translate import DeepLTextClient
from realminute.caption_translate import GeminiTextClient
from realminute.caption_translate import create_translation_provider
from realminute.caption_translate import translation_provider_names


class TranslationProviderRegistryTest(unittest.TestCase):
    def test_registry_lists_builtin_providers(self):
        self.assertEqual(translation_provider_names(), ("deepl", "gemini"))

    def test_deepl_factory_picks_endpoint_from_key_suffix(self):
        free = create_translation_provider("deepl", "synthetic-key:fx")
        self.assertIsInstance(free, DeepLTextClient)
        self.assertEqual(free.name, "deepl")
        self.assertEqual(free._base_url, "https://api-free.deepl.com")

        pro = create_translation_provider("deepl", "synthetic-key")
        self.assertEqual(pro._base_url, "https://api.deepl.com")

        override = create_translation_provider(
            "deepl", "synthetic-key:fx", base_url="http://127.0.0.1:29999/"
        )
        self.assertEqual(override._base_url, "http://127.0.0.1:29999")

    def test_gemini_factory_applies_defaults_and_overrides(self):
        default = create_translation_provider("gemini", "synthetic-key")
        self.assertIsInstance(default, GeminiTextClient)
        self.assertEqual(default.name, "gemini")
        self.assertEqual(default._model, DEFAULT_GEMINI_TRANSLATE_MODEL)
        self.assertEqual(default._base_url, DEFAULT_GEMINI_BASE_URL)

        custom = create_translation_provider(
            "gemini",
            "synthetic-key",
            base_url="http://127.0.0.1:29998",
            model="gemini-synthetic",
        )
        self.assertEqual(custom._model, "gemini-synthetic")
        self.assertEqual(custom._base_url, "http://127.0.0.1:29998")

    def test_unknown_provider_or_empty_key_is_rejected(self):
        with self.assertRaises(ValueError):
            create_translation_provider("other-v9", "synthetic-key")
        with self.assertRaises(ValueError):
            create_translation_provider("deepl", "")

    def test_builtin_clients_expose_the_provider_interface(self):
        clients = (
            create_translation_provider("deepl", "synthetic-key"),
            create_translation_provider("gemini", "synthetic-key"),
        )
        for client in clients:
            self.assertIsInstance(client.name, str)
            self.assertTrue(callable(client.translate))


if __name__ == "__main__":
    unittest.main()
