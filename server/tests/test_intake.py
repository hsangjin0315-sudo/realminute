"""클라우드 접수: 접수 열쇠 형식과, 봉인된 녹음을 서버로 가져오는 과정."""
from __future__ import annotations

import base64
import hashlib
import json
import struct
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import pytest

from realminute import intake, web
from realminute.intake import Puller, mint_intake_key

import test_web


INTAKE = "https://intake.example"


class FakeIntake:
    """Worker의 가져오기 API(`apps/intake`)를 메모리로 흉내 낸다. 그 밖의 주소는 실제 HTTP로 보낸다."""

    def __init__(self):
        self.items: dict[str, dict] = {}
        self.real = intake.Http(timeout=30)
        self.backend_calls: list[str] = []
        self.backend_sent: list[tuple[str, bytes]] = []
        self.part_gets = 0
        self.fail_backend_once: set[str] = set()
        self.lose_reply_once: set[str] = set()  # 서버는 처리했지만 응답이 오지 않는다
        self.open_down = False
        self.refuse_session = False

    def record(self, item_id: str, start: dict):
        self.items[item_id] = {"start": start, "pieces": {}}

    def piece(self, item_id: str, seq: int, data: bytes):
        self.items[item_id]["pieces"][seq] = data

    def seal_recording(self, item_id: str, meta: dict):
        pieces = self.items[item_id]["pieces"]
        self.items[item_id]["seal"] = {"id": item_id, "owner": "user@example.com", "parts": len(pieces),
                                       "bytes": sum(len(p) for p in pieces.values()), "sha256": None,
                                       "meta": {"kind": "recording", "produced": len(pieces), **meta}}

    def seal(self, item_id: str, data: bytes, meta: dict, part: int = 4, sha: bool = True):
        parts = [data[i:i + part] for i in range(0, len(data), part)]
        self.items[item_id] = {"parts": parts, "seal": {
            "id": item_id, "owner": "user@example.com", "parts": len(parts), "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest() if sha else None, "meta": meta}}

    def parts_data(self, item, url):
        return 405, b'{"ok": false}'  # 묶음을 모르는 옛 Worker. 묶음 시험은 하위 클래스에서 켠다.

    def __call__(self, method, url, body=None, headers=None):
        if not url.startswith(INTAKE):
            path = url.split("?")[0].split("127.0.0.1")[-1].split("/", 1)[-1]
            self.backend_calls.append("/" + path)
            self.backend_sent.append((url, body or b""))
            if "/" + path in self.fail_backend_once:
                self.fail_backend_once.discard("/" + path)
                return 0, b""
            reply = self.real(method, url, body, headers)
            if "/" + path in self.lose_reply_once:
                self.lose_reply_once.discard("/" + path)
                return 0, b""
            return reply
        assert headers["Authorization"] == "Bearer pull-token"
        rest = url[len(INTAKE + "/intake/v1/pull"):].strip("/").split("/") if url != INTAKE + "/intake/v1/pull" else []
        if method == "GET" and not rest:
            return 200, json.dumps({"ok": True, "items": sorted(k for k, v in self.items.items() if v.get("seal"))}).encode()
        if method == "GET" and rest == ["open"]:
            if self.open_down:
                return 530, b""
            return 200, json.dumps({"ok": True, "items": sorted(k for k, v in self.items.items()
                                                                   if not v.get("seal") and "start" in v)}).encode()
        item = self.items.get(rest[0])
        if item is None:
            return 404, b"{}"
        if method == "GET" and len(rest) == 1:
            return (200, json.dumps({"ok": True, "seal": item["seal"]}).encode()) if item.get("seal") else (404, b"{}")
        if method == "GET" and rest[1] == "start":
            return 200, json.dumps({"ok": True, "start": item["start"], "owner": "user@example.com"}).encode()
        if method == "PUT" and rest[1] == "session":
            if self.refuse_session:
                return 400, b'{"ok": false}'
            item["session"] = body.decode()
            return 200, b'{"ok": true}'
        if method == "GET" and rest[1].startswith("parts-data"):
            return self.parts_data(item, url)
        if method == "GET" and rest[1].startswith("parts") and len(rest) == 2:
            after = int(url.split("after=")[1]) if "after=" in url else -1
            listed = [{"seq": i, "size": len(p)} for i, p in sorted(item["pieces"].items()) if i > after]
            paused = {"paused": item["paused"]} if "paused" in item else {}  # 새 Worker만 답한다
            if "relay_resume_id" in item:
                paused["relay_resume_id"] = item["relay_resume_id"]
            return 200, json.dumps({"ok": True, "parts": listed, **paused}).encode()
        if method == "GET" and rest[1] == "parts":
            self.part_gets += 1
            if "pieces" in item:
                return 200, item["pieces"][int(rest[2])]
            return 200, item["parts"][int(rest[2])]
        if method == "DELETE":
            del self.items[rest[0]]
            return 200, b'{"ok": true}'
        return 405, b"{}"


class IntakeKeyTest(unittest.TestCase):
    def test_same_key_as_the_worker(self):
        # apps/intake/src/index.test.ts에 같은 값이 있다.
        key, exp = mint_intake_key("test-secret", "user@example.com", ttl_sec=0, now=4102444800)
        self.assertEqual(exp, 4102444800)
        self.assertEqual(key, "v1.dXNlckBleGFtcGxlLmNvbQ.4102444800.YBNZgLcsjhbirRqBRVFBlpgxXFG95FFH3r_3uz_Sae8")

    def test_requires_secret_and_email(self):
        with self.assertRaises(ValueError):
            mint_intake_key("", "user@example.com")


class _Server(unittest.TestCase):
    """test_web의 작은 호스트를 서버로 띄운다(그 시험들은 다시 돌리지 않는다)."""
    setUpClass = test_web.WebSmokeTest.__dict__["setUpClass"]
    tearDownClass = test_web.WebSmokeTest.__dict__["tearDownClass"]
    request = test_web.WebSmokeTest.request


def principal_of(account: str) -> str:
    return hashlib.sha256(account.encode()).hexdigest()


class PullTest(_Server):

    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.fake = FakeIntake()
        self.puller = Puller(INTAKE, "pull-token", f"http://127.0.0.1:{self.server.server_address[1]}",
                             Path(self.state.name), http=self.fake, log=lambda _m: None)

    def tearDown(self):
        self.state.cleanup()

    def meta(self, key: str, steps=None):
        return {"kind": "upload", "mime_type": "audio/webm",
                "upload_query": f"title=Cloud+demo&speech_language=ko&upload_key={key}",
                "steps": steps if steps is not None else []}

    def test_upload_made_by_another_account_is_refused(self):
        meta = self.meta("cloud-key-other")
        meta["upload_query"] += "&device_principal=" + principal_of("maker@example.com")
        self.fake.seal("item-other", b"synthetic audio", meta)
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "failed")
        self.assertNotIn("/api/meetings/upload", self.fake.backend_calls)
        self.assertIn("item-other", self.fake.items)

    def test_upload_made_by_the_sending_account_is_filed(self):
        meta = self.meta("cloud-key-own")
        meta["upload_query"] += "&device_principal=" + principal_of("user@example.com")
        self.fake.seal("item-own", b"synthetic audio", meta)
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "done")

    def test_server_refuses_an_upload_named_for_another_account(self):
        status, body = self.request(
            "POST", "/api/meetings/upload?title=x&device_principal=" + principal_of("maker@example.com"),
            body=b"synthetic audio", headers={"X-Requested-With": "XMLHttpRequest", "Content-Type": "audio/webm"})
        self.assertEqual((status, json.loads(body).get("block")), (403, "device-account"))

    def test_upload_then_steps_then_cloud_copy_removed(self):
        audio = b"synthetic audio from the cloud intake"
        steps = [{"path": "/api/meetings/transcribe", "body": {"dry_run": False, "reuse_transcript": False,
                                                                "force_short": True}}]
        self.fake.seal("item-0001", audio, self.meta("cloud-key-1", steps))
        self.fake.fail_backend_once.add("/api/meetings/transcribe")
        with patch.object(self.backend.job_runner, "submit",
                          return_value=({"job_id": "demo-job", "stage": "queued"}, True)) as submit:
            first = self.puller.pull_once()
            self.assertEqual(first[0]["outcome"], "retry")  # 연결 실패: 다음에 다시
            self.assertEqual(self.fake.items, {})  # 음성은 서버에 저장돼 클라우드 사본은 지웠다
            sid = first[0]["session_id"]
            session = self.backend.session_manager.get_session(sid)
            self.assertEqual(session.audio_path.read_bytes(), audio)
            second = self.puller.pull_once()
            self.assertEqual(second, [{"id": "item-0001", "outcome": "done", "session_id": sid}])
            self.assertEqual(submit.call_count, 1)
            self.assertEqual(self.puller.pull_once(), [])
        self.assertEqual(self.fake.backend_calls.count("/api/meetings/upload"), 1)

    def test_same_upload_key_does_not_make_a_second_session(self):
        audio = b"synthetic audio sent twice"
        self.fake.seal("item-0002", audio, self.meta("cloud-key-2"))
        sid = self.puller.pull_once()[0]["session_id"]
        # 같은 시도(같은 upload_key)가 다른 항목으로 또 왔다: 기존 세션으로 회수된다.
        self.fake.seal("item-0003", audio, self.meta("cloud-key-2"))
        self.assertEqual(self.puller.pull_once()[0]["session_id"], sid)

    def test_damaged_item_is_kept_and_reported(self):
        self.fake.seal("item-0004", b"synthetic audio", self.meta("cloud-key-4"))
        self.fake.items["item-0004"]["seal"]["sha256"] = "0" * 64
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "failed")
        self.assertIn("item-0004", self.fake.items)  # 지우지 않는다: 운영자가 확인할 수 있게
        self.assertEqual(self.fake.part_gets, 3 * len(self.fake.items["item-0004"]["parts"]))  # 세 번 받아 봤다
        self.assertNotIn("/api/meetings/upload", self.fake.backend_calls)
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "failed")  # 다시 받지 않는다

    def test_unknown_step_is_not_called(self):
        self.fake.seal("item-0005", b"synthetic audio", self.meta("cloud-key-5", [
            {"path": "/api/meetings/discard", "body": {}}]))
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "failed")
        self.assertNotIn("/api/meetings/discard", self.fake.backend_calls)

    def test_backend_401_is_a_retry_not_a_permanent_failure(self):
        # 서버 로그인 만료(401)는 다시 시도한다: 영구 실패로 찍어 다음 회차부터 건너뛰지 않는다.
        self.fake.seal("item-0006", b"synthetic audio", self.meta("cloud-key-6"))
        real = self.fake.real
        calls = {"n": 0}

        def sign_in_expired(method, url, body=None, headers=None):
            if "/api/meetings/upload" in url and calls["n"] == 0:
                calls["n"] += 1
                return 401, json.dumps({"ok": False, "error": "sign in again"}).encode()
            return real(method, url, body, headers)
        self.fake.real = sign_in_expired
        first = self.puller.pull_once()[0]
        self.assertEqual(first["outcome"], "retry")  # 실패가 아니다: 이유를 갖고 다음에 다시
        self.assertIn("401", first["error"])
        self.assertIn("item-0006", self.fake.items)  # 클라우드 사본을 지우지 않는다
        self.assertFalse((Path(self.state.name) / "item-0006.json").exists())  # 실패로 기록하지 않는다
        second = self.puller.pull_once()[0]
        self.assertEqual(second["outcome"], "done")  # 다시 로그인 뒤에는 끝까지 간다
        self.assertNotIn("item-0006", self.fake.items)


