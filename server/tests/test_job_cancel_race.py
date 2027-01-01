#!/usr/bin/env python3
"""취소 경합: revise 직후 cancel이 세션 생성 전에 도착해도 실행이 멈춘다.

유료 호출을 하지 않는다: 기존 가짜 HTTP·SSE 서버 헬퍼
(`test_job_server_runner`)를 import해 재사용한다.
"""
from __future__ import annotations

import threading
from unittest import mock


import test_job_server_runner as helper  # noqa: E402


class TestPreSessionCancel(helper.ServerRunnerTestBase):
    def test_request_cancel_before_run_sends_nothing(self):
        self.runner.request_cancel(self.session_dir)
        res = self.runner.run(
            self.argv(), self.bundle_path, {"usage": "기록형"},
        )
        self.assertFalse(res.get("ok"))
        self.assertTrue(res.get("aborted"), res)
        self.assertEqual(res.get("error"), "사용자 취소")
        self.assertEqual(self.state.sessions, [])
        self.assertEqual(self.state.prompts, [])


class TestMidTurnCancel(helper.ServerRunnerTestBase):
    def test_cancel_during_turn_aborts_and_rejects(self):
        self.state.script = [[]]
        self.state.pending_questions = [
            {"id": helper.QUESTION_ID, "sessionID": helper.SESSION_ID,
             "questions": []},
        ]
        holder: dict = {}
        entered = threading.Event()
        release = threading.Event()
        wait_turn = self.runner._wait_turn

        def _wait_turn(client, stream, events, *args, **kwargs):
            get = events.get

            def _get(*get_args, **get_kwargs):
                entered.set()
                self.assertTrue(release.wait(timeout=10.0), "큐 대기 해제 실패")
                return get(*get_args, **get_kwargs)

            with mock.patch.object(events, "get", side_effect=_get):
                return wait_turn(client, stream, events, *args, **kwargs)

        def _run():
            holder["res"] = self.runner.run(
                self.argv(), self.bundle_path, {"usage": "기록형"},
            )

        thread = threading.Thread(target=_run, daemon=True)
        with mock.patch.object(self.runner, "_wait_turn", side_effect=_wait_turn):
            thread.start()
            try:
                self.assertTrue(entered.wait(timeout=10.0), "큐 대기에 진입하지 않음")
                self.assertTrue(self.state.prompts, "프롬프트가 전송되지 않음")
                self.runner.request_cancel(self.session_dir)
                self.state.broadcast(helper.question_asked(2))
            finally:
                release.set()
                self.runner.request_cancel(self.session_dir)
                thread.join(timeout=15.0)
                self.assertFalse(thread.is_alive(), "실행 스레드가 끝나지 않음")
                self.runner.clear_cancel(self.session_dir)
        res = holder.get("res", {})
        self.assertFalse(res.get("ok"))
        self.assertTrue(res.get("aborted"), res)
        self.assertEqual(res.get("error"), "사용자 취소")
        self.assertEqual(self.state.aborts, [helper.SESSION_ID])
        self.assertEqual(
            set(self.state.rejects), {f"/api/session/{helper.SESSION_ID}/form/{helper.QUESTION_ID}"})


class TestCancelFlagCleared(helper.ServerRunnerTestBase):
    def test_flag_does_not_leak_into_next_run(self):
        self.runner.request_cancel(self.session_dir)
        first = self.runner.run(self.argv(), self.bundle_path, {})
        self.assertTrue(first.get("aborted"))
        # 플래그는 턴 종료 시 지워지므로 다음 실행은 정상 진행한다.
        self.state.script = [[helper.busy(), {"__write_minutes__": True},
                              helper.text_part("다음 턴 정상 완료"),
                              helper.idle()]]
        second = self.runner.run(self.argv(), self.bundle_path, {})
        self.assertTrue(second.get("ok"), second)
        self.assertEqual(len(self.state.sessions), 1)


if __name__ == "__main__":
    import unittest
    unittest.main()
