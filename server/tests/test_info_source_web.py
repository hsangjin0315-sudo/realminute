"""HTTP contract of the meeting-info source of truth: edit-save with `info`, info undo/redo,
the CSRF guard of the new route, and the HWPX `variant` (synthetic data only)."""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from realminute import meeting_info, web
from realminute.job import is_user_edit_record, save_user_edit_version
from realminute.recording import RecordingServer
from test_recording import VALID_MINUTES_A
from test_web import _Host

class _BinaryHost(_Host):
    """The smoke host's _write takes (status, body, type); the mixin's binary routes pass (status, type, body, headers)."""

    def _write(self, status, content_type, body, headers=None, **_kw) -> None:
        self.send_response(int(status))
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _write_json(self, status, payload) -> None:
        self._write(status, "application/json; charset=utf-8",
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"))


HEADERS = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _BinaryHost)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def post(self, path, payload, headers=HEADERS):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=30)
        conn.request("POST", path, body=json.dumps(payload).encode("utf-8"), headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode("utf-8"))

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=30)
        conn.request("GET", path)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode("utf-8"))

    def new_session(self, **kw):
        session = self.backend.session_manager.create_session(title="정보 정본", **kw)
        session.stop(duration_seconds=60.0)
        base = save_user_edit_version(session.session_dir, VALID_MINUTES_A, {"version": 0})
        session.minutes_current_version = base["version"]
        session._save_metadata()
        return session

    def versions(self, session):
        index = json.loads((session.session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))
        return index["current_version"], {v["version"]: v for v in index["versions"]}

    def text(self, session, n):
        return (session.session_dir / "minutes" / f"v{n}" / "minutes.md").read_text(encoding="utf-8")


class EditWithInfoTest(_Base):
    def edit(self, session, base, minutes, info=None):
        payload = {"session_id": session.session_id, "base_version": base, "minutes": minutes}
        if info is not None:
            payload["info"] = info
        return self.post("/api/meetings/minutes/edit", payload)

    def test_save_returns_canonical_info_for_multiline_participants_and_unchanged_save(self):
        session = self.new_session()
        raw = "  Demo group: Editor A\n\n  Demo team: Editor B  "
        canonical = "Demo group: Editor A\nDemo team: Editor B"
        status, res = self.edit(session, 1, VALID_MINUTES_A, {"participants_text": raw})
        self.assertEqual(status, 200, res)
        self.assertEqual(set(res["info"]), set(meeting_info.INFO_FIELDS))
        self.assertEqual(res["info"]["participants_text"], canonical)
        self.assertEqual(session.participants_raw_path.read_text(encoding="utf-8"), canonical)
        saved = self.text(session, res["version"])
        self.assertIn("  - Demo group: Editor A\n  - Demo team: Editor B\n", saved)
        status, inputs = self.get(f"/api/meetings/inputs?session_id={quote(session.session_id)}")
        self.assertEqual(status, 200, inputs)
        self.assertEqual(inputs["participants_text"], canonical)
        status, unchanged = self.edit(session, res["version"], saved, {"participants_text": raw})
        self.assertEqual(status, 200, unchanged)
        self.assertTrue(unchanged["unchanged"])
        self.assertEqual(unchanged["info"]["participants_text"], canonical)
        self.assertEqual(unchanged["version"], res["version"])

    def test_info_only_change_makes_exactly_one_version(self):
        session = self.new_session()
        status, res = self.edit(session, 1, VALID_MINUTES_A, {"venue": "본사 3층"})
        self.assertEqual(status, 200, res)
        self.assertEqual((res["version"], res["base_version"]), (2, 1))
        self.assertTrue(res["info_changed"])
        current, records = self.versions(session)
        self.assertEqual((current, sorted(records)), (2, [1, 2]))
        self.assertIn("- 장소: 본사 3층\n", self.text(session, 2))
        self.assertEqual(records[2]["origin"], "user_edit")
        self.assertEqual(res["session"]["venue"], "본사 3층")
        self.assertEqual(session.venue, "본사 3층")

    def test_body_and_info_together_are_one_version(self):
        session = self.new_session()
        body = VALID_MINUTES_A.replace("A 결정을 합의함", "A 결정을 다시 합의함")
        info = {"title": "새 회의 이름", "project": "새 사업", "meeting_date": "2026-10-02",
                "meeting_time": "14:00~15:00", "venue": "별관", "agenda": "예산 검토",
                "participants_text": "가 기관: 김가 팀장, 이나 과장"}
        status, res = self.edit(session, 1, body, info)
        self.assertEqual(status, 200, res)
        current, records = self.versions(session)
        self.assertEqual((current, sorted(records)), (2, [1, 2]))
        text = self.text(session, 2)
        self.assertTrue(text.startswith("# 새 회의 이름\n-새 사업\n\n2026-10-02. 테스트 작성;\n"))
        self.assertIn("- 일시: 2026-10-02 14:00~15:00\n- 장소: 별관\n", text)
        self.assertIn("- 참석자:\n  - 가 기관: 김가 팀장, 이나 과장\n", text)
        self.assertIn("A 결정을 다시 합의함", text)
        self.assertEqual(records[2]["sha256"], __import__("hashlib").sha256(text.encode()).hexdigest())
        s = res["session"]
        self.assertEqual((s["title"], s["title_source"], s["meeting_date"], s["meeting_time"], s["agenda"]),
                         ("새 회의 이름", "explicit", "2026-10-02", "14:00~15:00", "예산 검토"))
        self.assertEqual(s["index"]["participants_source"], "input")
        self.assertEqual(session.meeting_time_source, "user")

    def test_nothing_changed_is_unchanged_and_still_returns_the_session(self):
        session = self.new_session()
        status, res = self.edit(session, 1, VALID_MINUTES_A, {"venue": ""})
        self.assertEqual(status, 200, res)
        self.assertTrue(res["unchanged"])
        self.assertIn("session", res)
        self.assertEqual(sorted(self.versions(session)[1]), [1])

    def test_echoed_inferred_title_is_not_turned_into_an_explicit_one(self):
        session = self.new_session(title_source="default")
        session.title = "회의"
        session._save_metadata()
        shown = meeting_info.current_value(session, "title")
        status, res = self.edit(session, 1, VALID_MINUTES_A, {"title": shown, "venue": "본사"})
        self.assertEqual(status, 200, res)
        self.assertNotEqual(res["session"]["title_source"], "explicit")

    def test_invalid_info_is_rejected_before_anything_changes(self):
        session = self.new_session()
        status, res = self.edit(session, 1, VALID_MINUTES_A.replace("A 결정을", "B 결정을"),
                                {"venue": "본사", "meeting_time": "99:00~"})
        self.assertEqual(status, 400, res)
        self.assertIn("meeting_time", res["error"])
        self.assertEqual(sorted(self.versions(session)[1]), [1])
        self.assertEqual(session.venue, "")
        status, res = self.edit(session, 1, VALID_MINUTES_A, "not an object")
        self.assertEqual(status, 400)

    def test_format_error_after_header_rewrite_changes_nothing(self):
        session = self.new_session()
        broken = "# 제목만\n\n본문 없음\n"
        status, res = self.edit(session, 1, broken, {"venue": "본사"})
        self.assertEqual(status, 422, res)
        self.assertEqual(session.venue, "")
        self.assertEqual(sorted(self.versions(session)[1]), [1])

    def test_stale_base_still_conflicts(self):
        session = self.new_session()
        self.edit(session, 1, VALID_MINUTES_A, {"venue": "본사"})
        status, res = self.edit(session, 1, VALID_MINUTES_A, {"venue": "별관"})
        self.assertEqual(status, 409, res)
        self.assertEqual(res["current_version"], 2)
        self.assertEqual(session.venue, "본사")

    def test_participants_cleared_with_an_empty_string(self):
        session = self.new_session()
        self.edit(session, 1, VALID_MINUTES_A, {"participants_text": "가 기관: 김가 팀장"})
        self.assertTrue(session.participants_raw_path.is_file())
        status, res = self.edit(session, 2, self.text(session, 2), {"participants_text": ""})
        self.assertEqual(status, 200, res)
        self.assertFalse(session.participants_raw_path.exists())

    def test_the_edit_save_without_info_behaves_as_before(self):
        session = self.new_session()
        status, res = self.edit(session, 1, VALID_MINUTES_A.replace("A 결정을", "C 결정을"))
        self.assertEqual(status, 200, res)
        self.assertEqual(res["version"], 2)
        self.assertFalse(res["info_changed"])
        self.assertEqual(session.meeting_time_source, "")


