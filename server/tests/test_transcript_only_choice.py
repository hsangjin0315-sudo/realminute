from __future__ import annotations

import json
import os
import subprocess
import unittest
from unittest import mock

from realminute import authoring_choices as ac
from realminute import job
from realminute import web
from realminute.fileio import write_session_text
from realminute.recording.inputs import _rebuild_transcript_base
import test_authoring_choices
from meet_http import meet_http
from test_authoring_choices import settings
from test_desktop_authoring import wait

SEGMENTS = {"segments": [{"start": "00:00:00", "end": "00:00:01", "speaker": "A", "text": "합성 발언"}], "metadata": {}}


def transcriber(cmd, *args, **kwargs):
    markdown = cmd[cmd.index("--output-md") + 1]
    data = cmd[cmd.index("--output-json") + 1]
    with open(markdown, "w", encoding="utf-8") as stream:
        stream.write(_rebuild_transcript_base(SEGMENTS["segments"]) + "\n")
    with open(data, "w", encoding="utf-8") as stream:
        json.dump(SEGMENTS, stream, ensure_ascii=False)
    return subprocess.CompletedProcess(cmd, 0, "", "")


class NoAI(unittest.TestCase):
    session = test_authoring_choices.TeamServer.session
    run_job = test_authoring_choices.TeamServer.run_job

    def setUp(self):
        test_authoring_choices.TeamServer.setUp(self)
        patch = mock.patch("realminute.recording.server.authoring_reference",
                           side_effect=AssertionError("no search query leaves"))
        patch.start()
        self.addCleanup(patch.stop)

    def made(self, session, **kwargs):
        with mock.patch.object(self.server, "_run_transcribe_process", side_effect=transcriber) as heard:
            done = self.run_job(session, **kwargs)
        return done, heard.call_count

    def test_row_a6_a_meeting_without_ai_gets_a_transcript_and_no_version(self):
        for stored, items in (("none", {}), ("", {"spark": {"on": False}, "opus": {"on": False}})):
            with self.subTest(stored=stored):
                settings(self.root, **items)
                session = self.session("none")
                if not stored:
                    session.author_model = ""
                    session._save_metadata()
                done, heard = self.made(session)
                self.assertEqual((done["stage"], heard), ("transcript_completed", 1), done)
                self.assertEqual(done["request"]["operation"], "transcript_only")
                self.assertEqual(self.runner.argvs, [])
                self.assertFalse((session.session_dir / "minutes" / "index.json").exists())

    def test_a_transcript_written_on_windows_is_kept(self):
        def on_windows(cmd, *args, **kwargs):
            with mock.patch.object(os, "linesep", "\r\n"):
                write_session_text(cmd[cmd.index("--output-md") + 1], _rebuild_transcript_base(SEGMENTS["segments"]) + "\n")
                write_session_text(cmd[cmd.index("--output-json") + 1], json.dumps(SEGMENTS, ensure_ascii=False))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(self.server, "_run_transcribe_process", side_effect=on_windows):
            done = self.run_job(self.session("none"))
        self.assertEqual((done["stage"], done.get("error")), ("transcript_completed", None))

    def test_the_first_transcript_is_not_counted_as_transcribing_again(self):
        session = self.session("none")
        handler = object.__new__(web.MeetingsHandlerMixin)

        def counted(job_id):
            self.server.job_store.update(job_id, stage="failed", error="전사 실패")
            found = handler._meet_latest_transcript_only_job(self.server, session.session_id)
            terminal = handler._meet_latest_terminal_job(self.server, session.session_id)
            return (found or {}).get("job_id"), (terminal or {}).get("job_id")

        first, _ = self.made(session)
        self.assertTrue(first["request"]["first_transcript"])
        self.assertEqual(counted(first["job_id"]), (None, first["job_id"]))
        again, _ = self.made(session, operation="transcript_only")
        self.assertNotIn("first_transcript", again.get("request") or {})
        self.server.job_store.update(again["job_id"], request={"operation": "transcript_only"})
        self.assertEqual(counted(again["job_id"])[0], again["job_id"])

    def test_row_a6_1_nothing_to_do_when_a_transcript_or_only_a_memo_is_there(self):
        session = self.session("none")
        self.made(session)
        for name, kwargs in (("transcript already there", {}), ("memo only", {"memo_only": True})):
            with self.subTest(name):
                done, heard = self.made(session, **kwargs)
                self.assertEqual((done["stage"], done["error"], heard), ("failed", ac.CHOOSE_AI, 0), done)

    def test_row_a7_transcribing_again_still_runs(self):
        session = self.session("none")
        self.made(session)
        for name, kwargs in (("the menu", {"operation": "transcript_only"}),
                             ("the dialog, same language", {"reuse_transcript": False})):
            with self.subTest(name):
                done, heard = self.made(session, **kwargs)
                self.assertEqual((done["stage"], heard), ("transcript_completed", 1), done)
                self.assertFalse((done.get("request") or {}).get("first_transcript"))

    def test_every_transcription_without_ai_uses_the_language_of_the_meeting(self):
        make = {"dry_run": False, "reuse_transcript": True, "audience": "internal"}
        menu = {"dry_run": False, "operation": "transcript_only"}
        again = {"dry_run": False, "reuse_transcript": False, "audience": "internal"}
        heard = []

        def in_language(cmd, *args, **kwargs):
            language = cmd[cmd.index("--languages") + 1] if "--languages" in cmd else "ko"
            heard.append(language)
            segments = [{**SEGMENTS["segments"][0], "text": f"take {len(heard)} in {language}"}]
            with mock.patch.dict(SEGMENTS, {"segments": segments}):
                return transcriber(cmd)

        for spoken, other in (("en", "ja"), ("ko", "en"), ("ko-en", "ko")):
            session = self.session("none")
            session.speech_language = spoken
            session._save_metadata()
            heard.clear()
            with mock.patch.object(self.server, "_run_transcribe_process", side_effect=in_language), \
                    meet_http(self.server) as call:
                for name, body, language in (
                    ("first transcript", make, spoken),
                    ("the menu", menu, spoken),
                    ("the dialog, language untouched", again, spoken),
                    ("the dialog, same language", {**again, "speech_language": spoken}, spoken),
                    ("the dialog, another language", {**again, "speech_language": other}, other),
                ):
                    with self.subTest(name, spoken=spoken):
                        status, got = call("POST", "/api/meetings/transcribe",
                                           {"session_id": session.session_id, **body})
                        self.assertEqual(status, 202, got)
                        wait(lambda: self.server.job_store.load(got["job_id"])["stage"] in ("transcript_completed", "failed")
                             and not self.server.job_runner.session_running(session.session_id))
                        done = self.server.job_store.load(got["job_id"])
                        self.assertEqual(done["stage"], "transcript_completed", done)
                        self.assertEqual(heard[-1], language.replace("-", ","))
                        self.assertEqual(session.last_transcript_receipt["speech_language"], language)
                        self.assertIn(f"take {len(heard)} in", session.bundle_path.read_text(encoding="utf-8"))
                        self.assertTrue(self.server._verified_transcript_available(session))
                self.assertEqual(len(heard), 5)


if __name__ == "__main__":
    unittest.main()
