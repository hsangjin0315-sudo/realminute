#!/usr/bin/env python3
"""상주형 opencode 서버 실행 경로(`OpencodeServerRunner`) 계약 검증.

유료 호출을 하지 않는다: 가짜 HTTP·SSE 서버를 쓴다. 실제 opencode로 하는 확인은
`test_opencode_boundary.py`에 있다.
"""
from __future__ import annotations

import json
import queue
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


import realminute.job as mmj  # noqa: E402

FAKE_MINUTES = (
    "# 상주형 시험 회의\n- 시험\n\n"
    "## 회의 개요\n- 목적: 상주형 실행 경로 검증\n- 일시: 미확인\n- 장소: 미확인\n"
    "- 참석자:\n  - 시험 기관: 홍길동\n\n"
    "## 주요 결정사항 및 합의사항\n- 상주형 경로로 진행하기로 합의함\n"
)

SESSION_ID = "ses_faketest0001"
QUESTION_ID = "frm_faketest0001"


class FakeOpencodeState:
    """가짜 서버의 대본과 관측 기록."""

    def __init__(self) -> None:
        self.prompts: list[dict] = []
        self.sessions: list[dict] = []
        self.replies: list[dict] = []
        self.rejects: list[str] = []
        self.aborts: list[str] = []
        self.permission_replies: list[dict] = []
        self.pending_questions: list[dict] = []
        self.subscribers: list["queue.Queue[dict]"] = []
        self.lock = threading.Lock()
        # 프롬프트를 받을 때마다 꺼내 쓰는 대본 (없으면 busy→idle)
        self.script: list[list[dict]] = []
        self.prompt_statuses: list[int] = []
        self.reply_status = 204
        self.session_dir: Path | None = None

    def broadcast(self, event: dict) -> None:
        with self.lock:
            subs = list(self.subscribers)
        for sub in subs:
            sub.put(event)

    def emit_script(self) -> None:
        events = self.script.pop(0) if self.script else [
            busy(), idle(),
        ]
        for event in events:
            if event.get("__write_minutes__"):
                self._write_minutes()
                continue
            if "__link__" in event:
                event["__link__"].symlink_to(event["to"])
                continue
            self.broadcast(event)
            time.sleep(0.02)

    def _write_minutes(self) -> None:
        if self.session_dir is None:
            return
        version_dir = self.session_dir / "minutes" / "v1"
        version_dir.mkdir(parents=True, exist_ok=True)
        (version_dir / "minutes.md").write_text(FAKE_MINUTES, encoding="utf-8")


