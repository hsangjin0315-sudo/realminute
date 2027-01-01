from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

import realminute.job as mmj


class StubClient:
    def __init__(self) -> None:
        self.rejects: list[str] = []
        self.aborts: list[str] = []
        self.questions = [
            {"id": "frm_a", "sessionID": "ses_a"},
            {"id": "frm_b", "sessionID": "ses_b"},
        ]

    def list_questions(self, session_id: str):
        return [question for question in self.questions if question["sessionID"] == session_id]

    def question_reject(self, session_id: str, request_id: str):
        self.rejects.append(request_id)
        return (204, None)

    def abort(self, session_id: str):
        self.aborts.append(session_id)
        return (200, True)

    def is_running(self, session_id: str):
        return False


def make_runner(client: StubClient) -> mmj.OpencodeServerRunner:
    runner = mmj.OpencodeServerRunner.__new__(mmj.OpencodeServerRunner)
    runner._cancel_flags = {}
    runner._cancel_lock = threading.Lock()
    runner._streams = {}
    runner._stream_lock = threading.RLock()
    runner.ensure_server = lambda: client  # type: ignore[assignment]
    runner._release_stream = lambda directory: None  # type: ignore[assignment]
    return runner


class CancelWithoutSessionTest(unittest.TestCase):
    def test_reject_with_session_rejects_only_matching(self) -> None:
        client = StubClient()
        runner = make_runner(client)
        runner._reject_pending_questions(client, "ses_b")
        self.assertEqual(client.rejects, ["frm_b"])

    def test_abort_without_session_rejects_nothing(self) -> None:
        client = StubClient()
        runner = make_runner(client)
        info = runner._abort_for_cancel(client, None)
        self.assertEqual(info["aborts"], 0)
        self.assertEqual(client.rejects, [])
        self.assertEqual(client.aborts, [])

    def test_cancel_without_session_sets_flag_and_rejects_nothing(self) -> None:
        client = StubClient()
        runner = make_runner(client)
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "meeting"
            session_dir.mkdir()
            res = runner.cancel(session_dir, None)
        self.assertTrue(res["ok"])
        self.assertFalse(res["aborted"])
        self.assertEqual(res["rejected_questions"], [])
        self.assertEqual(client.rejects, [])
        self.assertEqual(client.aborts, [])
        self.assertTrue(runner.cancel_requested(session_dir))

    def test_cancel_with_session_rejects_only_matching(self) -> None:
        client = StubClient()
        runner = make_runner(client)
        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / "meeting"
            session_dir.mkdir()
            res = runner.cancel(session_dir, "ses_a")
        self.assertTrue(res["ok"])
        self.assertEqual(res["rejected_questions"], ["frm_a"])
        self.assertEqual(client.rejects, ["frm_a"])


if __name__ == "__main__":
    unittest.main()