class InfoUndoTest(_Base):
    def ai_change(self, session, field="venue", before="화상회의", after="본사"):
        """A model-corrected value, as the harvest records it: info updated, header carries it."""
        session.venue = before
        text = VALID_MINUTES_A.replace("- 장소: 화상회의", f"- 장소: {after}")
        base = save_user_edit_version(session.session_dir, text, {"version": 1})
        session.minutes_current_version = base["version"]
        meeting_info.apply_info(session, {field: after}, source="ai")
        (entry,) = meeting_info.record_changes(session, [(field, before, after)], by="ai", version=1)
        session._save_metadata()
        return entry

    def undo(self, session, change_id, direction="undo"):
        return self.post("/api/meetings/info/undo",
                         {"session_id": session.session_id, "change_id": change_id, "direction": direction})

    def test_undo_then_redo_each_make_one_version(self):
        session = self.new_session()
        change = self.ai_change(session)
        before_versions = sorted(self.versions(session)[1])
        status, res = self.undo(session, change["id"])
        self.assertEqual(status, 200, res)
        self.assertEqual(res["version"], before_versions[-1] + 1)
        self.assertEqual(res["change"]["state"], "undone")
        self.assertEqual(session.venue, "화상회의")
        text = self.text(session, res["version"])
        self.assertIn("- 장소: 화상회의\n", text)
        _current, records = self.versions(session)
        record = records[res["version"]]
        self.assertEqual((record["origin"], record["stage"]), ("info_undo", "user_edited"))
        self.assertTrue(is_user_edit_record(record))
        self.assertEqual(next(c for c in res["session"]["info_changes"] if c["id"] == change["id"])["state"], "undone")

        status, res2 = self.undo(session, change["id"], "redo")
        self.assertEqual(status, 200, res2)
        self.assertEqual(res2["version"], res["version"] + 1)
        self.assertEqual(res2["change"]["state"], "applied")
        self.assertEqual(session.venue, "본사")
        self.assertIn("- 장소: 본사\n", self.text(session, res2["version"]))

    def test_conflict_when_the_value_was_changed_since(self):
        session = self.new_session()
        change = self.ai_change(session)
        session.venue = "사람이 고친 곳"
        session._save_metadata()
        count = len(self.versions(session)[1])
        status, res = self.undo(session, change["id"])
        self.assertEqual(status, 409, res)
        self.assertEqual(res["block"], "info-changed")
        self.assertEqual(len(self.versions(session)[1]), count)
        self.assertEqual(session.venue, "사람이 고친 곳")
        self.assertEqual(session.info_changes[-1]["state"], "applied")

    def test_redo_before_undo_and_double_undo_are_refused(self):
        session = self.new_session()
        change = self.ai_change(session)
        status, res = self.undo(session, change["id"], "redo")
        self.assertEqual((status, res["block"]), (409, "info-changed"))
        self.assertEqual(self.undo(session, change["id"])[0], 200)
        status, res = self.undo(session, change["id"])
        self.assertEqual((status, res["block"]), (409, "info-changed"))

    def test_bad_requests(self):
        session = self.new_session()
        change = self.ai_change(session)
        self.assertEqual(self.undo(session, "nope")[0], 404)
        self.assertEqual(self.undo(session, change["id"], "sideways")[0], 400)
        status, _ = self.post("/api/meetings/info/undo", {"session_id": "no/such", "change_id": "x", "direction": "undo"})
        self.assertEqual(status, 400)

    def test_refused_while_a_minutes_job_is_running(self):
        session = self.new_session()
        change = self.ai_change(session)
        with mock.patch.object(self.backend.job_store, "find_active", return_value={"stage": "authoring", "job_id": "j1"}):
            status, res = self.undo(session, change["id"])
        self.assertEqual((status, res["block"]), (409, "job-active"))
        self.assertEqual(session.venue, "본사")

    def test_csrf_guard_covers_the_new_route(self):
        session = self.new_session()
        change = self.ai_change(session)
        payload = {"session_id": session.session_id, "change_id": change["id"], "direction": "undo"}
        status, _ = self.post("/api/meetings/info/undo", payload, {"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        status, _ = self.post("/api/meetings/info/undo", payload,
                              {**HEADERS, "Origin": "http://evil.example.com"})
        self.assertEqual(status, 403)
        self.assertEqual(session.venue, "본사")
        self.assertIn("/api/meetings/info/undo", web._MEET_POST_ROUTES)

    def test_wiki_gate_accepts_an_undo_version(self):
        from realminute import publish
        session = self.new_session()
        change = self.ai_change(session)
        status, res = self.undo(session, change["id"])
        self.assertEqual(status, 200, res)
        meta = json.loads((session.session_dir / "minutes" / f"v{res['version']}" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["origin"], "info_undo")
        self.assertEqual(meta["stage"], "user_edited")
        self.assertEqual(meta["trace"]["user_edit"]["base_version"], res["base_version"])
        built = publish.build_snapshot(
            session.session_dir, session.session_id, res["version"], "record", "일반 회의")
        self.assertTrue(built["ok"], built)
        snapshot = built["snapshot"]
        self.assertEqual(publish.check_eligibility(session.session_dir, snapshot), (True, [], "ok"))

        ok, reasons, verdict = publish.check_eligibility(
            session.session_dir, {**snapshot, "sha256": "0" * 64})
        self.assertFalse(ok)
        self.assertTrue(reasons)
        self.assertEqual(verdict, "fail")

        meta["needs_confirmation"] = ["Synthetic unresolved question"]
        meta_path = session.session_dir / "minutes" / f"v{res['version']}" / "meta.json"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        ok, reasons, verdict = publish.check_eligibility(session.session_dir, snapshot)
        self.assertFalse(ok)
        self.assertIn("판본에 확인 필요 항목이 남아 있습니다.", reasons)
        self.assertEqual(verdict, "block")


class HwpxVariantTest(_Base):
    EXTERNAL = (
        "# 외부 제출 회의\n-테스트 사업\n\n2026-09-13. 테스트 작성;\n\n"
        "## 회의 개요\n- 목적: 협의\n- 일시: 2026-09-12 10:00~10:30\n- 장소: 화상회의\n"
        "- 참석자:\n  - 테스트 기관: 홍길동 본부장\n\n"
        "## 주요 결정사항 및 합의사항\n- 협력 사안 합의\n"
    )

    def setUp(self):
        self.session = self.new_session()
        vdir = self.session.session_dir / "minutes" / "v1"
        (vdir / "v1-e.md").write_text(self.EXTERNAL, encoding="utf-8")
        index_path = self.session.session_dir / "minutes" / "index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        index["versions"][0]["files"] = [{"name": "minutes.md", "kind": "main"},
                                         {"name": "v1-e.md", "kind": "external"}]
        index_path.write_text(json.dumps(index), encoding="utf-8")
        self.root = Path(self.tmp.name) / "host-root"
        (self.root / ".agents" / "tools").mkdir(parents=True, exist_ok=True)
        (self.root / ".agents" / "tools" / "render_hwpx.py").write_text("# stand-in\n", encoding="utf-8")
        self.inputs = []

        def fake_run(cmd, **kw):
            self.inputs.append(Path(cmd[2]).read_text(encoding="utf-8"))
            Path(cmd[cmd.index("--output") + 1]).write_bytes(b"PK\x03\x04 synthetic")
            Path(cmd[cmd.index("--plan-out") + 1]).write_text(json.dumps({"status": "ok"}), encoding="utf-8")
            return mock.Mock(returncode=0, stdout="ok", stderr="")

        tpl = Path(self.tmp.name) / "tpl.hwpx"
        patches = [
            mock.patch.object(web, "REPO_ROOT", self.root),
            mock.patch.object(web, "meeting_photos", mock.Mock(photo_paths=lambda _d: [])),
            mock.patch.object(web.MeetingsHandlerMixin, "_meet_hwpx_template_paths", return_value=(tpl, tpl)),
            mock.patch.object(web.subprocess, "run", side_effect=fake_run),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def render(self, **extra):
        return self.post("/api/meetings/hwpx/render", {"session_id": self.session.session_id, **extra})

    def test_default_is_main_and_unchanged(self):
        status, res = self.render()
        self.assertEqual(status, 200, res)
        self.assertEqual((res["ok"], res["variant"], res["file"]), (True, "main", "meeting_public_kr_v3.hwpx"))
        self.assertEqual(self.inputs[-1], VALID_MINUTES_A)

    def test_external_renders_the_e_file_with_the_info_header_and_its_own_cache(self):
        meeting_info.apply_info(self.session, {"venue": "본사 3층", "meeting_time": "13:00~14:00"}, source="user")
        status, res = self.render(variant="external")
        self.assertEqual(status, 200, res)
        self.assertEqual((res["variant"], res["file"], res["cached"]), ("external", "meeting_public_kr_v3.external.hwpx", False))
        self.assertIn("- 장소: 본사 3층\n", self.inputs[-1])
        self.assertIn("2026-09-12 13:00~14:00", self.inputs[-1])
        self.assertIn("협력 사안 합의", self.inputs[-1])
        self.assertIn("화상회의", (self.session.session_dir / "minutes" / "v1" / "v1-e.md").read_text(encoding="utf-8"))
        calls = len(self.inputs)
        status, again = self.render(variant="external")
        self.assertTrue(again["cached"])
        self.assertEqual(len(self.inputs), calls)
        # the main variant has a separate cache
        status, main = self.render(variant="main")
        self.assertFalse(main["cached"])
        self.assertEqual(main["variant"], "main")

    def test_a_changed_info_value_invalidates_the_external_cache(self):
        self.render(variant="external")
        calls = len(self.inputs)
        meeting_info.apply_info(self.session, {"venue": "별관"}, source="user")
        status, res = self.render(variant="external")
        self.assertEqual(status, 200, res)
        self.assertFalse(res["cached"])
        self.assertEqual(len(self.inputs), calls + 1)
        self.assertIn("- 장소: 별관\n", self.inputs[-1])

    def test_external_without_an_e_file_is_404(self):
        (self.session.session_dir / "minutes" / "v1" / "v1-e.md").unlink()
        status, res = self.render(variant="external")
        self.assertEqual(status, 404, res)
        self.assertEqual(res["variant"], "external")

    def test_external_compare_skips_invalid_version_rows(self):
        from urllib.parse import quote

        index_path = self.session.session_dir / "minutes" / "index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        record = index["versions"][0]
        for invalid in (None, "Synthetic invalid row", [], 42):
            with self.subTest(invalid=invalid):
                index["versions"] = [invalid, record]
                index_path.write_text(json.dumps(index), encoding="utf-8")
                status, res = self.get(
                    f"/api/meetings/compare?session_id={quote(self.session.session_id)}&version=1")
                self.assertEqual(status, 200, res)
                self.assertEqual(res["external"], self.EXTERNAL)

    def test_external_render_without_a_matching_record_is_404(self):
        index_path = self.session.session_dir / "minutes" / "index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        index["versions"] = [None, {}, "Synthetic invalid row"]
        index_path.write_text(json.dumps(index), encoding="utf-8")
        status, res = self.render(variant="external")
        self.assertEqual(status, 404, res)
        self.assertEqual(res["variant"], "external")
        self.assertEqual(self.inputs, [])

    def test_unknown_variant_is_400(self):
        self.assertEqual(self.render(variant="both")[0], 400)

    def test_status_and_download_follow_the_variant(self):
        from urllib.parse import quote
        sid = quote(self.session.session_id)
        self.render(variant="external")
        status, res = self.get(f"/api/meetings/hwpx/status?session_id={sid}&variant=external")
        self.assertEqual((status, res["variant"]), (200, "external"))
        self.assertTrue(any(r["exists"] and r["variant"] == "external" for r in res["renders"]))
        status, res = self.get(f"/api/meetings/hwpx/status?session_id={sid}")
        self.assertEqual(res["variant"], "main")
        self.assertFalse(any(r["exists"] for r in res["renders"]))
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=30)
        conn.request("GET", f"/api/meetings/hwpx/download?session_id={sid}&variant=external")
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertIn("_external.hwpx", resp.getheader("Content-Disposition"))
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=30)
        conn.request("GET", f"/api/meetings/hwpx/download?session_id={sid}")
        resp = conn.getresponse()
        resp.read()
        conn.close()
        self.assertEqual(resp.status, 404)


if __name__ == "__main__":
    unittest.main()


