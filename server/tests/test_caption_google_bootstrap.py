from __future__ import annotations

import importlib.util
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from realminute.caption_budget import initialize_ledger
from realminute.recording import RecordingServer

OWNER = "owner@example.com"


def sdk_present() -> bool:
    try:
        return importlib.util.find_spec("google.cloud.speech_v1") is not None
    except Exception:
        return False


def close_server(server) -> None:
    try:
        server.shutdown()
    except Exception:
        pass
    try:
        server.server_close()
    except Exception:
        pass


class DisabledBootstrapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.servers: list = []

    def tearDown(self):
        for server in self.servers:
            close_server(server)
        self.tmp.cleanup()

    def test_default_boot_creates_no_caption_backend(self):
        env = {"REALMINUTE_CAPTION_PROVIDER": "",
               "REALMINUTE_CAPTION_LEDGER": str(Path(self.tmp.name) / "trial.json"),
               "REALMINUTE_CAPTION_ATTEMPT_SECONDS": "60"}
        before = set(threading.enumerate())
        with mock.patch.dict(os.environ, env, clear=True):
            server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
        self.servers.append(server)
        self.assertIsNone(server.caption_input)
        self.assertIsNone(server._caption_error)
        extra = set(threading.enumerate()) - before
        self.assertEqual([t for t in extra if t.name.startswith("caption")], [])
        session = server.session_manager.create_session(title="Synthetic caption", owner=OWNER)
        self.assertEqual(session.owner, OWNER)

    def test_unknown_provider_disables_with_fixed_code(self):
        env = {"REALMINUTE_CAPTION_PROVIDER": "other-v9",
               "REALMINUTE_CAPTION_LEDGER": str(Path(self.tmp.name) / "trial.json")}
        with mock.patch.dict(os.environ, env, clear=True):
            server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
        self.servers.append(server)
        self.assertIsNone(server.caption_input)
        self.assertEqual(server._caption_error, "caption-unknown-provider")
        session = server.session_manager.create_session(title="Synthetic caption", owner=OWNER)
        self.assertEqual(session.owner, OWNER)


class EnabledBootstrapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.servers: list = []
        self.ledger = Path(self.tmp.name) / "trial.json"
        initialize_ledger(self.ledger)

    def tearDown(self):
        for server in self.servers:
            close_server(server)
        self.tmp.cleanup()

    def test_google_value_connects_owned_receiver(self):
        sdk = sdk_present()
        env = {"REALMINUTE_CAPTION_PROVIDER": "google-v1",
               "REALMINUTE_CAPTION_QUOTA_PROJECT": "example-caption-project",
               "REALMINUTE_CAPTION_LEDGER": str(self.ledger),
               "REALMINUTE_CAPTION_ATTEMPT_SECONDS": "30"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("realminute.caption_google.GoogleCaptionProvider.warm", autospec=True) as warm:
                server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
        self.servers.append(server)
        if not sdk:
            self.assertIsNone(server.caption_input)
            self.assertEqual(server._caption_error, "caption-sdk-missing")
            return
        self.assertEqual(warm.call_count, 1)
        self.assertIsNotNone(server.caption_input)
        self.assertIsNone(server._caption_error)
        provider = server._owned_caption_provider
        self.assertIsNotNone(provider)
        self.assertEqual(provider._config.quota_project, "example-caption-project")
        self.assertEqual(provider._config.attempt_audio_seconds, 30)
        self.assertIs(server.caption_input.provider, provider)
        session = server.session_manager.create_session(title="Synthetic caption", owner=OWNER)
        ok, opened = server.caption_input.open(session, OWNER, 16000)
        self.assertTrue(ok, opened)

    @unittest.skipUnless(sdk_present(), "Google Speech SDK unavailable")
    def test_google_stream_uses_four_minutes_by_default(self):
        env = {"REALMINUTE_CAPTION_PROVIDER": "google-v1",
               "REALMINUTE_CAPTION_QUOTA_PROJECT": "example-caption-project",
               "REALMINUTE_CAPTION_LEDGER": str(self.ledger)}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("realminute.caption_google.GoogleCaptionProvider.warm", autospec=True):
                server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
        self.servers.append(server)
        self.assertIsNotNone(server.caption_input)
        self.assertEqual(server._owned_caption_provider._config.attempt_audio_seconds, 240)

    def test_warm_failure_disables_caption_only_and_preserves_recording(self):
        env = {"REALMINUTE_CAPTION_PROVIDER": "google-v1",
               "REALMINUTE_CAPTION_QUOTA_PROJECT": "example-caption-project",
               "REALMINUTE_CAPTION_LEDGER": str(self.ledger),
               "REALMINUTE_CAPTION_ATTEMPT_SECONDS": "30"}
        before = set(threading.enumerate())
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("importlib.util.find_spec", return_value=object()):
                with mock.patch(
                    "realminute.caption_google.GoogleCaptionProvider.warm",
                    side_effect=TimeoutError("warm deadline"),
                ):
                    server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
        self.servers.append(server)
        self.assertIsNone(server.caption_input)
        self.assertEqual(server._caption_error, "caption-warm-failed")
        extra = set(threading.enumerate()) - before
        self.assertEqual([t for t in extra if t.name.startswith("caption")], [])
        session = server.session_manager.create_session(title="Synthetic caption", owner=OWNER)
        self.assertEqual(session.owner, OWNER)

    def test_missing_ledger_disables_without_create(self):
        missing = Path(self.tmp.name) / "absent.json"
        env = {"REALMINUTE_CAPTION_PROVIDER": "google-v1",
               "REALMINUTE_CAPTION_QUOTA_PROJECT": "example-caption-project",
               "REALMINUTE_CAPTION_LEDGER": str(missing),
               "REALMINUTE_CAPTION_ATTEMPT_SECONDS": "30"}
        with mock.patch.dict(os.environ, env, clear=True):
            server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
        self.servers.append(server)
        if not sdk_present():
            self.assertEqual(server._caption_error, "caption-sdk-missing")
            return
        self.assertIsNone(server.caption_input)
        self.assertEqual(server._caption_error, "caption-budget-error")
        self.assertFalse(missing.exists())

    def test_missing_quota_project_disables_caption_only(self):
        for value in (None, "", "   "):
            env = {"REALMINUTE_CAPTION_PROVIDER": "google-v1",
                   "REALMINUTE_CAPTION_LEDGER": str(self.ledger)}
            if value is not None:
                env["REALMINUTE_CAPTION_QUOTA_PROJECT"] = value
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertLogs("realminute.recording", level="WARNING") as logs:
                        server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
                self.servers.append(server)
                self.assertIsNone(server.caption_input)
                self.assertEqual(server._caption_error, "caption-project-missing")
                self.assertIn("REALMINUTE_CAPTION_QUOTA_PROJECT", "\n".join(logs.output))
                session = server.session_manager.create_session(title="Synthetic caption", owner=OWNER)
                self.assertEqual(session.owner, OWNER)

    def test_shutdown_and_close_are_idempotent(self):
        env = {"REALMINUTE_CAPTION_PROVIDER": "",
               "REALMINUTE_CAPTION_LEDGER": str(self.ledger)}
        with mock.patch.dict(os.environ, env, clear=True):
            server = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "rec", bind=False)
        self.servers.append(server)
        provider = server._owned_caption_provider
        server.shutdown()
        server.shutdown()
        server.server_close()
        server.server_close()
        self.assertIs(server._owned_caption_provider, provider)


if __name__ == "__main__":
    unittest.main()
