from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute import web
from realminute.recording import RecordingServer


class RecordPress(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(RecordingServer, "always_needs_press", True)
        patch.start()
        self.addCleanup(patch.stop)

    def server(self, setting="1"):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with mock.patch.dict("os.environ", {"MINUTES_REQUIRE_PRESS": setting}):
            server = RecordingServer("127.0.0.1", 0, Path(temp.name), bind=False)
        self.addCleanup(server.server_close)
        return server

    def test_rows_r2_r5_r6(self):
        server = self.server("1")
        self.assertFalse(server.record_may_send("s", "gemini"))
        server.note_record_press("s", {"sends_to": ["gemini"]})
        self.assertEqual([server.record_may_send(sid, place) for sid, place in
                          (("s", "gemini"), ("s", "google"), ("other", "gemini"))], [True, False, False])
        for later_start in (None, {"sends_to": "gemini"}, {}):
            server.note_record_press("s", {"sends_to": ["gemini"]})
            server.note_record_press("s", later_start)
            self.assertFalse(server.record_may_send("s", "gemini"), later_start)

    def test_translation_has_its_own_place_and_a_frame_is_checked_too(self):
        backend = self.server("1")
        session = mock.Mock(session_id="s")
        handler = object.__new__(web.MeetingsHandlerMixin)
        refused = []
        handler._meet_backend_or_503 = lambda: backend
        handler._meet_caption_refused = refused.append
        handler._meet_caption_access = lambda *_: (session, "p")
        handler._meet_caption_int = lambda *_: 0
        handler._meet_caption_receiver = mock.Mock(side_effect=AssertionError("audio path used"))
        backend.note_record_press("s", {"sends_to": ["gemini"]})
        handler._handle_caption_frame({"session_id": ["s"], "run": ["r"]})
        self.assertEqual([r["block"] for r in refused], ["caption-no-consent"])
        backend.note_record_press("s", {"sends_to": ["google"]})
        self.assertFalse(backend.record_may_send("s", "caption-translation"))

    def test_a_withdrawn_press_stops_the_caption_stream(self):
        backend = self.server("1")
        session = mock.Mock(session_id="20261224_000000_합성", owner="p")
        backend.session_manager.get_session_for_write = lambda sid: session
        frames = bytearray()
        for seq in (0, 1):
            frame = web._CAPTION_STREAM_HEADER.pack(seq, seq * 2) + b"\x00\x01"
            frames += bytes([0x82, 0x80 | len(frame)]) + bytes(4) + frame
        heard, sent = [], []

        def accept(*args, **kwargs):
            heard.append(args[3])
            backend.note_record_press(session.session_id, None)
            return True, {"ok": True}

        backend.note_record_press(session.session_id, {"sends_to": ["google"]})
        handler = object.__new__(web.MeetingsHandlerMixin)
        handler.rfile = io.BytesIO(bytes(frames))
        handler._meet_caption_receiver = lambda _: mock.Mock(
            bind_stream=lambda *a: {"ok": True, "sample_rate": 16000}, accept=accept)
        conn = mock.Mock(user={"id": "p"}, closed=False, level=None)
        conn.send = lambda message: sent.append(message) or True
        try:
            handler._meet_caption_stream(backend, conn, {"sid": session.session_id, "run": "a" * 32})
        except EOFError:
            pass
        self.assertEqual(heard, [0])
        self.assertEqual(sent[-1], {"t": "caption.ack", "seq": 1, "ok": False, "block": "caption-no-consent"})

    def test_no_setting_sends_audio_without_a_press(self):
        for setting in ("0", ""):
            self.assertFalse(self.server(setting).record_may_send("s", "gemini"), setting)

    def test_a_press_survives_a_restart_for_its_own_recording_and_places_only(self):
        server = self.server()
        pressed, other = (server.session_manager.create_session(title=t) for t in ("Pressed", "Other"))
        server.note_record_press(pressed.session_id, {"sends_to": ["gemini"]})
        self.assertNotIn("record_press", pressed.to_dict())
        for withdrawn in (False, True):
            if withdrawn:
                server.note_record_press(pressed.session_id, None)
            again = RecordingServer("127.0.0.1", 0, server.recordings_dir, bind=False)
            self.addCleanup(again.server_close)
            self.assertEqual([again.record_may_send(sid, place) for sid, place in (
                (pressed.session_id, "gemini"), (pressed.session_id, "google"), (other.session_id, "gemini"))],
                [not withdrawn, False, False])

    def test_a_press_that_cannot_be_saved_does_not_stop_the_recording(self):
        server = self.server()
        session = server.session_manager.create_session(title="Synthetic")
        with mock.patch.object(session, "_save_metadata", side_effect=OSError("synthetic")):
            server.note_record_press(session.session_id, {"sends_to": ["gemini"]})
        self.assertTrue(server.record_may_send(session.session_id, "gemini"))

    def test_pre_transcription_asks_before_each_chunk(self):
        server = self.server("1")
        session = mock.Mock(session_id="s")
        self.assertFalse(server.pretranscriber.may_send(session))
        server.note_record_press("s", {"sends_to": ["gemini"]})
        self.assertTrue(server.pretranscriber.may_send(session))

    def test_captions_open_only_after_a_press_that_showed_them(self):
        backend = self.server("1")
        session = mock.Mock(session_id="s")
        handler = object.__new__(web.MeetingsHandlerMixin)
        refused = []
        handler._meet_backend_or_503 = lambda: backend
        handler._meet_caption_read = lambda *a, **k: {"session_id": "s"}
        handler._meet_caption_access = lambda *_: (session, "p")
        handler._meet_caption_refused = refused.append
        handler._meet_caption_receiver = mock.Mock(side_effect=AssertionError("audio path opened"))
        backend.note_record_press("s", {"sends_to": ["gemini"]})
        handler._handle_caption_open()
        self.assertEqual([r["block"] for r in refused], ["caption-no-consent"])


if __name__ == "__main__":
    unittest.main()
