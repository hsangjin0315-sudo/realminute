from __future__ import annotations

import contextlib
import http.client
import json
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from realminute import info_cas, live, meeting_info, memo_lines, recording, web
from realminute.job import save_user_edit_version
from realminute.recording import RecordingServer
from test_recording import VALID_MINUTES_A
from test_web import _Host

HEADERS = {"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"}
MINUTES_TITLE = "테스트 회의 A"


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.backend = RecordingServer("127.0.0.1", 0, Path(cls.tmp.name) / "recordings", bind=False)
        cls._saved = web._MEET_BACKEND
        web._MEET_BACKEND = cls.backend
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        web._MEET_BACKEND = cls._saved
        cls.tmp.cleanup()

    def setUp(self):
        self.hub = live.Hub()
        self.hub.resolve = self.resolve
        patcher = mock.patch.object(live, "HUB", self.hub)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.session = self.backend.session_manager.create_session(
            title="데모 주간 회의", venue="본관 2층", agenda="일정 확인", project="데모 사업",
            project_source="fixed", project_id="demo-project", title_source="explicit")
        self.session.stop(duration_seconds=60.0)
        record = save_user_edit_version(self.session.session_dir, VALID_MINUTES_A, {"version": 0})
        self.session.minutes_current_version = record["version"]
        self.session._save_metadata()

    def resolve(self, sid):
        current = self.backend.session_manager.get_session(sid)
        return (current.session_dir, 0, current.to_dict()) if current else None

    def request(self, method, path, payload=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=30)
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        conn.request(method, path, body=body, headers={**HEADERS, **(headers or {})})
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, json.loads(raw.decode("utf-8"))

    def read(self):
        status, body = self.request("GET", f"/api/meetings/inputs?session_id={quote(self.session.session_id)}&part=info")
        self.assertEqual(status, 200, body)
        return body

    def save(self, units, revision=None, **extra):
        payload = {"session_id": self.session.session_id, "info_cas": units, **extra}
        rev = self.session.note_revision if revision is None else revision
        return self.request("POST", "/api/meetings/memo", payload, {"X-Meeting-Revision": rev})

    def cas(self, unit, value, base=None, write="w1"):
        if base is None:
            base = self.read()["info"][unit]["token"]
        status, body = self.save({unit: {"value": value, "base": base, "write": write}})
        self.assertEqual(status, 200, body)
        return body["info_results"][unit], body


class ReadTest(_Base):
    def test_part_info_returns_every_unit_with_its_token_and_nothing_else(self):
        memo_lines.merge_outside(self.session, [{"id": "b1", "text": "데모 메모"}])
        body = self.read()
        self.assertEqual(set(body["info"]), set(info_cas.UNITS))
        self.assertEqual(body["info"]["venue"], {"value": "본관 2층", "token": info_cas.token("본관 2층")})
        self.assertEqual(body["info"]["project"]["value"],
                         {"project": "데모 사업", "project_source": "fixed", "project_id": "demo-project"})
        self.assertEqual(body["info"]["participants"]["value"], {"text": "", "status": ""})
        self.assertEqual(body["info_rev"], self.session.info_rev)
        self.assertNotIn("memo_blocks", body)

    def test_full_inputs_carries_the_same_info(self):
        memo_lines.merge_outside(self.session, [{"id": "b1", "text": "데모 메모"}])
        status, full = self.request("GET", f"/api/meetings/inputs?session_id={quote(self.session.session_id)}")
        self.assertEqual(status, 200)
        part = self.read()
        self.assertEqual((full["info"], full["info_rev"]), (part["info"], part["info_rev"]))
        self.assertEqual([(b["id"], b["text"]) for b in full["memo_blocks"]], [("b1", "데모 메모")])

    def test_participants_unit_reads_the_raw_file_not_the_minutes_roster(self):
        self.assertTrue(meeting_info.effective_participants_text(self.session))
        self.assertEqual(self.read()["info"]["participants"]["value"]["text"], "")