class IntakeKeyRouteTest(_Server):
    def test_disabled_without_settings_or_identity(self):
        status, raw = self.request("GET", "/api/meetings/intake-key")
        self.assertEqual((status, json.loads(raw)["enabled"]), (200, False))

    def test_key_for_the_signed_in_person(self):
        saved = web._IDENTITY
        env = {"MINUTES_INTAKE_URL": INTAKE, "MINUTES_INTAKE_KEY_SECRET": "test-secret"}
        try:
            web.configure(identity=lambda _h: {"id": "user@example.com", "name": "User"})
            with patch.dict("os.environ", env):
                status, raw = self.request("GET", "/api/meetings/intake-key")
        finally:
            web._IDENTITY = saved
        data = json.loads(raw)
        self.assertEqual((status, data["enabled"], data["url"]), (200, True, INTAKE))
        self.assertTrue(data["key"].startswith("v1.dXNlckBleGFtcGxlLmNvbQ."))


class PullSafetyTest(_Server):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.fake = FakeIntake()
        self.puller = Puller(INTAKE, "pull-token", f"http://127.0.0.1:{self.server.server_address[1]}",
                             Path(self.state.name), http=self.fake, log=lambda _m: None)

    def tearDown(self):
        self.state.cleanup()

    def test_device_cannot_pass_server_paths_or_pick_a_session(self):
        other = self.backend.session_manager.create_session(title="Other meeting", project="", mime_type="audio/webm")
        meta = {"kind": "upload", "mime_type": "audio/webm",
                "upload_query": f"title=Cloud&upload_key=cloud-key-9&session_id={other.session_id}",
                "steps": [{"path": "/api/meetings/transcribe", "body": {
                    "dry_run": True, "extra_paths": ["/etc"], "extra_paths_note": "x", "write_canonical": True}}]}
        self.fake.seal("item-0009", b"synthetic audio", meta)
        with patch.object(self.backend.job_runner, "submit",
                          return_value=({"job_id": "demo-job", "stage": "queued"}, True)):
            result = self.puller.pull_once()[0]
        self.assertNotEqual(result.get("session_id"), other.session_id)
        upload_url = next(u for u, _ in self.fake.backend_sent if "/api/meetings/upload" in u)
        self.assertNotIn("session_id", upload_url)
        sent = [json.loads(b) for u, b in self.fake.backend_sent if u.endswith("/api/meetings/transcribe")]
        self.assertTrue(sent)
        for body in sent:
            self.assertFalse({"extra_paths", "extra_paths_note", "write_canonical"} & set(body))

    def test_stop_warnings_stop_the_minutes_request(self):
        meta = {"kind": "upload", "mime_type": "audio/webm",
                "upload_query": "title=Cloud&upload_key=cloud-key-10",
                "steps": [{"path": "/api/meetings/stop", "body": {}},
                          {"path": "/api/meetings/transcribe", "body": {"dry_run": False}}]}
        self.fake.seal("item-0010", b"synthetic audio", meta)
        real = self.fake.real

        def stop_warns(method, url, body=None, headers=None):
            if url.endswith("/api/meetings/stop"):
                return 200, json.dumps({"ok": True, "warnings": ["참석자 저장 실패"]}).encode()
            return real(method, url, body, headers)
        self.fake.real = stop_warns
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "failed")
        self.assertIn("참석자 저장 실패", result["error"])
        self.assertNotIn("/api/meetings/transcribe", self.fake.backend_calls)

    def test_one_broken_item_does_not_stop_the_others(self):
        self.fake.seal("item-0011", b"synthetic audio one", {"kind": "upload", "upload_query": "upload_key=k11"})
        self.fake.seal("item-0012", b"synthetic audio two", {"kind": "upload", "upload_query": "upload_key=k12"})
        inner = self.fake.__call__

        def flaky(method, url, body=None, headers=None):
            if "item-0011/parts" in url:
                raise RuntimeError("synthetic failure")
            return inner(method, url, body, headers)
        self.puller.http = flaky
        results = {r["id"]: r["outcome"] for r in self.puller.pull_once()}
        self.assertEqual(results, {"item-0011": "retry", "item-0012": "done"})