class RecordingEditTest(_Base):
    def test_shared_decisions_preserve_details_across_topics(self):
        from realminute import job
        from realminute.recording import SessionManager
        from realminute.recording.meeting_paths import session_meeting_meta
        from realminute.text_runner import TextRunner

        header = "# 진행 점검\n## 회의 개요\n- 목적: 업무 확인\n## 주요 결정사항 및 합의사항\n"
        first = "가나 씨가 4월 12일까지 자료를 배포합니다."
        distribution = f"- 합의한 결정: 자료 배포 결정\n- {first}\n"
        for owner, date, prefix, reverse in (("다라", "4월 12일", "", False),
                                             ("가나", "5월 10일", "참석자: ", True),
                                             ("가나", "4월 12일", "참석자: ", False)):
            with self.subTest(owner=owner, date=date):
                manager = self.backend.session_manager
                session = manager.create_session(title="진행 점검", status="completed")
                transcript = (f"자료 배포를 결정했습니다.\n{first}\n보고서 제출을 결정했습니다.\n"
                              f"{owner} 씨가 {date}까지 보고서를 제출합니다.")
                session.bundle_path.write_text(transcript, encoding="utf-8")
                report = f"- 합의한 결정: 보고서 제출 결정\n- {prefix}담당자는 {owner}입니다.\n- 기하는 {date}입니다.\n"
                answer = header + (report + distribution if reverse else distribution + report)
                runner = TextRunner(lambda *_: answer)
                args = session.bundle_path, session_meeting_meta(session), session.session_dir
                for version in (1, 2):
                    result = runner.draft(*args) if version == 1 else runner.review(
                        *args, base_version=1, memo="", participants="")
                    self.assertTrue(result["ok"], result)
                    self.assertTrue(job.register_skill_outputs(session.session_dir, result["output_files"], {}, None))
                    self.assertEqual(self.text(session, version), answer)
                edited = answer + "- 참석자: 담당자는 가나입니다.\n"
                self.save_and_reopen(session, 2, edited, {"venue": "본관"})
                self.backend.session_manager = SessionManager(manager.base_dir)
                status, opened = self.get(f"/api/meetings/minutes?session_id={quote(session.session_id)}")
                self.assertEqual((status, opened["version"], opened["minutes"]), (200, 3, edited))

    def test_decision_cleanup_requires_unambiguous_scope(self):
        from realminute.text_runner import _restore_summary

        action = "가나 씨가 4월 12일까지 자료를 배포합니다."
        transcript = f"자료 배포를 결정했습니다.\n{action}"
        both = transcript + "\n보고서 제출을 결정했습니다.\n가나 씨가 4월 12일까지 보고서를 제출합니다."
        shared = "## 주요 결정사항 및 합의사항\n"
        details = "- 참석자: 담당자는 가나입니다.\n- 기하는 4월 12일입니다.\n"
        assignment = f"- {action}\n"
        for source, body in ((both, shared + details + assignment),
                             (transcript, shared + assignment + "- 보고서 제출 결정\n" + details),
                             (transcript, shared + "- 결정: 보고서 제출 결정\n" + details + assignment)):
            self.assertEqual(_restore_summary(body, source, auto_title=False), body)
        report = "## 보고서 제출\n" + details
        scoped = "## 자료 배포\n" + details + assignment + report
        self.assertEqual(_restore_summary(scoped, both, auto_title=False), "## 자료 배포\n" + assignment + report)

    def test_preserve_unconfirmed_or_existing_decision_details(self):
        from realminute.text_runner import _restore_summary

        action = "이하나 씨가 7월 2일까지 자료를 배포합니다."
        transcript = f"자료 배포를 결정했습니다.\n{action}"
        details = "- 참석자: 담당자는 이하나입니다.\n- 기하는 7월 2일입니다.\n"
        summary = "## 자료 배포\n" + details
        full = summary + f"- {action}\n"
        for body in (summary, summary + f'- "{action}"\n', summary + f"## 기타\n- {action}\n",
                     full.replace("7월 2일입니다", "7월 3일입니다").replace("이하나입니다", "박지수입니다"),
                     "## 자료 배포\n- " + action + "\n### 발언\n" + details):
            self.assertEqual(_restore_summary(body, transcript, auto_title=False), body)
        self.assertEqual(_restore_summary(full, transcript, auto_title=False, previous=full), full)
        cancelled = transcript + "\n자료 배포를 취소합니다."
        self.assertEqual(_restore_summary(full, cancelled, auto_title=False), full)

    def test_generated_decision_details_through_review_and_edit(self):
        from realminute import job
        from realminute.recording import SessionManager
        from realminute.recording.meeting_paths import session_meeting_meta
        from realminute.text_runner import TextRunner

        for owner, date, label in (("김민수", "3월 15일", "기하는"), ("이하나", "7월 2일", "마가는"),
                                   ("박지수", "5월 9일", "기한은")):
            with self.subTest(owner=owner):
                manager = self.backend.session_manager
                session = manager.create_session(title="회의", status="completed", time_zone="Asia/Seoul",
                                                 recording_started_at="2026-12-30T18:00:52+09:00")
                session.duration_seconds = 95.82
                decision = "오늘 회의에서 신제품 출시를 결정했습니다."
                person = f"담당자는 {owner}입니다."
                field = f"{label} {date}입니다."
                action = f"{owner} 씨가 {date}까지 신제품을 출시합니다."
                bundle = "## [상세 전사 세그먼트]\n" + "".join(
                    f"\n**[spk_1] 00:0{i} ~ 00:0{i+1}**\n{line}\n"
                    for i, line in enumerate((decision, person, field, action)))
                session.bundle_path.write_text(bundle, encoding="utf-8")
                start = ("# 신제품 출시 협의\n\n## 회의 개요\n- 목적: 신제품 출시 결정\n"
                         "- 일시: 18:00~18:02 (녹음 기준 추정)\n\n## 주요 결정사항 및 합의사항\n"
                         f"- 합의한 결정: {decision}\n")
                normal = label == "기한은"
                details = f"- 참석자: {person}\n- {field}\n"
                keep = f"- 참석자: {owner}\n- {field}\n" if normal else ""
                end = f"- {action}\n"
                if label.startswith("마"):
                    end += f'### 발언\n- "{field}"\n- "참석자: {person}"\n'
                answer = start + (keep if normal else details) + end
                runner = TextRunner(lambda *_: answer)
                args = session.bundle_path, session_meeting_meta(session), session.session_dir
                views = []
                for version in (1, 2):
                    options = dict(memo=f"참석자: {owner}" if normal else "", participants="")
                    result = (runner.draft(*args, **options) if version == 1 else
                              runner.review(*args, base_version=1, **options))
                    self.assertTrue(result["ok"], result)
                    self.assertTrue(job.register_skill_outputs(session.session_dir, result["output_files"], {}, None))
                    path = f"/api/meetings/minutes?session_id={quote(session.session_id)}"
                    status, opened = self.get(path)
                    self.assertEqual((status, opened["version"]), (200, version))
                    self.assertEqual(opened["info"]["meeting_time"], "18:00~18:02")
                    views.append(opened["minutes"].strip())
                edit = "\n## 사용자 메모\n" + details
                saved = self.save_and_reopen(session, 2, views[-1] + edit, opened["info"])
                self.backend.session_manager = SessionManager(manager.base_dir)
                status, reopened = self.get(path)
                self.assertEqual((status, reopened["version"], reopened["minutes"]), (200, 3, saved["minutes"]))
                self.assertEqual(session.bundle_path.read_text(encoding="utf-8"), bundle)
                expected = (start + keep + end).strip()
                self.assertEqual(views + [reopened["minutes"].strip()], [expected, expected, expected + edit.rstrip()])

    def test_missing_clock_and_quote_only_assignment(self):
        from realminute import job
        from realminute.recording.meeting_paths import session_meeting_meta
        from realminute.text_runner import TextRunner

        session = self.backend.session_manager.create_session(
            title="회의", status="completed", recording_started_at="2026-12-30T18:00:52+09:00",
            time_zone="Asia/Seoul")
        session.duration_seconds = 95.82
        decision = "오늘 회의에서 자료 배포를 결정했습니다."
        action = "이하나 씨가 4월 12일까지 자료를 배포합니다."
        session.bundle_path.write_text(f"{decision}\n{action}", encoding="utf-8")
        quotes = f'### 발언\n- **[spk_1]** 00:00: "{decision}"\n- **[spk_1]** 00:05: "{action}"\n'
        answer = ("# 회의 주제\n회의\n\n## 회의 개요\n- 목적: 자료 배포 결정\n- 참석자: 이하나\n"
                  "## 주요 결정사항 및 합의사항\n- 합의한 결정: 자료 배포 결정\n" + quotes)
        runner = TextRunner(lambda *_: answer)
        args = (session.bundle_path, session_meeting_meta(session), session.session_dir)
        for version in (1, 2):
            options = {"memo": "", "participants": ""}
            result = runner.draft(*args, **options) if version == 1 else runner.review(*args, base_version=1, **options)
            self.assertTrue(result["ok"], result)
            self.assertTrue(job.register_skill_outputs(session.session_dir, result["output_files"], {}, None))
            status, opened = self.get(f"/api/meetings/minutes?session_id={quote(session.session_id)}")
            self.assertEqual(status, 200, opened)
            self.assertEqual(opened["version"], version)
            self.assertEqual(opened["info"]["meeting_time"], "18:00~18:02")
            self.assertEqual(opened["info"]["participants_text"], "")
            self.assertIn("자료 배포", opened["info"]["title"])
            body = opened["minutes"]
            self.assertIn("- 일시: 18:00~18:02 (녹음 기준 추정)", body)
            self.assertIn(quotes, body)
            self.assertIn(action, body.partition("### 발언")[0])
        edited = self.save_and_reopen(session, 2, body + "\n편집 확인\n", opened["info"])
        self.assertEqual(edited["minutes"].strip(), (body + "\n편집 확인").strip())
        self.assertEqual(session.meeting_time_source, "recording")
        self.assertEqual(edited["info"]["meeting_time"], "18:00~18:02")
        fixed = self.save_and_reopen(session, 3, edited["minutes"], {"meeting_time": "17:00~18:00"})
        self.assertIn("- 일시: 17:00~18:00", fixed["minutes"])
        self.assertNotIn("추정", fixed["minutes"])
        empty = self.save_and_reopen(session, 4, fixed["minutes"], {"meeting_time": ""})
        self.assertEqual(empty["info"]["meeting_time"], "")
        self.assertNotIn("17:00", empty["minutes"])
        reset = self.save_and_reopen(session, 5, empty["minutes"], {"meeting_time": "09:00~"})
        self.assertIn("- 일시: 09:00~", reset["minutes"])

    def test_explicit_selection_of_schedule_suggestion(self):
        session = self.new_session(recording_started_at="2026-09-12T10:00:00+09:00")
        session.duration_seconds = 95.82
        body = VALID_MINUTES_A.replace("10:00~10:30", "10:00~10:02 (녹음 기준 추정)")
        status, saved = self.post("/api/meetings/minutes/edit", {
            "session_id": session.session_id, "base_version": 1, "minutes": body,
            "info_base": {"meeting_time": "10:00~10:02"}, "info": {"meeting_time": "10:00~10:30"}})
        self.assertEqual(status, 200, saved)
        self.assertEqual(session.meeting_time_source, "user")
        self.assertEqual(saved["info"]["meeting_time"], "10:00~10:30")
        self.assertIn("- 일시: 2026-09-12 10:00~10:30\n", self.text(session, 2))

    def test_summary_requires_matching_evidence(self):
        from realminute.text_runner import _restore_summary

        action = "이하나 씨가 4월 12일까지 자료를 배포합니다."
        body = ('# 회의 주제\n## 회의 개요\n- 목적: 자료 배포 결정\n## 주요 내용\n'
                f'- 발언:\n  - **[spk_1]** 00:10: "{action}"\n')
        self.assertEqual(_restore_summary(body, action.replace("12일", "13일"), auto_title=True), body)
        evidence = f"자료 배포를 결정했습니다.\n{action}"
        restored = _restore_summary(body, evidence, auto_title=False)
        self.assertTrue(restored.startswith("# 회의 주제\n"))
        self.assertIn(f"- 후속 업무: {action}", restored)
        self.assertEqual(_restore_summary(restored, evidence, auto_title=False), restored)
        negative = action.replace("배포합니다", "배포하지 못합니다")
        self.assertEqual(_restore_summary(body.replace(action, negative), negative, auto_title=True),
                         body.replace(action, negative))

    def test_assignment_scope_through_review_and_save(self):
        from realminute import job
        from realminute.recording.meeting_paths import session_meeting_meta
        from realminute.text_runner import TextRunner

        first = "가나 씨가 4월 12일까지 자료를 배포합니다."
        second = "다라 씨가 5월 15일까지 보고서를 제출합니다."
        decision = "자료 배포를 결정했습니다."
        other = "보고서 제출을 결정했습니다."
        header = "# 진행 점검\n## 회의 개요\n- 목적: 자료 배포 결정\n## 자료 배포\n"
        quote = f'### 발언\n- "{first}"\n'
        report = f'### 발언\n- "{second}"\n'
        summary = "- 자료 배포 (담당 가나, 기한 4월 12일)\n"
        assigned = f"- 후속 업무: {first}\n"
        assignment = f"- 후속 업무: {second}\n"
        multiline = "- 할 일: 자료 배포\n  - 담당: 이하나\n  - 기한: 4/12\n"
        existing = multiline + quote.replace("가나", "이하나")
        separate = quote.replace("가나", "이하나") + "## 할 일\n" + multiline.replace("  -", "-")
        both = first.replace("가나", "이하나") + "\n" + other + "\n" + second
        left = quote.replace("가나", "이하나")
        right = "## 보고서 제출\n" + report
        kept = "## 보고서 제출\n" + assignment + report
        cases = []
        for change in ("자료 배포와 보고서 제출 모두 보류합니다.", "자료 배포와 보고서 제출을 모두 취소합니다.",
                       "자료 배포 외 나머지도 전부 취소합니다.", "앞서 정한 업무를 정정하겠습니다."):
            cases.append((both + "\n" + change, left + right, left + right))
        for change in ("자료 배포를 취소합니다.", "자료 배포 기한을 4월 20일로 정정합니다.",
                       "이하나 씨가 4월 20일까지 자료를 배포합니다."):
            cases.append((both + "\n" + change + "\n감사합니다.", left + right, left + kept))
        third = "마바 씨가 6월 10일까지 안내문을 게시합니다."
        notice = f'## 안내문 게시\n### 발언\n- "{third}"\n'
        three = both + "\n안내문 게시를 결정했습니다.\n" + third
        cases.append((three + "\n자료 배포 및 안내문 게시만 보류합니다.", left + right + notice,
                      left + kept + notice))
        cases.append((three + "\n자료 배포와 보고서 제출 모두 보류합니다.", left + right + notice,
                      left + right + notice.replace("### 발언", f"- 후속 업무: {third}\n### 발언")))
        cases.append((both + "\n보고서 제출만 보류합니다.", existing + right, existing + right))
        cases.append((both + "\n자료 배포와 보고서 제출을 모두 취소합니다.", existing + right, existing + right))
        cases.append((both + "\n자료 배포와 나머지 업무를 취소합니다.", left + right, left + right))
        for followup in ("방금 배포 건은 취소합니다.", "결론은 다음 회의까지 유보합니다.", "배포하지 아니합니다."):
            cases.append((first + "\n" + followup, quote, quote))
        negative = first.replace("배포합니다", "배포하지 아니합니다")
        denied = quote.replace(first, negative)
        cases.extend([
            (negative, denied, denied),
            ("다음 업무는 잠정 보류입니다.\n" + first, quote, quote),
            ("취소된 기존 문구를 읽겠습니다.\n" + first, quote, quote),
            (first.replace("가나", "이하나"), existing, existing),
            (first.replace("가나", "이하나"), separate, separate),
            (first, "- 최종 결정: 잠정 보류\n" + quote, "- 최종 결정: 잠정 보류\n" + quote),
            (first + "\n" + other + "\n" + second + "\n자료 배포는 보류합니다.",
             quote + right, quote + kept),
            (first + "\n" + other + "\n" + second + "\n둘 다 진행하지 않습니다.",
             quote + "## 보고서 제출\n" + report, quote + "## 보고서 제출\n" + report),
            (first + "\n감사합니다.", quote, assigned + quote),
            (first + "\n" + other + "\n" + second + "\n감사합니다.", quote + "## 보고서 제출\n" + report,
             assigned + quote + "## 보고서 제출\n" + assignment + report),
            (first, summary + quote, summary + quote),
            (first + "\n" + other + "\n" + second, quote + "## 보고서 제출\n" + report,
             assigned + quote + "## 보고서 제출\n" + assignment + report),
            (first + "\n" + other + "\n" + second, quote + "## 기타\n" + report,
             assigned + quote + "## 기타\n" + report),
            (first + "\n" + other + "\n" + second, summary + quote + "## 보고서 제출\n" + report,
             summary + quote + "## 보고서 제출\n" + assignment + report),
        ])
        for speech, original, expected in cases:
            with self.subTest(speech=speech, original=original):
                session = self.backend.session_manager.create_session(title="진행 점검", status="completed")
                session.bundle_path.write_text(decision + "\n" + speech, encoding="utf-8")
                runner = TextRunner(lambda *_: header + original)
                args = (session.bundle_path, session_meeting_meta(session), session.session_dir)
                for version in (1, 2):
                    result = runner.draft(*args) if version == 1 else runner.review(
                        *args, base_version=1, memo="", participants="")
                    self.assertTrue(result["ok"], result)
                    self.assertTrue(job.register_skill_outputs(session.session_dir, result["output_files"], {}, None))
                    self.assertEqual(self.text(session, version), header + expected)
                body = header + expected + "\n편집 확인\n"
                edited = self.save_and_reopen(session, 2, body, {"venue": "본관"})
                self.assertEqual(edited["minutes"], body)
                self.assertEqual(edited["info"]["participants_text"], "")

    def test_legacy_save_without_baseline_repeats_suggestion(self):
        session = self.new_session(recording_started_at="2026-09-12T10:00:00+09:00")
        session.duration_seconds = 95.82
        body = VALID_MINUTES_A.replace("10:00~10:30", "10:00~10:02 (녹음 기준 추정)")
        opened = self.save_and_reopen(session, 1, body, {"venue": "별관", "meeting_time": "10:00~10:30"})
        self.assertEqual(session.meeting_time_source, "recording")
        self.assertEqual(opened["info"]["meeting_time"], "10:00~10:02")
        self.assertIn("10:00~10:02 (녹음 기준 추정)", opened["minutes"])
        fixed = self.save_and_reopen(session, 2, opened["minutes"], {"meeting_time": "10:00~10:30"})
        self.assertEqual(session.meeting_time_source, "user")
        self.assertEqual(fixed["info"]["meeting_time"], "10:00~10:30")

    def test_unrelated_edit_does_not_confirm_repeated_defaults(self):
        session = self.new_session(recording_started_at="2026-12-23T18:00:00+09:00")
        session.save_participants_text("개발팀: 김민수 담당")
        session.participants_status = "planned"
        body = VALID_MINUTES_A.replace("10:00~10:30", "18:00~18:01 (녹음 기준 추정)").replace(
            "  - 테스트 기관: 홍길동 본부장\n", "")
        status, result = self.post("/api/meetings/minutes/edit", {
            "session_id": session.session_id, "base_version": 1, "minutes": body,
            "info": {"venue": "별관", "meeting_time": session.meeting_time,
                     "participants_text": "개발팀: 김민수 담당"}})
        self.assertEqual(status, 200, result)
        self.assertEqual(session.meeting_time_source, "recording")
        self.assertEqual(session.participants_status, "planned")
        saved = self.text(session, 2)
        self.assertIn("18:00~18:01 (녹음 기준 추정)", saved)
        self.assertNotIn("김민수", saved)

    def test_clear_recording_clock_round_trip(self):
        session = self.new_session(recording_started_at="2026-09-12T10:00:00+09:00")
        body = VALID_MINUTES_A.replace("10:00~10:30", "10:00~10:01 (녹음 기준 추정)")
        status, result = self.post("/api/meetings/minutes/edit", {
            "session_id": session.session_id, "base_version": 1, "minutes": body,
            "info": {"meeting_time": ""}})
        self.assertEqual(status, 200, result)
        status, reopened = self.get(f"/api/meetings/minutes?session_id={quote(session.session_id)}")
        self.assertEqual(status, 200, reopened)
        self.assertEqual(session.meeting_time_source, "user")
        self.assertEqual(reopened["info"]["meeting_time"], "")
        self.assertEqual(reopened["minutes"], self.text(session, 2))
        self.assertIn("- 일시: 2026-09-12\n", reopened["minutes"])
        self.assertNotIn("추정", reopened["minutes"])

    def test_roster_without_tasks(self):
        first, middle, last = "개발팀: 이하나", "영업팀: 박지수", "지원팀: 김민수"
        new = "개발팀: 이두리"
        for original, edited in (
            ([first, middle], [first, new]),
            ([first, middle, last], [new, middle, last]),
            ([first, middle, last], [first, new, last]),
            ([first, middle], [first, middle, last]),
            ([first, middle, last], [first, last]),
            ([first, middle, last], [first, last, middle]),
        ):
            for simultaneous in (False, True):
                with self.subTest(edited=edited, simultaneous=simultaneous):
                    self.check_clean_roster(original, edited, simultaneous, replace=True)

    def test_roster_without_tasks_direct_clear(self):
        self.check_clean_roster(["개발팀: 이하나", "영업팀: 박지수"], ["개발팀: 이하나", "개발팀: 이두리"],
                                False, replace=False)

    def test_roster_without_tasks_saved_input(self):
        self.check_clean_roster(["개발팀: 이하나", "영업팀: 박지수"], ["개발팀: 이하나", "개발팀: 이두리"],
                                False, replace=False, raw=True)

    def test_roster_task_boundary_edits(self):
        first, middle, last = "개발팀: 이하나", "영업팀: 박지수", "지원팀: 강두리"
        new = "개발팀: 이두리"
        for original, edited in (
            ([first, middle], [first, new]),
            ([first, middle, last], [new, middle, last]),
            ([first, middle, last], [first, new, last]),
        ):
            for task in (True, False):
                for raw in (False, True):
                    for simultaneous in (False, True):
                        with self.subTest(edited=edited, task=task, raw=raw, simultaneous=simultaneous):
                            self.check_clean_roster(original, edited, simultaneous, replace=True, raw=raw, task=task)

    def test_roster_unreadable_or_missing_is_not_a_clear(self):
        from realminute.recording.inputs import roster_signature

        original = "개발팀: 이하나"
        for replacement, raw in (("", original), ("- 참석자:\n  - 확인 중\n", original),
                                 ("- 참석자:\n", "영업팀: 박지수")):
            with self.subTest(replacement=replacement, raw=raw):
                session = self.backend.session_manager.create_session(title="합성 회의", status="completed")
                base = VALID_MINUTES_A.replace("테스트 기관: 홍길동 본부장", original)
                signed = roster_signature([{"raw": original}])
                saved = save_user_edit_version(session.session_dir, base, {
                    "version": 0, "edited_roster_sha256": signed["roster_sha256"]})
                session.minutes_current_version = saved["version"]
                session.save_participants_text(raw)
                session._save_metadata()
                body = base.replace(f"- 참석자:\n  - {original}\n", replacement)
                status, result = self.post("/api/meetings/minutes/edit", {
                    "session_id": session.session_id, "base_version": saved["version"], "minutes": body})
                self.assertEqual(status, 200, result)
                self.assertEqual(self.text(session, result["version"]), body)
                self.assertEqual(meeting_info.effective_participants_text(session), raw)

    def test_roster_body_clear(self):
        for raw in (True, False):
            for task in (False, True):
                for simultaneous in (False, True):
                    with self.subTest(task=task, raw=raw, simultaneous=simultaneous):
                        self.check_clean_roster(["개발팀: 이하나", "영업팀: 박지수"], [], simultaneous,
                                                replace=False, raw=raw, task=task)

    def test_roster_changed_task_title(self):
        self.check_changed_task("최지우 본부장")

    def test_roster_changed_task_description(self):
        self.check_changed_task("최지우 일정 검토")

    def test_roster_changed_task_name(self):
        self.check_changed_task("최지우")

    def test_roster_changed_task_name_clear(self):
        self.check_clean_roster(["개발팀: 이하나", "영업팀: 박지수"], [], False, replace=False,
                                raw=True, task=True, new_task="최지우")

    def check_changed_task(self, new_task):
        for raw in (False, True):
            for simultaneous in (False, True):
                for clear in (False, True):
                    edited = [] if clear else ["개발팀: 이하나", "개발팀: 이두리"]
                    with self.subTest(raw=raw, simultaneous=simultaneous, clear=clear):
                        self.check_clean_roster(["개발팀: 이하나", "영업팀: 박지수"], edited, simultaneous,
                                                replace=not clear, raw=raw, task=True, new_task=new_task)

    def test_roster_non_attendee_content(self):
        self.check_non_attendees(["불참자: 김민수", "업무: 홍길동"],
                                 ["불참자: 최지우 본부장", "업무: 강두리 일정 검토"])

    def test_roster_non_attendee_later_task(self):
        self.check_non_attendees(["불참자: 김민수", "업무: 홍길동"],
                                 ["불참자: 김민수", "업무: 강두리 일정 검토"])

    def test_roster_non_attendee_protects_later_rows(self):
        self.check_non_attendees(["불참자: 김민수", "개발팀: 홍길동 본부장"],
                                 ["담당자：강두리", "개발팀: 최지우 본부장", "참고: 별도 확인"])

    def test_roster_non_attendee_order(self):
        absent, task = "불참자: 김민수", "업무: 홍길동"
        for before, after in (([absent, task], [task, absent]), ([task], [absent, task]),
                              ([absent, task], [task]), ([absent], [task, absent]),
                              ([task, absent], [absent]), ([], [absent, task]), ([task, absent], [])):
            self.check_non_attendees(before, after)

    def check_non_attendees(self, before, after):
        for raw in (False, True):
            for simultaneous in (False, True):
                for clear in (False, True):
                    with self.subTest(before=before, after=after, raw=raw, simultaneous=simultaneous, clear=clear):
                        edited = [] if clear else ["개발팀: 이하나", "개발팀: 이두리"]
                        self.check_clean_roster(["개발팀: 이하나", "영업팀: 박지수"], edited, simultaneous,
                                                replace=not clear, raw=raw, tails=(before, after))

    def check_clean_roster(self, original, edited, simultaneous, *, replace, raw=False, task=False, new_task=None,
                           tails=None):
        with tempfile.TemporaryDirectory(dir=self.tmp.name) as folder:
            backend = RecordingServer("127.0.0.1", 0, Path(folder) / "recordings", bind=False)
            with mock.patch.object(web, "_MEET_BACKEND", backend), mock.patch.object(self, "backend", backend):
                self.check_roster_versions(original, edited, simultaneous, replace, raw, task, new_task, tails)

    def check_roster_versions(self, original, edited, simultaneous, replace, raw, task, new_task, tails):
        from realminute.recording import SessionManager
        from realminute.recording.inputs import roster_signature, saved_roster

        manager = self.backend.session_manager
        if tails is None:
            note = ["참고: 일정은 별도 협의"] if new_task else []
            tails = (["업무: 김민수"] + note, [f"업무: {new_task or '김민수'}"] + note) if task else ([], [])
        tail = tails[0]
        session = manager.create_session(title="합성 회의", status="completed")
        sid = session.session_id

        def document(people):
            return VALID_MINUTES_A.replace("  - 테스트 기관: 홍길동 본부장\n",
                                           "".join(f"  - {line}\n" for line in [*people, *tail]))

        signature = roster_signature([{"raw": person} for person in original])
        saved = save_user_edit_version(session.session_dir, document(original), {
            "version": 0, "edited_roster_sha256": signature["roster_sha256"]})
        session.minutes_current_version = saved["version"]
        if raw:
            session.save_participants_text("\n".join(original))
        session._save_metadata()
        tail = tails[1]

        def check(version, people):
            self.backend.session_manager = SessionManager(manager.base_dir)
            status, opened = self.get(f"/api/meetings/minutes?session_id={quote(sid)}")
            self.assertEqual(status, 200)
            self.assertEqual((opened["version"], opened["minutes"]), (version, document(people)))
            self.assertEqual(opened["info"]["participants_text"], "\n".join(people))
            status, historical = self.get(f"/api/meetings/minutes?session_id={quote(sid)}&version={version}")
            self.assertEqual(status, 200)
            self.assertEqual(historical["info"]["participants_text"], opened["info"]["participants_text"])
            rows = saved_roster(session.session_dir, opened["minutes"], version)
            self.assertEqual([row["raw"] for row in rows], people)
            names = {person.split(": ")[1] for person in original + edited}
            if any(tails):
                names.update(("김민수", "홍길동", "최지우", "강두리"))
            for name in names:
                _, count = self.backend.session_manager.search_sessions(
                    participant=name, visible=lambda item: item.session_id == sid)
                self.assertEqual(count, int(any(name in person for person in people)))

        version = 1
        current = edited
        before_clear = [edited[-1]] if replace else (edited or original)
        for target in [edited] + ([before_clear] if replace else []) + ([[]] if edited else []):
            info = {} if target == edited and not simultaneous else {"participants_text": "\n".join(target)}
            version += 1
            for attempt in range(2):
                status, saved = self.post("/api/meetings/minutes/edit", {
                    "session_id": sid, "base_version": version - 1 + attempt,
                    "minutes": document(current), "info": info})
                self.assertEqual(status, 200, saved)
                current = target
                check(version, current)
        loaded = self.backend.session_manager.get_session(sid)
        change, = meeting_info.record_changes(loaded, [("participants_text", "\n".join(before_clear), "")],
                                              by="ai", version=version)
        loaded._save_metadata()
        for direction, people in (("undo", before_clear), ("redo", [])):
            status, response = self.post("/api/meetings/info/undo", {
                "session_id": sid, "change_id": change["id"], "direction": direction})
            self.assertEqual(status, 200, response)
            version += 1
            check(version, people)

        if any(tails):
            status, initial_edit = self.get(f"/api/meetings/minutes?session_id={quote(sid)}&version=2")
            self.assertEqual(status, 200)
            self.assertEqual(initial_edit["minutes"], document(edited))
            self.assertEqual(initial_edit["info"]["participants_text"], "\n".join(edited))

    def test_roster_legacy_index_does_not_authorize_removal(self):
        from realminute import job
        from realminute.recording.inputs import saved_roster

        for echo in (True, False):
            session = self.backend.session_manager.create_session(title="테스트 회의 A", status="completed")
            folder = session.session_dir / "minutes" / "v1"
            folder.mkdir(parents=True)
            row = "Harbor Z: 홍길동 본부장"
            body = VALID_MINUTES_A.replace("테스트 기관: 홍길동 본부장", row)
            (folder / "minutes.md").write_text(body)
            job.register_skill_outputs(session.session_dir, job.collect_minutes_outputs(session.session_dir), {}, None)
            session.minutes_current_version = 1
            session._save_metadata()
            self.assertEqual(meeting_info.effective_participants_text(session), row)
            info = {"venue": "별관"}
            if echo:
                info["participants_text"] = row
            opened = self.save_and_reopen(session, 1, body, info)
            self.assertEqual(saved_roster(session.session_dir, opened["minutes"], 2), [])
            self.assertFalse(session._read_participants_raw())
            changed = self.save_and_reopen(session, 2, opened["minutes"], {"participants_text": "지원팀: 이두리"})
            self.assertIn(f"  - {row}\n", changed["minutes"])

    def test_roster_nominal_reference(self):
        for first in (True, False):
            self.check_roster_edit("Task A: 김민수 본부장", first, plan="## 향후 계획(안)\n- 업무 번호 확인 (Task A)")

    def test_roster_same_org_resize(self):
        for prior in (["개발팀: 이하나", "영업팀: 박지수"], []):
            for simultaneous in (False, True):
                self.check_resize(prior, simultaneous, replacement="개발팀: 이두리")

    def test_roster_same_org_insert(self):
        for simultaneous in (True, False):
            self.check_resize(["개발팀: 이하나", "영업팀: 박지수"], simultaneous,
                              replacement="개발팀: 이하나", insert=True)

    def test_roster_other_department_task_after_retained_first(self):
        self.check_resize(["개발팀: 이하나", "영업팀: 박지수"], False,
                          replacement="개발팀: 이하나", insert=True, task_org="기획팀")

    def test_roster_same_shape_task_is_not_confirmed(self):
        self.check_resize([], False, replacement="개발팀: 이하나", insert=True)

    def test_roster_plan_references(self):
        for heading in ("향후 계획(안)", "향후 계획", "후속조치"):
            for label in ("Task A", "Absent A"):
                for first in (True, False):
                    with self.subTest(heading=heading, label=label, first=first):
                        plan = f"## {heading}\n- 업무 번호를 확인함 ({label})"
                        self.check_roster_edit(f"{label}: 김민수 본부장", first, plan=plan)

    def test_roster_resize_prefix_only(self):
        first = "지원팀: 이두리"
        other = "영업팀: 강두리"
        session = self.new_session()
        saved = self.save_and_reopen(session, 1, VALID_MINUTES_A, {"participants_text": first + "\n" + other})
        reduced = self.save_and_reopen(session, saved["version"], saved["minutes"], {"participants_text": first})
        self.assertEqual(reduced["minutes"], saved["minutes"].replace(f"  - {other}\n", ""))

    def test_roster_resize_body_only(self):
        self.check_resize(["기획팀: 이하나", "영업팀: 박지수"], False)

    def test_roster_resize_and_info(self):
        self.check_resize(["기획팀: 이하나", "영업팀: 박지수"], True)

    def test_roster_resize_empty(self):
        self.check_resize([], True)
        self.check_resize([], False)

    def check_resize(self, prior, simultaneous, replacement="지원팀: 이두리", insert=False, task_org="개발팀"):
        from realminute.recording import SessionManager
        from realminute.recording.inputs import roster_signature, saved_roster

        manager = self.backend.session_manager
        session = manager.create_session(title="합성 회의", status="completed")
        sid = session.session_id
        task = "개발팀: 최지우 본부장"

        def document(people):
            return VALID_MINUTES_A.replace("테스트 기관: 홍길동 본부장", "\n  - ".join([*people, task]))

        original = document(prior).replace("최지우", "김민수")
        if insert:
            task = f"{task_org}: 최지우 본부장\n  - 개발팀: 김민수 본부장"
        signature = roster_signature([{"raw": row} for row in prior])
        saved = save_user_edit_version(session.session_dir, original, {
            "version": 0, "edited_roster_sha256": signature["roster_sha256"]})
        session.minutes_current_version = saved["version"]
        session._save_metadata()

        def check(version, people):
            self.backend.session_manager = SessionManager(manager.base_dir)
            status, opened = self.get(f"/api/meetings/minutes?session_id={quote(sid)}")
            self.assertEqual(status, 200)
            self.assertEqual((opened["version"], opened["minutes"]), (version, document(people)))
            self.assertEqual(opened["info"]["participants_text"], "\n".join(people))
            frozen = saved_roster(session.session_dir, opened["minutes"], version)
            self.assertEqual([item["raw"] for item in frozen], people)
            for name in ("최지우", "김민수", "이두리", "이하나"):
                rows, _ = self.backend.session_manager.search_sessions(participant=name)
                self.assertEqual(any(row["session_id"] == sid for row in rows), name in "\n".join(people))

        version = 1
        current = [replacement]
        for value in ([replacement] if simultaneous else [None, replacement]) + ["기획팀: 강두리", ""]:
            for attempt in range(2):
                status, response = self.post("/api/meetings/minutes/edit", {
                    "session_id": sid, "base_version": version, "minutes": document(current),
                    "info": {} if value is None else {"participants_text": value}})
                self.assertEqual(status, 200, response)
                version += int(attempt == 0 and (version == 1 or value != replacement))
                if value is not None:
                    current = value.splitlines()
                check(version, current)
        loaded = self.backend.session_manager.get_session(sid)
        change, = meeting_info.record_changes(loaded, [("participants_text", "기획팀: 강두리", "")],
                                              by="ai", version=version)
        loaded._save_metadata()
        for direction, people in (("undo", ["기획팀: 강두리"]), ("redo", [])):
            status, response = self.post("/api/meetings/info/undo", {
                "session_id": sid, "change_id": change["id"], "direction": direction})
            self.assertEqual(status, 200, response)
            version += 1
            check(version, people)

    def test_roster_detail_references(self):
        for label in ("Task A", "Absent A"):
            for first in (True, False):
                with self.subTest(label=label, first=first):
                    self.check_roster_edit(f"{label}: 김민수 본부장", first, detail=f"- 담당 업무를 검토함 ({label})\n")

    def test_roster_outside_edits(self):
        self.check_roster_edit("개발팀: 김민수 본부장", True)

    def test_roster_outside_simultaneous_replacement(self):
        self.check_roster_edit("개발팀: 김민수 본부장", True, simultaneous=True)

    def test_roster_direct_edit_stops_at_verified_task(self):
        from realminute.recording.inputs import roster_signature, saved_roster

        session = self.backend.session_manager.create_session(title="합성 회의", status="completed")
        original = "테스트 기관: 홍길동 본부장"
        task = "개발팀: 김민수 본부장"
        body = VALID_MINUTES_A.replace(original, f"{original}\n  - {task}")
        saved = save_user_edit_version(session.session_dir, body, {
            "version": 0, "edited_roster_sha256": roster_signature([{"raw": original}])["roster_sha256"]})
        session.minutes_current_version = saved["version"]
        session._save_metadata()
        for people in ("지원팀: 이하나", "", "영업팀: 이두리"):
            body = body.replace(f"  - {original}\n", "") if original else body
            if people:
                body = body.replace(f"  - {task}", f"  - {people}\n  - {task}")
            status, saved = self.post("/api/meetings/minutes/edit", {
                "session_id": session.session_id, "base_version": saved["version"], "minutes": body})
            self.assertEqual(status, 200, saved)
            self.assertEqual(self.text(session, saved["version"]), body)
            rows = saved_roster(session.session_dir, body, saved["version"])
            self.assertEqual([row["raw"] for row in rows], people.splitlines())
            original = people

    def check_roster_edit(self, task, first, *, detail="", simultaneous=False, plan=""):
        from realminute.recording import SessionManager
        from realminute.recording.inputs import roster_signature, saved_roster

        manager = self.backend.session_manager
        session = manager.create_session(title="합성 회의", status="completed")
        sid = session.session_id
        original = "테스트 기관: 홍길동 본부장"
        before = "" if first else original
        replacement = "지원팀: 이두리"
        tail = f"  - {task}\n  - 업무: 박지수"
        empty = VALID_MINUTES_A.replace("  - " + original, tail) + detail

        def document(people):
            return empty.replace(tail, f"  - {people}\n{tail}") if people else empty

        base = {"version": 0}
        if plan:
            empty = empty.replace("## 향후 계획(안)\n- A 과제 (테스트 기관)", plan)
        if not detail and not plan:
            base["edited_roster_sha256"] = roster_signature([])["roster_sha256"]
        saved = save_user_edit_version(session.session_dir, document(before), base)
        session.minutes_current_version = saved["version"]
        session._save_metadata()

        def check(version, people):
            self.backend.session_manager = SessionManager(manager.base_dir)
            status, opened = self.get(f"/api/meetings/minutes?session_id={quote(sid)}")
            self.assertEqual(status, 200)
            rows, _ = self.backend.session_manager.search_sessions(participant="김민수")
            found = any(row["session_id"] == sid for row in rows)
            self.assertEqual((opened["version"], opened["info"]["participants_text"], found, opened["minutes"]),
                             (version, people, False, document(people)))
            if version > 1:
                frozen = saved_roster(session.session_dir, opened["minutes"], version)
                self.assertEqual([p["raw"] for p in frozen], people.splitlines())

        check(1, before)
        version = 1
        empty = empty.replace("박지수", "최지우")
        tail = tail.replace("박지수", "최지우")
        for people in ([replacement] if simultaneous else [before, replacement]):
            info = {"participants_text": replacement} if people == replacement else {}
            for attempt in range(2):
                status, response = self.post("/api/meetings/minutes/edit", {
                    "session_id": sid, "base_version": version,
                    "minutes": document(people if attempt else before), "info": info})
                self.assertEqual(status, 200, response)
                version += int(attempt == 0)
                check(version, people)
        current = self.backend.session_manager.get_session(sid)
        change, = meeting_info.record_changes(current, [("participants_text", before, replacement)],
                                              by="ai", version=version)
        current._save_metadata()
        for direction, people in (("undo", before), ("redo", replacement)):
            status, response = self.post("/api/meetings/info/undo", {
                "session_id": sid, "change_id": change["id"], "direction": direction})
            self.assertEqual(status, 200, response)
            version += 1
            check(version, people)

    def test_roster_titled_tasks_and_clear(self):
        from realminute.recording import SessionManager

        failures = []
        for label in ("Task A", "Absent A", "Owner A", "Assignee A", "Action A", "Lead A"):
            for first in (True, False):
                manager = self.backend.session_manager
                session = manager.create_session(title="합성 회의", status="completed")
                sid = session.session_id
                original = "테스트 기관: 홍길동 본부장"
                task = f"  - {label}: 김민수 본부장"
                body = VALID_MINUTES_A.replace("  - " + original, task if first else f"  - {original}\n{task}")
                saved = save_user_edit_version(session.session_dir, body, {"version": 0})
                session.minutes_current_version = saved["version"]
                session._save_metadata()
                path = f"/api/meetings/minutes?session_id={quote(sid)}"

                def check(version, expected, people):
                    status, opened = self.get(path)
                    self.assertEqual(status, 200)
                    rows, _ = self.backend.session_manager.search_sessions(participant="김민수")
                    found = any(row["session_id"] == sid for row in rows)
                    if (opened["version"], opened["minutes"], opened["info"]["participants_text"], found) != (
                            version, expected, people, False):
                        failures.append((label, first, opened["version"], found, task in opened["minutes"]))
                    return opened

                opened = check(1, body, "" if first else original)
                empty = body.replace(f"  - {original}\n", "")
                replacement = "지원팀: 이두리"
                for version, value in ([(2, replacement), (3, "")] if first else [(2, "")]):
                    expected = empty.replace(task, f"  - {value}\n{task}") if value else empty
                    for _ in range(2):
                        status, response = self.post("/api/meetings/minutes/edit", {
                            "session_id": sid, "base_version": opened["version"], "minutes": opened["minutes"],
                            "info": {"participants_text": value}})
                        self.assertEqual(status, 200, response)
                        self.backend.session_manager = SessionManager(manager.base_dir)
                        opened = check(version, expected, value)
        self.assertEqual(failures, [])

    def test_roster_explicit_boundary_survives_edits(self):
        from realminute.recording.inputs import roster_signature, saved_roster

        session = self.backend.session_manager.create_session(title="합성 회의", status="completed")
        task = "  - 개발팀: 김민수 본부장"
        body = VALID_MINUTES_A.replace("  - 테스트 기관: 홍길동 본부장", task)
        saved = save_user_edit_version(session.session_dir, body, {
            "version": 0, "edited_roster_sha256": roster_signature([])["roster_sha256"]})
        session.minutes_current_version = saved["version"]
        session._save_metadata()
        path = f"/api/meetings/minutes?session_id={quote(session.session_id)}"
        body = body.replace(task, task + "\n- 참고: 별관")
        for version, info, people in ((2, {"venue": "별관"}, ""), (3, {"participants_text": "지원팀: 이두리"}, "지원팀: 이두리"),
                                      (4, {"participants_text": ""}, ""), (4, {"participants_text": ""}, "")):
            status, response = self.post("/api/meetings/minutes/edit", {
                "session_id": session.session_id, "base_version": saved["version"], "minutes": body, "info": info})
            self.assertEqual(status, 200, response)
            status, saved = self.get(path)
            self.assertEqual(status, 200)
            body = saved["minutes"]
            self.assertIn(task, body)
            self.assertEqual((saved["version"], saved["info"]["participants_text"]), (version, people))
            self.assertEqual([row["raw"] for row in saved_roster(session.session_dir, body, version)], people.splitlines())
        for version, people in ((1, ""), (2, ""), (3, "지원팀: 이두리"), (4, "")):
            status, opened = self.get(f"{path}&version={version}")
            self.assertEqual(status, 200)
            self.assertIn(task, opened["minutes"])
            self.assertEqual(opened["info"]["participants_text"], people)

    def test_ambiguous_roster_rows_survive_replacement(self):
        manager = self.backend.session_manager
        original = "테스트 기관: 홍길동 본부장"
        replacement = "지원팀: 이두리"
        misclassified = []
        for label in ("TODO A", "REVIEW PR", "FIX BUG", "DUE BY", "Lead A", "No Show A",
                      "Follow Up A", "Release QA", "Delta  QA"):
            with self.subTest(label=label):
                session = manager.create_session(title="합성 회의", status="completed")
                body = VALID_MINUTES_A.replace(original, f"{original}\n  - {label}: 김민수")
                saved = save_user_edit_version(session.session_dir, body, {"version": 0})
                session.minutes_current_version = saved["version"]
                session._save_metadata()
                path = f"/api/meetings/minutes?session_id={quote(session.session_id)}"
                status, opened = self.get(path)
                self.assertEqual(status, 200)
                hits, _ = manager.search_sessions(participant="김민수")
                found = any(row["session_id"] == session.session_id for row in hits)
                info = {"participants_text": replacement}
                edited = self.save_and_reopen(session, saved["version"], body, info)
                again = self.save_and_reopen(session, edited["version"], edited["minutes"], info)
                if (found or opened["info"]["participants_text"] != original
                        or again["minutes"] != body.replace(original, replacement)):
                    misclassified.append((label, found, label not in again["minutes"]))
                self.assertEqual(again["version"], edited["version"])
                hits, _ = manager.search_sessions(participant="김민수")
                self.assertFalse(any(row["session_id"] == session.session_id for row in hits))

        self.assertEqual(misclassified, [], "label, indexed, removed")

    def test_roster_latin_suffixes_and_confirmed_codes(self):
        from realminute.minutes_header import apply_info_header
        from realminute.recording import parse_participants_from_minutes

        for org in ("Delta Inc.", "Delta Technologies", "Delta  QA", "Harbor Z"):
            with self.subTest(org=org):
                row = f"{org}: 이하나"
                body = VALID_MINUTES_A.replace("테스트 기관: 홍길동 본부장", row)
                confirmed = row if org in ("Delta  QA", "Harbor Z") else ""
                items = parse_participants_from_minutes(body, confirmed=confirmed)
                self.assertEqual([item["raw"] for item in items], [row])
                self.assertEqual(apply_info_header(body, {"participants_text": "지원팀: 이두리"},
                                                   previous_participants=confirmed),
                                 body.replace(row, "지원팀: 이두리"))

    def test_latin_organization_roster_and_edit(self):
        manager = self.backend.session_manager
        session = manager.create_session(title="합성 회의", status="completed")
        first = "Orchid Labs: 홍길동 본부장"
        second = "Harbor Technologies: 이하나"
        task = "  - 업무: 김민수"
        body = VALID_MINUTES_A.replace("  - 테스트 기관: 홍길동 본부장",
                                       f"  - {first}\n  - {second}\n{task}")
        saved = save_user_edit_version(session.session_dir, body, {"version": 0})
        session.minutes_current_version = saved["version"]
        session._save_metadata()

        def matches(term):
            rows, _ = manager.search_sessions(participant=term)
            return any(row["session_id"] == session.session_id for row in rows)

        status, opened = self.get(f"/api/meetings/minutes?session_id={quote(session.session_id)}")
        self.assertEqual(status, 200)
        self.assertEqual(opened["minutes"], body)
        self.assertEqual(opened["info"]["participants_text"], f"{first}\n{second}")
        self.assertTrue(matches("orchid labs"))
        self.assertTrue(matches("이하나"))
        self.assertFalse(matches("김민수"))
        replacement = "지원팀: 이두리"
        edited = self.save_and_reopen(session, saved["version"], body, {"participants_text": replacement})
        self.assertEqual(edited["minutes"], body.replace(f"{first}\n  - {second}", replacement))
        self.assertFalse(matches("Orchid Labs"))
        self.assertTrue(matches("이두리"))

        confirmed = "Harbor Z: 이하나"
        restored = self.save_and_reopen(session, edited["version"], edited["minutes"],
                                        {"participants_text": confirmed})
        self.assertEqual(restored["minutes"], edited["minutes"].replace(replacement, confirmed))
        self.assertTrue(matches("Harbor Z"))
        self.assertTrue(matches("이하나"))

    def test_role_and_task_boundaries_after_latin_organization(self):
        from realminute.minutes_header import apply_info_header
        from realminute.recording import parse_participants_from_minutes

        first = "Orchid Labs: 홍길동 본부장"
        for row in ("불참자: 김민수", "담당자: 김민수", "후속 업무: 김민수", "출시 담당: 김민수",
                    "Absent: Kim", "Task A: Kim", "Release Task B: Kim", "Task Owner: Kim", "Action Items: Kim",
                    "Orchid Labs: 신제품 출시 검토"):
            with self.subTest(row=row):
                body = VALID_MINUTES_A.replace("테스트 기관: 홍길동 본부장", f"{first}\n  - {row}")
                self.assertEqual([p["raw"] for p in parse_participants_from_minutes(body)], [first])
                self.assertEqual(apply_info_header(body, {"participants_text": "지원팀: 이두리"}),
                                 body.replace(first, "지원팀: 이두리"))

    def test_confirmed_roster_replacement(self):
        for title in ("연구원", "주임", "브랜드 전략 책임자"):
            with self.subTest(title=title):
                session = self.new_session()
                original = f"개발팀: 김민수 {title}"
                first = self.save_and_reopen(session, 1, VALID_MINUTES_A, {"participants_text": original})
                second = self.save_and_reopen(session, first["version"], first["minutes"],
                                              {"participants_text": "영업팀: 이하나"})
                again = self.save_and_reopen(session, second["version"], second["minutes"],
                                             {"participants_text": "영업팀: 이하나"})
                self.assertEqual(again["version"], second["version"])
                self.assertEqual(again["info"]["participants_text"], "영업팀: 이하나")
                self.assertIn("  - 영업팀: 이하나\n", again["minutes"])
                self.assertNotIn(original, again["minutes"])

    def save_and_reopen(self, session, version, body, info):
        status, saved = self.post("/api/meetings/minutes/edit", {
            "session_id": session.session_id, "base_version": version, "minutes": body, "info": info})
        self.assertEqual(status, 200, saved)
        status, opened = self.get(f"/api/meetings/minutes?session_id={quote(session.session_id)}")
        self.assertEqual(status, 200, opened)
        self.assertEqual(opened["version"], saved["version"])
        self.assertEqual(opened["minutes"], self.text(session, opened["version"]))
        from realminute.recording import parse_participants_from_minutes

        confirmed = opened["info"]["participants_text"]
        parsed = parse_participants_from_minutes(opened["minutes"], confirmed=confirmed)
        self.assertEqual([item["raw"] for item in parsed], confirmed.splitlines())
        return opened

    def test_confirmed_roster_clear_and_unrelated_edit(self):
        session = self.new_session()
        roster = "개발팀: 김민수 연구원, 박지수 주임\n브랜드랩: 이하나 전략 파트너"
        task = "  - 개발팀: 김민수 연구원 출시 일정 검토"
        body = VALID_MINUTES_A.replace("  - 테스트 기관: 홍길동 본부장", "  - 테스트 기관: 홍길동 본부장\n\n" + task)
        first = self.save_and_reopen(session, 1, body, {"participants_text": roster})
        edited = self.save_and_reopen(session, first["version"], first["minutes"], {"venue": "별관"})
        self.assertEqual(edited["info"]["participants_text"], roster)
        self.assertEqual(edited["minutes"], first["minutes"].replace("화상회의", "별관"))
        replacement = "영업팀: 이하나\n창작실: 최지우 디자인 리드"
        replaced = self.save_and_reopen(session, edited["version"], edited["minutes"],
                                        {"participants_text": replacement})
        self.assertEqual(replaced["info"]["participants_text"], replacement)
        self.assertNotIn("박지수", replaced["minutes"])
        self.assertNotIn("전략 파트너", replaced["minutes"])
        self.assertIn(task, replaced["minutes"])
        cleared = self.save_and_reopen(session, replaced["version"], replaced["minutes"], {"participants_text": ""})
        self.assertEqual(cleared["info"]["participants_text"], "")
        self.assertIn(task, cleared["minutes"])
        self.assertNotIn("박지수", cleared["minutes"])
        self.assertNotIn("이하나", cleared["minutes"])
        self.assertEqual(session._derive_participants(), ([], None))
        again = self.save_and_reopen(session, cleared["version"], cleared["minutes"], {"participants_text": ""})
        self.assertEqual(again["version"], cleared["version"])

    def test_generated_roster_with_role_evidence(self):
        from realminute import job
        from realminute.recording.meeting_paths import session_meeting_meta
        from realminute.text_runner import TextRunner

        for title, confirmed, before, gap, mixed in (
            ("연구원", False, False, "\n\n", False),
            ("주임", True, False, "\n", False),
            ("제품 전략 책임자", False, True, "\n", False),
            ("브랜드 리드", True, True, "\n\n\n", False),
            ("연구원", False, True, "\n", True),
            ("주임", False, False, "\n", True),
            ("선임", False, True, "\n", False),
            ("협력 담당관", False, False, "\n\n", False),
        ):
            with self.subTest(title=title, confirmed=confirmed, before=before):
                session = self.backend.session_manager.create_session(title="테스트 회의 A", status="completed")
                attendee = "이하나 전략 연구원" if title == "선임" else "이하나"
                present = f"영업팀: {attendee}"
                absent = f"김민수 {title}"
                memo = f"참석자: {attendee} / 불참: {absent}"
                if title == "선임":
                    session.save_memo_blocks([{"id": "b1", "audio_sec": 0, "text": memo}])
                else:
                    session.save_memo_raw(memo)
                people = present if confirmed else ""
                if people:
                    session.save_participants_text(people)
                session.bundle_path.write_text("", encoding="utf-8")
                task = f"  - 개발팀: {absent} 신제품 출시 일정 검토"
                rows = [present, absent if title == "협력 담당관" else f"개발팀: {absent}"]
                if before:
                    rows.reverse()
                if mixed:
                    rows = ["영업팀: " + (f"{absent}, 이하나" if before else f"이하나, {absent}")]
                original = "  - 테스트 기관: 홍길동 본부장"
                roster = gap.join(f"  - {row}" for row in rows)
                answer = VALID_MINUTES_A.replace(original, f"{roster}\n{task}")
                expected = VALID_MINUTES_A.replace(original, f"  - {present}\n{task}")
                runner = TextRunner(lambda *_: answer)
                args = (session.bundle_path, session_meeting_meta(session), session.session_dir)
                options = {"memo": memo, "participants": people, "memo_only_reason": "chosen"}
                snapshots = []
                for version in (1, 2):
                    result = runner.draft(*args, **options) if version == 1 else runner.review(*args, base_version=1, **options)
                    self.assertTrue(result["ok"], result)
                    self.assertTrue(job.register_skill_outputs(session.session_dir, result["output_files"], {}, None))
                    status, opened = self.get(f"/api/meetings/minutes?session_id={quote(session.session_id)}&version={version}")
                    self.assertEqual(status, 200, opened)
                    self.assertEqual(opened["version"], version)
                    self.assertEqual(opened["minutes"], self.text(session, version))
                    indexed, _ = session._derive_participants()
                    self.assertEqual([row["raw"] for row in indexed], [present])
                    snapshots.append((opened["info"]["participants_text"], opened["minutes"]))
                self.assertEqual(snapshots, [(present, expected)] * 2)
                edited = self.save_and_reopen(session, 2, expected, {"participants_text": "지원팀: 이두리 연구원"})
                self.assertIn(task, edited["minutes"])
                self.assertNotIn(present, edited["minutes"])

    def test_roster_sources_round_trip(self):
        from realminute import fileio, job
        from realminute.recording.inputs import INPUTS_SECTION_MARKER
        from realminute.recording.meeting_paths import session_meeting_meta
        from realminute.text_runner import TextRunner

        for source in ("transcript", "memo", "both", "explicit"):
            with self.subTest(source=source):
                session = self.backend.session_manager.create_session(title="테스트 회의 A", status="completed")
                roles = "참석자: 이하나 연구원 / 불참: 김민수 주임"
                spoken = roles if source != "memo" else ""
                memo = roles if source == "memo" else ("참석자: 박지수 선임" if source == "both" else "")
                confirmed = "기획팀: 정두리 수석" if source == "explicit" else ""
                if memo:
                    session.save_memo_raw(memo)
                if confirmed:
                    session.save_participants_text(confirmed)
                bundle = (f"# 전사\n\n## [상세 전사 세그먼트]\n[00:00:00] {spoken}\n"
                          f"{INPUTS_SECTION_MARKER}\n참석자: 김민수 주임\n")
                session.bundle_path.write_text(bundle, encoding="utf-8")
                present = "영업팀: 이하나 연구원" + ("\n연구소: 박지수 선임" if source == "both" else "")
                expected = confirmed or present
                task = "  - 영업팀: 이하나 연구원 신제품 출시 일정 검토"
                original = "  - 테스트 기관: 홍길동 본부장"
                answer = VALID_MINUTES_A.replace(original, "  - " + present.replace("\n", "\n  - ")
                                                 + "\n  - 개발팀: 김민수 주임\n" + task)
                runner = TextRunner(lambda *_: answer)
                args = (session.bundle_path, session_meeting_meta(session), session.session_dir)
                options = {"memo": memo, "participants": confirmed, "memo_only_reason": "chosen" if not spoken else None}
                views = []
                for version in (1, 2):
                    result = runner.draft(*args, **options) if version == 1 else runner.review(*args, base_version=1, **options)
                    self.assertTrue(result["ok"], result)
                    self.assertTrue(job.register_skill_outputs(session.session_dir, result["output_files"], {}, None))
                    path = f"/api/meetings/minutes?session_id={quote(session.session_id)}&version={version}"
                    status, opened = self.get(path)
                    self.assertEqual(status, 200)
                    self.assertEqual(opened["minutes"], VALID_MINUTES_A.replace(
                        original, "  - " + expected.replace("\n", "\n  - ") + "\n" + task))
                    indexed, _ = session._derive_participants()
                    views.append((opened["info"]["participants_text"], [p["raw"] for p in indexed]))
                with mock.patch.object(fileio, "open_session_file", wraps=fileio.open_session_file) as reads:
                    self.get(path)
                    session._derive_participants()
                    self.assertFalse(any(call.args[0] == session.bundle_path for call in reads.call_args_list))
                edited = self.save_and_reopen(session, 2, opened["minutes"], {"participants_text": "지원팀: 이두리"})
                self.assertNotIn("  - 영업팀: 이하나 연구원\n", edited["minutes"])
                self.assertEqual(views, [(expected, expected.splitlines())] * 2)
                self.assertIn(task, edited["minutes"])
                cleared = self.save_and_reopen(session, edited["version"], edited["minutes"], {"participants_text": ""})
                again = self.save_and_reopen(session, cleared["version"], cleared["minutes"], {"participants_text": ""})
                self.assertEqual(again["version"], cleared["version"])
                self.assertEqual(again["info"]["participants_text"], "")
                self.assertEqual(session._derive_participants(), ([], None))
                self.assertIn(task, again["minutes"])
                self.assertEqual(session.bundle_path.read_text(encoding="utf-8"), bundle)

    def test_roster_sources_cache_is_lazy_and_tracks_the_bundle(self):
        from realminute import fileio
        from realminute.recording.inputs import INPUTS_SECTION_MARKER, parse_participants_from_minutes

        session = self.backend.session_manager.create_session(title="참석 근거", status="completed")
        opening = "## [상세 전사 세그먼트]\n[00:00:00] 참석자: "
        session.bundle_path.write_text(opening + "이하나 연구원", encoding="utf-8")
        other = session.session_dir / "other.md"
        other.write_text(opening + "박지수 주임\n" + INPUTS_SECTION_MARKER + "\n참석자: 이하나 연구원", encoding="utf-8")
        simple = "## 회의 개요\n- 참석자:\n  - 영업팀: 이하나"
        with mock.patch.object(fileio, "open_session_file", wraps=fileio.open_session_file) as reads:
            self.assertTrue(parse_participants_from_minutes(simple, session=session))
            self.assertFalse(any(call.args[0] == session.bundle_path for call in reads.call_args_list))
            for _ in range(3):
                self.assertTrue(parse_participants_from_minutes(simple + " 연구원", session=session))
            self.assertEqual(sum(call.args[0] == session.bundle_path for call in reads.call_args_list), 1)
            session.bundle_path = other
            self.assertFalse(parse_participants_from_minutes(simple + " 연구원", session=session))
            self.assertTrue(parse_participants_from_minutes(simple.replace("이하나", "박지수 주임"), session=session))
            self.assertEqual(sum(call.args[0] == other for call in reads.call_args_list), 1)

    def test_frozen_roster_after_source_change(self):
        from realminute import job
        from realminute.recording import SessionManager
        from realminute.recording.meeting_paths import session_meeting_meta
        from realminute.text_runner import TextRunner

        for source in ("memo", "transcript"):
            for remove in (False, True):
                with self.subTest(source=source, remove=remove):
                    manager = self.backend.session_manager
                    session = manager.create_session(title="테스트 회의 A", status="completed")
                    sid = session.session_id
                    task = "  - 영업팀: 이하나 연구원 신제품 출시 일정 검토"
                    runner = TextRunner(lambda *_: answer)
                    def inputs(name):
                        roles = f"참석자: {name} 연구원 / 불참: 김민수 주임" if name else ""
                        spoken = roles if source == "transcript" else ""
                        memo = roles if source == "memo" else ""
                        session.save_memo_raw(memo)
                        session.bundle_path.write_text(f"## [상세 전사 세그먼트]\n[00:00:00] {spoken}\n", encoding="utf-8")
                        return dict(memo=memo, participants="", memo_only_reason="chosen" if memo else None)

                    def fetch(version):
                        status, response = self.get(f"/api/meetings/minutes?session_id={quote(sid)}&version={version}")
                        self.assertEqual(status, 200, response)
                        return response

                    old = "영업팀: 이하나 연구원"
                    answer = VALID_MINUTES_A.replace("  - 테스트 기관: 홍길동 본부장", f"  - {old}\n{task}")
                    options = inputs("이하나")
                    args = (session.bundle_path, session_meeting_meta(session), session.session_dir)
                    for version in (1, 2):
                        result = runner.draft(*args, **options) if version == 1 else runner.review(*args, base_version=1, **options)
                        self.assertTrue(job.register_skill_outputs(session.session_dir, result["output_files"], {}, None))
                        self.assertEqual(fetch(version)["info"]["participants_text"], old)
                    inputs("" if remove else "박지수")
                    self.backend.session_manager = SessionManager(manager.base_dir)
                    session = self.backend.session_manager.get_session(sid)
                    before = fetch(2)
                    indexed = [row["raw"] for row in session._derive_participants()[0]]
                    status, edit = self.post("/api/meetings/minutes/edit", {
                        "session_id": sid, "base_version": 2, "minutes": before["minutes"],
                        "info": {"participants_text": "지원팀: 이두리"}})
                    self.assertEqual(status, 200, edit)
                    third = fetch(3)
                    fourth = self.save_and_reopen(session, 3, third["minutes"], {"participants_text": ""})
                    again = self.save_and_reopen(session, 4, fourth["minutes"], {"participants_text": ""})
                    self.assertEqual((before["info"]["participants_text"], indexed, third["minutes"], again["minutes"]),
                                     (old, [old], answer.replace(old, "지원팀: 이두리", 1), answer.replace(f"  - {old}\n", "", 1)))
                    self.assertEqual(again["version"], 4)
                    for v, roster in ((1, old), (2, old), (3, "지원팀: 이두리"), (4, "")):
                        self.assertEqual(fetch(v)["info"]["participants_text"], roster)
                    self.assertEqual(fetch(1)["minutes"], answer)
                    self.assertEqual(fetch(2)["minutes"], answer)
                    options = inputs("박지수")
                    answer = answer.replace(old, "영업팀: 박지수 연구원", 1)
                    fresh = runner.draft(session.bundle_path, session_meeting_meta(session), session.session_dir, **options)
                    self.assertTrue(job.register_skill_outputs(session.session_dir, fresh["output_files"], {}, None))
                    self.assertEqual(fetch(5)["info"]["participants_text"], "영업팀: 박지수 연구원")
                    self.assertEqual(fetch(4)["info"]["participants_text"], "")

    def check_saved_boundary(self, *, revise, bad_count=None, multiple=False, corrupt_digest=False):
        from realminute import job
        from realminute.recording import SessionManager
        from realminute.recording.meeting_paths import session_meeting_meta
        from realminute.text_runner import TextRunner

        manager = self.backend.session_manager
        session = manager.create_session(title="테스트 회의 A", status="completed")
        sid = session.session_id
        names = "이하나 연구원" + (", 박지수 주임" if multiple else "")
        session.bundle_path.write_text(f"## [상세 전사 세그먼트]\n[00:00:00] 참석자: {names}\n", encoding="utf-8")
        roster = "영업팀: 이하나 연구원" + ("\n기획팀: 박지수 주임" if multiple else "")
        task = "  - 영업팀: 이하나 연구원 신제품 출시 일정 검토"
        original = "  - 테스트 기관: 홍길동 본부장"
        answer = VALID_MINUTES_A.replace(original, "  - " + roster.replace("\n", "\n  - ") + "\n" + task)
        runner = TextRunner(lambda *_: answer)
        args = session.bundle_path, session_meeting_meta(session), session.session_dir
        draft = runner.draft(*args)
        self.assertTrue(job.register_skill_outputs(session.session_dir, draft["output_files"], {}, None))
        if revise:
            session.bundle_path.write_text("## [상세 전사 세그먼트]\n[00:00:00] 다른 안건입니다.\n", encoding="utf-8")
            answer = answer.replace("화상회의", "별관")
            result = runner.revise(*args, base_version=1, memo="", participants="", request="장소만 별관으로 수정")
            self.assertTrue(job.register_skill_outputs(session.session_dir, result["output_files"], {}, None))
        index_path = session.session_dir / "minutes/index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        current = index["current_version"]
        if bad_count is not None:
            record = next(row for row in index["versions"] if row["version"] == current)
            record["roster_rows"] = bad_count
            if corrupt_digest:
                record.pop("roster_sha256", None)
            if corrupt_digest == "both":
                meta = index_path.parent / f"v{current}" / "meta.json"
                meta.write_text(json.dumps(record), encoding="utf-8")
            index_path.write_text(json.dumps(index), encoding="utf-8")
        self.backend.session_manager = SessionManager(manager.base_dir)
        session = self.backend.session_manager.get_session(sid)
        status, opened = self.get(f"/api/meetings/minutes?session_id={quote(sid)}&version={current}")
        self.assertEqual(status, 200)
        self.assertEqual(opened["minutes"], answer)
        indexed = [row["raw"] for row in session._derive_participants()[0]]
        edited = self.save_and_reopen(session, current, answer, {"participants_text": "지원팀: 이두리"})
        self.assertIn(task, edited["minutes"])
        self.assertEqual(opened["info"]["participants_text"], roster)
        self.assertEqual(indexed, roster.splitlines())
        self.assertNotIn("  - 영업팀: 이하나 연구원\n", edited["minutes"])
        self.assertNotIn("박지수", edited["minutes"])
        again = self.save_and_reopen(session, edited["version"], edited["minutes"], {"participants_text": "지원팀: 이두리"})
        self.assertEqual(again["version"], edited["version"])
        later = self.save_and_reopen(session, again["version"], again["minutes"], {"venue": "회의실"})
        self.assertEqual(later["info"]["participants_text"], "지원팀: 이두리")
        self.assertIn(task, later["minutes"])

    def test_revision_boundary(self):
        self.check_saved_boundary(revise=True)

    def test_invalid_roster_boundary(self):
        for size, multiple in ((99, False), (2, False), (0, False), (1, True), (3, True)):
            for missing in (False, True, "both"):
                with self.subTest(size=size, multiple=multiple, missing=missing):
                    self.check_saved_boundary(revise=False, bad_count=size, multiple=multiple, corrupt_digest=missing)
