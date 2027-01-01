import json
import tempfile
import unittest
from pathlib import Path

from realminute.web import MeetingsHandlerMixin


class _Backend:
    def __init__(self, root: Path):
        self.recordings_dir = root


class TestUploadLedgerCap879(unittest.TestCase):
    def test_over_cap_keeps_newest_5000_and_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = _Backend(Path(tmp))
            mixin = MeetingsHandlerMixin()
            keys = {f"key-{i:04d}": {"session_id": f"sid-{i}"} for i in range(5005)}
            with self.assertLogs("realminute.web", level="WARNING") as logs:
                mixin._meet_upload_key_save_or_fail(backend, keys)
            saved = json.loads((Path(tmp) / "upload_keys.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 5000)
            for i in range(5):
                self.assertNotIn(f"key-{i:04d}", saved)
            self.assertIn("key-0005", saved)
            self.assertIn("key-5004", saved)
            self.assertTrue(any("evicted 5 oldest" in line for line in logs.output),
                            f"warning must name the evicted count: {logs.output}")

    def test_under_cap_keeps_everything(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = _Backend(Path(tmp))
            mixin = MeetingsHandlerMixin()
            keys = {f"key-{i:04d}": {"session_id": f"sid-{i}"} for i in range(505)}
            with self.assertNoLogs("realminute.web", level="WARNING"):
                mixin._meet_upload_key_save_or_fail(backend, keys)
            saved = json.loads((Path(tmp) / "upload_keys.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 505)
            self.assertIn("key-0000", saved)


if __name__ == "__main__":
    unittest.main()