class HttpTest(unittest.TestCase):
    def test_cut_off_response_counts_as_connection_problem(self):
        import http.client
        with patch("http.client.HTTPSConnection.request", side_effect=http.client.IncompleteRead(b"par", 10)):
            self.assertEqual(intake.Http()("GET", "https://intake.example/x"), (0, b""))

    def test_requests_name_themselves(self):
        seen = {}

        class Resp:
            status = 200
            will_close = False
            def read(self): return b"{}"

        class Conn:
            def __init__(self, *a, **k): pass
            def request(self, method, target, body=None, headers=None):
                seen.update(headers); seen["target"] = target
            def getresponse(self): return Resp()
            def close(self): pass
        with patch("http.client.HTTPSConnection", Conn):
            intake.Http()("GET", "https://intake.example/x?a=1", headers={"Authorization": "Bearer t"})
        self.assertEqual(seen.get("User-Agent"), intake.USER_AGENT)
        self.assertEqual(seen.get("Authorization"), "Bearer t")
        self.assertEqual(seen["target"], "/x?a=1")

    def test_upload_query_keeps_known_fields_only(self):
        self.assertEqual(intake.clean_upload_query("title=A&session_id=s1&upload_key=k&x=1"), "title=A&upload_key=k")


class AlertsTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.sent: list[str] = []
        self.alerts = intake.Alerts(self.sent.append, retry_alert_sec=600, clock=lambda: self.now)

    def test_failure_is_told_once(self):
        failed = {"id": "item-0001", "outcome": "failed", "session_id": "s1", "error": "upload HTTP 400"}
        self.alerts.see([failed])
        self.alerts.see([failed])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("실패 item-0001 (서버 세션 s1): upload HTTP 400", self.sent[0])

    def test_short_retry_is_quiet_long_retry_is_told_then_cleared(self):
        retry = {"id": "item-0002", "outcome": "retry", "error": "upload HTTP 0"}
        self.alerts.see([retry])
        self.now += 300
        self.alerts.see([retry])
        self.assertEqual(self.sent, [])
        self.now += 400
        self.alerts.see([retry])
        self.alerts.see([retry])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("11분째 다시 시도 중 item-0002", self.sent[0])
        self.alerts.see([{"id": "item-0002", "outcome": "done"}])
        self.assertIn("풀림 item-0002", self.sent[1])
        self.assertEqual(len(self.sent), 2)

    def test_retry_that_ends_quickly_says_nothing(self):
        self.alerts.see([{"id": "item-0003", "outcome": "retry"}])
        self.alerts.see([])
        self.assertEqual(self.sent, [])


