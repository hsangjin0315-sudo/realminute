from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from realminute import web
from realminute.recording import RecordingServer


class TranscriptWordsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.backend = RecordingServer("127.0.0.1", 0, Path(self.tmp.name) / "recordings", bind=False)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _segments(self, segments):
        sess = self.backend.session_manager.create_session(title="word timing probe")
        (Path(sess.session_dir) / "transcription_bundle.json").write_text(
            json.dumps({"segments": segments}, ensure_ascii=False), encoding="utf-8")
        return web.MeetingsHandlerMixin._meet_transcript_segments(
            web.MeetingsHandlerMixin.__new__(web.MeetingsHandlerMixin), self.backend, sess)

    def test_timed_words_pass_through_sanitized(self):
        rows = self._segments([{
            "speaker": "spk_1", "start_sec": 0.0, "end_sec": 6.0,
            "text": "Synthetic timed paragraph here.",
            "words": [
                {"word": "Synthetic", "start_sec": 0.0, "end_sec": 1.0},
                {"word": "timed", "start_sec": -2.0, "end_sec": 99.0},
                {"word": "missing", "start_sec": 2.0, "end_sec": 3.0},
                {"word": "here.", "start_sec": "junk", "end_sec": 4.0},
                "junk",
            ],
        }, {
            "speaker": "spk_2", "start_sec": 6.0, "end_sec": 9.0,
            "text": "Synthetic legacy row.",
        }])
        self.assertEqual(rows[0]["text"], "Synthetic timed paragraph here.")
        self.assertEqual(rows[0]["words"], [
            {"word": "Synthetic", "start_sec": 0.0, "end_sec": 1.0},
            {"word": "timed", "start_sec": 0.0, "end_sec": 6.0},
        ])
        self.assertNotIn("words", rows[1])
        self.assertEqual((rows[1]["speaker"], rows[1]["start_sec"]), ("spk_2", 6.0))

    def test_oversized_word_list_is_dropped_as_a_whole(self):
        rows = self._segments([{
            "speaker": "spk_1", "start_sec": 0.0, "end_sec": 4.0,
            "text": "Synthetic overflow row.",
            "words": [{"word": "Synthetic", "start_sec": i, "end_sec": i + 1} for i in range(513)],
        }])
        self.assertNotIn("words", rows[0])
        self.assertEqual(rows[0]["text"], "Synthetic overflow row.")


if __name__ == "__main__":
    unittest.main()