class FakeOpencodeHandler(BaseHTTPRequestHandler):
    state: FakeOpencodeState = None  # type: ignore[assignment]

    def log_message(self, *args) -> None:  # 조용히
        return

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        session = f"/api/session/{SESSION_ID}"
        if parsed.path == "/api/info":
            self._json(200, {})
        elif parsed.path == "/api/agent":
            self._json(200, {"data": agents_of_a_started_server()})
        elif parsed.path == "/api/session/active":
            self._json(200, {"data": {}})
        elif parsed.path == session:
            self._json(200, {"data": {"location": {"directory": str(mmj.agent_copy(self.state.session_dir))}}})
        elif parsed.path == f"{session}/message":
            self._json(200, {"data": [{"type": "user", "text": mmj.layout_note(self.state.session_dir)}]})
        elif parsed.path == f"{session}/form":
            self._json(200, {"data": list(self.state.pending_questions)})
        elif parsed.path == f"{session}/form/{QUESTION_ID}" and self.state.reply_status != 404:
            self._json(200, {"data": question_asked(2)["data"]["form"]})
        elif parsed.path == "/api/event":
            self._stream_events()
        else:
            self._json(404, {"error": "not found"})

    def _stream_events(self) -> None:
        sub: "queue.Queue[dict]" = queue.Queue()
        with self.state.lock:
            self.state.subscribers.append(sub)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            while True:
                try:
                    event = sub.get(timeout=0.5)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                payload = json.dumps(event, ensure_ascii=False)
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
        except Exception:
            return
        finally:
            with self.state.lock:
                if sub in self.state.subscribers:
                    self.state.subscribers.remove(sub)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        body = self._read_json()
        if path == "/api/session":
            self.state.sessions.append(body)
            self._json(200, {"data": {"id": SESSION_ID}})
        elif path.endswith("/prompt"):
            self.state.prompts.append({"body": body, "path": path})
            status = self.state.prompt_statuses.pop(0) if self.state.prompt_statuses else 200
            self._json(status, {"data": {}} if status == 200 else {"message": "Unable to read attachment"})
            if status == 200:
                threading.Thread(target=self.state.emit_script, daemon=True).start()
        elif path.endswith("/interrupt"):
            self.state.aborts.append(path.split("/")[3])
            self._json(200, {"interrupted": True})
        elif "/form/" in path and path.endswith("/reply"):
            self.state.replies.append({"id": path.split("/")[5], "body": body})
            self._empty(self.state.reply_status)
            if self.state.reply_status == 204:
                threading.Thread(target=self.state.emit_script, daemon=True).start()
        elif "/permission/" in path and path.endswith("/reply"):
            self.state.permission_replies.append({"id": path.split("/")[5], **body})
            self._empty(204)
        else:
            self._json(404, {"error": "not found"})

    def do_DELETE(self) -> None:  # noqa: N802
        self.state.rejects.append(urlparse(self.path).path)
        self._empty(204)

    def _empty(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()


def agents_of_a_started_server() -> list:
    agents = json.loads(mmj._server_authoring_env()["OPENCODE_CONFIG_CONTENT"])["agents"]
    return [{"id": name, **role} for name, role in agents.items()]


def event(kind: str, **data) -> dict:
    return {"type": kind, "data": {"sessionID": SESSION_ID, **data}}


def busy() -> dict:
    return event("session.execution.started")


def idle() -> dict:
    return event("session.execution.succeeded")


def failed(kind: str, message: str) -> dict:
    return event("session.execution.failed", error={"type": kind, "message": message})


def text_part(text: str) -> dict:
    return event("session.text.ended", text=text)


def permission(request_id: str, action: str, *resources) -> dict:
    return event("permission.asked", id=request_id, action=action, resources=list(resources))


def question_asked(count: int = 2) -> dict:
    return {"type": "form.created", "data": {"form": {
        "id": QUESTION_ID,
        "sessionID": SESSION_ID,
        "fields": [
            {"key": f"q{i}", "type": "string", "title": f"머리말{i + 1}",
             "description": f"확인 질문 {i + 1}?", "options": []}
            for i in range(count)
        ],
    }}}


class ServerRunnerTestBase(unittest.TestCase):
    """가짜 opencode 서버 + 세션 디렉터리를 갖춘 공통 바탕."""

    def setUp(self) -> None:
        self.state = FakeOpencodeState()
        handler = type("BoundHandler", (FakeOpencodeHandler,), {"state": self.state})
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

    def tearDown(self) -> None:
        try:
            self.runner.close()
        except Exception:
            pass
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def argv(self, session: str | None = None) -> list:
        return mmj.build_authoring_argv(
            self.bundle_path,
            {"usage": "기록형", "style": "민간", "output": "렌더형"},
            {"title": "상주형 시험 회의", "project": "", "meeting_date": "2026-09-15"},
            self.session_dir,
            opencode_session=session,
        )


class TestServerRunnerRun(ServerRunnerTestBase):
    def test_commentary_is_not_report_text(self):
        """2026-10-13: 진행 멘트가 완료 보고로 오류 문구에 실리지 않는다."""
        commentary = text_part("주요 용어를 대조하고 있습니다.")
        commentary["data"]["native"] = {"openai": {"phase": "commentary"}}
        self.state.script = [[busy(), commentary, idle()]]
        res = self.runner.run(self.argv(), self.bundle_path, {"usage": "기록형"})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res["report_text"], "")

    def test_continue_unwritten_prompts_same_session(self):
        sent = []
        with mock.patch.object(
            self.runner, "run",
            side_effect=lambda argv, *a, **k: sent.append(argv) or {"ok": True},
        ):
            self.runner.continue_unwritten(
                self.bundle_path, {"usage": "기록형"}, {}, "ses_prev",
            )
        argv = sent[0]
        self.assertEqual(argv[argv.index("--session") + 1], "ses_prev")
        self.assertIn("회의록 파일을 쓰지 않고 작업을 끝냈다", argv[2])
        self.assertIn(f"{self.session_dir.resolve()}/minutes/v1/minutes.md", argv[2])

    def test_follow_up_passes_run_through_to_resident_server(self):
        res = self.runner.continue_unwritten(
            self.bundle_path, {"usage": "기록형"}, {}, SESSION_ID,
        )
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(len(self.state.prompts), 1)

    def test_follow_up_cancelled_before_start_sends_nothing(self):
        res = self.runner.continue_unwritten(
            self.bundle_path, {"usage": "기록형"}, {}, "ses_prev",
            should_cancel=lambda: True,
        )
        self.assertTrue(res.get("cancelled"), res)
        self.assertEqual(self.state.prompts, [])

    def test_creates_session_and_attaches_files(self):
        self.state.script = [[busy(), {"__write_minutes__": True},
                              text_part("회의록 v1을 작성했습니다."), idle()]]
        res = self.runner.run(
            self.argv(), self.bundle_path, {"usage": "기록형"},
        )
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res["opencode_session"], SESSION_ID)
        self.assertEqual(res["report_text"], "회의록 v1을 작성했습니다.")
        self.assertEqual(len(self.state.sessions), 1)
        created = self.state.sessions[0]
        self.assertEqual(created["location"], {"directory": str(mmj.agent_copy(self.session_dir))})
        self.assertEqual(created["agent"], mmj.SKILL_AGENT_NAME)
        self.assertIn("providerID", created["model"])
        files = self.state.prompts[0]["body"]["files"]
        self.assertTrue(files)
        self.assertTrue(all(item["uri"].startswith("file://") for item in files))
        self.assertIn("meeting_input_bundle.md", [item["name"] for item in files])
        # 판본 파일은 stdout이 아니라 세션 minutes/에서 회수한다
        self.assertEqual([f["rel"] for f in res["output_files"]], ["minutes/v1/minutes.md"])

    def test_same_session_sends_only_changed_inputs_and_new_session_restores_all(self):
        from unittest.mock import Mock
        client = Mock()
        client.prompt.return_value = (200, None)
        skill = self.session_dir / "SKILL.md"
        skill.write_text("skill rules", encoding="utf-8")
        files = [str(self.bundle_path), str(skill)]

        def send(sid):
            self.assertTrue(self.runner._send_prompt(
                client, sid, "회의록 작성", files)[0])
            return [item["name"] for item in client.prompt.call_args.args[2]]

        self.assertEqual(send("first"), ["meeting_input_bundle.md", "SKILL.md"])
        self.assertEqual(send("first"), [])
        self.bundle_path.write_text("changed source", encoding="utf-8")
        self.assertEqual(send("first"), ["meeting_input_bundle.md"])
        self.assertEqual(send("recovered"), ["meeting_input_bundle.md", "SKILL.md"])
        client.prompt.return_value = (500, "failed")
        self.assertFalse(self.runner._send_prompt(
            client, "rejected", "회의록 작성", files)[0])
        client.prompt.return_value = (200, None)
        self.assertEqual(send("rejected"), ["meeting_input_bundle.md", "SKILL.md"])

    def test_question_asked_maps_to_questions(self):
        self.state.script = [[busy(), question_asked(2)]]
        res = self.runner.run(self.argv(), self.bundle_path, {})
        self.assertTrue(res.get("ok"), res)
        questions = res["questions"]
        self.assertEqual(len(questions), 2)
        self.assertEqual(questions[0]["id"], f"{QUESTION_ID}#0")
        self.assertEqual(questions[0]["question"], "확인 질문 1?")
        self.assertEqual(questions[0]["header"], "머리말1")
        self.assertEqual(questions[0]["request_id"], QUESTION_ID)
        self.assertEqual(res["question_request_id"], QUESTION_ID)

    def test_session_error_is_failure(self):
        self.state.script = [[busy(), failed("provider.api", "모델 오류")]]
        res = self.runner.run(self.argv(), self.bundle_path, {})
        self.assertFalse(res.get("ok"))
        self.assertIn("provider.api", res["error"])

    def test_binary_attachment_is_not_sent_as_a_file_part(self):
        """모델이 삼킬 수 없는 .pptx는 첨부로 보내지 않고 경로만 알린다."""
        pptx = self.session_dir / "inputs" / "주간계획.pptx"
        pptx.parent.mkdir()
        # OOXML은 zip이다 — 앞머리에 PK와 널바이트가 든 실제 이진 내용을 쓴다.
        pptx.write_bytes(b"PK\x03\x04" + bytes(range(256)) * 8)
        argv = mmj.build_authoring_argv(
            self.bundle_path,
            {"usage": "기록형", "style": "민간", "output": "렌더형"},
            {"title": "첨부 시험", "project": "", "meeting_date": "2026-09-21"},
            self.session_dir,
            extra_inputs=(pptx,),
        )
        copy = self.session_dir.resolve() / ".model-work" / pptx.relative_to(self.session_dir)
        self.assertIn(str(copy), argv)
        self.state.script = [[busy(), {"__write_minutes__": True},
                              text_part("작성했습니다."), idle()]]
        res = self.runner.run(argv, self.bundle_path, {"usage": "기록형"})
        self.assertTrue(res.get("ok"), res)
        sent = self.state.prompts[0]["body"]
        self.assertNotIn("주간계획.pptx", [item["name"] for item in sent["files"]])
        # 대신 경로가 본문에 남아 에이전트가 제 도구로 읽을 수 있어야 한다.
        self.assertIn(str(copy), sent["text"])

    def test_binary_attachment_read_error_is_not_fatal(self):
        """서버가 첨부를 읽지 못해 요청을 거절해도 작성은 경로를 적은 본문으로 이어진다."""
        self.state.prompt_statuses = [400]
        self.state.script = [[busy(), {"__write_minutes__": True},
                              text_part("첨부는 제 도구로 읽고 작성했습니다."), idle()]]
        res = self.runner.run(self.argv(), self.bundle_path, {})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(len(self.state.prompts), 2)
        retry = self.state.prompts[1]["body"]
        self.assertEqual(retry["files"], [])
        self.assertIn(self.bundle_path.name, retry["text"])

    def test_abort_marks_cancelled(self):
        self.state.script = [[busy(), event("session.execution.interrupted", reason="user")]]
        res = self.runner.run(self.argv(), self.bundle_path, {})
        self.assertFalse(res.get("ok"))
        self.assertTrue(res.get("cancelled"))

    def test_an_interruption_nobody_asked_for_is_a_failure(self):
        for reason in ("shutdown", "superseded", "inactivity"):
            self.state.script = [[busy(), event("session.execution.interrupted", reason=reason)]]
            res = self.runner.run(self.argv(), self.bundle_path, {})
            self.assertFalse(res.get("ok") or res.get("cancelled"), res)
            self.assertIn(reason, res["error"])

    def test_media_type_rejection_falls_back_to_paths_in_text(self):
        """제공자가 첨부 media type을 거절하면 경로를 본문에 명시해 다시 보낸다.

        거절은 HTTP 400이 아니라 실행 중 실패로 온다.
        """
        self.state.script = [
            [busy(), failed("provider.unknown", "'file part media type text/markdown' functionality not supported.")],
            [busy(), {"__write_minutes__": True}, text_part("경로로 읽고 작성했습니다."), idle()],
        ]
        res = self.runner.run(self.argv(), self.bundle_path, {})
        self.assertTrue(res.get("ok"), res)
        self.assertIn("media type", res.get("runner_note", ""))
        self.assertEqual(len(self.state.prompts), 2)
        retry = self.state.prompts[1]["body"]
        self.assertEqual(retry["files"], [])
        self.assertIn(str(self.bundle_path.resolve().parent / ".model-work" / self.bundle_path.name),
                      retry["text"])

    def test_timeout_aborts_and_fails(self):
        self.runner.job_timeout = 2
        self.state.script = [[busy()]]  # idle 없음 — 상한까지 기다린다
        res = self.runner.run(self.argv(), self.bundle_path, {})
        self.assertFalse(res.get("ok"))
        self.assertIn("시간 초과", res["error"])
        self.assertIn(SESSION_ID, self.state.aborts)

    def test_progress_text_callback(self):
        seen: list[str] = []
        self.runner.progress_callback = seen.append
        self.state.script = [[busy(), text_part("입력을 읽는 중"),
                              text_part("회의록을 쓰는 중"), idle()]]
        self.runner.run(self.argv(), self.bundle_path, {})
        self.assertIn("입력을 읽는 중", seen)
        self.assertIn("회의록을 쓰는 중", seen)

    def _replies(self, *requests) -> dict:
        self.state.script = [[busy(), *requests, idle()]]
        self.runner.run(self.argv(), self.bundle_path, {})
        for item in self.state.permission_replies:
            self.assertEqual(bool(item.get("message")), item["decision"] == "reject", item)
        return {item["id"]: item["decision"] for item in self.state.permission_replies}

    def test_permission_asked_is_answered_from_agent_config(self):
        replies = self._replies(
            permission("per_1", "external_directory", f"{self.session_dir.resolve() / '.model-work'}/*"),
            permission("per_2", "webfetch", "https://example.com"),
        )
        self.assertEqual(replies, {"per_1": "once", "per_2": "reject"})

    def test_files_are_judged_by_where_they_lead(self):
        meeting = self.session_dir.resolve()
        work, minutes = meeting / ".model-work", meeting / "minutes"
        outside = Path(self.tmp.name).resolve() / "outside"
        outside.mkdir()
        minutes.mkdir()
        plant = {"__link__": minutes / "elsewhere", "to": outside}
        allowed = {
            "read_input": permission("read_input", "read", f"{work}/notes.txt"),
            "read_repository": permission("read_repository", "read", "AGENTS.md"),
            "edit_minutes": permission("edit_minutes", "edit", f"{minutes}/v1/minutes.md"),
            "open_minutes": permission("open_minutes", "external_directory", f"{minutes}/*"),
        }
        refused = {
            "read_meeting": permission("read_meeting", "read", f"{meeting}/state.json"),
            "read_recording": permission("read_recording", "read", f"{work}/audio.WebM"),
            "read_link": permission("read_link", "read", f"{minutes}/elsewhere/a.txt"),
            "read_parent": permission("read_parent", "read", f"{work}/../state.json"),
            "read_two": permission("read_two", "read", f"{work}/notes.txt", f"{outside}/a.txt"),
            "read_nothing": permission("read_nothing", "read"),
            "edit_input": permission("edit_input", "edit", f"{work}/notes.txt"),
            "edit_repository": permission("edit_repository", "edit", "AGENTS.md"),
            "edit_code": permission("edit_code", "edit", f"{minutes}/v1/a.py"),
            "edit_link": permission("edit_link", "edit", f"{minutes}/elsewhere/a.md"),
            "open_meeting": permission("open_meeting", "external_directory", f"{meeting}/*"),
            "open_link": permission("open_link", "external_directory", f"{minutes}/elsewhere/*"),
            "new_tool": permission("new_tool", "tool_added_later", f"{work}/notes.txt"),
        }
        self.assertEqual(
            self._replies(plant, *allowed.values(), *refused.values()),
            {**dict.fromkeys(allowed, "once"), **dict.fromkeys(refused, "reject")})

    def test_bash_permission_narrow_to_minutes_context_cli(self):
        """셸은 맥락 검색 명령만 허용한다."""
        replies = self._replies(
            permission("per_cli", "shell", "python3 -m realminute.context project list"),
            permission("per_cat", "shell", "cat /etc/passwd"),
        )
        self.assertEqual(replies, {"per_cli": "once", "per_cat": "reject"})

    def test_bash_permission_rejects_mixed_targets_without_caching_allow_328(self):
        safe = "python3 -m realminute.context project list"
        unsafe = "python3 -m realminute.context glossary seed"
        self.assertEqual(self._replies(
            permission("safe_before", "shell", safe),
            permission("mixed", "shell", safe, unsafe),
            permission("mixed_reversed", "shell", unsafe, safe),
            permission("empty", "shell"),
            event("permission.asked", id="malformed", action="shell", resources=None),
            permission("not_text", "shell", safe, None),
            permission("safe_after", "shell", safe),
        ), {
            "safe_before": "once", "mixed": "reject", "mixed_reversed": "reject", "empty": "reject",
            "malformed": "reject", "not_text": "reject", "safe_after": "once",
        })

    def test_reuses_given_session_without_creating_new(self):
        self.state.script = [[busy(), idle()]]
        res = self.runner.run(self.argv(session=SESSION_ID), self.bundle_path, {})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(self.state.sessions, [])
        self.assertEqual(self.state.prompts[0]["path"], f"/api/session/{SESSION_ID}/prompt")