class ListFailureTest(unittest.TestCase):
    def test_unreadable_list_is_a_retry_result(self):
        puller = Puller(INTAKE, "pull-token", "http://127.0.0.1:9", Path(tempfile.gettempdir()),
                        http=lambda *a, **k: (530, b""), log=lambda _m: None)
        self.assertEqual(puller.pull_once()[0]["id"], intake.LIST_ID)
        self.assertEqual(puller.pull_once()[0]["outcome"], "retry")


class RelayTest(_Server):
    """녹음 중에도 클라우드 조각을 세션으로 이어 넣고, 봉인되면 마친다."""

    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.fake = FakeIntake()
        self.puller = Puller(INTAKE, "pull-token", f"http://127.0.0.1:{self.server.server_address[1]}",
                             Path(self.state.name), http=self.fake, log=lambda _m: None, owner_header="X-Meetings-User")
        self.start = {"title": "Relay demo", "speech_language": "ko", "mime_type": "audio/webm",
                      "owner": "someone-else", "extra_paths": ["/etc"]}

    def tearDown(self):
        self.state.cleanup()

    def session(self, sid):
        return self.backend.session_manager.get_session(sid)

    def _pull_recording_that_asks_for_minutes(self, always: bool):
        from realminute import job, reference_consent as rc

        item = "rec-consent-" + ("always" if always else "none")
        root = self.backend.session_manager.base_dir
        rc.set_preferences(root, rc.LOCAL_ACCOUNT_ID, ["codex", "opencode"], "always" if always else "ask")
        self.fake.record(item, self.start)
        self.fake.piece(item, 0, b"RIFF" + b"\x00" * 20)
        self.fake.seal_recording(item, {"after": "transcribe", "duration_seconds": 30.0,
                                        "transcribe": {"dry_run": False, "force_short": True}})
        switch = {"MINUTES_MCP_WRITERS": "spark", "MINUTES_MCP_SEARCH_COMMAND": "fake-qw"}
        with patch.dict("os.environ", switch), patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"), \
                patch.object(job, "MINUTES_RUNNER", "opencode"), \
                patch.object(self.backend.job_runner, "submit",
                             return_value=({"job_id": "j", "stage": "queued"}, True)) as submit:
            result = self.puller.pull_once()[0]
        self.assertEqual((result["outcome"], submit.call_count), ("done", 1), result)
        return submit.call_args[0][2]

    def test_recording_without_excerpt_consent_is_kept_as_a_transcript(self):
        request = self._pull_recording_that_asks_for_minutes(always=False)
        self.assertEqual((request.get("operation"), request.get("first_transcript"),
                          request.get("awaiting_reference_consent")), ("transcript_only", True, True))

    def test_recording_with_standing_consent_goes_on_to_minutes(self):
        request = self._pull_recording_that_asks_for_minutes(always=True)
        self.assertNotIn("operation", request)

    def test_part_listing_retry_and_recovery_log_the_request_ids(self):
        item = "rec-log-test"
        self.fake.record(item, self.start)
        self.puller.pull_once()
        self.fake.piece(item, 0, b"RIFF" + b"\x00" * 20)
        logs = []
        self.puller.log = logs.append
        request_ids = []

        def http(method, url, body=None, headers=None):
            if url.startswith(INTAKE) and "/parts?" in url:
                request_ids.append(headers["X-RealMinute-Request-ID"])
                if len(request_ids) == 1:
                    return 500, b"Synthetic private response"
            return self.fake(method, url, body, headers)

        self.puller.http = http
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "retry")
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "relaying")
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "relaying")
        events = [line for line in logs if line.startswith("{")]
        failure, recovered, audio = map(json.loads, events)
        self.assertEqual((failure["event"], failure["status"]), ("intake_parts_failed", 500))
        self.assertEqual((recovered["event"], recovered["status"]), ("intake_parts_recovered", 200))
        self.assertEqual(failure["request_id"], request_ids[0])
        self.assertEqual(recovered["failed_request_id"], request_ids[0])
        self.assertEqual(recovered["request_id"], request_ids[1])
        self.assertEqual(recovered["listed_parts"], 1)
        self.assertEqual(audio["event"], "intake_audio_received")
        self.assertEqual(audio["request_id"], recovered["request_id"])
        self.assertEqual(audio["recording_ref"], hashlib.sha256(item.encode()).hexdigest()[:16])
        self.assertEqual(audio["seqs"], [0])
        self.assertNotIn(item, "".join(events))
        self.assertNotIn("Synthetic private response", "".join(events))

    def test_unknown_pause_does_not_stop_the_session_or_block_audio(self):
        item = "rec-paused-test"
        self.fake.record(item, self.start)
        self.puller.pull_once()
        session = self.session(self.fake.items[item]["session"])
        state_file = Path(self.state.name) / f"{item}.json"
        state = json.loads(state_file.read_text())
        state["last_new_at"] -= 4 * 3600 + 5
        state_file.write_text(json.dumps(state))

        def http(method, url, body=None, headers=None):
            status, raw = self.fake(method, url, body, headers)
            if url.startswith(INTAKE) and "/parts?" in url:
                self.assertEqual(headers["X-RealMinute-Partial-Listing"], "1")
                raw = json.dumps({**json.loads(raw), "unavailable": ["pause"]}).encode()
            return status, raw

        self.puller.http = http
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "relaying")
        self.assertEqual(session.status, "recording")
        self.fake.piece(item, 0, b"RIFF" + b"\x00" * 20)
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "relaying")
        self.assertEqual(session.chunks_received, 1)

    def test_cloud_quiet_is_reported_so_the_server_can_tell_a_stalled_device(self):
        self.fake.record("rec-0005", self.start)
        self.puller.pull_once()
        sid = self.fake.items["rec-0005"]["session"]
        self.fake.piece("rec-0005", 0, b"RIFF" + b"\x00" * 20)
        self.puller.pull_once()
        self.assertIn("/api/meetings/relay-seen", self.fake.backend_calls)
        self.assertFalse(self.session(sid).recording_stalled())
        # 클라우드에도 3분 넘게 새 조각이 없다(기기가 꺼짐): 서버가 끊김으로 본다.
        path = Path(self.state.name) / "rec-0005.json"
        state = json.loads(path.read_text())
        state["last_new_at"] -= 200
        path.write_text(json.dumps(state))
        self.puller.pull_once()
        self.assertTrue(self.session(sid).recording_stalled())
        # 기기가 돌아와 조각이 다시 오면 풀린다.
        self.fake.piece("rec-0005", 1, b"C1" + b"\x01" * 20)
        self.puller.pull_once()
        self.assertFalse(self.session(sid).recording_stalled())

    def test_cloud_recording_takes_over_a_preparing_meeting(self):
        """「+ 새 회의」로 만든 준비 중 회의(#228 C)를 클라우드 녹음이 넘겨받는다. 그 회의의 제목·메모는 둔다."""
        mgr = self.backend.session_manager
        prepared = mgr.create_session(title="Demo prepared", status="preparing")
        self.fake.record("rec-0011", {**self.start, "prepared_session_id": prepared.session_id,
                                      "title": "Stale device title"})
        self.fake.piece("rec-0011", 0, b"RIFF" + b"\x00" * 20)
        self.puller.pull_once()
        self.assertEqual(self.fake.items["rec-0011"]["session"], prepared.session_id)
        self.assertEqual((prepared.status, prepared.recording_relay, prepared.title),
                         ("recording", "cloud", "Demo prepared"))
        self.assertEqual(prepared.chunks_received, 1)

    def test_cloud_start_already_adopted_by_the_device_is_not_split_by_the_intake(self):
        mgr = self.backend.session_manager
        prepared = mgr.create_session(title="Demo prepared", status="preparing", owner="user@example.com")
        mgr.adopt_prepared(prepared.session_id, recording_source="portal_recording", owner="user@example.com",
                           relay_item="rec-0013")
        prepared.prepared_by["at"] = "2026-10-28T08:00:00"
        before = len(mgr.sessions)
        self.fake.record("rec-0013", {**self.start, "prepared_session_id": prepared.session_id})
        self.fake.piece("rec-0013", 0, b"RIFF" + b"\x00" * 20)
        self.puller.pull_once()
        self.assertEqual(self.fake.items["rec-0013"]["session"], prepared.session_id)
        self.assertEqual(len(mgr.sessions), before)
        self.assertEqual((prepared.status, prepared.recording_relay, prepared.chunks_received),
                         ("recording", "cloud", 1))

    def test_lost_takeover_reply_does_not_split_the_meeting(self):
        mgr = self.backend.session_manager
        prepared = mgr.create_session(title="Demo prepared", status="preparing", owner="user@example.com")
        self.fake.record("rec-0012", {**self.start, "prepared_session_id": prepared.session_id})
        self.fake.piece("rec-0012", 0, b"RIFF" + b"\x00" * 20)
        self.fake.lose_reply_once.add("/api/meetings/start")
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "retry")
        before = len(mgr.list_sessions())
        self.puller.pull_once()
        self.assertEqual(self.fake.items["rec-0012"]["session"], prepared.session_id)
        self.assertEqual(len(mgr.list_sessions()), before)
        self.assertEqual(prepared.chunks_received, 1)

    def test_cloud_copy_is_kept_until_the_handoff_marker_is_told(self):
        self.fake.refuse_session = True
        self.fake.record("rec-0021", self.start)
        self.puller.pull_once()
        self.fake.piece("rec-0021", 0, b"RIFF" + b"\x00" * 20)
        self.puller.pull_once()
        self.fake.seal_recording("rec-0021", {"after": "stop", "duration_seconds": 1.0, "stop": {}})
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "retry", result)
        self.assertIn("rec-0021", self.fake.items)
        self.fake.refuse_session = False
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "done", result)
        self.assertNotIn("rec-0021", self.fake.items)

    def test_open_recording_is_relayed_in_order_then_finished(self):
        shown = {"sends_to": ["gemini"]}
        self.fake.record("rec-0001", {**self.start, "record_choice": shown})
        self.assertEqual(self.puller.pull_once(), [{"id": "rec-0001", "outcome": "relaying",
                                                    "session_id": self.fake.items["rec-0001"]["session"]}])
        sid = self.fake.items["rec-0001"]["session"]
        self.assertEqual(self.session(sid).title, "Relay demo")
        self.assertEqual(self.session(sid).recording_relay, "cloud")  # 늦게 와도 끊김으로 보지 않는다
        # 조각이 0, 2 순서로 오고 1이 늦게 온다(기기는 여럿을 함께 보낸다).
        self.fake.piece("rec-0001", 0, b"RIFF" + b"\x00" * 20)
        self.fake.piece("rec-0001", 2, b"C2" + b"\x02" * 20)
        self.puller.pull_once()
        self.fake.piece("rec-0001", 1, b"C1" + b"\x01" * 20)
        self.puller.pull_once()
        self.assertEqual(self.session(sid).chunks_received, 3)
        self.fake.seal_recording("rec-0001", {"after": "transcribe", "duration_seconds": 3.0,
                                              "stop": {"participants_text": "Demo Person", "extra_paths": ["/x"]},
                                              "transcribe": {"dry_run": True, "force_short": True}})
        result = self.puller.pull_once()[0]
        self.assertEqual((result["outcome"], result["session_id"]), ("done", sid), result)
        self.assertNotIn("rec-0001", self.fake.items)
        sent = [(u.split("?")[0].rsplit("/", 1)[-1], b) for u, b in self.fake.backend_sent]
        stop = json.loads(dict(sent)["stop"])
        self.assertEqual((stop["chunk_total"], stop["chunk_produced"], stop["duration_seconds"]), (3, 3, 3.0))
        self.assertNotIn("extra_paths", stop)
        self.assertTrue(json.loads(dict(sent)["transcribe"])["reuse_transcript"])
        started = json.loads(dict(sent)["start"])
        self.assertNotIn("owner", started)
        self.assertNotIn("extra_paths", started)
        self.assertEqual(started["record_choice"], shown)
        self.assertEqual(self.session(sid).audio_path.read_bytes(),
                         b"RIFF" + b"\x00" * 20 + b"C1" + b"\x01" * 20 + b"C2" + b"\x02" * 20)

    def test_sealed_before_first_pull_and_cancelled_goes_to_trash(self):
        self.fake.record("rec-0002", self.start)
        self.fake.piece("rec-0002", 0, b"RIFF" + b"\x00" * 20)
        self.fake.seal_recording("rec-0002", {"after": "discard", "duration_seconds": 1.0})
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "done", result)
        self.assertIn("/api/meetings/discard", self.fake.backend_calls)
        self.assertNotIn("/api/meetings/transcribe", self.fake.backend_calls)

    def test_stop_carries_info_typed_while_the_pc_was_off(self):
        self.fake.record("rec-0013", self.start)
        self.fake.piece("rec-0013", 0, b"RIFF" + b"\x00" * 20)
        self.fake.seal_recording("rec-0013", {"after": "stop", "duration_seconds": 1.0,
                                              "stop": {"title": "Demo renamed offline", "venue": "Room 7"}})
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "done", result)
        sess = self.session(result["session_id"])
        self.assertEqual((sess.title, sess.venue), ("Demo renamed offline", "Room 7"))

    def test_short_recording_is_only_stopped(self):
        self.fake.record("rec-0003", self.start)
        self.fake.piece("rec-0003", 0, b"RIFF" + b"\x00" * 20)
        self.fake.seal_recording("rec-0003", {"after": "stop", "duration_seconds": 1.0})
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "done")
        self.assertIn("/api/meetings/stop", self.fake.backend_calls)
        self.assertNotIn("/api/meetings/transcribe", self.fake.backend_calls)

    def test_backend_down_mid_recording_resumes_without_a_second_session(self):
        self.fake.record("rec-0004", self.start)
        self.fake.piece("rec-0004", 0, b"RIFF" + b"\x00" * 20)
        self.fake.fail_backend_once.add("/api/meetings/chunk")
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "retry")
        # 가져오기를 다시 띄운다(진행 기록에서 이어 간다).
        again = Puller(INTAKE, "pull-token", self.puller.backend, Path(self.state.name), http=self.fake,
                       log=lambda _m: None)
        self.fake.piece("rec-0004", 1, b"C1" + b"\x01" * 20)
        self.assertEqual(again.pull_once()[0]["outcome"], "relaying")
        self.assertEqual(self.fake.backend_calls.count("/api/meetings/start"), 1)
        self.assertEqual(self.session(self.fake.items["rec-0004"]["session"]).chunks_received, 2)

    def test_recording_waits_for_its_start(self):
        self.fake.items["rec-0005"] = {"pieces": {0: b"x"}}
        self.assertEqual([r["id"] for r in self.puller.pull_once()], [])
        self.fake.open_down = True
        self.assertEqual(self.puller.pull_once()[0]["id"], intake.LIST_ID)

    def test_recorder_is_passed_to_the_server(self):
        from unittest import mock
        seen = []
        with mock.patch.object(web, "_IDENTITY", lambda h: seen.append(h.headers.get("X-Meetings-User")) or {}):
            self.fake.record("rec-0006", self.start)
            self.puller.pull_once()
        self.assertEqual(seen[0], "user@example.com")

    def test_recording_started_without_a_key_is_filed_as_anonymous(self):
        from unittest import mock
        seen = []
        def who(h):
            seen.append(h.headers.get("X-Meetings-User"))
            return {"id": urllib.parse.unquote(h.headers.get("X-Meetings-User") or "")}
        with mock.patch.object(web, "_IDENTITY", who):
            self.fake.record("rec-0021", {**self.start, "anonymous": True})
            self.fake.piece("rec-0021", 0, b"RIFF" + b"\x00" * 20)
            self.assertEqual(self.puller.pull_once()[0]["outcome"], "relaying")
            again = Puller(INTAKE, "pull-token", self.puller.backend, Path(self.state.name), http=self.fake,
                           log=lambda _m: None, owner_header="X-Meetings-User")
            self.fake.seal_recording("rec-0021", {"after": "stop", "duration_seconds": 1.0})
            result = again.pull_once()[0]
        self.assertEqual(result["outcome"], "done", result)
        self.assertEqual(set(seen), {urllib.parse.quote("익명")}, "start, chunks and stop, across a restart")
        self.assertEqual(self.session(result["session_id"]).owner, "익명")
        state = json.loads((Path(self.state.name) / "rec-0021.json").read_text(encoding="utf-8"))
        self.assertEqual((state["owner"], state["key_owner"]), ("익명", "user@example.com"), "the key owner is kept for audit")
        started = json.loads(dict((u.split("?")[0].rsplit("/", 1)[-1], b) for u, b in self.fake.backend_sent)["start"])
        self.assertNotIn("anonymous", started)

    def test_sealed_keyless_recording_reads_the_flag_from_the_seal(self):
        from unittest import mock
        seen = []
        with mock.patch.object(web, "_IDENTITY", lambda h: seen.append(h.headers.get("X-Meetings-User")) or {}):
            self.fake.record("rec-0022", {**self.start, "anonymous": True})
            self.fake.piece("rec-0022", 0, b"RIFF" + b"\x00" * 20)
            self.fake.seal_recording("rec-0022", {"after": "stop", "duration_seconds": 1.0,
                                                  "start": {**self.start, "anonymous": True}})
            self.assertEqual(self.puller.pull_once()[0]["outcome"], "done")
        self.assertEqual(set(seen), {urllib.parse.quote("익명")})

    def test_recording_made_by_another_account_is_not_opened(self):
        for item, anonymous in (("rec-other", False), ("rec-anon-other", True)):
            self.fake.record(item, {**self.start, "anonymous": anonymous,
                                    "device_principal": principal_of("maker@example.com")})
            result = self.puller.pull_once()[0]
            self.assertEqual(result["outcome"], "failed", item)
            self.assertNotIn("/api/meetings/start", self.fake.backend_calls)
            del self.fake.items[item]

    def test_recording_made_by_the_sending_account_is_opened(self):
        self.fake.record("rec-mine-1", {**self.start, "device_principal": principal_of("user@example.com")})
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "relaying")

    def test_keyed_recording_keeps_the_key_owner(self):
        from unittest import mock
        headers = []
        with mock.patch.object(web, "_IDENTITY", lambda h: headers.append(dict(h.headers)) or {}):
            self.fake.record("rec-0023", {**self.start, "anonymous": False})
            self.fake.piece("rec-0023", 0, b"RIFF" + b"\x00" * 20)
            self.fake.seal_recording("rec-0023", {"after": "stop", "duration_seconds": 1.0})
            self.assertEqual(self.puller.pull_once()[0]["outcome"], "done")
        self.assertEqual({h.get("X-Meetings-User") for h in headers}, {"user@example.com"})
        self.assertNotIn("key_owner", json.loads((Path(self.state.name) / "rec-0023.json").read_text(encoding="utf-8")))
        self.assertFalse(any("X-Meetings-User-Name" in h for h in headers))

    def test_part_no_copy_holds_is_declared_to_the_stop(self):
        from synthetic_gap_audio import synthetic_webm_chunks
        audio = synthetic_webm_chunks(4)
        self.fake.record("rec-0024", self.start)
        for seq in (0, 2, 3):
            self.fake.piece("rec-0024", seq, audio[seq])
        self.assertEqual(self.puller.pull_once()[0]["outcome"], "relaying")
        self.fake.seal_recording("rec-0024", {"after": "stop", "duration_seconds": 4.0, "produced": 4,
                                              "stop": {"unrecoverable_chunks": [0, 1, 2]}})
        self.fake.items["rec-0024"]["seal"].update(parts=4, unrecoverable_chunks=[1])
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "done", result)
        sent = [(u.split("?")[0].rsplit("/", 1)[-1], b) for u, b in self.fake.backend_sent]
        stop = json.loads(dict(sent)["stop"])
        self.assertEqual((stop["chunk_total"], stop["chunk_produced"], stop["unrecoverable_chunks"]), (4, 4, [1]),
                         "only the Worker's declaration reaches the stop")
        sess = self.session(result["session_id"])
        self.assertEqual((sess.status, sess.audio_gap_ack.get("missing")), ("completed", [1]))

    def test_seal_without_a_declaration_still_waits_for_the_hole(self):
        self.fake.record("rec-0025", self.start)
        for seq in (0, 2):
            self.fake.piece("rec-0025", seq, b"C" + bytes([seq]) * 20)
        self.fake.seal_recording("rec-0025", {"after": "stop", "duration_seconds": 3.0, "produced": 3})
        self.fake.items["rec-0025"]["seal"]["parts"] = 3
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "retry", result)
        self.assertNotIn("/api/meetings/stop", self.fake.backend_calls)

    def test_bitmap_declaration_is_passed_as_is(self):
        from synthetic_gap_audio import synthetic_webm_chunks
        audio = synthetic_webm_chunks(4)
        self.fake.record("rec-0026", self.start)
        for seq in (0, 3):
            self.fake.piece("rec-0026", seq, audio[seq])
        self.fake.seal_recording("rec-0026", {"after": "stop", "duration_seconds": 4.0, "produced": 4})
        bitmap = base64.b64encode(bytes([0b110])).decode()
        self.fake.items["rec-0026"]["seal"].update(parts=4, unrecoverable_bitmap=bitmap)
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "done", result)
        stop = json.loads(dict((u.split("?")[0].rsplit("/", 1)[-1], b) for u, b in self.fake.backend_sent)["stop"])
        self.assertEqual(stop["unrecoverable_bitmap"], bitmap)
        self.assertEqual(self.session(result["session_id"]).audio_gap_ack.get("missing"), [1, 2])


