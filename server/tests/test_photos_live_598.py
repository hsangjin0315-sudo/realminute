"""#598: photo upload/delete must notify other screens over the live channel.

The memo/info/minutes paths push `live.HUB` messages so every open screen
follows; the photo handlers did not, so screen B kept a stale materials
section until reload. These tests fail when the handlers do not broadcast.
"""
from __future__ import annotations

import tempfile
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
        self.invalidated: list[str] = []

    def _key(self, session_dir) -> str:
        return str(Path(session_dir))

    def save_photo(self, session_dir, data: bytes, filename: str) -> str:
        key = self._key(session_dir)
        current = self.store.setdefault(key, [])
        name = f"{len(current) + 1:03d}.jpg"
        current.append(name)
        return name

    def delete_photo(self, session_dir, photo) -> bool:
        key = self._key(session_dir)
        current = self.store.get(key, [])
        name = str(photo or "")
        if name not in current:
            return False
        current.remove(name)
        return True

    def list_photos(self, session_dir):
        return list(self.store.get(self._key(session_dir), []))

    def invalidate_hwpx(self, session_dir) -> None:
        self.invalidated.append(self._key(session_dir))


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
    mixin._meet_read_json = lambda _limit=64 * 1024: dict(mixin._json_body)  # type: ignore[attr-defined]
    return mixin, written


class PhotoLiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.session_dir = Path(self.tmp.name) / "sess-598"
        self.session_dir.mkdir(parents=True)
        self.session = SimpleNamespace(session_id="sess-598", session_dir=self.session_dir)
        self.photos = FakePhotos()
        self._saved_photos = web.meeting_photos
        web.meeting_photos = self.photos  # type: ignore[assignment]

    def tearDown(self):
        web.meeting_photos = self._saved_photos
        self.tmp.cleanup()

    def test_upload_broadcasts_photos_to_other_screens(self):
        mixin, written = _mixin_with_stubs(self.session)
        with mock.patch.object(live.HUB, "broadcast") as broadcast:
            mixin._handle_meet_photo_upload({"session_id": ["sess-598"], "filename": ["a.jpg"]})
        self.assertEqual(written["status"], 200, written)
        self.assertEqual(written["payload"]["photos"], ["001.jpg"])
        self.assertEqual(broadcast.call_count, 1)
        message = broadcast.call_args[0][0]
        self.assertEqual(message["t"], "photos")
        self.assertEqual(message["session_id"], "sess-598")
        self.assertEqual(message["photos"], ["001.jpg"])

    def test_delete_broadcasts_emptied_photos_to_other_screens(self):
        self.photos.store[str(self.session_dir)] = ["001.jpg"]
        mixin, written = _mixin_with_stubs(self.session)
        mixin._json_body = {"session_id": "sess-598", "photo": "001.jpg"}  # type: ignore[attr-defined]
        with mock.patch.object(live.HUB, "broadcast") as broadcast:
            mixin._handle_meet_photo_delete()
        self.assertEqual(written["status"], 200, written)
        self.assertEqual(written["payload"]["photos"], [])
        self.assertEqual(broadcast.call_count, 1)
        message = broadcast.call_args[0][0]
        self.assertEqual(message["t"], "photos")
        self.assertEqual(message["session_id"], "sess-598")
        self.assertEqual(message["photos"], [])

    def test_delete_missing_photo_does_not_broadcast(self):
        mixin, written = _mixin_with_stubs(self.session)
        mixin._json_body = {"session_id": "sess-598", "photo": "nope.jpg"}  # type: ignore[attr-defined]
        with mock.patch.object(live.HUB, "broadcast") as broadcast:
            mixin._handle_meet_photo_delete()
        self.assertEqual(written["status"], 404, written)
        broadcast.assert_not_called()


if __name__ == "__main__":
    unittest.main()
