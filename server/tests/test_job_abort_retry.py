#!/usr/bin/env python3
"""중단 재시도 검증."""
from __future__ import annotations

import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


import realminute.job as mmj  # noqa: E402
import test_job_server_runner as helper  # noqa: E402


class AbortRetryState(helper.FakeOpencodeState):
    def __init__(self) -> None:
        super().__init__()
        self.status_queue: list[str] = ["idle"]
        self.status_calls: list[str] = []

    def next_status(self) -> str:
        with self.lock:
            self.status_calls.append("status")
            if len(self.status_queue) > 1:
                return self.status_queue.pop(0)
            return self.status_queue[0] if self.status_queue else "idle"


class AbortRetryHandler(helper.FakeOpencodeHandler):
    state: AbortRetryState = None  # type: ignore[assignment]

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/session/active":
            busy = self.state.next_status() == "busy"
            self._json(200, {"data": {helper.SESSION_ID: {"type": "running"}} if busy else {}})
            return
        super().do_GET()


class AbortRetryTestBase(helper.ServerRunnerTestBase):
    """상태 조회 핸들러를 쓰는 바탕 (버전 구성은 기존 바탕과 동일)."""

    def setUp(self) -> None:
        self.state = AbortRetryState()
        handler = type("BoundStatusHandler", (AbortRetryHandler,), {"state": self.state})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.session_dir = Path(self.tmp.name) / "20260915_120000_회의"
        self.session_dir.mkdir(parents=True)
        self.bundle_path = self.session_dir / "meeting_input_bundle.md"
        self.bundle_path.write_text("# 입력 번들\n- 전사\n", encoding="utf-8")
        self.state.session_dir = self.session_dir
        self.runner = mmj.OpencodeServerRunner(
            server=mmj.OpencodeServerProcess(
                opencode_bin="/nonexistent-opencode", host="127.0.0.1", port=self.port
            ),
            job_timeout=20,
        )

    def abort_info(self) -> dict:
        client = self.runner.ensure_server()
        return self.runner._abort_for_cancel(
            client, helper.SESSION_ID)


class TestAbortRetry(AbortRetryTestBase):
    def test_busy_then_idle_aborts_twice_and_stops(self):
        """① abort 직후 busy → 두 번째 abort 뒤 idle: aborts==2, stopped==True."""
        self.state.status_queue = ["busy", "idle"]
        info = self.abort_info()
        self.assertEqual(set(info.keys()), {"aborts", "stopped"})
        self.assertEqual(info["aborts"], 2)
        self.assertTrue(info["stopped"])
        self.assertEqual(len(self.state.aborts), 2)

    def test_idle_from_start_aborts_once(self):
        """② 처음부터 idle: aborts==1 (즉시 멈춤 확인, 추가 abort 없음)."""
        self.state.status_queue = ["idle"]
        info = self.abort_info()
        self.assertEqual(info["aborts"], 1)
        self.assertTrue(info["stopped"])
        self.assertEqual(len(self.state.aborts), 1)

    def test_always_busy_gives_up_after_four_aborts(self):
        """③ 6초 내내 busy: aborts==4, stopped==False (예외 없이 반환)."""
        self.state.status_queue = ["busy"] * 100
        info = self.abort_info()
        self.assertEqual(info["aborts"], 4)
        self.assertFalse(info["stopped"])
        self.assertEqual(len(self.state.aborts), 4)


if __name__ == "__main__":
    unittest.main()