class TestReadCheckComesFirst(ServerRunnerTestBase):
    def test_nothing_is_sent_when_the_read_rules_do_not_apply(self):
        self.runner._applies_read_rules = lambda *_args: False
        ran = self.runner.run(self.argv(), self.bundle_path, {})
        answered = self.runner.resume(
            self.bundle_path, {}, {"title": "t"}, [{"id": f"{QUESTION_ID}#0", "answer": "답"}], SESSION_ID)
        for res in (ran, answered):
            self.assertIn("접근 차단을 확인하지 못해", res["error"])
        self.assertEqual((self.state.sessions, self.state.prompts, self.state.replies), ([], [], []))


class TestStreamCleanup(ServerRunnerTestBase):
    def test_turn_releases_stream_and_thread_exits(self):
        """한 턴이 끝나면 스트림을 닫고 등록에서 뺀다. 같은 directory 재실행도 누수 없음."""
        self.state.script = [
            [busy(), {"__write_minutes__": True}, text_part("완료"), idle()],
            [busy(), text_part("완료2"), idle()],
        ]
        seen: list = []
        original = self.runner._stream_for

        def _spy(client, directory):
            stream = original(client, directory)
            seen.append(stream)
            return stream

        self.runner._stream_for = _spy  # type: ignore[method-assign]
        res = self.runner.run(self.argv(), self.bundle_path, {})
        self.assertTrue(res.get("ok"), res)
        res2 = self.runner.run(self.argv(), self.bundle_path, {})
        self.assertTrue(res2.get("ok"), res2)
        self.assertEqual(self.runner._streams, {})
        self.assertEqual(len(seen), 2)
        deadline = time.time() + 5.0
        for stream in seen:
            remaining = deadline - time.time()
            if remaining > 0:
                stream._thread.join(remaining)
            self.assertFalse(stream._thread.is_alive(), "SSE 스레드가 5초 안에 끝나지 않음")

    def test_shared_directory_stream_survives_other_job(self):
        """두 회의가 한 directory를 공유할 때 한쪽 완료가 다른 쪽 스트림을 닫지 않는다."""
        import threading as _th

        class FakeStream:
            def __init__(self):
                self._queues = {"ses-A": queue.Queue()}
                self._lock = _th.Lock()
                self.closed = False

            def close(self):
                self.closed = True

        fake = FakeStream()
        self.runner._streams["shared-dir"] = fake
        self.runner._release_stream("shared-dir")
        self.assertFalse(fake.closed, "다른 잡의 대기자가 남아 있으면 닫지 않아야 함")
        self.assertIn("shared-dir", self.runner._streams)
        fake._queues.clear()
        self.runner._release_stream("shared-dir")
        self.assertTrue(fake.closed, "대기자가 없으면 닫아야 함")
        self.assertNotIn("shared-dir", self.runner._streams)