def test_permanent_failure_is_reported_to_the_owner_status(tmp_path):
    calls = []
    def http(method, url, body=None, headers=None):
        calls.append((method, url, json.loads(body)))
        return 200, b'{}'
    puller = Puller("https://intake.example", "synthetic-token", "http://localhost", tmp_path, http=http)
    puller._save_state("demo-item-185", {"failed": True, "error": "Synthetic stop failed"})
    assert calls == [("PUT", "https://intake.example/intake/v1/pull/demo-item-185/failure", {"error": "Synthetic stop failed"})]
    assert puller._load_state("demo-item-185")["failed"] is True


def test_revoke_cli_never_echoes_the_key(monkeypatch, capsys):
    import io
    from realminute import intake
    monkeypatch.setattr(intake, "intake_config", lambda: {"url": "https://intake.example", "pull_token": "synthetic-token"})
    monkeypatch.setattr(intake.sys, "stdin", io.StringIO("synthetic-secret-key"))
    calls = []
    def http(method, url, **kw):
        calls.append((method, url, json.loads(kw["body"])))
        return 200, b'{}'
    monkeypatch.setattr(intake, "Http", lambda: http)
    assert intake.main(["revoke-key"]) == 0
    captured = capsys.readouterr()
    assert "synthetic-secret-key" not in captured.out + captured.err
    assert calls[0][2] == {"key": "synthetic-secret-key"}


