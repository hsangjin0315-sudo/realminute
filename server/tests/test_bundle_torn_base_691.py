"""#691 follow-up: a nonempty truncated bundle is never a valid refresh base.

The transcript base is validated against transcription_bundle.json (or the
memo-only bundle shape); a torn base is rebuilt from that trustworthy source
instead of being accepted with the transcript missing.
"""
from __future__ import annotations

import errno
import io
import json
import os
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from realminute.recording.inputs import (
    INPUTS_SECTION_MARKER,
    MEMO_ONLY_BUNDLE,
    prepare_memo_only_bundle,
    refresh_session_inputs_bundle,
    session_inputs_bundle_is_complete,
)
from realminute.recording.manager import SessionManager
from realminute.recording.server import RecordingServer
from realminute.transcribe import format_meeting_input_markdown
from reference_consent_fixture import reference_consent_given

SEGMENTS = [
    {"speaker": "spk_1", "start": "00:00:01", "end": "00:00:05",
     "text": "합의합니다"},
    {"speaker": "spk_2", "start": "00:00:06", "end": "00:00:10",
     "text": "다음 주까지 보고합니다"},
]

FULL_BUNDLE = (
    "# 회의 원시 전사록 및 통합 컨텍스트\n\n"
    "## [상세 전사 세그먼트]\n\n"
    "**[spk_1] 00:00:01 ~ 00:00:05**\n합의합니다\n\n"
    "**[spk_2] 00:00:06 ~ 00:00:10**\n다음 주까지 보고합니다\n"
)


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


class TornBundleBaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = SessionManager(base_dir=Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _session_with_transcript(self):
        s = self.mgr.create_session(title="torn base")
        s.append_chunk_checked(b"audio-bytes-0123456789", seq=None)
        s._save_metadata()
        (s.session_dir / "transcription_bundle.json").write_text(json.dumps(
            {"metadata": {}, "segments": SEGMENTS, "notes": [],
             "context": [], "custom_vocabulary_count": 0},
            ensure_ascii=False), encoding="utf-8")
        s.bundle_path.write_text(FULL_BUNDLE, encoding="utf-8")
        s.save_memo_raw("user memo")
        return s

    def test_nonempty_truncated_base_is_rebuilt(self):
        s = self._session_with_transcript()
        # Historical in-place write tore the bundle to a nonempty prefix.
        s.bundle_path.write_text("# 회의 원시 전사록 및 통합 컨텍스트\n",
                                 encoding="utf-8")

        ok = refresh_session_inputs_bundle(s)

        self.assertTrue(ok)
        bundle = s.bundle_path.read_text(encoding="utf-8")
        self.assertIn("합의합니다", bundle)
        self.assertIn("다음 주까지 보고합니다", bundle)
        self.assertIn("## [상세 전사 세그먼트]", bundle)
        self.assertIn("user memo", bundle)
        self.assertIn(INPUTS_SECTION_MARKER, bundle)

    def test_tail_truncation_after_marker_is_rebuilt(self):
        s = self._session_with_transcript()
        # Torn right after the first segment: marker kept, tail lost.
        s.bundle_path.write_text(
            "# 회의 원시 전사록 및 통합 컨텍스트\n\n"
            "## [상세 전사 세그먼트]\n\n"
            "**[spk_1] 00:00:01 ~ 00:00:05**\n합의합니다\n",
            encoding="utf-8")

        ok = refresh_session_inputs_bundle(s)

        self.assertTrue(ok)
        bundle = s.bundle_path.read_text(encoding="utf-8")
        self.assertIn("합의합니다", bundle)
        self.assertIn("다음 주까지 보고합니다", bundle)
        self.assertIn("user memo", bundle)

    def test_intact_base_is_kept_byte_identical(self):
        s = self._session_with_transcript()
        before = s.bundle_path.read_bytes()

        ok = refresh_session_inputs_bundle(s)

        self.assertTrue(ok)
        bundle = s.bundle_path.read_text(encoding="utf-8")
        self.assertTrue(bundle.startswith(before.decode("utf-8")))
        self.assertIn("다음 주까지 보고합니다", bundle)

    def test_failed_refresh_on_torn_base_keeps_bytes(self):
        s = self._session_with_transcript()
        s.bundle_path.write_text("# 회의 원시 전사록 및 통합 컨텍스트\n",
                                 encoding="utf-8")
        before = s.bundle_path.read_bytes()

        with mock.patch.object(io, "open", side_effect=_enospc_open(io.open)):
            ok = refresh_session_inputs_bundle(s)

        self.assertFalse(ok)
        self.assertEqual(s.bundle_path.read_bytes(), before)

    def test_torn_memo_only_bundle_is_restored(self):
        s = self.mgr.create_session(title="torn memo-only")
        s.append_chunk_checked(b"audio-bytes", seq=None)
        s._save_metadata()
        prepare_memo_only_bundle(s)
        self.assertIn("## 전사", s.bundle_path.read_text(encoding="utf-8"))
        s.save_memo_raw("user memo")
        s.bundle_path.write_text("# 회의 입력\n", encoding="utf-8")

        ok = refresh_session_inputs_bundle(s)

        self.assertTrue(ok)
        bundle = s.bundle_path.read_text(encoding="utf-8")
        self.assertIn("## 전사", bundle)
        self.assertIn("(없음 — 녹음에 소리가 없음)", bundle)
        self.assertIn("user memo", bundle)
        self.assertEqual(
            bundle.split(INPUTS_SECTION_MARKER)[0].strip(),
            MEMO_ONLY_BUNDLE.strip())

    def _set_segments(self, session, segments):
        (session.session_dir / "transcription_bundle.json").write_text(
            json.dumps({"segments": segments}, ensure_ascii=False), encoding="utf-8")

    def _render(self, segments, **kwargs):
        return format_meeting_input_markdown(
            {}, segments, [], kwargs.pop("context_cards", []), [], **kwargs)

    def _assert_transcript(self, session, segments):
        bundle = session.bundle_path.read_text(encoding="utf-8")
        transcript = bundle.split("## [상세 전사 세그먼트]\n", 1)[1]
        transcript = transcript.split(INPUTS_SECTION_MARKER, 1)[0]
        expected = self._render(segments).split("## [상세 전사 세그먼트]\n", 1)[1]
        self.assertEqual(transcript.strip(), expected.strip())
        self.assertIn("user memo", bundle)
        self.assertTrue(session_inputs_bundle_is_complete(session))

    def test_repeated_and_subsumed_turns_cannot_share_one_occurrence(self):
        cases = [
            ("합의합니다", "합의합니다"),
            ("다음 주까지 보고합니다", "보고합니다"),
            ("합의합니다", ""),
        ]
        for first_text, second_text in cases:
            with self.subTest(first=first_text, second=second_text):
                s = self._session_with_transcript()
                segments = [dict(SEGMENTS[0], text=first_text),
                            dict(SEGMENTS[1], text=second_text)]
                self._set_segments(s, segments)
                full = self._render(segments)
                s.bundle_path.write_text(full[:full.rindex("**[spk_2]")], encoding="utf-8")

                self.assertTrue(refresh_session_inputs_bundle(s))
                self._assert_transcript(s, segments)

    def test_identical_turn_headers_still_require_two_occurrences(self):
        s = self._session_with_transcript()
        segments = [dict(SEGMENTS[0]), dict(SEGMENTS[0])]
        self._set_segments(s, segments)
        full = self._render(segments)
        s.bundle_path.write_text(full[:full.rindex("**[spk_1]")], encoding="utf-8")

        self.assertTrue(refresh_session_inputs_bundle(s))
        self._assert_transcript(s, segments)

    def test_partial_last_turn_is_rebuilt_with_long_repeated_text(self):
        s = self._session_with_transcript()
        text = "Synthetic repeated transcript. " * 10000
        segments = [dict(SEGMENTS[0], text=text), dict(SEGMENTS[1], text=text)]
        self._set_segments(s, segments)
        full = self._render(segments)
        s.bundle_path.write_text(full[:-1000], encoding="utf-8")

        self.assertTrue(refresh_session_inputs_bundle(s))
        self._assert_transcript(s, segments)

    def test_changed_order_speaker_and_times_are_reconstructed(self):
        cases = [
            list(reversed(SEGMENTS)),
            [SEGMENTS[0], dict(SEGMENTS[1], speaker="spk_1")],
            [SEGMENTS[0], dict(SEGMENTS[1], start="00:00:01", end="00:00:05")],
        ]
        for damaged in cases:
            with self.subTest(damaged=damaged):
                s = self._session_with_transcript()
                s.bundle_path.write_text(self._render(damaged), encoding="utf-8")

                self.assertTrue(refresh_session_inputs_bundle(s))
                self._assert_transcript(s, SEGMENTS)

    def test_memo_and_context_text_cannot_stand_in_for_a_transcript_turn(self):
        missing_turn = "**[spk_2] 00:00:06 ~ 00:00:10**\n다음 주까지 보고합니다"
        for outside in (
                {"memo_raw": missing_turn},
                {"context_cards": [{"title": "Synthetic context", "path": "synthetic.md",
                                    "snippet": missing_turn}]}):
            with self.subTest(section=outside):
                s = self._session_with_transcript()
                full = self._render(SEGMENTS, **outside)
                s.bundle_path.write_text(full[:full.rindex("**[spk_2]")], encoding="utf-8")

                self.assertTrue(refresh_session_inputs_bundle(s))
                self._assert_transcript(s, SEGMENTS)

    def test_intact_turn_notes_and_context_are_preserved(self):
        s = self._session_with_transcript()
        segments = [dict(SEGMENTS[0], matched_notes=["Synthetic aligned note"]), SEGMENTS[1]]
        self._set_segments(s, segments)
        full = self._render(segments, memo_raw="Original free memo", context_cards=[
            {"title": "Synthetic context", "path": "synthetic.md", "snippet": "Context bytes"}])
        s.bundle_path.write_text(full, encoding="utf-8")

        self.assertTrue(refresh_session_inputs_bundle(s))
        self.assertTrue(s.bundle_path.read_bytes().startswith(full.encode("utf-8")))
        self._assert_transcript(s, segments)

    def test_unavailable_sidecars_refuse_even_nonempty_bases_without_writing(self):
        sidecars = [None, b"{", b"\xff", b"[]", b"{}", b'{"segments": null}',
                    b'{"segments": "lost"}', b'{"segments": [null]}',
                    b'{"segments": [{"text": "valid"}, null]}',
                    b'{"segments": [{"text": 7}]}',
                    b'{"segments": [{"text": "valid", "start": -1}]}',
                    b'{"segments": [{"text": "valid", "matched_notes": null}]}']
        for sidecar in sidecars:
            for base in ("# 회의 원시 전사록 및 통합 컨텍스트\n", FULL_BUNDLE):
                with self.subTest(sidecar=sidecar, base=base):
                    s = self._session_with_transcript()
                    source = s.session_dir / "transcription_bundle.json"
                    if sidecar is None:
                        source.unlink()
                    else:
                        source.write_bytes(sidecar)
                    s.bundle_path.write_text(base, encoding="utf-8")
                    before = (s.bundle_path.read_bytes(), s.memo_raw_path.read_bytes(),
                              s.meta_path.read_bytes())

                    with mock.patch("realminute.recording.inputs.atomic_write_bytes") as write:
                        self.assertFalse(refresh_session_inputs_bundle(s))
                    write.assert_not_called()
                    self.assertFalse(session_inputs_bundle_is_complete(s))
                    self.assertEqual((s.bundle_path.read_bytes(), s.memo_raw_path.read_bytes(),
                                      s.meta_path.read_bytes()), before)

    def test_unreadable_sidecar_refuses_refresh_and_cleanup(self):
        s = self._session_with_transcript()
        s.memo_raw_path.unlink()
        s.bundle_path.write_text(FULL_BUNDLE + INPUTS_SECTION_MARKER + "\nstale inputs\n",
                                 encoding="utf-8")
        before = s.bundle_path.read_bytes()
        source = s.session_dir / "transcription_bundle.json"
        real_read = Path.read_text

        def read(path, *args, **kwargs):
            if path == source:
                raise PermissionError(errno.EACCES, "Synthetic read failure")
            return real_read(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", new=read):
            self.assertFalse(refresh_session_inputs_bundle(s))
        self.assertEqual(s.bundle_path.read_bytes(), before)

    def test_sidecar_recovery_after_reload_preserves_acknowledged_inputs(self):
        s = self._session_with_transcript()
        s.bundle_path.write_text("# 회의 원시 전사록 및 통합 컨텍스트\n", encoding="utf-8")
        source = s.session_dir / "transcription_bundle.json"
        source_before = source.read_bytes()
        before = (s.bundle_path.read_bytes(), s.memo_raw_path.read_bytes(), s.meta_path.read_bytes())
        source.write_bytes(b"{")
        self.assertFalse(refresh_session_inputs_bundle(s))
        reloaded = SessionManager(base_dir=Path(self.tmp.name)).get_session(s.session_id)
        self.assertIsNotNone(reloaded)
        self.assertFalse(refresh_session_inputs_bundle(reloaded))
        self.assertEqual((s.bundle_path.read_bytes(), s.memo_raw_path.read_bytes(),
                          s.meta_path.read_bytes()), before)

        source.write_bytes(source_before)
        self.assertTrue(refresh_session_inputs_bundle(reloaded))
        self._assert_transcript(reloaded, SEGMENTS)
        self.assertEqual(s.memo_raw_path.read_bytes(), before[1])
        self.assertEqual(s.meta_path.read_bytes(), before[2])

    def test_partial_reconstruction_write_keeps_original_bytes_until_retry(self):
        s = self._session_with_transcript()
        s.bundle_path.write_text("# 회의 원시 전사록 및 통합 컨텍스트\n", encoding="utf-8")
        before = (s.bundle_path.read_bytes(), s.memo_raw_path.read_bytes(), s.meta_path.read_bytes())
        real_fdopen = os.fdopen

        def partial_fdopen(*args, **kwargs):
            stream = real_fdopen(*args, **kwargs)
            real_write = stream.write

            def partial_write(data):
                real_write(data[:len(data) // 2])
                stream.flush()
                raise OSError(errno.ENOSPC, "Synthetic partial write")

            stream.write = partial_write
            return stream

        with mock.patch("realminute.fileio.os.fdopen", side_effect=partial_fdopen):
            self.assertFalse(refresh_session_inputs_bundle(s))
        self.assertEqual((s.bundle_path.read_bytes(), s.memo_raw_path.read_bytes(),
                          s.meta_path.read_bytes()), before)
        self.assertEqual(list(s.session_dir.glob(s.bundle_path.name + ".*.tmp")), [])
        reloaded = SessionManager(base_dir=Path(self.tmp.name)).get_session(s.session_id)
        self.assertIsNotNone(reloaded)
        self.assertTrue(refresh_session_inputs_bundle(reloaded))
        self._assert_transcript(reloaded, SEGMENTS)
        self.assertEqual(s.memo_raw_path.read_bytes(), before[1])
        self.assertEqual(s.meta_path.read_bytes(), before[2])

    def test_memo_only_truncation_after_transcript_heading_is_repaired(self):
        s = self.mgr.create_session(title="Synthetic truncated memo-only")
        prepare_memo_only_bundle(s)
        s.save_memo_raw("user memo")
        s.bundle_path.write_text(MEMO_ONLY_BUNDLE.split("(없음", 1)[0], encoding="utf-8")

        self.assertTrue(refresh_session_inputs_bundle(s))
        self.assertEqual(s.bundle_path.read_text(encoding="utf-8").split(INPUTS_SECTION_MARKER)[0].strip(),
                         MEMO_ONLY_BUNDLE.strip())

    def test_verified_no_input_noop_remains_complete(self):
        s = self._session_with_transcript()
        s.memo_raw_path.unlink()
        before = s.bundle_path.read_bytes()

        self.assertFalse(refresh_session_inputs_bundle(s))
        self.assertTrue(session_inputs_bundle_is_complete(s))
        self.assertEqual(s.bundle_path.read_bytes(), before)

    def test_authoring_stops_when_refresh_cannot_supply_a_complete_transcript(self):
        for reused in (False, True):
            for failure in ("missing_source", "failed_reconstruction"):
                with self.subTest(reused=reused, failure=failure):
                    s = self._session_with_transcript()
                    s.bundle_path.write_text("# 회의 원시 전사록 및 통합 컨텍스트\n", encoding="utf-8")
                    if failure == "missing_source":
                        (s.session_dir / "transcription_bundle.json").unlink()
                    backend = SimpleNamespace(
                        _minutes_job_cancelled=mock.Mock(return_value=False),
                        _hold_for_low_transcript=mock.Mock(return_value=False),
                        _minutes_version_numbers=mock.Mock(return_value=set()),
                        _refusal=mock.Mock(return_value=None),
                        _effective_reference_choice=mock.Mock(return_value=(None, False, [])),
                        _consent_gate=mock.Mock(return_value=lambda: None),
                        _review_gate=mock.Mock(return_value=lambda: None),
                        _requester=mock.Mock(return_value=None),
                        _bind_progress=lambda job_id: nullcontext(), authoring_runner=mock.Mock(),
                        _chat=mock.Mock(), job_store=mock.Mock(), broadcaster=mock.Mock())
                    before = s.bundle_path.read_bytes()
                    with mock.patch("realminute.recording.server.trigger_meeting_pipeline_integration",
                                    side_effect=RuntimeError("Synthetic writer must not run")) as author, \
                            mock.patch("realminute.recording.inputs.atomic_write_bytes",
                                       side_effect=OSError(errno.ENOSPC, "Synthetic full disk")):
                        RecordingServer._run_minutes_authoring_phase(
                            backend, "synthetic-job", s, dry_run=False, profile=None,
                            meeting_date=None, output="synthetic transcription", transcript_reused=reused,
                            memo_only_used=False, mode="live")

                    author.assert_not_called()
                    backend.broadcaster.broadcast.assert_not_called()
                    update = backend.job_store.update.call_args.kwargs
                    self.assertEqual(update["stage"], "failed")
                    self.assertEqual(update["result"]["failure_kind"], "bundle_incomplete")
                    self.assertIn("다시 전사", update["error"])
                    self.assertEqual(s.review_stage, "failed")
                    self.assertEqual(s.bundle_path.read_bytes(), before)
                    self.assertEqual(s.memo_raw_path.read_text(encoding="utf-8"), "user memo")


if __name__ == "__main__":
    unittest.main()