class TestServerRunnerResume(ServerRunnerTestBase):
    def test_answer_resume_survives_concurrent_stream_release(self):
        """2026-10-15 #331: 다른 잡이 닫는 순간에도 답변 재개 구독이 산다.

        같은 실행 디렉터리를 쓰는 오래된 호출이 끝나는 순간(`unsubscribe`+
        `release`)과 새 답변 재개의 스트림 확보 사이가 벌어지면, 재개가 이미
        멈춘 스트림에 구독해 완료 이벤트를 영영 놓치고 시간 초과로 실패했다.
        확보와 구독을 원자적으로 하면 해제 측은 구독이 등록될 때까지 닫지
        못하므로, `wait_ready` 안에서 오래된 호출이 끝나도 재개는 성공한다.
        """
        directory = str(mmj.agent_copy(self.session_dir))
        client = self.runner.ensure_server()
        older = self.runner._stream_for(client, directory)
        older.wait_ready(timeout=10.0)
        older.subscribe("ses-older-A")
        orig_wait = mmj.OpencodeEventStream.wait_ready
        runner = self.runner
        state = {"done": False}

        def racing_wait(self, timeout=10.0):
            if not state["done"]:
                state["done"] = True
                current = runner._streams.get(directory)
                if current is not None:
                    current.unsubscribe("ses-older-A")
                runner._release_stream(directory)
            return orig_wait(self, timeout)

        self.runner.job_timeout = 5
        self.state.script = [[busy(), text_part("답변을 반영했습니다."), idle()]]
        with mock.patch.object(mmj.OpencodeEventStream, "wait_ready", racing_wait):
            res = self.runner.resume(
                self.bundle_path, {}, {"title": "t"},
                [{"id": f"{QUESTION_ID}#0", "answer": "예"}],
                SESSION_ID,
            )
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res["report_text"], "답변을 반영했습니다.")
        self.assertEqual(len(self.state.replies), 1)
        self.assertEqual(self.runner._streams, {})

    def test_answers_go_to_question_reply_in_order(self):
        self.state.script = [[busy(), {"__write_minutes__": True},
                              text_part("답변을 반영했습니다."), idle()]]
        res = self.runner.resume(
            self.bundle_path, {}, {"title": "t"},
            [{"id": f"{QUESTION_ID}#1", "answer": "두 번째"},
             {"id": f"{QUESTION_ID}#0", "answer": "첫 번째"}],
            SESSION_ID,
        )
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(len(self.state.replies), 1)
        self.assertEqual(self.state.replies[0]["id"], QUESTION_ID)
        self.assertEqual(self.state.replies[0]["body"]["answer"], {"q0": "첫 번째", "q1": "두 번째"})
        self.assertEqual(self.state.prompts, [])  # 재프롬프트 없이 답변만 보냄

    def test_note_answer_is_appended_as_extra_note(self):
        self.state.script = [[busy(), idle()]]
        self.runner.resume(
            self.bundle_path, {}, {"title": "t"},
            [{"id": f"{QUESTION_ID}#0", "answer": "답"},
             {"id": "note", "answer": "추가로 참고하세요"}],
            SESSION_ID,
        )
        self.assertEqual(self.state.replies[0]["body"]["answer"], {"q0": "답\n추가 설명: 추가로 참고하세요"})

    def test_missing_question_falls_back_to_session_prompt(self):
        for gone in (404, 409):
            self.state.reply_status = gone
            self.state.prompts.clear()
            self.state.script = [[busy(), idle()]]
            res = self.runner.resume(
                self.bundle_path, {}, {"title": "t"},
                [{"id": f"{QUESTION_ID}#0", "answer": "답"}],
                SESSION_ID,
            )
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(len(self.state.prompts), 1)
        self.assertEqual(self.state.prompts[0]["path"], f"/api/session/{SESSION_ID}/prompt")
        prompt_text = self.state.prompts[0]["body"]["text"]
        self.assertIn("답변", prompt_text)
        self.assertEqual(self.state.sessions, [])  # 세션·이력은 그대로 이어간다

    def test_file_questions_without_server_id_use_prompt_path(self):
        self.state.script = [[busy(), idle()]]
        res = self.runner.resume(
            self.bundle_path, {}, {"title": "t"},
            [{"id": "q1", "answer": "파일 질문 답"}],
            SESSION_ID,
        )
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(self.state.replies, [])
        self.assertEqual(len(self.state.prompts), 1)


