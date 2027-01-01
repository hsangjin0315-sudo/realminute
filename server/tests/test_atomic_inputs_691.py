"""#691: memo/participant inputs and the authoring bundle save atomically.

A save that fails (full disk, crash mid-write) must leave the previously
saved inputs intact, and a failed bundle refresh must neither truncate the
bundle nor accept a truncated bundle as the valid base.
"""
from __future__ import annotations

import errno
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from realminute.recording.inputs import INPUTS_SECTION_MARKER, refresh_session_inputs_bundle
from realminute.recording.manager import SessionManager


def _enospc_open(real_open):
    def faulty_open(*args, **kwargs):
        f = real_open(*args, **kwargs)
        mode = args[1] if len(args) > 1 else kwargs.get("mode", "r")
        if "w" in str(mode) or "a" in str(mode) or "+" in str(mode):
            def boom(*a, **k):
                raise OSError(errno.ENOSPC, "No space left on device")
            try:
                f.write = boom
            except AttributeError:
                pass
        return f
    return faulty_open


class AtomicInputsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(base_dir=Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_failed_saves_keep_previous_inputs(self):
        s = self.mgr.create_session(title="atomic inputs")
        s.save_memo_raw("original memo text - user acknowledged")
        s.save_speaker_mapping("spk_1=Kim Director")
        s.save_participants_text("Org: Kim Director")
        s.save_extra_paths(["/data/plan.pdf"], "please read")
        s.save_memo_blocks([{"id": "b1", "text": "block one", "clock_ts": "",
                             "audio_sec": None, "source": "none", "updated_ts": ""}])
        before = {
            "memo_raw": s.memo_raw_path.read_bytes(),
            "speaker_mapping": s.speaker_mapping_path.read_bytes(),
            "participants": s.participants_raw_path.read_bytes(),
            "extra_paths": s.extra_paths_path.read_bytes(),
            "memo_blocks": s.memo_blocks_path.read_bytes(),
        }
        self.assertTrue(before["memo_raw"].startswith(b"original memo text"))

        attempts = [
            lambda: s.save_memo_raw("new memo"),
            lambda: s.save_speaker_mapping("spk_1=Lee"),
            lambda: s.save_participants_text("Org2: Lee"),
            lambda: s.save_extra_paths(["/data/other.pdf"], "x"),
            lambda: s.save_memo_blocks([{"id": "b2", "text": "new"}]),
        ]
        with mock.patch.object(io, "open", side_effect=_enospc_open(io.open)):
            for fn in attempts:
                with self.assertRaises(OSError):
                    fn()

        self.assertEqual(s.memo_raw_path.read_bytes(), before["memo_raw"])
        self.assertEqual(s.speaker_mapping_path.read_bytes(), before["speaker_mapping"])
        self.assertEqual(s.participants_raw_path.read_bytes(), before["participants"])
        self.assertEqual(s.extra_paths_path.read_bytes(), before["extra_paths"])
        self.assertEqual(s.memo_blocks_path.read_bytes(), before["memo_blocks"])

    def test_failed_bundle_refresh_keeps_transcript(self):
        s = self.mgr.create_session(title="atomic bundle")
        s.append_chunk_checked(b"audio-bytes-0123456789", seq=None)
        s._save_metadata()
        s.bundle_path.write_text("# meeting bundle\n\nTRANSCRIPT WORDS HERE\n", encoding="utf-8")
        s.save_memo_raw("user memo")
        (s.session_dir / "transcription_bundle.json").write_text(
            json.dumps({"segments": [{"text": "TRANSCRIPT WORDS HERE"}]}), encoding="utf-8")
        before = s.bundle_path.read_bytes()

        with mock.patch.object(io, "open", side_effect=_enospc_open(io.open)):
            ok = refresh_session_inputs_bundle(s)
        self.assertFalse(ok)
        self.assertEqual(s.bundle_path.read_bytes(), before)

        # Disk freed: the next refresh must keep the transcript.
        ok2 = refresh_session_inputs_bundle(s)
        self.assertTrue(ok2)
        bundle = s.bundle_path.read_text(encoding="utf-8")
        self.assertIn("TRANSCRIPT WORDS HERE", bundle)
        self.assertIn(INPUTS_SECTION_MARKER, bundle)

    def test_truncated_bundle_is_not_a_valid_base(self):
        s = self.mgr.create_session(title="torn bundle")
        s.append_chunk_checked(b"audio-bytes", seq=None)
        s._save_metadata()
        s.bundle_path.write_bytes(b"")
        s.save_memo_raw("user memo")

        ok = refresh_session_inputs_bundle(s)
        self.assertFalse(ok)
        self.assertEqual(s.bundle_path.read_bytes(), b"")
        self.assertNotIn(INPUTS_SECTION_MARKER, s.bundle_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