def test_existing_failed_intake_is_reported_once_without_resubmitting_audio(tmp_path):
    calls = []
    def http(method, url, body=None, headers=None):
        calls.append((method, url))
        return 200, b'{}'
    puller = Puller("https://intake.example", "synthetic-token", "http://localhost", tmp_path, http=http)
    tmp_path.mkdir(exist_ok=True)
    puller._state_path("old-failure").write_text(json.dumps({"failed": True, "error": "Synthetic legacy failure"}))
    assert puller._take("old-failure")["outcome"] == "failed"
    assert puller._take("old-failure")["outcome"] == "failed"
    assert [method for method, url in calls] == ["GET", "PUT"]


def _frame(parts):
    return b"".join(struct.pack(">II", seq, len(data)) + data for seq, data in parts)


def test_deleted_meeting_is_erased_and_only_finished_sessions_are_cleared(tmp_path):
    calls = []

    def http(method, url, body=None, headers=None):
        calls.append((method, url, json.loads(body) if body else None))
        if url.endswith("/api/meetings/relay-seen"):
            return 200, json.dumps({"ok": True, "erase": ["s-done", "s-더"]}).encode()
        if "/by-session/s-done" in url:
            return 200, json.dumps({"ok": True, "complete": True}).encode()
        if "/by-session/" in url:
            return 200, json.dumps({"ok": True, "complete": False}).encode()
        return 200, b'{"ok":true,"items":[]}'

    Puller("https://i.example", "tok", "http://b", tmp_path, http=http).pull_once()
    deletes = [c[1] for c in calls if c[0] == "DELETE"]
    assert deletes == ["https://i.example/intake/v1/pull/by-session/s-done",
                       "https://i.example/intake/v1/pull/by-session/s-%EB%8D%94"]
    acks = [c[2] for c in calls if c[1].endswith("relay-seen") and c[2].get("erased")]
    assert acks == [{"cloud_erase": True, "erased": ["s-done"]}]