class TestServerRunnerCancelAndRevise(ServerRunnerTestBase):
    def test_cancel_aborts_and_rejects_pending_questions(self):
        self.state.pending_questions = [{"id": QUESTION_ID, "sessionID": SESSION_ID, "fields": []}]
        res = self.runner.cancel(self.session_dir, SESSION_ID)
        self.assertTrue(res["ok"])
        self.assertTrue(res["aborted"])
        self.assertEqual(self.state.aborts, [SESSION_ID])
        self.assertEqual(self.state.rejects, [f"/api/session/{SESSION_ID}/form/{QUESTION_ID}"])

    def test_revise_reuses_session_and_quotes_request(self):
        self.state.script = [[busy(), {"__write_minutes__": True}, idle()]]
        message = mmj.build_revise_message("금액 '내외'를 빼 주세요", 1, 2, None)
        res = self.runner.revise(
            self.bundle_path, {}, {"title": "t"}, message, SESSION_ID,
        )
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(self.state.sessions, [])
        sent = self.state.prompts[0]["body"]["text"]
        self.assertIn("minutes/v2/minutes.md", sent)
        self.assertIn("금액 '내외'를 빼 주세요", sent)


class TestPureHelpers(unittest.TestCase):
    def test_parse_authoring_argv_roundtrip(self):
        argv = mmj.build_authoring_argv(
            Path("/tmp/s/bundle.md"), {"usage": "기록형"},
            {"title": "t"}, Path("/tmp/s"),
            extra_inputs=(Path("/tmp/s/inputs/memo_raw.txt"),),
            opencode_session="ses_z",
        )
        parsed = mmj.parse_authoring_argv(argv)
        self.assertEqual(parsed["session"], "ses_z")
        self.assertEqual(parsed["agent"], mmj.SKILL_AGENT_NAME)
        self.assertIn(str(Path("/tmp/s").resolve() / ".model-work" / "bundle.md"), parsed["files"])
        self.assertIn(str(Path("/tmp/s").resolve() / ".model-work/inputs/memo_raw.txt"), parsed["files"])

    def test_group_answers_by_request_orders_and_splits_note(self):
        request_id, ordered, note = mmj.group_answers_by_request([
            {"id": "frm_a#2", "answer": "셋"},
            {"id": "frm_a#0", "answer": "하나"},
            {"id": "note", "answer": "덧붙임"},
        ])
        self.assertEqual(request_id, "frm_a")
        self.assertEqual(ordered, [["하나"], [""], ["셋"]])
        self.assertEqual(note, "덧붙임")

    def test_group_answers_without_server_ids(self):
        self.assertEqual(
            mmj.group_answers_by_request([{"id": "q1", "answer": "x"}]),
            (None, [], ""),
        )

    def test_resume_message_renders_note_separately(self):
        text = mmj.build_resume_message([
            {"id": "q1", "answer": "답1"},
            {"id": "note", "answer": "자유 설명"},
        ])
        self.assertIn("- 답변 q1: 답1", text)
        self.assertIn("- 추가 설명: 자유 설명", text)

    def test_revise_message_keeps_request_verbatim(self):
        text = mmj.build_revise_message("참석자에 직급을 넣어 주세요", 2, 3, "v2-e.md")
        self.assertIn("minutes/v3/minutes.md", text)
        self.assertIn("minutes/v3/v3-e.md", text)
        self.assertIn("minutes/v2/", text)
        self.assertIn("참석자에 직급을 넣어 주세요", text)

    def test_runner_switch(self):
        self.assertIsInstance(
            mmj.build_authoring_runner(mode="subprocess"), mmj.OpencodeAuthoringAdapter
        )
        runner = mmj.build_authoring_runner(mode="server")
        self.assertIsInstance(runner, mmj.OpencodeServerRunner)
        self.assertIsNone(runner.server._proc)

    def test_cancelled_is_a_stage(self):
        self.assertIn("cancelled", mmj.JOB_STAGES)


