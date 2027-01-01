"""#598 follow-up: overlapping photo updates must publish in order.

Two uploads (or deletes) can run on neighboring threads of the
ThreadingHTTPServer. Snapshot capture and delivery must be one ordered step:
a viewer that keeps the highest-numbered list must end on the newest photos,
never on a stale list broadcast last. Without the lock + version, handler A
captures [a.jpg], pauses before broadcast, handler B captures and broadcasts
[a.jpg, b.jpg], then A broadcasts its older [a.jpg] last and every idle
viewer hides b.jpg until reload.
"""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from realminute import live, web


class FakePhotos:
    class PhotoError(Exception):
        pass

    PHOTO_MAX_BYTES = 40 * 1024 * 1024

    def __init__(self):
        self.store: dict[str, list[str]] = {}

    def _key(self, session_dir) -> str:
        return str(Path(session_dir))

    def save_photo(self, session_dir, data: bytes, filename: str) -> str:
        current = self.store.setdefault(self._key(session_dir), [])
        name = f"{len(current) + 1:03d}.jpg"
        current.append(name)
        return name

    def list_photos(self, session_dir):
        return list(self.store.get(self._key(session_dir), []))

    def invalidate_hwpx(self, session_dir) -> None:
        pass


def _mixin_with_stubs(session, body: bytes = b"fake-jpeg"):
    mixin = web.MeetingsHandlerMixin.__new__(web.MeetingsHandlerMixin)
    mixin._meet_backend_or_503 = lambda: SimpleNamespace()  # type: ignore[attr-defined]
    mixin._meet_session = lambda _backend, _sid: session  # type: ignore[attr-defined]
    mixin._meet_read_body = lambda _limit: body  # type: ignore[attr-defined]
    mixin._meet_write_body_unread = lambda _msg: None  # type: ignore[attr-defined]
    written: dict = {}

    def _write_json(status, payload):
        written["status"] = int(status)
        written["payload"] = payload

    mixin._write_json = _write_json  # type: ignore[attr-defined]
    mixin._err = lambda status, error: _write_json(status, {"ok": False, "error": error})  # type: ignore[attr-defined]
    return mixin, written


class PhotoOrderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.session_dir = Path(self.tmp.name) / "sess-order"
        self.session_dir.mkdir(parents=True)
        self.session = SimpleNamespace(session_id="sess-order", session_dir=self.session_dir)
        self.photos = FakePhotos()
        self._saved_photos = web.meeting_photos
        web.meeting_photos = self.photos  # type: ignore[assignment]

    def tearDown(self):
        web.meeting_photos = self._saved_photos
        self.tmp.cleanup()

    def test_successive_uploads_number_their_broadcasts(self):
        mixin, _ = _mixin_with_stubs(self.session)
        with mock.patch.object(live.HUB, "broadcast") as broadcast:
            mixin._handle_meet_photo_upload({"session_id": ["sess-order"], "filename": ["a.jpg"]})
            mixin._handle_meet_photo_upload({"session_id": ["sess-order"], "filename": ["b.jpg"]})
        versions = [call[0][0]["v"] for call in broadcast.call_args_list]
        self.assertEqual(len(versions), 2)
        self.assertLess(versions[0], versions[1])
        self.assertEqual(broadcast.call_args_list[-1][0][0]["photos"], ["001.jpg", "002.jpg"])

    def test_overlapping_uploads_never_publish_stale_last(self):
        """A's broadcast pauses after capture; B runs fully; A resumes.

        The viewer keeps the highest-numbered list, so it must end on the
        full list. Without ordered publication the stale [a.jpg] lands last.
        """
        mixin_a, _ = _mixin_with_stubs(self.session, body=b"a")
        mixin_b, _ = _mixin_with_stubs(self.session, body=b"b")
        delivered: list[dict] = []
        a_inside_broadcast = threading.Event()
        release_a = threading.Event()

        def spy_broadcast(message):
            if message.get("photos") == ["a.jpg"]:
                a_inside_broadcast.set()
                self.assertTrue(release_a.wait(timeout=10), "deadlock in test")
            delivered.append(dict(message))

        with mock.patch.object(
            self.photos, "list_photos", side_effect=[["a.jpg"], ["a.jpg", "b.jpg"]]
        ), mock.patch.object(live.HUB, "broadcast", side_effect=spy_broadcast):
            thread_a = threading.Thread(
                target=mixin_a._handle_meet_photo_upload,
                args=({"session_id": ["sess-order"], "filename": ["a.jpg"]},),
            )
            thread_a.start()
            self.assertTrue(a_inside_broadcast.wait(timeout=10), "A never reached broadcast")
            thread_b = threading.Thread(
                target=mixin_b._handle_meet_photo_upload,
                args=({"session_id": ["sess-order"], "filename": ["b.jpg"]},),
            )
            thread_b.start()
            thread_b.join(timeout=5)
            release_a.set()
            thread_a.join(timeout=10)
            thread_b.join(timeout=10)
        self.assertFalse(thread_a.is_alive())
        self.assertFalse(thread_b.is_alive())
        self.assertEqual(len(delivered), 2, delivered)
        versions = [message["v"] for message in delivered]
        self.assertEqual(versions, sorted(versions), delivered)
        self.assertLess(versions[0], versions[1])
        self.assertEqual(delivered[-1]["photos"], ["a.jpg", "b.jpg"], delivered)
        newest = max(delivered, key=lambda message: message["v"])
        self.assertEqual(newest["photos"], ["a.jpg", "b.jpg"], delivered)


if __name__ == "__main__":
    unittest.main()