class StepsTest(_Base):
    def test_a_save_on_the_current_token_stores_and_returns_the_reread_value(self):
        before = self.read()
        result, body = self.cas("venue", "  별관 회의실 ")
        self.assertEqual(result, {"status": "ok", "value": "별관 회의실", "token": info_cas.token("별관 회의실")})
        self.assertEqual(self.session.venue, "별관 회의실")
        self.assertNotEqual(body["info_rev"], before["info_rev"])
        saved = json.loads((Path(self.session.session_dir) / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["venue"], "별관 회의실")

    def test_a_retry_with_the_same_write_id_is_ok_and_never_stores_twice(self):
        base = self.read()["info"]["agenda"]["token"]
        self.cas("agenda", "첫 안건", base=base, write="retry-1")
        with mock.patch.object(info_cas, "_store") as store:
            again, _ = self.cas("agenda", "첫 안건", base=base, write="retry-1")
        store.assert_not_called()
        self.assertEqual((again["status"], again["value"]), ("ok", "첫 안건"))

    def test_a_retry_after_someone_else_changed_the_unit_is_landed(self):
        base = self.read()["info"]["agenda"]["token"]
        self.cas("agenda", "내 안건", base=base, write="mine")
        self.cas("agenda", "남의 안건", write="theirs")
        late, _ = self.cas("agenda", "내 안건", base=base, write="mine")
        self.assertEqual((late["status"], late["value"]), ("landed", "남의 안건"))
        self.assertEqual(self.session.agenda, "남의 안건")

    def test_a_fresh_session_with_the_same_id_does_not_inherit_prior_writes(self):
        self.cas("agenda", "이전 세션 안건", write="same-write")
        with tempfile.TemporaryDirectory() as other_dir:
            fresh = recording.RecordingSession(
                session_id=self.session.session_id,
                session_dir=Path(other_dir) / self.session.session_id,
                title="데모 주간 회의",
                project="",
            )
            results, stored = info_cas.apply(
                fresh,
                {"agenda": {"value": "이전 세션 안건", "base": info_cas.token(""), "write": "same-write"}},
                lambda body: (body, None),
                web.MeetingsHandlerMixin._meet_apply_info,
            )
            self.assertEqual((results["agenda"]["status"], fresh.agenda), ("ok", "이전 세션 안건"))
            self.assertTrue(stored)

    def test_a_stale_base_with_a_different_value_is_a_conflict_and_not_stored(self):
        stale = self.read()["info"]["venue"]["token"]
        self.cas("venue", "먼저 저장", write="first")
        result, _ = self.cas("venue", "늦게 저장", base=stale, write="second")
        self.assertEqual(result, {"status": "conflict", "value": "먼저 저장", "token": info_cas.token("먼저 저장")})
        self.assertEqual(self.session.venue, "먼저 저장")

    def test_a_value_that_cleans_to_the_current_one_is_ok_even_on_a_stale_base(self):
        result, _ = self.cas("venue", "본관 2층   ", base="0000000000000000")
        self.assertEqual((result["status"], result["value"]), ("ok", "본관 2층"))

    def test_an_invalid_unit_does_not_stop_the_others(self):
        info = self.read()["info"]
        status, body = self.save({
            "venue": {"value": "가" * 201, "base": info["venue"]["token"], "write": "v"},
            "agenda": {"value": "남은 안건", "base": info["agenda"]["token"], "write": "a"},
            "author_model": {"value": "unknown-model", "base": info["author_model"]["token"], "write": "m"},
        })
        self.assertEqual(status, 200)
        results = body["info_results"]
        self.assertEqual((results["venue"]["status"], results["venue"]["value"]), ("invalid", "본관 2층"))
        self.assertEqual(results["author_model"]["status"], "invalid")
        self.assertEqual((results["agenda"]["status"], self.session.agenda), ("ok", "남은 안건"))

    def test_clearing_the_title_reverts_to_the_minutes_title_and_says_so(self):
        result, _ = self.cas("title", "")
        self.assertEqual(result, {"status": "ok", "value": MINUTES_TITLE, "token": info_cas.token(MINUTES_TITLE)})
        self.assertEqual(self.read()["info"]["title"]["value"], MINUTES_TITLE)

    def test_empty_author_model_and_purpose_normalize_to_their_defaults(self):
        self.assertEqual(self.cas("author_model", "", write="m")[0]["value"], "spark")
        self.assertEqual(self.cas("meeting_purpose", "", write="p")[0]["value"], "auto")

    def test_emoji_and_joined_characters_round_trip(self):
        value = "회의실 \U0001F389 \U0001F469‍\U0001F469‍\U0001F467 é"
        result, _ = self.cas("venue", value)
        self.assertEqual((result["status"], result["value"]), ("ok", value))
        self.assertEqual(self.read()["info"]["venue"]["token"], result["token"])


class BundleTest(_Base):
    def test_project_is_saved_as_one_unit(self):
        value = {"project": "다른 사업", "project_source": "etc", "project_id": ""}
        result, _ = self.cas("project", value)
        self.assertEqual((result["status"], result["value"]), ("ok", value))
        self.assertEqual((self.session.project, self.session.project_source, self.session.project_id),
                         ("다른 사업", "etc", ""))

    def test_a_project_bundle_with_a_missing_key_or_bad_source_is_invalid(self):
        current = self.read()["info"]["project"]["value"]
        for value in ({"project": "다른 사업", "project_source": "etc"},
                      {"project": "다른 사업", "project_source": "bogus", "project_id": ""},
                      "다른 사업"):
            result, _ = self.cas("project", value, write="bad")
            self.assertEqual((result["status"], result["value"]), ("invalid", current), value)

    def test_participants_text_and_status_together(self):
        result, _ = self.cas("participants", {"text": "데모기관: 김하나\n예시처: 이두리 ", "status": "planned"})
        self.assertEqual(result["value"], {"text": "데모기관: 김하나\n예시처: 이두리", "status": "planned"})
        self.assertEqual(self.session.participants_raw_path.read_text(encoding="utf-8"), "데모기관: 김하나\n예시처: 이두리")
        self.assertEqual(self.session.participants_status, "planned")

    def test_empty_participants_removes_the_file(self):
        self.cas("participants", {"text": "데모기관: 김하나", "status": ""}, write="set")
        result, _ = self.cas("participants", {"text": "   ", "status": ""}, write="clear")
        empty = {"text": "", "status": ""}
        self.assertEqual(result, {"status": "ok", "value": empty, "token": info_cas.token(empty)})
        self.assertFalse(self.session.participants_raw_path.exists())

    def test_participants_up_to_the_limit_are_kept_and_over_it_are_invalid(self):
        limit = recording.PARTICIPANTS_TEXT_MAX
        full = "가" * limit
        result, _ = self.cas("participants", {"text": full, "status": ""}, write="full")
        self.assertEqual((result["status"], len(result["value"]["text"])), ("ok", limit))
        over, _ = self.cas("participants", {"text": full + "나", "status": ""}, write="over")
        self.assertEqual((over["status"], over["value"]["text"]), ("invalid", full))
        bad_status, _ = self.cas("participants", {"text": "데모기관", "status": "maybe"}, write="st")
        self.assertEqual(bad_status["status"], "invalid")

    def test_whitespace_line_breaks_and_crlf_are_kept_as_the_cleaner_leaves_them(self):
        inner = "데모기관: 김하나  \n\n예시처: 이두리\t"
        result, _ = self.cas("participants", {"text": "\n " + inner + " \n", "status": ""}, write="ws")
        self.assertEqual(result["value"]["text"], inner.rstrip())
        crlf = "데모기관: 김하나\r\n예시처: 이두리"
        result, _ = self.cas("participants", {"text": crlf, "status": ""}, write="crlf")
        self.assertEqual(result["value"]["text"], crlf)
        again, _ = self.cas("participants", {"text": crlf, "status": ""}, base="stale", write="crlf-2")
        self.assertEqual(again["status"], "ok")
        only_space, _ = self.cas("venue", "본관 2층\t", base="stale", write="tab")
        self.assertEqual(only_space["status"], "ok")


class RequestShapeTest(_Base):
    def test_a_malformed_container_is_refused_whole(self):
        token = self.read()["info"]["venue"]["token"]
        good = {"value": "새 장소", "base": token, "write": "ok-id"}
        for units in ([], {}, {"room": good}, {"venue": {"value": "새 장소", "base": token}},
                      {"venue": {**good, "write": "bad id"}}, {"venue": {**good, "write": "x" * 65}},
                      {"venue": {**good, "base": 7}}, {"venue": "새 장소"}):
            status, _ = self.save(units)
            self.assertEqual(status, 400, units)
        status, _ = self.save({"venue": good}, memo_text="메모와 섞인 요청")
        self.assertEqual(status, 400)
        self.assertEqual(self.session.venue, "본관 2층")

    def test_a_restored_note_is_refused_with_412(self):
        token = self.read()["info"]["venue"]["token"]
        status, body = self.save({"venue": {"value": "새 장소", "base": token, "write": "r"}}, revision="old")
        self.assertEqual((status, body["block"]), (412, "note-revision"))

    def test_a_save_without_info_cas_keeps_last_writer_wins_and_logs_one_line(self):
        with self.assertLogs("realminute.info_cas", "WARNING") as logs:
            status, _ = self.request("POST", "/api/meetings/memo",
                                     {"session_id": self.session.session_id, "venue": "옛 탭 장소"},
                                     {"X-Meeting-Revision": self.session.note_revision})
        self.assertEqual((status, self.session.venue), (200, "옛 탭 장소"))
        self.assertEqual(len(logs.records), 1)
        self.assertIn("venue", logs.output[0])


class InfoRevTest(_Base):
    def test_info_rev_moves_for_every_unit(self):
        changes = {
            "title": "다른 제목", "venue": "다른 장소", "agenda": "다른 안건", "meeting_purpose": "progress",
            "author_model": "opus", "participants": {"text": "데모기관: 김하나", "status": "planned"},
            "project": {"project": "데모 사업", "project_source": "fixed", "project_id": "other-project"},
        }
        for unit, value in changes.items():
            before = self.session.info_rev
            result, body = self.cas(unit, value, write=f"rev-{unit}")
            self.assertEqual(result["status"], "ok", unit)
            self.assertNotEqual(body["info_rev"], before, unit)
            self.assertEqual(body["info_rev"], self.session.info_rev, unit)
        before = self.session.info_rev
        self.cas("participants", {"text": "데모기관: 김하나", "status": ""}, write="rev-status")
        self.assertNotEqual(self.session.info_rev, before)

    def test_info_rev_before_is_the_rev_the_save_was_applied_on(self):
        read = self.read()
        _, body = self.cas("venue", "별관", base=read["info"]["venue"]["token"], write="mine-1")
        self.assertEqual(body["info_rev_before"], read["info_rev"])
        self.assertEqual(body["info_rev"], self.session.info_rev)
        self.assertNotEqual(body["info_rev"], body["info_rev_before"])

    def test_info_rev_before_shows_a_change_made_after_the_screen_read(self):
        read = self.read()
        self.cas("agenda", "다른 화면의 안건", write="other-1")
        between = self.session.info_rev
        _, body = self.cas("venue", "별관", base=read["info"]["venue"]["token"], write="mine-1")
        self.assertEqual(body["info_rev_before"], between)
        self.assertNotEqual(body["info_rev_before"], read["info_rev"])


class EditSignalTest(_Base):
    def test_an_info_save_counts_as_editing_without_any_room(self):
        self.assertEqual(self.hub.counts()["editing"], 0)
        self.cas("venue", "입력 중 장소")
        self.assertEqual(self.hub.counts()["editing"], 1)
        with mock.patch.object(live, "EDIT_ACTIVE_SEC", 0):
            self.assertEqual(self.hub.counts()["editing"], 0)

    def test_no_room_is_created_for_a_note_nobody_opened(self):
        self.cas("venue", "아무도 없는 회의")
        self.assertEqual(self.hub.rooms, {})


class ConcurrencyTest(_Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(recording, "_TRASH_LOCK", contextlib.nullcontext())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.entered = threading.Event()
        real = web.MeetingsHandlerMixin._meet_apply_info

        def slow_apply(session, info):
            self.entered.set()
            time.sleep(0.3)
            real(session, info)

        patcher = mock.patch.object(web.MeetingsHandlerMixin, "_meet_apply_info", staticmethod(slow_apply))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_two_saves_on_the_same_base_land_once(self):
        base = self.read()["info"]["venue"]["token"]
        results = {}

        def send(value, write):
            status, body = self.save({"venue": {"value": value, "base": base, "write": write}})
            results[write] = (status, body["info_results"]["venue"])

        threads = [threading.Thread(target=send, args=(f"장소 {n}", f"t{n}")) for n in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        statuses = sorted(r[1]["status"] for r in results.values())
        self.assertEqual(statuses, ["conflict", "ok"])
        winner = next(r[1]["value"] for r in results.values() if r[1]["status"] == "ok")
        self.assertEqual(self.session.venue, winner)
        self.assertTrue(all(r[1]["value"] == winner for r in results.values()))

    def test_an_outside_writer_waits_for_the_save_in_progress(self):
        base = self.read()["info"]["venue"]["token"]
        answer = {}

        def send():
            answer["result"] = self.save({"venue": {"value": "사람이 쓴 장소", "base": base, "write": "p"}})[1]

        saver = threading.Thread(target=send)
        saver.start()
        self.assertTrue(self.entered.wait(5))
        meeting_info.apply_info(self.session, {"venue": "모델이 고친 장소"}, source="ai")
        saver.join(10)
        result = answer["result"]["info_results"]["venue"]
        self.assertEqual((result["status"], result["value"]), ("ok", "사람이 쓴 장소"))
        self.assertEqual(self.session.venue, "모델이 고친 장소")
        self.assertEqual(self.read()["info"]["venue"]["token"], info_cas.token("모델이 고친 장소"))


if __name__ == "__main__":
    unittest.main()