class TestChatFile(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.session_dir = Path(self.tmp.name) / "sess"
        self.session_dir.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_line_format_and_key_order(self):
        mmj.append_chat_message(
            self.session_dir, role="agent", kind="report", text="완료했습니다.",
            job_id="minutes_x", version=2, question_ids=None, source=None,
        )
        raw = mmj.chat_path(self.session_dir).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(raw), 1)
        record = json.loads(raw[0])
        self.assertEqual(
            list(record.keys()),
            ["id", "ts", "role", "kind", "text", "job_id", "version",
             "question_ids", "source"],
        )
        self.assertEqual(record["role"], "agent")
        self.assertEqual(record["kind"], "report")
        self.assertEqual(record["version"], 2)
        self.assertIsNone(record["question_ids"])

    def test_append_only(self):
        for i in range(3):
            mmj.append_chat_message(
                self.session_dir, role="user", kind="answer", text=f"답 {i}")
        lines = mmj.chat_path(self.session_dir).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(json.loads(lines[0])["text"], "답 0")
        self.assertEqual(json.loads(lines[2])["text"], "답 2")

    def test_rejects_unknown_role_or_kind(self):
        self.assertIsNone(mmj.append_chat_message(
            self.session_dir, role="admin", kind="report", text="x"))
        self.assertIsNone(mmj.append_chat_message(
            self.session_dir, role="agent", kind="unknown", text="x"))
        self.assertFalse(mmj.chat_path(self.session_dir).exists())

    def test_source_marks_auto_resume(self):
        mmj.append_chat_message(
            self.session_dir, role="user", kind="answer", text="기본값",
            source="auto_resume", question_ids=["frm_a#0"])
        record = json.loads(
            mmj.chat_path(self.session_dir).read_text(encoding="utf-8").strip())
        self.assertEqual(record["source"], "auto_resume")
        self.assertEqual(record["question_ids"], ["frm_a#0"])