def _restore_http(frames, sha):
    def http(method, url, body=None, headers=None):
        if "/by-session/" in url:
            return 200, json.dumps({"ok": True, "items": ["item-0001"]}).encode()
        if "/parts-data" in url:
            return 200, frames.pop(0)
        return 200, json.dumps({"ok": True, "seal": {"parts": 3, "bytes": 6, "sha256": sha,
                                                     "meta": {"kind": "recording"}}}).encode()
    return http


def test_restore_skips_the_parts_the_seal_declares_lost(tmp_path):
    sha = hashlib.sha256(b"aacc").hexdigest()
    frames = [_frame([(0, b"aa"), (2, b"cc")])]
    def http(method, url, body=None, headers=None):
        if "/by-session/" in url:
            return 200, json.dumps({"ok": True, "items": ["item-0001"]}).encode()
        if "/parts-data" in url:
            return 200, frames.pop(0)
        return 200, json.dumps({"ok": True, "seal": {"parts": 4, "bytes": 4, "sha256": sha,
                                                     "unrecoverable_chunks": [1, 3]}}).encode()
    out = tmp_path / "audio.webm"
    got = Puller("https://i.example", "tok", "", tmp_path, http=http).restore("20261110_회의", out)
    assert out.read_bytes() == b"aacc" and got["lost"] == [1, 3] and got["bytes"] == 4
    assert frames == [], "nothing is fetched after the last held part"


