#!/usr/bin/env python3
from __future__ import annotations

import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("MINUTES_PRETRANSCRIBE", "0")

from realminute import job as job_module
from realminute.recording import server as server_module


class _OwnedRunner:
    def __init__(self) -> None:
        self.child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
        self.closed = False

    def close(self) -> None:
        self.closed = True
        if self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait(timeout=5)


class _OrderOwnedRunner(_OwnedRunner):
    def __init__(self, order: list) -> None:
        self.order = order
        super().__init__()

    def close(self) -> None:
        self.order.append("authoring")
        super().close()


class _InjectedRunner:
    def __init__(self) -> None:
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


class _FalseyRunner:
    def __init__(self) -> None:
        self.close_calls = 0

    def __bool__(self) -> bool:
        return False

    def close(self) -> None:
        self.close_calls += 1


def _port_open(port: int) -> bool:
    s = socket.socket()
    s.settimeout(1.0)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _free_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _make_server(tmp: str, *, bind: bool, runner=None):
    kwargs = {"bind": bind}
    if runner is not None:
        kwargs["authoring_runner"] = runner
    with patch.object(server_module.RecordingServer, "_sweep_loop", lambda self: None):
        return server_module.RecordingServer("127.0.0.1", 0, pathlib.Path(tmp), **kwargs)


class TestOwnedAuthoringRunnerTeardown(unittest.TestCase):
    def test_shutdown_closes_owned_child(self):
        owned = _OwnedRunner()
        tmp = tempfile.TemporaryDirectory(prefix="shutdown-owned-")
        try:
            with patch.object(server_module, "build_authoring_runner", return_value=owned):
                server = _make_server(tmp.name, bind=False)
            self.assertTrue(owned.child.poll() is None)
            server.shutdown()
            server.server_close()
            time.sleep(0.2)
            self.assertTrue(owned.closed)
            self.assertIsNotNone(owned.child.poll())
            server.shutdown()
            server.server_close()
            self.assertIsNotNone(owned.child.poll())
        finally:
            owned.close()
            tmp.cleanup()

    def test_server_close_only_closes_owned_child(self):
        owned = _OwnedRunner()
        tmp = tempfile.TemporaryDirectory(prefix="shutdown-cli-")
        try:
            with patch.object(server_module, "build_authoring_runner", return_value=owned):
                server = _make_server(tmp.name, bind=False)
            server.server_close()
            time.sleep(0.2)
            self.assertTrue(owned.closed)
            self.assertIsNotNone(owned.child.poll())
            server.shutdown()
            self.assertIsNotNone(owned.child.poll())
        finally:
            owned.close()
            tmp.cleanup()

    def test_embedded_shutdown_closes_owned_without_socket(self):
        owned = _OwnedRunner()
        tmp = tempfile.TemporaryDirectory(prefix="shutdown-embedded-")
        try:
            with patch.object(server_module, "build_authoring_runner", return_value=owned):
                server = _make_server(tmp.name, bind=False)
            server.shutdown()
            server.server_close()
            self.assertTrue(owned.closed)
            self.assertIsNotNone(owned.child.poll())
            server.shutdown()
            server.server_close()
            self.assertIsNotNone(owned.child.poll())
        finally:
            owned.close()
            tmp.cleanup()

    def test_injected_runner_is_left_alone(self):
        injected = _InjectedRunner()
        tmp = tempfile.TemporaryDirectory(prefix="shutdown-injected-")
        try:
            server = _make_server(tmp.name, bind=False, runner=injected)
            self.assertIsNone(getattr(server, "_owned_authoring_runner", None))
            server.shutdown()
            server.server_close()
            self.assertEqual(injected.close_calls, 0)
        finally:
            tmp.cleanup()

    def test_falsey_injected_runner_is_retained_and_left_alone(self):
        injected = _FalseyRunner()
        tmp = tempfile.TemporaryDirectory(prefix="shutdown-falsey-")
        try:
            with patch.object(server_module, "build_authoring_runner") as factory:
                server = _make_server(tmp.name, bind=False, runner=injected)
                factory.assert_not_called()
            self.assertIs(server.authoring_runner, injected)
            self.assertIsNone(getattr(server, "_owned_authoring_runner", None))
            server.shutdown()
            server.server_close()
            self.assertEqual(injected.close_calls, 0)
        finally:
            tmp.cleanup()

    def test_job_runner_closes_before_owned_authoring_runner(self):
        order: list[str] = []
        owned = _OrderOwnedRunner(order)
        tmp = tempfile.TemporaryDirectory(prefix="shutdown-order-")
        try:
            with patch.object(server_module, "build_authoring_runner", return_value=owned):
                server = _make_server(tmp.name, bind=False)
            orig_job_close = server.job_runner.close

            def _record_job_close(timeout=None):
                order.append("job")
                return orig_job_close(timeout=timeout)

            with patch.object(server.job_runner, "close", _record_job_close):
                server.shutdown()
            server.server_close()
            self.assertEqual(order[:2], ["job", "authoring"])
        finally:
            owned.close()
            tmp.cleanup()


    def test_owned_runner_cannot_restart_after_teardown(self):
        spawns = []
        process = job_module.OpencodeServerProcess(
            opencode_bin="/nonexistent-opencode", host="127.0.0.1", port=_free_port())
        owned = job_module.OpencodeServerRunner(server=process)
        tmp = tempfile.TemporaryDirectory(prefix="shutdown-restart-")
        try:
            with patch.object(server_module, "build_authoring_runner", return_value=owned):
                server = _make_server(tmp.name, bind=False)
            server.shutdown()
            server.server_close()
            with patch.object(process, "_spawn", side_effect=lambda: spawns.append(1)):
                with self.assertRaises(job_module.OpencodeServerUnavailable):
                    owned.ensure_server()
            self.assertEqual(spawns, [])
        finally:
            tmp.cleanup()

if __name__ == "__main__":
    unittest.main()