class TestTranscribeProgress(unittest.TestCase):
    def test_write_and_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = mmj.transcribe_progress_path(Path(tmp))
            self.assertIsNone(mmj.read_transcribe_progress(path))
            mmj.write_transcribe_progress(path, 3, 7)
            self.assertEqual(mmj.read_transcribe_progress(path), {"done": 3, "total": 7})

    def test_bad_values_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.json"
            path.write_text(json.dumps({"done": 1}), encoding="utf-8")
            self.assertIsNone(mmj.read_transcribe_progress(path))
            path.write_text(json.dumps({"done": 1, "total": 0}), encoding="utf-8")
            self.assertIsNone(mmj.read_transcribe_progress(path))


class TestCancelledStageIsTerminal(unittest.TestCase):
    def test_late_stage_update_does_not_overwrite_cancelled(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = mmj.JobStore(Path(tmp) / "_jobs")
            store.create("j1", "sess", "minutes", {})
            store.update("j1", stage="cancelled", error="사용자 취소")
            store.update("j1", stage="failed", error="뒤늦은 실패")
            record = store.load("j1")
            self.assertEqual(record["stage"], "cancelled")
            self.assertEqual(record["error"], "사용자 취소")

    def test_cancelled_is_not_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = mmj.JobStore(Path(tmp) / "_jobs")
            store.create("j1", "sess", "minutes", {})
            store.update("j1", stage="cancelled")
            self.assertIsNone(store.find_active("sess", "minutes"))


class TestConcurrentProgressBinding(ServerRunnerTestBase):
    """#332: 동시에 도는 두 턴이 서로의 잡 기록에 진행 문장을 쓰지 않는다."""

    def test_concurrent_turns_keep_own_progress(self):
        import realminute.recording as rec
        server = rec.RecordingServer.__new__(rec.RecordingServer)
        server.authoring_runner = self.runner
        server.job_store = mmj.JobStore(Path(self.tmp.name) / "_jobs")
        server.job_store.create("job-a", "sess-a", "minutes", {})
        server.job_store.create("job-b", "sess-b", "minutes", {})
        a_bound = threading.Event()
        b_bound = threading.Event()
        a_emitted = threading.Event()
        a_exited = threading.Event()
        errors: list[str] = []

        def turn_a():
            try:
                with rec.RecordingServer._bind_progress(server, "job-a"):
                    a_bound.set()
                    if not b_bound.wait(timeout=10):
                        errors.append("B가 바인딩하지 않음")
                        return
                    self.runner._emit_progress("A 회의의 작성 문장")
                    a_emitted.set()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"A 실패: {exc}")
            finally:
                a_exited.set()

        def turn_b():
            try:
                if not a_bound.wait(timeout=10):
                    errors.append("A가 바인딩하지 않음")
                    return
                with rec.RecordingServer._bind_progress(server, "job-b"):
                    b_bound.set()
                    if not a_emitted.wait(timeout=10):
                        errors.append("A가 진행 문장을 내지 않음")
                        return
                    # A가 먼저 끝나 콜백을 치워도 B의 콜백은 살아 있어야 한다.
                    if not a_exited.wait(timeout=10):
                        errors.append("A가 끝나지 않음")
                        return
                    self.runner._emit_progress("B 회의의 작성 문장")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"B 실패: {exc}")

        ta = threading.Thread(target=turn_a)
        tb = threading.Thread(target=turn_b)
        ta.start()
        tb.start()
        ta.join(timeout=15)
        tb.join(timeout=15)
        self.assertFalse(ta.is_alive())
        self.assertFalse(tb.is_alive())
        self.assertEqual(errors, [])
        prog_a = (server.job_store.load("job-a") or {}).get("result") or {}
        prog_b = (server.job_store.load("job-b") or {}).get("result") or {}
        self.assertEqual(prog_a.get("progress_text"), "A 회의의 작성 문장")
        self.assertEqual(prog_b.get("progress_text"), "B 회의의 작성 문장")


class TestAttachedServerCheck(unittest.TestCase):
    """붙을 기존 서버에 작성 모델 제공자 인증이 없으면 거부한다 (시험이 남긴 서버 사고)."""

    def _process(self, provider_reply):
        process = mmj.OpencodeServerProcess(opencode_bin="/nonexistent-opencode", port=1)
        process.client.healthy = lambda: True
        process.client.request = lambda _method, path, *_args, **_kwargs: (
            provider_reply if path == "/api/provider" else (200, {"data": agents_of_a_started_server()}))
        return process

    def test_rejects_server_without_provider_login(self):
        process = self._process((200, {"data": [{"id": "other"}]}))
        with self.assertRaises(mmj.OpencodeServerUnavailable) as ctx:
            process.ensure_running()
        self.assertIn("opencode", str(ctx.exception))

    def test_accepts_server_with_provider_login(self):
        process = self._process((200, {"data": [{"id": "opencode"}, {"id": "opencode-go"}]}))
        self.assertIs(process.ensure_running(), process.client)

    def test_accepts_server_without_provider_list(self):
        process = self._process((404, "not found"))
        self.assertIs(process.ensure_running(), process.client)


if __name__ == "__main__":
    unittest.main()