def test_restore_joins_the_parts_in_order(tmp_path):
    sha = hashlib.sha256(b"aabbcc").hexdigest()
    http = _restore_http([_frame([(0, b"aa"), (1, b"bb")]), _frame([(2, b"cc")])], sha)
    out = tmp_path / "audio.webm"
    got = Puller("https://i.example", "tok", "", tmp_path, http=http).restore("20261110_회의", out)
    assert out.read_bytes() == b"aabbcc" and got["item"] == "item-0001" and got["bytes"] == 6


@pytest.mark.parametrize("frames, sha, why", [
    ([_frame([(0, b"aa"), (2, b"cc")])], None, "조각 1번"),
    ([_frame([(0, b"aa"), (1, b"bb"), (2, b"cc")])], "0" * 64, "SHA-256"),
])
def test_restore_refuses_incomplete_or_altered_audio(tmp_path, frames, sha, why):
    out = tmp_path / "audio.webm"
    with pytest.raises(ValueError, match=why):
        Puller("https://i.example", "tok", "", tmp_path, http=_restore_http(frames, sha)).restore("s", out)
    assert not out.exists()


def test_puller_rejects_invalid_item_ids(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    outside = tmp_path / "escape.json"
    outside.write_text('{"secret": true}', encoding="utf-8")
    seen_urls = []

    def http(method, url, body=None, headers=None):
        seen_urls.append((method, url))
        if url.endswith("/open"):
            return 200, json.dumps({"ok": True, "items": ["../escape"]}).encode()
        if "/by-session/" in url:
            return 200, json.dumps({"ok": True, "items": []}).encode()
        return 200, json.dumps({"ok": True, "items": ["../escape"]}).encode()

    puller = Puller("https://i.example", "tok", "", state_dir, http=http)
    with pytest.raises(ValueError, match="올바르지 않은 접수 id"):
        puller._state_path("../escape")

    results = puller.pull_once()
    assert len(results) == 1
    assert results[0]["outcome"] == "failed"
    assert results[0]["id"] == "../escape"
    assert json.loads(outside.read_text(encoding="utf-8")) == {"secret": True}

    with pytest.raises(ValueError, match="올바르지 않은 접수 id"):
        puller.restore("../escape", tmp_path / "out.webm")
    assert not any(url.endswith("/../escape") for _method, url in seen_urls)

