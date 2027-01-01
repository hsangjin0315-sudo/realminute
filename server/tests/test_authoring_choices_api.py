from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import authoring_choices as ac
from realminute import job, web
from test_authoring_choices import settings


class Listing(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for patch in (mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"),
                      mock.patch.dict("os.environ", {"GEMINI_API_KEY": "synthetic-secret-key"})):
            patch.start()
            self.addCleanup(patch.stop)

    def test_the_team_without_a_file_sees_spark_opus_and_no_ai(self):
        got = ac.listing(self.root)
        self.assertEqual([c["id"] for c in got["choices"]], ["spark", "opus", "none"])
        self.assertEqual((got["default"], got["voice"]), ("spark", ["gemini"]))
        self.assertEqual(got["choices"][0]["sends_to"], ["codex", "opencode"])
        self.assertEqual(got["choices"][2]["sends_to"], [])

    def test_an_alias_and_a_switch_show_and_no_key_does(self):
        settings(self.root, "gemini", gemini={"on": True, "alias": "빠른 작성"}, opus={"on": False})
        got = ac.listing(self.root)
        self.assertEqual([(c["id"], c["name"]) for c in got["choices"]],
                         [("spark", "Spark"), ("gemini", "빠른 작성"), ("none", "이번엔 AI 없이")])
        self.assertEqual(got["default"], "gemini")
        self.assertNotIn("synthetic-secret-key", json.dumps(got))
        self.assertNotIn("secret", json.dumps(got))

    def test_an_unresolvable_default_is_not_replaced(self):
        settings(self.root, "opus", opus={"on": False})
        self.assertEqual(ac.listing(self.root)["default"], "")

    def test_saving_checks_the_names_and_drops_control_characters(self):
        ac.save(self.root, {"default": "opus", "items": [{"id": "opus", "alias": "\x00긴" + "가" * 80}]})
        name = ac.listing(self.root)["choices"][1]["name"]
        self.assertEqual((name[0], len(name)), ("긴", 40))
        for bad in ({"default": "gpt"}, {"items": [{"id": "spark", "off": True}]}, [], {"items": "x"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ac.save(self.root, bad)
        self.assertEqual(ac.listing(self.root)["default"], "opus")


class Routes(unittest.TestCase):
    def test_the_list_is_readable_and_only_an_administrator_writes_it(self):
        path = "/api/meetings/authoring-choices"
        self.assertIn(path, web._ACCESS_GET)
        self.assertIn(path, web._ACCESS_WRITE)
        self.assertNotIn(path, web._ACCESS_AUTHORING)
        handler = object.__new__(web.MeetingsHandlerMixin)
        sent = []
        handler._err = lambda status, message, **_: sent.append(int(status))
        handler._meet_backend_or_503 = lambda: mock.Mock()
        handler._meet_read_json = lambda limit=None: {}
        handler._meet_is_admin = lambda: False
        with mock.patch.object(web, "_ACCESS", True), mock.patch.object(ac, "save") as save:
            handler._handle_meet_save_choices()
        self.assertEqual(sent, [403])
        save.assert_not_called()

    def test_leaving_meeting_permissions_off_does_not_let_everyone_write_the_list(self):
        handler = object.__new__(web.MeetingsHandlerMixin)
        sent = []
        handler._err = lambda status, message, **_: sent.append(int(status))
        handler._meet_backend_or_503 = lambda: mock.Mock()
        handler._meet_read_json = lambda limit=None: {}
        handler._meet_is_admin = lambda: False
        with mock.patch.object(web, "_ACCESS", False), mock.patch.object(ac, "save") as save:
            handler._handle_meet_save_choices()
        self.assertEqual(sent, [403])
        save.assert_not_called()

    def test_the_list_says_whether_presses_are_enforced(self):
        for enforced in (True, False):
            with self.subTest(enforced), tempfile.TemporaryDirectory() as root:
                handler = object.__new__(web.MeetingsHandlerMixin)
                sent = []
                handler._write_json = lambda status, payload: sent.append(payload)
                backend = mock.Mock(takes_press=True, require_press=enforced, record_places=lambda: ["gemini"])
                backend.session_manager.base_dir = Path(root)
                handler._meet_backend_or_503 = lambda: backend
                handler._route_meetings_get("/api/meetings/authoring-choices", {}, None)
                self.assertEqual((sent[0]["require_press"], sent[0]["record"]), (enforced, ["gemini"]))

    def _guest_route_payload(self, root: Path) -> dict:
        settings(root, "opus", spark={"alias": "합성 별칭"})
        handler = object.__new__(web.MeetingsHandlerMixin)
        sent = []
        handler._write_json = lambda status, payload: sent.append(payload)
        handler._meet_guest = lambda: True
        backend = mock.Mock(takes_press=True, require_press=True, record_places=lambda: ["gemini"])
        backend.session_manager.base_dir = root
        handler._meet_backend_or_503 = lambda: backend
        # `_ensure_host()` re-reads MINUTES_REVIEW_RUNNER from the environment,
        # so pin the environment as well as the module attribute; conftest
        # clears the variable unless MINUTES_ALLOW_REAL_MODEL=1.
        with mock.patch.dict(os.environ, {"MINUTES_REVIEW_RUNNER": "codex"}), \
                mock.patch.object(job, "MINUTES_REVIEW_RUNNER", "codex"), \
                mock.patch.object(web, "_HOST_READY", web._HOST_READY):
            handler._route_meetings_get("/api/meetings/authoring-choices", {}, None)
        return sent[0]

    def test_a_guest_sees_only_what_draws_the_button_of_its_own_writer(self):
        with tempfile.TemporaryDirectory() as root:
            got = self._guest_route_payload(Path(root))
        self.assertEqual(got["choices"], [
            {"id": "spark", "name": "합성 별칭", "sends_to": ["codex", "opencode"]}])
        self.assertEqual((got["default"], got["voice"], got["record"]), ("spark", ["gemini"], ["gemini"]))

    def test_a_guest_route_is_isolated_from_the_conftest_review_runner_env(self):
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.dict(os.environ, {"MINUTES_REVIEW_RUNNER": ""}), \
                mock.patch.object(web, "_HOST_READY", False), \
                mock.patch.object(job, "MINUTES_REVIEW_RUNNER", ""):
            got = self._guest_route_payload(Path(root))
        self.assertEqual(got["choices"][0]["sends_to"], ["codex", "opencode"])

    def test_a_meeting_can_store_any_listed_writer_and_nothing_else(self):
        handler = object.__new__(web.MeetingsHandlerMixin)
        self.assertEqual([handler._meet_clean_author_model(v) for v in ("", "gemini", "Opus", "none", "gpt", 1)],
                         ["spark", "gemini", "opus", "none", None, None])

if __name__ == "__main__":
    unittest.main()
