#!/usr/bin/env python3
"""realminute.recording 시험 — 녹음 조각 수신·세션 저장·복원·작업 연계·검토·첨부."""
from __future__ import annotations

import datetime
from http.client import RemoteDisconnected
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from synthetic_gap_audio import synthetic_webm_chunks
from meet_http import meet_http
from read_fault import unreadable
from reference_consent_fixture import reference_consent_given
from test_retry_accept_race_571 import _post_meet_transcribe


# 단어집 2단계: 이 모듈의 테스트는 실제 단어집 저장소·위키·캐시를 건드리지 않는다.
# 힌트·학습을 검사하는 테스트만 가짜 공급자를 patch해서 쓴다.
os.environ["MINUTES_VOCAB_PROVIDER"] = "none"

from realminute import authoring_choices
from realminute.transcribe import parse_timestamped_notes  # Phase 1 호환성 검증
import realminute.job as _mmj_for_review_env  # noqa: E402
from realminute.job import (
    GATE_IDS,
    GATE_RECEIPT_FILENAME,
    JobStore,
    OpencodeAuthoringAdapter,
    normalize_doc_profile,
    validate_minutes_text,
)
from realminute.recording import (
    RecordingServer,
    RecordingSession,
    SessionManager,
    clean_speaker_mapping,
    format_bytes,
    format_seconds_to_time,
    prepare_weekly_plan_input,
    sanitize_filename,
    session_meeting_meta,
    store_optional_inputs,
    transcribe_timeout_for,
    trigger_meeting_pipeline_integration,
)
from realminute.fake_models import FakeAuthoringRunner, FakeReviewRunner

# 끝난 단계만 둔다. "transcribed"(전사 완료·작성 전)는 중간 단계라 넣지 않는다 — 넣으면
# 부하가 걸릴 때 작성 전 순간을 붙잡아 일찍 돌아온다(2026-10-04, 전사 분량 검사가 그 틈을 넓혔다).
TERMINAL_JOB_STAGES = (
    "review_pending", "validation_failed", "failed",
    "unclear_retry_needed", "author_skipped", "simulated", "transcript_low",
)


_saved_review_runner_env = None


def setUpModule():
    # 기존 테스트는 가짜 실행기의 검토 경로를 타므로 Opus 기본값을 끈다.
    # Opus 라우팅 자체는 RealMinute server/tests/test_job.py에서 계약 검증한다.
    global _saved_review_runner_env
    _saved_review_runner_env = _mmj_for_review_env.MINUTES_REVIEW_RUNNER
    _mmj_for_review_env.MINUTES_REVIEW_RUNNER = ""


def tearDownModule():
    _mmj_for_review_env.MINUTES_REVIEW_RUNNER = _saved_review_runner_env


def fake_subprocess(run):
    """`realminute.recording.subprocess` 대역: 전사 실행은 Popen 경유이므로 `run` 대역을 Popen으로 감싼다."""
    ns = SimpleNamespace(run=run, PIPE=subprocess.PIPE,
                         TimeoutExpired=subprocess.TimeoutExpired,
                         CompletedProcess=subprocess.CompletedProcess)

    class _Popen:
        pid = 0  # 0 이하 pid에는 신호를 보내지 않는다

        def __init__(self, cmd, **kwargs):
            self._cmd, self._kwargs = cmd, kwargs
            self.returncode = None

        def communicate(self, timeout=None):
            kwargs = {k: v for k, v in self._kwargs.items() if k != "start_new_session"}
            done = ns.run(self._cmd, **kwargs)
            self.returncode = done.returncode
            return done.stdout, done.stderr

    ns.Popen = _Popen
    return ns


class MockTranscription:
    """전사 호출을 테스트 fixture로 대체한다. 환경·자격증명에 접근하지 않는다."""

    @staticmethod
    def pipeline(**kwargs):
        text = "# 테스트 전사 입력\n\n" + Path(kwargs["notes_path"]).read_text(encoding="utf-8")
        Path(kwargs["output_md"]).write_text(text, encoding="utf-8")
        return {"markdown": text}

    @classmethod
    def run(cls, argv, **kwargs):
        if list(argv[1:4]) != ["-m", "realminute.transcribe", "transcribe"]:
            raise AssertionError("테스트에서 예상하지 않은 subprocess 실행")
        result = cls.pipeline(
            notes_path=argv[argv.index("--notes") + 1],
            output_md=argv[argv.index("--output-md") + 1],
        )
        Path(argv[argv.index("--output-json") + 1]).write_text(
            json.dumps({"test_fixture": True, "text": result["markdown"]}), encoding="utf-8"
        )
        # Supply the same reconstruction source as a successful real transcription.
        source = Path(argv[argv.index("--output-json") + 1])
        structured = json.loads(source.read_text(encoding="utf-8"))
        structured["segments"] = [{"text": result["markdown"]}]
        source.write_text(json.dumps(structured), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, stdout="test fixture", stderr="")

    def __enter__(self):
        self._pipeline = unittest.mock.patch("realminute.transcribe.run_transcription_pipeline", side_effect=self.pipeline)
        self._process = unittest.mock.patch(
            "realminute.recording.subprocess", fake_subprocess(self.run)
        )
        self._pipeline.start()
        self._process.start()
        return self

    def __exit__(self, *exc):
        self._process.stop()
        self._pipeline.stop()
        return False


class TestRecordingServerCore(unittest.TestCase):
    """세션 관리, 바이트 포맷팅, 브로드캐스터 단위 테스트."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_cloud_auto_stop_uses_confirmed_quiet_time_after_relay_catches_up(self):
        from realminute.recording import RECORDING_AUTO_STOP_SEC
        session = self.mgr.create_session(title="Synthetic delayed relay")
        session.recording_relay = "cloud"
        session.recording_started_at = (datetime.datetime.now() - datetime.timedelta(hours=6)).isoformat()
        self.assertFalse(session.auto_stop_if_overdue(), "unknown relay state preserves audio")
        session.note_relay(quiet_sec=1, behind_parts=20)
        self.assertFalse(session.auto_stop_if_overdue())
        session.note_relay(quiet_sec=RECORDING_AUTO_STOP_SEC + 1, behind_parts=1)
        self.assertFalse(session.auto_stop_if_overdue(), "undelivered chunks prevent auto-stop")
        session.note_relay(quiet_sec=RECORDING_AUTO_STOP_SEC + 1, behind_parts=0)
        self.assertTrue(session.auto_stop_if_overdue())

    def test_format_seconds_and_sanitize(self):
        self.assertEqual(format_seconds_to_time(0), "00:00")
        self.assertEqual(format_seconds_to_time(65), "01:05")
        self.assertEqual(format_seconds_to_time(3665), "01:01:05")
        self.assertEqual(sanitize_filename("2026/09/11 회의 !"), "20260911_회의")

    def test_format_bytes(self):
        self.assertEqual(format_bytes(512), "512 B")
        self.assertEqual(format_bytes(1024), "1.0 KB")
        self.assertEqual(format_bytes(1024 * 1024 * 2), "2.00 MB")

    def test_session_creation_and_chunk_streaming(self):
        session = self.mgr.create_session(title="NIDF_협의", project="NIDF")
        self.assertTrue(session.session_dir.exists())
        self.assertTrue(session.audio_path.exists())
        self.assertTrue(session.notes_path.exists())
        self.assertTrue(session.meta_path.exists())

        # Stream 3 chunks
        chunk1 = b"RIFF" + b"\x00" * 20
        chunk2 = b"WAVE" + b"\x01" * 20
        chunk3 = b"data" + b"\x02" * 20

        session.append_chunk_checked(chunk1, seq=0)["bytes_written"]
        session.append_chunk_checked(chunk2, seq=1)["bytes_written"]
        session.append_chunk_checked(chunk3, seq=2)["bytes_written"]

        self.assertEqual(session.chunks_received, 3)
        self.assertEqual(session.bytes_written, len(chunk1) + len(chunk2) + len(chunk3))
        self.assertEqual(session.audio_path.read_bytes(), chunk1 + chunk2 + chunk3)

    def test_append_after_stop_does_not_grow(self):
        # 2026-10-11 (#50): stop과 경합한 늦은 청크는 완료 세션에 덧붙지 않고
        # 거부되어야 한다. 종료 보고 뒤 오디오는 자라지 않는다.
        session = self.mgr.create_session(title="종료후_청크", project="테스트")
        first = b"RIFF" + b"\x00" * 20
        session.append_chunk_checked(first, seq=0)
        session.stop(duration_seconds=10.0)
        before = session.bytes_written
        res = session.append_chunk_checked(b"LATE" + b"\x02" * 20, seq=1)
        self.assertTrue(res.get("stopped"), res)
        self.assertEqual(session.bytes_written, before)
        self.assertEqual(session.audio_path.read_bytes(), first)

        # 단건 업로드 경로(seq=None)도 종료 뒤에는 덧붙지 않는다.
        single = self.mgr.create_session(title="종료후_단건", project="테스트")
        single.stop(duration_seconds=1.0)
        res_single = single.append_chunk_checked(b"late single", seq=None)
        self.assertTrue(res_single.get("stopped"), res_single)
        self.assertEqual(single.bytes_written, 0)
        self.assertEqual(single.audio_path.stat().st_size, 0)

    def test_auto_stop_recovers_outstanding_chunk_and_finalizes(self):
        # 2026-10-11 (#50 재검토): 서버 자동 종료는 사용자 확정이 아니므로
        # 미수신 번호 조각은 복구 수신돼야 마침 게이트가 닫힌다. 실제 공유
        # 세션 구현으로 자동 종료+미결 조각을 재현한다.
        session = self.mgr.create_session(title="자동종료_복구", project="테스트")
        first = b"RIFF" + b"\x00" * 20
        session.append_chunk_checked(first, seq=0)
        session.stop(duration_seconds=10.0, reason="auto")
        late = b"LATE" + b"\x02" * 20
        res = session.append_chunk_checked(late, seq=1, recover_auto_stop=True)
        self.assertFalse(res.get("conflict"), res)
        self.assertTrue(res.get("recovered"), res)
        self.assertTrue(res.get("stopped"), res)
        self.assertEqual(session.audio_path.read_bytes(), first + late)
        # 전부 수신됐으므로 사용자 마침 확정이 성립한다.
        self.assertTrue(session.set_expected_chunks(2, 2, "client"))
        self.assertTrue(session.chunk_gate()["ok"], session.chunk_gate())

    def test_auto_stop_recovery_is_opt_in(self):
        # 2026-10-12 (#50 3차 검토): 복구 수신은 회의 API만 켠다. 녹음 API는
        # 자동 종료 뒤 미수신 번호도 거부해 완료 오디오가 자라지 않는다.
        session = self.mgr.create_session(title="자동종료_녹음API", project="테스트")
        first = b"RIFF" + b"\x00" * 20
        session.append_chunk_checked(first, seq=0)
        session.stop(duration_seconds=10.0, reason="auto")
        res = session.append_chunk_checked(b"LATE" + b"\x02" * 20, seq=1)
        self.assertTrue(res.get("stopped"), res)
        self.assertFalse(res.get("recovered"), res)
        self.assertEqual(session.audio_path.read_bytes(), first)

    def test_manual_stop_rejection_is_not_a_hash_conflict(self):
        # 2026-10-11 (#50 재검토): 수동 종료 뒤 미수신분은 stopped로만 보고돼
        # 해시 충돌(영구 실패)과 구분돼야 화면이 조각을 버리지 않는다.
        session = self.mgr.create_session(title="수동종료_구분", project="테스트")
        session.append_chunk_checked(b"RIFF" + b"\x00" * 20, seq=0)
        session.stop(duration_seconds=5.0)
        res = session.append_chunk_checked(b"LATE" + b"\x02" * 20, seq=1)
        self.assertTrue(res.get("stopped"), res)
        self.assertFalse(res.get("conflict"), res)
        self.assertFalse(res.get("dedup"), res)

    def test_giant_chunk_seq_rejected_in_constant_time(self):
        session = self.mgr.create_session(title="거대번호_방어", project="테스트")
        first = session.append_chunk_checked(b"RIFF" + b"\x00" * 20, seq=0)
        self.assertFalse(first.get("rejected"), first)

        # 50M seq must be rejected fast without storing anything, so later
        # chunks on the same session are never blocked behind a huge scan.
        t0 = time.time()
        res = session.append_chunk_checked(b"XXXX" + b"\x01" * 20, seq=50_000_000)
        elapsed = time.time() - t0
        self.assertTrue(res.get("rejected"), res)
        self.assertLess(elapsed, 5.0, f"giant seq took {elapsed:.1f}s")
        self.assertNotIn("50000000", session.chunk_index)
        self.assertEqual(session.chunks_received, 1)

        t0 = time.time()
        nxt = session.append_chunk_checked(b"WAVE" + b"\x02" * 20, seq=1)
        self.assertLess(time.time() - t0, 5.0)
        self.assertFalse(nxt.get("rejected"), nxt)
        self.assertFalse(nxt.get("conflict"), nxt)
        self.assertEqual(session.chunks_received, 2)
        self.assertLessEqual(len(session._missing_chunk_seqs()), 50)

        # A huge claimed total must not trigger a huge scan either.
        t0 = time.time()
        self.assertFalse(session.set_expected_chunks(50_000_000))
        self.assertLess(time.time() - t0, 2.0)
        self.assertIsNone(session.expected_chunks)
        session.expected_chunks = 50_000_000
        try:
            t0 = time.time()
            missing = session._missing_chunk_seqs()
            self.assertLess(time.time() - t0, 2.0)
            self.assertLessEqual(len(missing), 200)
            self.assertEqual(missing[:3], [2, 3, 4])
        finally:
            session.expected_chunks = None

    def test_reset_expected_chunks_reports_failure_and_keeps_old_value(self):
        # 2026-10-13 (#85): 확정된 기대 수를 다른 값으로 다시 두면 새 값을
        # 적용하거나 실패(False)를 알려야 한다. 성공(True)을 알리고 옛값을
        # 그대로 두면 고친 수를 냈다고 믿은 쪽과 조각 문지기 수가 어긋난다.
        session = self.mgr.create_session(title="기대수_재설정", project="테스트")
        for i in range(5):
            session.append_chunk_checked(b"DATA" + bytes([i]) * 20, seq=i)
        self.assertTrue(session.set_expected_chunks(5, source="client"))
        self.assertTrue(session.set_expected_chunks(5, source="client"))
        self.assertEqual(session.expected_chunks, 5)
        self.assertFalse(session.set_expected_chunks(6, source="client"))
        self.assertEqual(session.expected_chunks, 5)

    def test_failed_count_growth_remains_pending_after_reload(self):
        session = self.mgr.create_session(title="pending-count")
        session.append_chunk_checked(b"A", seq=0)
        self.assertTrue(session.set_expected_chunks(2, 2, "client"))
        session.append_chunk_checked(b"B", seq=1)
        self.assertFalse(session.set_expected_chunks(3, 3, "client"))
        self.assertEqual(session.expected_chunks, 2)
        self.assertEqual(session.pending_expected_chunks, 3)
        self.assertTrue(session.set_expected_chunks(2, 2, "client"))
        self.assertEqual(session.chunk_gate()["missing"], [2])
        reloaded = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
        self.assertEqual(reloaded.expected_chunks, 2)
        self.assertEqual(reloaded.pending_expected_chunks, 3)
        self.assertEqual(reloaded.chunk_gate()["missing"], [2])
        self.assertEqual(reloaded.audio_path.read_bytes(), b"AB")
        self.assertEqual(reloaded.chunk_index, session.chunk_index)

    def test_invalid_count_does_not_change_pending_requirement(self):
        session = self.mgr.create_session(title="invalid-pending-count")
        session.append_chunk_checked(b"A", seq=0)
        self.assertTrue(session.set_expected_chunks(2, 2, "client"))
        session.append_chunk_checked(b"B", seq=1)
        self.assertFalse(session.set_expected_chunks(3, 3, "client"))
        before = session.meta_path.read_bytes()
        for total, produced in ((-1, -1), (10 ** 400, 10 ** 400), (4, 3)):
            with self.subTest(total=total, produced=produced):
                self.assertFalse(session.set_expected_chunks(total, produced, "client"))
                self.assertEqual(session.expected_chunks, 2)
                self.assertEqual(session.pending_expected_chunks, 3)
                self.assertEqual(session.meta_path.read_bytes(), before)
                self.assertEqual(session.audio_path.read_bytes(), b"AB")

    def test_failed_count_growth_heals_before_saving_pending_count(self):
        session = self.mgr.create_session(title="pending-count-heal")
        session.append_chunk_checked(b"AAA", seq=0)
        session.append_chunk_checked(b"BBB", seq=1)
        self.assertTrue(session.set_expected_chunks(2, 2, "client"))
        session._store_chunk_part(1, b"BBB")
        session.audio_path.write_bytes(b"AAA")
        self.assertFalse(session.set_expected_chunks(3, 3, "client"))
        self.assertEqual(session.audio_path.read_bytes(), b"AAABBB")
        self.assertFalse(session.audio_damaged)
        self.assertEqual(session.expected_chunks, 2)
        self.assertEqual(session.pending_expected_chunks, 3)
        self.assertEqual(session.chunk_gate()["missing"], [2])
        reloaded = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
        self.assertEqual(reloaded.audio_path.read_bytes(), b"AAABBB")
        self.assertFalse(reloaded.audio_damaged)
        self.assertEqual(reloaded.chunk_gate()["missing"], [2])

    def test_notes_format_compatible_with_phase1_parser(self):
        session = self.mgr.create_session(title="정합_테스트", project="테스트")
        session.add_note(seconds=5.0, text="참석자 확인 및 개회")
        session.add_note(seconds=145.0, text="박서연 팀장: 사업 일정 및 예산 합의")
        session.add_note(seconds=3620.0, text="차기 회의 일정 확정 후 종료")
        session.stop(duration_seconds=3630.0)

        # notes.txt 내용 직접 확인
        notes_content = session.notes_path.read_text(encoding="utf-8")
        self.assertIn("[00:05] 참석자 확인 및 개회", notes_content)
        self.assertIn("[02:25] 박서연 팀장: 사업 일정 및 예산 합의", notes_content)
        self.assertIn("[01:00:20] 차기 회의 일정 확정 후 종료", notes_content)

        # 전사 모듈의 parse_timestamped_notes와 연계 검증
        parsed = parse_timestamped_notes(notes_content)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0]["seconds"], 5.0)
        self.assertEqual(parsed[0]["note"], "참석자 확인 및 개회")
        self.assertEqual(parsed[1]["seconds"], 145.0)
        self.assertEqual(parsed[1]["note"], "박서연 팀장: 사업 일정 및 예산 합의")
        self.assertEqual(parsed[2]["seconds"], 3620.0)
        self.assertEqual(parsed[2]["note"], "차기 회의 일정 확정 후 종료")

    def test_stop_rejects_malformed_duration_and_keeps_session(self):
        session = self.mgr.create_session(title="중지_검증", project="테스트")
        for bad in ("abc", {"x": 1}, [70.0], True, float("nan"),
                    float("inf"), 10 ** 400, -(10 ** 400)):
            with self.assertRaises(ValueError, msg=f"duration_seconds={bad!r}"):
                session.stop(duration_seconds=bad)
            self.assertEqual(session.status, "recording")
            self.assertEqual(session.duration_seconds, 0.0)
        session.stop(duration_seconds=70.0)
        self.assertEqual(session.status, "completed")
        self.assertEqual(session.duration_seconds, 70.0)

    def test_repeat_stop_preserves_first_stop_record(self):
        session = self.mgr.create_session(title="이중마침", project="테스트")
        session.stop(duration_seconds=70.0, reason="manual")
        first_stopped = session.stopped_at.isoformat()
        time.sleep(0.05)
        session.stop()
        self.assertEqual(session.status, "completed")
        self.assertEqual(session.stopped_at.isoformat(), first_stopped)
        self.assertEqual(session.duration_seconds, 70.0)
        self.assertEqual(session.stop_reason, "manual")

        auto_session = self.mgr.create_session(title="사유뒤집힘", project="테스트")
        auto_session.stop(duration_seconds=10.0, reason="auto")
        auto_session.stop(duration_seconds=10.0)
        self.assertEqual(auto_session.stop_reason, "auto")

    def test_stop_retries_failed_metadata_write_without_rewriting_first_stop(self):
        for reason in ("manual", "auto"):
            with self.subTest(reason=reason):
                session = self.mgr.create_session(
                    title=f"Stop persistence {reason}", project="Demo")
                from realminute.recording import atomic_write_json
                writes = 0

                def fail_once(path, data):
                    nonlocal writes
                    writes += 1
                    if writes == 1:
                        raise OSError("synthetic storage failure")
                    return atomic_write_json(path, data)

                with unittest.mock.patch(
                        "realminute.recording.atomic_write_json", side_effect=fail_once):
                    with self.assertRaises(OSError):
                        session.stop(duration_seconds=70.0, reason=reason, gap_ack=[2])
                    first_stopped = session.stopped_at
                    first_ack = dict(session.audio_gap_ack)
                    self.assertEqual(session.status, "completed")
                    stale = json.loads(session.meta_path.read_text(encoding="utf-8"))
                    self.assertEqual(stale["status"], "recording")
                    self.assertIsNone(stale["stopped_at"])

                    class LaterDateTime(datetime.datetime):
                        @classmethod
                        def now(cls, tz=None):
                            return first_stopped + datetime.timedelta(days=1)

                    with unittest.mock.patch(
                            "realminute.recording.datetime.datetime",
                            LaterDateTime):
                        session.stop(duration_seconds=999.0,
                                     reason="manual" if reason == "auto" else "auto",
                                     gap_ack=[3])
                    self.assertEqual(writes, 2)
                    # Once saved, subsequent stops do not attempt another write.
                    session.stop()
                    self.assertEqual(writes, 2)
                persisted = json.loads(session.meta_path.read_text(encoding="utf-8"))
                self.assertEqual(persisted["status"], "completed")
                self.assertEqual(persisted["stopped_at"], first_stopped.isoformat())
                self.assertEqual(persisted["duration_seconds"], 70.0)
                self.assertEqual(persisted["stop_reason"], reason)
                self.assertEqual(persisted["audio_gap_ack"], first_ack)
                reloaded = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
                self.assertIsNotNone(reloaded)
                self.assertEqual(reloaded.status, "completed")
                self.assertEqual(reloaded.stopped_at, first_stopped)
                self.assertEqual(reloaded.duration_seconds, 70.0)
                self.assertEqual(reloaded.stop_reason, reason)
                self.assertEqual(reloaded.audio_gap_ack, first_ack)

    def test_older_unlocked_metadata_save_cannot_overwrite_client_finalization(self):
        from concurrent.futures import ThreadPoolExecutor
        import realminute.recording as recording
        session = self.mgr.create_session(title="Demo stale lifecycle snapshot")
        session.append_chunk_checked(b"demo audio", seq=0)
        session._stop_without_client()
        self.assertTrue(session.set_expected_chunks(1, 1))
        first = (session.stopped_at, session.duration_seconds, session.stop_reason)
        serialized, release, finalizing = threading.Event(), threading.Event(), threading.Event()
        finalizer_ident = []
        underlying_lock = session._save_lock

        class ObservedSaveLock:
            def __enter__(self):
                if threading.get_ident() in finalizer_ident:
                    finalizing.set()
                return underlying_lock.__enter__()

            def __exit__(self, *args):
                return underlying_lock.__exit__(*args)

        real_write = recording.atomic_write_json

        def pause_old_snapshot(path, data):
            if Path(path) == session.meta_path and not data["client_finalized"]:
                serialized.set()
                if not release.wait(5):
                    raise AssertionError("Demo old snapshot was not released")
            return real_write(path, data)

        def finalize():
            finalizer_ident.append(threading.get_ident())
            return session.stop(duration_seconds=1.0, check_chunks=True)

        with unittest.mock.patch.object(session, "_save_lock", ObservedSaveLock()), \
                unittest.mock.patch.object(recording, "atomic_write_json", side_effect=pause_old_snapshot), \
                ThreadPoolExecutor(max_workers=2) as pool:
            saver = pool.submit(session._save_metadata)
            try:
                self.assertTrue(serialized.wait(5))
                confirmation = pool.submit(finalize)
                self.assertTrue(finalizing.wait(5))
                self.assertFalse(confirmation.done())
            finally:
                release.set()
            saver.result(timeout=5)
            self.assertTrue(confirmation.result(timeout=5)["ok"])
        reloaded = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
        self.assertTrue(reloaded.client_finalized)
        self.assertFalse(reloaded.late_chunk_recovery_open())
        self.assertEqual((reloaded.stopped_at, reloaded.duration_seconds, reloaded.stop_reason), first)

    def test_stale_memo_snapshot_refreshes_stop_without_a_new_receipt(self):
        from concurrent.futures import ThreadPoolExecutor
        import realminute.recording as recording

        for fail_final_save in (False, True):
            with self.subTest(fail_final_save=fail_final_save):
                session = self.mgr.create_session(title="Demo unconfirmed snapshot")
                session.append_chunk_checked(b"demo audio", seq=0)
                session._stop_without_client()
                first = (session.stopped_at, session.duration_seconds, session.stop_reason)
                receipt_epoch = session._receipt_epoch
                session.title = "Demo edited memo title"
                session.venue = "Demo room"
                paused, release = threading.Event(), threading.Event()
                saver_ident = []
                real_index = session.compute_index
                real_write = recording.atomic_write_json

                def pause_memo_snapshot():
                    if threading.get_ident() in saver_ident:
                        paused.set()
                        if not release.wait(5):
                            raise AssertionError("Demo memo snapshot was not released")
                    return real_index()

                def save_memo():
                    saver_ident.append(threading.get_ident())
                    session._save_metadata()

                def fail_confirmation(path, data):
                    if Path(path) == session.meta_path and data.get("client_finalized"):
                        raise OSError("Demo final metadata write failed")
                    return real_write(path, data)

                with unittest.mock.patch.object(session, "compute_index", side_effect=pause_memo_snapshot), \
                        ThreadPoolExecutor(max_workers=1) as pool:
                    saver = pool.submit(save_memo)
                    try:
                        self.assertTrue(paused.wait(5))
                        self.assertTrue(session.set_expected_chunks(1, 1))
                        if fail_final_save:
                            with unittest.mock.patch.object(recording, "atomic_write_json", side_effect=fail_confirmation):
                                with self.assertRaises(recording.StopMetadataSaveError):
                                    session.stop(check_chunks=True)
                            self.assertTrue(session._metadata_unsaved)
                        else:
                            self.assertTrue(session.stop(check_chunks=True)["ok"])
                    finally:
                        release.set()
                    saver.result(timeout=5)

                self.assertEqual(session._receipt_epoch, receipt_epoch)
                reloaded = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
                self.assertEqual(reloaded.title, "Demo edited memo title")
                self.assertEqual(reloaded.venue, "Demo room")
                self.assertEqual(reloaded.expected_source, "client")
                self.assertEqual(reloaded.client_finalized, not fail_final_save)
                self.assertEqual(reloaded.client_stop_unconfirmed(), fail_final_save)
                self.assertEqual(reloaded.late_chunk_recovery_open(), fail_final_save)
                self.assertEqual((reloaded.stopped_at, reloaded.duration_seconds, reloaded.stop_reason), first)
                self.assertTrue(reloaded.stop(check_chunks=True)["ok"])
                self.assertTrue(reloaded.client_finalized)
                self.assertFalse(reloaded.late_chunk_recovery_open())

class TestDamagedMetadataSession(unittest.TestCase):
    """metadata.json이 깨진 회의는 목록에서 사라지지 않고 손상으로 남는다 (#35)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        mgr = SessionManager(base_dir=self.base_dir)
        self.good = mgr.create_session(title="멀쩡한 회의", project="데모")
        bad = mgr.create_session(title="손상될 회의", project="데모")
        bad.append_chunk_checked(b"A" * 100, seq=0)
        # 원래 세션 번호는 깨진 파일 안에 있으므로, 복원된 손상 세션은 폴더 이름으로 불린다.
        self.bad_id = bad.session_dir.name
        self.bad_meta = bad.meta_path
        self.bad_meta.write_text('{"session_id": "' + bad.session_id + '", "title": "손', encoding="utf-8")
        self.damaged_bytes = self.bad_meta.read_bytes()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_damaged_session_is_listed_and_left_untouched(self):
        mgr = SessionManager(base_dir=self.base_dir)
        self.assertIn(self.good.session_id, mgr.sessions)
        got = mgr.get_session(self.bad_id)
        self.assertIsNotNone(got)
        self.assertEqual(got.status, "damaged")
        self.assertTrue(got.metadata_damaged)
        data = got.to_dict()
        self.assertTrue(data["metadata_damaged"])
        self.assertEqual(data["status_bucket"], "failed")
        self.assertEqual(got.bytes_written, 100)
        got.title = "덮어쓰기 시도"
        got._save_metadata()
        self.assertEqual(self.bad_meta.read_bytes(), self.damaged_bytes)
        self.assertEqual(got.audio_path.read_bytes(), b"A" * 100)
        # 다시 켜도 같은 상태로 남는다.
        again = SessionManager(base_dir=self.base_dir).get_session(self.bad_id)
        self.assertEqual(again.status, "damaged")

    def test_jobs_refuse_a_damaged_session(self):
        mgr = SessionManager(base_dir=self.base_dir)
        updates = []
        server = SimpleNamespace(
            session_manager=mgr,
            _minutes_job_cancelled=lambda job_id: False,
            job_store=SimpleNamespace(update=lambda job_id, **kw: updates.append((job_id, kw))))
        RecordingServer.run_minutes_job(server, "j1", self.bad_id, False, None, None)
        self.assertEqual(updates[-1][1]["stage"], "failed")
        self.assertIn("손상", updates[-1][1]["error"])
        self.assertEqual(self.bad_meta.read_bytes(), self.damaged_bytes)


    def test_delete_session_refuses_a_damaged_session(self):
        """#70 리뷰: 휴지통 이동은 깨진 metadata 원본을 새 내용으로 덮어쓰므로 거절한다."""
        mgr = SessionManager(base_dir=self.base_dir)
        res = mgr.delete_session(self.bad_id)
        self.assertFalse(res["ok"])
        self.assertEqual(res.get("block"), "metadata-damaged")
        self.assertEqual(self.bad_meta.read_bytes(), self.damaged_bytes)
        self.assertFalse(any((self.base_dir / "_trash").glob("*")))

    def test_metadata_less_dir_with_audio_is_listed_as_damaged(self):
        """#222: metadata.json 없이 충돌한 세션도 재시작 뒤에 손상으로 보인다."""
        orphan = self.base_dir / "20261013_120000_crashed_meeting"
        orphan.mkdir(parents=True)
        (orphan / "audio.webm").write_bytes(b"FAKE-AUDIO" * 1000)
        (orphan / "notes.txt").write_text("# crashed notes\n", encoding="utf-8")
        empty = self.base_dir / "20261013_130000_empty"
        empty.mkdir(parents=True)
        mgr = SessionManager(base_dir=self.base_dir)
        got = mgr.get_session(orphan.name)
        self.assertIsNotNone(got)
        self.assertEqual(got.status, "damaged")
        self.assertTrue(got.metadata_damaged)
        self.assertEqual(got.bytes_written, 10000)
        self.assertIn(orphan.name, [s["session_id"] for s in mgr.list_sessions()])
        self.assertEqual(got.to_dict()["status_bucket"], "failed")
        got._save_metadata()
        self.assertFalse((orphan / "metadata.json").exists())
        self.assertEqual((orphan / "audio.webm").read_bytes(), b"FAKE-AUDIO" * 1000)
        self.assertIsNone(mgr.get_session(empty.name))
        self.assertNotIn(empty.name, [s["session_id"] for s in mgr.list_sessions()])


class TestRestoreNonObjectMetadata(unittest.TestCase):
    """#147: metadata.json이 객체가 아닌 JSON([], null)이어도 복원이 꼬이지 않는다."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _trashed_with_payload(self, payload):
        mgr = SessionManager(base_dir=self.base_dir)
        s = mgr.create_session(title="Synthetic restore meeting", project="Demo")
        s.append_chunk_checked(b"synthetic-audio", seq=0)
        sid = s.session_id
        res = mgr.delete_session(sid)
        self.assertTrue(res["ok"])
        found = sorted((self.base_dir / "_trash").glob(f"{sid}__*"))
        self.assertEqual(len(found), 1)
        (found[0] / "metadata.json").write_text(payload, encoding="utf-8")
        return sid, found[0]

    def _assert_restore_registers_damaged(self, payload):
        sid, trash_dir = self._trashed_with_payload(payload)
        mgr = SessionManager(base_dir=self.base_dir)
        res = mgr.restore_session(sid)
        self.assertTrue(res["ok"], res)
        got = mgr.get_session(sid)
        self.assertIsNotNone(got)
        self.assertTrue(got.metadata_damaged)
        self.assertTrue((self.base_dir / sid).is_dir())
        self.assertEqual(list((self.base_dir / "_trash").glob(f"{sid}__*")), [])

    def test_restore_list_metadata_registers_damaged(self):
        self._assert_restore_registers_damaged("[]")

    def test_restore_null_metadata_registers_damaged(self):
        self._assert_restore_registers_damaged("null")


class TestDamagedMetadataReviewFollowups(unittest.TestCase):
    """#70 리뷰: 형식은 맞지만 복원에 실패한 metadata."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        mgr = SessionManager(base_dir=self.base_dir)
        bad = mgr.create_session(title="손상될 회의", project="데모")
        bad.append_chunk_checked(b"A" * 100, seq=0)
        bad.save_memo_raw("원래 메모")
        self.bad_id = bad.session_dir.name
        self.bad_dir = bad.session_dir
        meta = json.loads(bad.meta_path.read_text(encoding="utf-8"))
        meta["session_id"] = "other-id"
        meta["created_at"] = 12345  # JSON으로는 읽히지만 복원(fromisoformat)에 실패한다
        bad.meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.temp_dir.cleanup()

    def snapshot(self):
        return {p.relative_to(self.bad_dir).as_posix(): p.read_bytes()
                for p in sorted(self.bad_dir.rglob("*")) if p.is_file()}

    def test_valid_json_that_fails_restore_is_reported_damaged(self):
        got = SessionManager(base_dir=self.base_dir).get_session(self.bad_id)
        self.assertIsNotNone(got)
        self.assertTrue(got.metadata_damaged)
        data = got.to_dict()
        self.assertTrue(data["metadata_damaged"])
        self.assertEqual(data["session_id"], self.bad_id)
        self.assertEqual(data["status"], "damaged")


class TestCorruptTrashEntries(unittest.TestCase):
    """#95: 읽지 못한 휴지통 항목은 목록에 보이고, 만료되면 청소되며, 복원 실패에 유실되지 않는다."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        mgr = SessionManager(base_dir=self.base_dir)
        s = mgr.create_session(title="QA 회의", project="QA")
        s.append_chunk_checked(b"audio-bytes-123", seq=0)
        self.sid = s.session_id
        res = mgr.delete_session(self.sid)
        self.assertTrue(res["ok"])
        found = sorted((self.base_dir / "_trash").glob(f"{self.sid}__*"))
        self.assertEqual(len(found), 1)
        self.trash_dir = found[0]
        (self.trash_dir / "metadata.json").write_text("{corrupt json!!!", encoding="utf-8")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _sweeper(self):
        srv = RecordingServer.__new__(RecordingServer)
        srv.recordings_dir = self.base_dir
        return srv

    def test_list_trash_surfaces_unreadable_entry(self):
        mgr = SessionManager(base_dir=self.base_dir)
        items = mgr.list_trash()
        self.assertEqual(len(items), 1)
        entry = items[0]
        self.assertEqual(entry["session_id"], self.sid)
        self.assertEqual(entry["status"], "deleted")
        self.assertTrue(entry["metadata_error"])

    def test_sweep_keeps_fresh_unreadable_entry(self):
        self.assertEqual(self._sweeper().sweep_expired_trash(), [])
        self.assertTrue(self.trash_dir.exists())

    def test_sweep_purges_expired_unreadable_entry(self):
        purged = self._sweeper().sweep_expired_trash(retention_days=-1)
        self.assertEqual(purged, [self.trash_dir.name])
        self.assertFalse(self.trash_dir.exists())

    def test_sweep_uses_deletion_time_not_metadata_mtime(self):
        """#95 review: 삭제 메타 쓰기 실패 + 오래된 metadata mtime이라도
        오늘 지운 항목은 기본 청소(30일)가 지우지 않는다. 기한 기준은
        휴지통 폴더명의 삭제 시각이다."""
        import realminute.recording as rec
        tmp = tempfile.TemporaryDirectory()
        try:
            base = Path(tmp.name)
            mgr = SessionManager(base_dir=base)
            s = mgr.create_session(title="오래된 회의", project="QA")
            s.append_chunk_checked(b"audio-bytes-123", seq=0)
            sid = s.session_id
            meta_path = base / sid / "metadata.json"
            old = time.time() - 40 * 86400
            os.utime(meta_path, (old, old))
            with unittest.mock.patch.object(
                    rec, "atomic_write_json",
                    side_effect=OSError("disk full")):
                res = mgr.delete_session(sid)
            self.assertTrue(res["ok"])
            found = sorted((base / "_trash").glob(f"{sid}__*"))
            self.assertEqual(len(found), 1)
            trash_meta = json.loads(
                (found[0] / "metadata.json").read_text(encoding="utf-8"))
            self.assertNotIn("purge_after", trash_meta)
            srv = RecordingServer.__new__(RecordingServer)
            srv.recordings_dir = base
            self.assertEqual(srv.sweep_expired_trash(), [])
            self.assertTrue(found[0].exists())
        finally:
            tmp.cleanup()

    def test_sweep_does_not_delete_entry_restored_and_rolled_back_midway(self):
        """#95 review: 90-day entry at day 60. The sweeper reads the entry's
        metadata while restore has moved it out of trash; restore then fails
        and moves it back. The sweep must neither treat the vanished entry as
        expired nor delete it once it is back."""
        import realminute.recording as rec
        tmp = tempfile.TemporaryDirectory()
        try:
            base = Path(tmp.name)
            mgr = SessionManager(base_dir=base)
            s = mgr.create_session(title="QA", project="QA")
            s.append_chunk_checked(b"audio-bytes-123", seq=0)
            sid = s.session_id
            self.assertTrue(mgr.delete_session(sid, retention_days=90)["ok"])
            entry = sorted((base / "_trash").glob(f"{sid}__*"))[0]
            audio = sorted(p for p in entry.rglob("*") if p.is_file()
                           and p.read_bytes() == b"audio-bytes-123")
            self.assertTrue(audio)
            orig_meta = (entry / "metadata.json").read_bytes()
            # Day 60: the folder-name deletion time is 60 days old.
            aged = entry.with_name(
                f"{sid}__{(datetime.datetime.now() - datetime.timedelta(days=60)).strftime('%Y%m%dT%H%M%S')}")
            entry.rename(aged)
            entry = aged
            meta = json.loads((entry / "metadata.json").read_text(encoding="utf-8"))
            meta["purge_after"] = (datetime.datetime.now() + datetime.timedelta(days=30)).isoformat()
            (entry / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
            orig_meta = (entry / "metadata.json").read_bytes()

            trash_root = base / "_trash"
            listed = threading.Event()        # sweeper has listed trash
            go = threading.Event()            # restore is mid-flight
            at_rmtree = threading.Event()     # sweeper decided to delete
            restore_done = threading.Event()  # restore finished and rolled back
            real_iterdir = Path.iterdir
            real_rmtree = shutil.rmtree
            real_load = SessionManager._load_session_dir
            sweeper = {}

            def iterdir(self_):
                items = list(real_iterdir(self_))
                if self_ == trash_root and threading.current_thread() is sweeper.get("t"):
                    listed.set()
                    go.wait(5)
                return iter(items)

            def rmtree(path, *a, **k):
                if threading.current_thread() is sweeper.get("t"):
                    at_rmtree.set()
                    restore_done.wait(5)
                return real_rmtree(path, *a, **k)

            def failing_load(self_, d, readonly=False):
                if readonly:
                    return real_load(self_, d, readonly=readonly)
                # The entry now sits outside trash. Let the sweeper run; if it
                # is not excluded it reaches its delete step (at_rmtree). With
                # the lock it stays blocked, so the wait just times out.
                go.set()
                at_rmtree.wait(1)
                return None

            srv = RecordingServer.__new__(RecordingServer)
            srv.recordings_dir = base
            purged = []
            t = threading.Thread(target=lambda: purged.extend(srv.sweep_expired_trash()))
            sweeper["t"] = t
            with unittest.mock.patch.object(Path, "iterdir", iterdir), \
                    unittest.mock.patch.object(rec.shutil, "rmtree", rmtree), \
                    unittest.mock.patch.object(SessionManager, "_load_session_dir", failing_load):
                t.start()
                self.assertTrue(listed.wait(5))
                res = mgr.restore_session(sid)
                restore_done.set()
                t.join(10)
            self.assertFalse(t.is_alive())
            self.assertFalse(res["ok"])
            self.assertEqual(purged, [])
            self.assertTrue(entry.is_dir())
            self.assertEqual((entry / "metadata.json").read_bytes(), orig_meta)
            self.assertTrue(any(p.read_bytes() == b"audio-bytes-123"
                                for p in entry.rglob("*") if p.is_file()))
        finally:
            tmp.cleanup()


class TestChunkAssemblyCrashRecovery(unittest.TestCase):
    """조각 조립은 어느 시점에 죽어도 재시작이 같은 오디오를 만든다 (#33)."""

    A, B, C = b"A" * 100, b"B" * 100, b"C" * 100

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)
        self.s = self.mgr.create_session(title="조각 복구 회의", project="데모")

    def tearDown(self):
        self.temp_dir.cleanup()

    def reload(self):
        return SessionManager(base_dir=self.base_dir).get_session(self.s.session_id)

    def park_b_with_gap(self):
        """0번 조립, 2번 대기(1번 빠짐) 뒤 1번 조각만 디스크에 받은 상태."""
        self.s.append_chunk_checked(self.A, seq=0)
        self.s.append_chunk_checked(self.C, seq=2)
        self.assertEqual(self.s.audio_path.read_bytes(), self.A)
        self.s._store_chunk_part(1, self.B)

    def test_crash_after_append_before_checkpoint_does_not_duplicate(self):
        self.park_b_with_gap()
        with open(self.s.audio_path, "ab") as dst:  # 붙이다가 죽음: 기록 전
            dst.write(self.B)
        for _ in range(2):  # 두 번 연속 재시작해도 같다
            got = self.reload()
            self.assertEqual(got.audio_path.read_bytes(), self.A + self.B + self.C)
            self.assertEqual(got.bytes_written, 300)
            self.assertEqual(got.assembled_seq, 3)
        self.assertEqual(list(got.chunk_parts_dir.glob("*.part")), [])

    def test_partial_append_is_cut_back_before_retry(self):
        self.park_b_with_gap()
        with open(self.s.audio_path, "ab") as dst:
            dst.write(self.B[:37])
        got = self.reload()
        self.assertEqual(got.audio_path.read_bytes(), self.A + self.B + self.C)

    def test_crash_after_checkpoint_before_part_delete(self):
        self.s.append_chunk_checked(self.A, seq=0)
        self.s.append_chunk_checked(self.B, seq=1)
        self.s._store_chunk_part(1, self.B)  # 확정 뒤 지우기 전에 죽어 조각이 남음
        got = self.reload()
        self.assertEqual(got.audio_path.read_bytes(), self.A + self.B)
        self.assertEqual(list(got.chunk_parts_dir.glob("*.part")), [])
        got.append_chunk_checked(self.C, seq=2)
        self.assertEqual(got.audio_path.read_bytes(), self.A + self.B + self.C)

    def test_checkpoint_failure_keeps_boundary_and_retries(self):
        self.s.append_chunk_checked(self.A, seq=0)
        real = self.s._checkpoint_assembly
        calls = {"n": 0}

        def flaky(seq_int, size):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk full")
            return real(seq_int, size)

        with unittest.mock.patch.object(self.s, "_checkpoint_assembly", side_effect=flaky):
            res = self.s.append_chunk_checked(self.B, seq=1)
            self.assertEqual(res["bytes_written"], 100)
            self.assertEqual(self.s.audio_path.read_bytes(), self.A)
            self.assertEqual(self.s.assembled_seq, 1)
            # 저장소가 돌아온 뒤 다음 조각이 B부터 다시 붙인다(중복 없음).
            self.s.append_chunk_checked(self.C, seq=2)
        self.assertEqual(self.s.audio_path.read_bytes(), self.A + self.B + self.C)
        self.assertEqual(self.reload().audio_path.read_bytes(), self.A + self.B + self.C)

    def test_restart_recovery_keeps_saved_session_fields(self):
        self.s.review_stage = "review_done"
        self.s.minutes_current_version = 3
        self.s.canonical_written = True
        self.s.legacy_delivery = {"delivery_dest": "old"}
        self.s._save_metadata()
        self.park_b_with_gap()
        before = json.loads(self.s.meta_path.read_text(encoding="utf-8"))
        self.reload()
        after = json.loads(self.s.meta_path.read_text(encoding="utf-8"))
        # The recovered pending part also restores its received count. Other
        # session fields must still match the original snapshot exactly.
        before["chunks_received"] += 1
        self.assertEqual(after["chunks_received"], 3)
        chunk_keys = {"chunk_index", "chunk_mode", "assembled_seq", "bytes_written"}
        # 복원 중 조립은 조각 기록만 바꾸고 다른 저장 필드는 그대로 둔다.
        self.assertEqual({k: v for k, v in after.items() if k not in chunk_keys},
                         {k: v for k, v in before.items() if k not in chunk_keys})
        self.assertIn("1", after["chunk_index"])
        got = self.reload()
        self.assertEqual(got.review_stage, "review_done")
        self.assertEqual(got.minutes_current_version, 3)
        self.assertTrue(got.canonical_written)
        self.assertEqual(got.audio_path.read_bytes(), self.A + self.B + self.C)

    def test_restart_before_first_chunk_keeps_waiting_parts(self):
        self.s.append_chunk_checked(self.B, seq=1)  # 0번보다 1번이 먼저 옴
        got = self.reload()
        self.assertEqual(got.assembled_seq, 0)
        self.assertEqual(len(list(got.chunk_parts_dir.glob("*.part"))), 1)
        got.append_chunk_checked(self.A, seq=0)
        self.assertEqual(got.audio_path.read_bytes(), self.A + self.B)
        self.assertEqual(got.missing_chunk_seqs() if hasattr(got, "missing_chunk_seqs")
                         else got._missing_chunk_seqs(), [])


class TestChunkAssemblyReviewFollowups(unittest.TestCase):
    """#67 리뷰: 마지막 조각 확정 실패·metadata 확정 전 죽음 (#33)."""

    A, B, B2 = b"A" * 100, b"B" * 100, b"X" * 100

    class Crash(BaseException):
        """프로세스 죽음 흉내. except Exception에 걸리지 않는다."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)
        self.s = self.mgr.create_session(title="조각 복구 회의", project="데모")

    def tearDown(self):
        self.temp_dir.cleanup()

    def reload(self):
        return SessionManager(base_dir=self.base_dir).get_session(self.s.session_id)

    def fail_checkpoint_once(self):
        real = self.s._checkpoint_assembly
        state = {"failed": False}

        def flaky(seq_int, size):
            if not state["failed"]:
                state["failed"] = True
                raise OSError("disk full")
            return real(seq_int, size)

        return unittest.mock.patch.object(self.s, "_checkpoint_assembly", side_effect=flaky)

    def test_final_chunk_checkpoint_failure_blocks_gate_until_retransmit(self):
        self.s.append_chunk_checked(self.A, seq=0)
        with self.fail_checkpoint_once():
            self.s.append_chunk_checked(self.B, seq=1)
            self.assertEqual(self.s.audio_path.read_bytes(), self.A)
            with unittest.mock.patch.object(self.s, "_retry_pending_assembly"):
                gate = self.s.chunk_gate()
            self.assertFalse(gate["ok"])
            self.assertEqual(gate["unassembled"], [1])
            res = self.s.append_chunk_checked(self.B, seq=1)  # 같은 내용 재전송
        self.assertTrue(res["dedup"])
        self.assertEqual(res["bytes_written"], 200)
        self.assertEqual(self.s.audio_path.read_bytes(), self.A + self.B)
        self.assertTrue(self.s.chunk_gate()["ok"])
        self.assertEqual(self.reload().audio_path.read_bytes(), self.A + self.B)

    def test_gate_retries_pending_assembly_without_new_chunk(self):
        self.s.append_chunk_checked(self.A, seq=0)
        with self.fail_checkpoint_once():
            self.s.append_chunk_checked(self.B, seq=1)
            gate = self.s.chunk_gate()
        self.assertTrue(gate["ok"])
        self.assertEqual(gate["unassembled"], [])
        self.assertEqual(self.s.audio_path.read_bytes(), self.A + self.B)

    def test_gate_fails_closed_when_retry_cannot_read_part(self):
        """#33 review: an I/O error while re-assembling must block the gate, not escape it."""
        self.s.append_chunk_checked(self.A, seq=0)
        with self.fail_checkpoint_once():
            self.s.append_chunk_checked(self.B, seq=1)
        with unreadable(lambda name: name.endswith(".part")):
            gate = self.s.chunk_gate()
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["unassembled"], [1])
        self.assertEqual(self.s.audio_path.read_bytes(), self.A)
        self.assertTrue(self.s.chunk_gate()["ok"])
        self.assertEqual(self.s.audio_path.read_bytes(), self.A + self.B)

    def test_gate_fails_closed_when_retry_cannot_open_audio(self):
        import builtins
        self.s.append_chunk_checked(self.A, seq=0)
        with self.fail_checkpoint_once():
            self.s.append_chunk_checked(self.B, seq=1)
        real_open = builtins.open
        audio = str(self.s.audio_path)

        def broken_open(file, mode="r", *a, **k):
            if str(file) == audio and "+" in mode:
                raise OSError("audio locked")
            return real_open(file, mode, *a, **k)

        with unittest.mock.patch("builtins.open", broken_open):
            gate = self.s.chunk_gate()
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["unassembled"], [1])
        self.assertEqual(self.s.audio_path.read_bytes(), self.A)

    def test_gate_fails_closed_on_unexpected_retry_error(self):
        self.s.append_chunk_checked(self.A, seq=0)
        with unittest.mock.patch.object(self.s, "_retry_pending_assembly",
                                        side_effect=RuntimeError("boom")):
            gate = self.s.chunk_gate()
        self.assertFalse(gate["ok"])

    def test_crash_after_checkpoint_before_metadata_keeps_receipt(self):
        real = self.s._checkpoint_assembly
        state = {"checkpointed": False}

        def mark(seq_int, size):
            real(seq_int, size)
            state["checkpointed"] = True

        real_save = self.s._save_metadata

        def save():
            if state["checkpointed"]:
                raise self.Crash()
            real_save()

        with unittest.mock.patch.object(self.s, "_checkpoint_assembly", side_effect=mark), \
                unittest.mock.patch.object(self.s, "_save_metadata", side_effect=save):
            with self.assertRaises(self.Crash):
                self.s.append_chunk_checked(self.A, seq=0)
        got = self.reload()
        self.assertEqual(got.audio_path.read_bytes(), self.A)
        self.assertEqual(got.chunk_mode, "chunked")
        self.assertIn("0", got.chunk_index)
        res = got.append_chunk_checked(self.B2, seq=0)  # 같은 번호, 다른 내용
        self.assertTrue(res["conflict"])
        self.assertEqual(got.audio_path.read_bytes(), self.A)

    def test_metadata_failure_keeps_part_as_receipt_source(self):
        with unittest.mock.patch.object(self.s, "_save_metadata", side_effect=OSError("ro")):
            self.s.append_chunk_checked(self.A, seq=0)
            # 수신 기록을 확정 못 했으니 조각을 지우지도 붙이지도 않는다.
            self.assertEqual(self.s.audio_path.read_bytes(), b"")
            self.assertTrue(self.s._chunk_part_path(0).is_file())
        got = self.reload()  # 기록 없이 재시작해도 조각으로 되살린다
        self.assertEqual(got.audio_path.read_bytes(), self.A)
        self.assertIn("0", got.chunk_index)
        self.assertTrue(got.append_chunk_checked(self.B2, seq=0)["conflict"])
        self.assertTrue(got.append_chunk_checked(self.A, seq=0)["dedup"])


class TestChunkIngestionCostFlat88(unittest.TestCase):
    """#88: 세션 청크 수가 늘어도 청크당 수신 비용이 평탄해야 한다.

    원인은 매 청크 metadata.json 전체(chunk_index 포함) 재작성 +
    O(n) 최댓값·누락 스캔이었다. 전체 저장을 200개·5초마다로 미루므로
    1000개 수신 동안 metadata 쓰기 횟수가 청크 수에 비례하지 않는다.
    """

    # The review regressions below supersede the initial periodic cadence with
    # bounded ingestion snapshots and retain receipts until an explicit flush.

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_many_chunks_do_not_rewrite_metadata_per_chunk(self):
        import realminute.recording as recording_mod

        session = self.mgr.create_session(title="비용 평탄 회의", project="데모")
        real_write = recording_mod.atomic_write_json
        calls = {"n": 0}
        meta_path = session.meta_path

        def counting(path, data, *args, **kwargs):
            try:
                if Path(path) == meta_path:
                    calls["n"] += 1
            except (TypeError, ValueError, OSError):
                pass
            return real_write(path, data, *args, **kwargs)

        payload = b"w" * 64
        with unittest.mock.patch.object(recording_mod, "atomic_write_json",
                                        side_effect=counting):
            for i in range(1000):
                res = session.append_chunk_checked(payload, seq=i)
                self.assertFalse(res.get("conflict"), res)
                self.assertFalse(res.get("rejected"), res)
        # 고치기 전에는 청크당 2회씩 ≈2000회 쓰기가 나간다.
        self.assertLess(calls["n"], 800,
                        f"metadata rewrites per 1000 chunks: {calls['n']}")
        self.assertEqual(session.chunks_received, 1000)
        self.assertEqual(session._expected_chunk_seq(), 1000)
        self.assertEqual(session._missing_chunk_seqs(), [])
        session._save_metadata()
        self.assertEqual(len(session.chunk_index), 1000)

    def test_deferred_receipts_survive_reload(self):
        clock = unittest.mock.patch("realminute.recording.time.time", return_value=1000.0)
        clock.start()
        self.addCleanup(clock.stop)
        session = self.mgr.create_session(title="미룸 복구 회의", project="데모")
        payload = b"v" * 64
        for i in range(600):
            session.append_chunk_checked(payload, seq=i)
        expect_audio = session.audio_path.read_bytes()
        got = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
        self.assertEqual(got.audio_path.read_bytes(), expect_audio)
        self.assertEqual(len(got.chunk_index), 600)
        self.assertEqual(got.assembled_seq, 600)
        self.assertTrue(got.chunk_gate()["ok"])
        self.assertEqual(got.chunks_received, 600)
        meta = json.loads(got.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["chunks_received"], 600)
        self.assertEqual(len(meta["chunk_index"]), 600)
        duplicate = got.append_chunk_checked(payload, seq=599)
        self.assertTrue(duplicate["dedup"])
        self.assertEqual(duplicate["chunks_received"], 600)
        self.assertEqual(got.audio_path.read_bytes(), expect_audio)
        added = got.append_chunk_checked(payload, seq=600)
        self.assertFalse(added["dedup"])
        self.assertEqual(added["chunks_received"], 601)
        self.assertEqual(got.chunk_gate()["chunks_received"], 601)
        self.assertEqual(got.audio_path.read_bytes(), expect_audio + payload)
        got._save_metadata()
        meta = json.loads(got.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["chunks_received"], 601)
        self.assertEqual(len(meta["chunk_index"]), 601)
        again = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
        self.assertEqual(again.chunks_received, 601)
        self.assertEqual(len(again.chunk_index), 601)

    def test_serialized_and_written_work_stays_bounded_across_blocks(self):
        import realminute.recording as recording_mod

        session = self.mgr.create_session(title="Receipt growth", project="Demo")
        payload = b"w" * 64
        work = {"json": 0, "parts": 0, "audio": 0}
        real_dump, real_dumps = json.dump, json.dumps
        real_store = session._store_chunk_part
        real_checkpoint = session._checkpoint_assembly
        measured_thread = threading.get_ident()

        def counting_dump(data, stream, *args, **kwargs):
            if threading.get_ident() == measured_thread:
                work["json"] += len(real_dumps(data, *args, **kwargs).encode("utf-8"))
            return real_dump(data, stream, *args, **kwargs)

        def counting_dumps(*args, **kwargs):
            serialized = real_dumps(*args, **kwargs)
            if threading.get_ident() == measured_thread:
                work["json"] += len(serialized.encode("utf-8"))
            return serialized

        def counting_store(seq, data):
            work["parts"] += len(data)
            return real_store(seq, data)

        def counting_checkpoint(seq, size):
            work["audio"] += size - session.assembled_bytes
            return real_checkpoint(seq, size)

        blocks = []
        with unittest.mock.patch.object(recording_mod.time, "time", return_value=1000.0):
            for seq in range(600):
                session.append_chunk_checked(payload, seq=seq)
            with unittest.mock.patch.object(json, "dump", side_effect=counting_dump), \
                    unittest.mock.patch.object(json, "dumps", side_effect=counting_dumps), \
                    unittest.mock.patch.object(session, "_store_chunk_part",
                                               side_effect=counting_store), \
                    unittest.mock.patch.object(session, "_checkpoint_assembly",
                                               side_effect=counting_checkpoint):
                for start in range(600, 1600, 200):
                    before = dict(work)
                    if start == 800:
                        unrelated_serialization = threading.Thread(
                            target=json.dumps, args=({"note": "x" * 1529},))
                        unrelated_serialization.start()
                        unrelated_serialization.join(timeout=5)
                        self.assertFalse(unrelated_serialization.is_alive())
                    for seq in range(start, start + 200):
                        response = session.append_chunk_checked(payload, seq=seq)
                        self.assertFalse(response.get("conflict"), response)
                        self.assertFalse(response.get("rejected"), response)
                    blocks.append({key: work[key] - before[key] for key in work})
        self.assertGreater(blocks[0]["json"], 0)
        for block in blocks:
            # Count bytes, including both JSON persistence paths, rather than
            # merely counting snapshots. Allow only the journal's digit growth.
            self.assertLessEqual(block["json"], blocks[0]["json"] * 1.1)
            self.assertLessEqual(block["json"], 200 * 128)
            self.assertEqual(block["parts"], 200 * len(payload))
            self.assertEqual(block["audio"], 200 * len(payload))
        self.assertEqual(session.chunks_received, 1600)
        self.assertEqual(session.assembled_seq, 1600)
        self.assertEqual(session.audio_path.read_bytes(), payload * 1600)

    def test_deadlines_and_clean_receipts_do_not_trigger_large_snapshots(self):
        import realminute.recording as recording_mod

        session = self.mgr.create_session(title="Receipt deadlines", project="Demo")
        payload = b"w" * 64
        with unittest.mock.patch.object(recording_mod.time, "time", return_value=1000.0):
            for seq in range(600):
                session.append_chunk_checked(payload, seq=seq)
            session._save_metadata()
        self.assertFalse(session._receipts_unsaved)
        with unittest.mock.patch.object(recording_mod, "atomic_write_json",
                                        wraps=recording_mod.atomic_write_json) as writes, \
                unittest.mock.patch.object(recording_mod.time, "time",
                                           return_value=2000.0) as clock:
            self.assertTrue(session._persist_receipts())
            for seq in range(600, 603):
                clock.return_value += 1000.0
                session.append_chunk_checked(payload, seq=seq)
            self.assertEqual(writes.call_count, 0)
        session._save_metadata()
        meta = json.loads(session.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["chunks_received"], 603)
        self.assertEqual(len(meta["chunk_index"]), 603)
        self.assertEqual(list(session.chunk_parts_dir.glob("*.part")), [])

    def _session_with_deferred_parts(self):
        import realminute.recording as recording_mod

        session = self.mgr.create_session(title="Deferred receipt recovery", project="Demo")
        payload = b"v" * 64
        with unittest.mock.patch.object(recording_mod.time, "time", return_value=1000.0):
            for seq in range(598):
                session.append_chunk_checked(payload, seq=seq)
            session._save_metadata()
            session.append_chunk_checked(payload, seq=598)
            session.append_chunk_checked(payload, seq=599)
        return session, payload

    def test_failed_deferred_read_retains_evidence_until_next_reload(self):
        session, payload = self._session_with_deferred_parts()
        retained = session._chunk_part_path(598)
        readable = session._chunk_part_path(599)
        with unreadable(lambda name: name == retained.name):
            got = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
            self.assertNotIn("598", got.chunk_index)
            self.assertIn("599", got.chunk_index)
            self.assertEqual(got.chunks_received, 599)
            meta = json.loads(got.meta_path.read_text(encoding="utf-8"))
            self.assertNotIn("598", meta["chunk_index"])
            self.assertIn("599", meta["chunk_index"])
            self.assertEqual(meta["chunks_received"], 599)
            self.assertTrue(retained.is_file())
            self.assertFalse(readable.exists())
            rejected = got.append_chunk_checked(b"x" * 64, seq=598)
            self.assertTrue(rejected.get("rejected"), rejected)
            self.assertEqual(got.chunks_received, 599)
            self.assertFalse(got.chunk_gate()["ok"])
            got._save_metadata()
            self.assertTrue(retained.is_file())
        self.assertEqual(retained.read_bytes(), payload)
        again = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
        self.assertEqual(again.chunks_received, 600)
        self.assertEqual(len(again.chunk_index), 600)
        self.assertTrue(again.chunk_gate()["ok"])
        self.assertTrue(again.append_chunk_checked(b"x" * 64, seq=598)["conflict"])
        duplicate = again.append_chunk_checked(payload, seq=598)
        self.assertTrue(duplicate["dedup"])
        self.assertEqual(duplicate["chunks_received"], 600)
        self.assertEqual(again.audio_path.read_bytes(), payload * 600)
        meta = json.loads(again.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["chunks_received"], 600)
        self.assertEqual(len(meta["chunk_index"]), 600)
        self.assertFalse(retained.exists())

    def test_retransmission_recovers_retained_receipt_without_restart(self):
        session, payload = self._session_with_deferred_parts()
        retained = session._chunk_part_path(598)
        with unreadable(lambda name: name == retained.name):
            got = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
        conflict = got.append_chunk_checked(b"x" * 64, seq=598)
        self.assertTrue(conflict["conflict"])
        self.assertEqual(conflict["chunks_received"], 600)
        self.assertEqual(retained.read_bytes(), payload)
        self.assertTrue(got.append_chunk_checked(payload, seq=598)["dedup"])
        added = got.append_chunk_checked(payload, seq=600)
        self.assertEqual(added["chunks_received"], 601)
        self.assertEqual(got.audio_path.read_bytes(), payload * 601)
        got._save_metadata()
        meta = json.loads(got.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["chunks_received"], 601)
        self.assertEqual(len(meta["chunk_index"]), 601)
        self.assertFalse(retained.exists())


class TestUnlockedSaveKeepsNewerReceipts88(unittest.TestCase):
    """#88 review: a metadata save without session._lock (memo endpoint) must
    only clean up and mark clean what its own snapshot covered."""

    def test_save_in_flight_does_not_drop_newer_chunk_evidence(self):
        import realminute.recording as recording_mod

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        base_dir = Path(temp_dir.name)
        session = SessionManager(base_dir=base_dir).create_session(
            title="Interleaved save", project="Demo")
        payload = b"v" * 64
        with unittest.mock.patch.object(recording_mod.time, "time", return_value=1000.0):
            for seq in range(600):
                session.append_chunk_checked(payload, seq=seq)
            serialized = threading.Event()
            resume = threading.Event()
            saver_ident = []
            real_write = recording_mod.atomic_write_json

            def paused_write(path, data, *args, **kwargs):
                if threading.get_ident() in saver_ident and Path(path) == session.meta_path:
                    serialized.set()
                    self.assertTrue(resume.wait(10))
                return real_write(path, data, *args, **kwargs)

            def unlocked_save():
                saver_ident.append(threading.get_ident())
                session._save_metadata()

            with unittest.mock.patch.object(recording_mod, "atomic_write_json", paused_write):
                saver = threading.Thread(target=unlocked_save)
                saver.start()
                self.assertTrue(serialized.wait(10))
                added = session.append_chunk_checked(payload, seq=600)
                self.assertFalse(added.get("rejected"), added)
                resume.set()
                saver.join(10)
                self.assertFalse(saver.is_alive())

        # The saved snapshot predates seq 600, so its part is the only evidence.
        self.assertTrue(session._chunk_part_path(600).is_file())
        self.assertTrue(session._receipts_unsaved)
        reloaded = SessionManager(base_dir=base_dir).get_session(session.session_id)
        self.assertEqual(reloaded.chunks_received, 601)
        self.assertEqual(len(reloaded.chunk_index), 601)
        self.assertTrue(reloaded.append_chunk_checked(b"x" * 64, seq=600)["conflict"])
        self.assertTrue(reloaded.append_chunk_checked(payload, seq=600)["dedup"])


class TestOverlappingUnlockedSaves299(unittest.TestCase):
    """#299: when a newer save publishes before an older snapshot resumes,
    the older snapshot must not replace it."""

    def test_older_snapshot_dropped_when_newer_save_publishes_first(self):
        import realminute.recording as recording_mod

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        base_dir = Path(temp_dir.name)
        session = SessionManager(base_dir=base_dir).create_session(
            title="Overlapping saves", project="Demo")
        payload = b"v" * 64
        with unittest.mock.patch.object(recording_mod.time, "time", return_value=1000.0):
            for seq in range(600):
                session.append_chunk_checked(payload, seq=seq)
            session._save_metadata()
            paused = threading.Event()
            resume = threading.Event()
            saver_ident: list = []
            real_compute_index = session.compute_index

            def gated_compute_index():
                if threading.get_ident() in saver_ident:
                    paused.set()
                    self.assertTrue(resume.wait(10))
                return real_compute_index()

            def unlocked_save():
                saver_ident.append(threading.get_ident())
                session._save_metadata()

            with unittest.mock.patch.object(
                    session, "compute_index", side_effect=gated_compute_index):
                saver = threading.Thread(target=unlocked_save)
                saver.start()
                self.assertTrue(paused.wait(10))
                added = session.append_chunk_checked(payload, seq=600)
                self.assertFalse(added.get("rejected"), added)
                session._save_metadata()
                resume.set()
                saver.join(10)
                self.assertFalse(saver.is_alive())

        reloaded = SessionManager(base_dir=base_dir).get_session(session.session_id)
        self.assertEqual(reloaded.chunks_received, 601)
        self.assertEqual(len(reloaded.chunk_index), 601)
        self.assertTrue(reloaded.append_chunk_checked(b"x" * 64, seq=600)["conflict"])
        self.assertTrue(reloaded.append_chunk_checked(payload, seq=600)["dedup"])


class TestMemoSaveRefreshedWithoutNewerPublication299(unittest.TestCase):
    """#299 review: a memo save carrying a title edit must publish refreshed
    when a chunk arrives mid-save with no newer publication superseding it."""

    def test_memo_edit_survives_when_chunk_arrives_without_newer_save(self):
        import realminute.recording as recording_mod

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        base_dir = Path(temp_dir.name)
        session = SessionManager(base_dir=base_dir).create_session(
            title="Before", project="Demo")
        payload = b"v" * 64
        with unittest.mock.patch.object(recording_mod.time, "time", return_value=1000.0):
            for seq in range(600):
                session.append_chunk_checked(payload, seq=seq)
            session._save_metadata()
            session.title = "Edited title"
            paused = threading.Event()
            resume = threading.Event()
            saver_ident: list = []
            gated_once: list = []
            real_compute_index = session.compute_index

            def gated_compute_index():
                if threading.get_ident() in saver_ident and not gated_once:
                    gated_once.append(True)
                    paused.set()
                    self.assertTrue(resume.wait(10))
                return real_compute_index()

            def unlocked_save():
                saver_ident.append(threading.get_ident())
                session._save_metadata()

            with unittest.mock.patch.object(
                    session, "compute_index", side_effect=gated_compute_index):
                saver = threading.Thread(target=unlocked_save)
                saver.start()
                self.assertTrue(paused.wait(10))
                added = session.append_chunk_checked(payload, seq=600)
                self.assertFalse(added.get("rejected"), added)
                resume.set()
                saver.join(10)
                self.assertFalse(saver.is_alive())

        reloaded = SessionManager(base_dir=base_dir).get_session(session.session_id)
        self.assertEqual(reloaded.title, "Edited title")
        self.assertEqual(reloaded.chunks_received, 601)
        self.assertEqual(len(reloaded.chunk_index), 601)
        self.assertTrue(reloaded.append_chunk_checked(b"x" * 64, seq=600)["conflict"])
        self.assertTrue(reloaded.append_chunk_checked(payload, seq=600)["dedup"])


class TestMetadataPublicationOrder382(unittest.TestCase):
    """Only successful newer publications may supersede a pending save."""

    def test_delayed_snapshot_preserves_acknowledged_edit(self):
        from concurrent.futures import ThreadPoolExecutor
        import realminute.recording as recording

        for after_ack in ("none", "failed_save", "receipt"):
            with self.subTest(after_ack=after_ack), tempfile.TemporaryDirectory() as tmp:
                base_dir = Path(tmp)
                session = SessionManager(base_dir=base_dir).create_session(
                    title="Earlier example title", project="Demo")
                receipt_epoch = session._receipt_epoch
                paused, release = threading.Event(), threading.Event()
                saver_ident = []
                real_index = session.compute_index

                def pause_snapshot():
                    if threading.get_ident() in saver_ident:
                        paused.set()
                        if not release.wait(10):
                            raise AssertionError("Example metadata snapshot was not released")
                    return real_index()

                def save_earlier():
                    saver_ident.append(threading.get_ident())
                    session._save_metadata()

                with unittest.mock.patch.object(session, "compute_index", side_effect=pause_snapshot), \
                        unittest.mock.patch.object(recording, "RECEIPT_FULL_SAVE_LIMIT", 1), \
                        ThreadPoolExecutor(max_workers=1) as pool:
                    saver = pool.submit(save_earlier)
                    try:
                        self.assertTrue(paused.wait(10))
                        session.title = "Acknowledged example title"
                        session.venue = "Example room"
                        session.project = "Example project"
                        session.meeting_date = "2026-10-16"
                        session._save_metadata()
                        acknowledged = session.meta_path.read_bytes()
                        self.assertEqual(json.loads(acknowledged)["title"], session.title)
                        self.assertEqual(session._receipt_epoch, receipt_epoch)
                        if after_ack == "failed_save":
                            session.title = "Unsaved example title"
                            with unittest.mock.patch.object(recording, "atomic_write_json",
                                                            side_effect=OSError("Example save failed")):
                                with self.assertRaises(OSError):
                                    session._save_metadata()
                        elif after_ack == "receipt":
                            added = session.append_chunk_checked(b"example audio", seq=0)
                            self.assertFalse(added.get("rejected"), added)
                            self.assertTrue(session._receipts_unsaved)
                            self.assertTrue(session._chunk_part_path(0).is_file())
                    finally:
                        release.set()
                    saver.result(timeout=10)

                self.assertEqual(session.meta_path.read_bytes(), acknowledged)
                self.assertEqual(session._receipt_epoch,
                                 receipt_epoch + int(after_ack == "receipt"))
                self.assertEqual(session._receipts_unsaved, after_ack == "receipt")
                self.assertEqual(session._chunk_part_path(0).is_file(), after_ack == "receipt")
                reloaded = SessionManager(base_dir=base_dir).get_session(session.session_id)
                self.assertEqual(reloaded.title, "Acknowledged example title")
                self.assertEqual(reloaded.venue, "Example room")
                self.assertEqual(reloaded.project, "Example project")
                self.assertEqual(reloaded.meeting_date, "2026-10-16")
                self.assertEqual(reloaded.compute_index(), json.loads(acknowledged)["index"])
                self.assertEqual(reloaded.chunks_received, int(after_ack == "receipt"))
                if after_ack == "receipt":
                    self.assertEqual(reloaded.assembled_seq, 1)
                    self.assertEqual(reloaded.audio_path.read_bytes(), b"example audio")
                    self.assertTrue(reloaded.append_chunk_checked(b"other audio", seq=0)["conflict"])
                    self.assertTrue(reloaded.append_chunk_checked(b"example audio", seq=0)["dedup"])

    def test_pending_edit_survives_receipts_and_failed_newer_save(self):
        from concurrent.futures import ThreadPoolExecutor
        import realminute.recording as recording

        for new_receipt, failed_newer_save in ((False, True), (True, False), (True, True)):
            with self.subTest(new_receipt=new_receipt, failed_newer_save=failed_newer_save), \
                    tempfile.TemporaryDirectory() as tmp:
                base_dir = Path(tmp)
                session = SessionManager(base_dir=base_dir).create_session(
                    title="Earlier example title", project="Demo")
                before = session.meta_path.read_bytes()
                session.title = "Required example edit"
                session.venue = "Required example room"
                paused, release = threading.Event(), threading.Event()
                saver_ident = []
                real_index = session.compute_index

                def pause_snapshot():
                    if threading.get_ident() in saver_ident:
                        paused.set()
                        if not release.wait(10):
                            raise AssertionError("Example metadata snapshot was not released")
                    return real_index()

                def save_edit():
                    saver_ident.append(threading.get_ident())
                    session._save_metadata()

                with unittest.mock.patch.object(session, "compute_index", side_effect=pause_snapshot), \
                        unittest.mock.patch.object(recording, "RECEIPT_FULL_SAVE_LIMIT", 1), \
                        ThreadPoolExecutor(max_workers=1) as pool:
                    saver = pool.submit(save_edit)
                    try:
                        self.assertTrue(paused.wait(10))
                        if new_receipt:
                            added = session.append_chunk_checked(b"example audio", seq=0)
                            self.assertFalse(added.get("rejected"), added)
                            self.assertTrue(session._receipts_unsaved)
                            self.assertTrue(session._chunk_part_path(0).is_file())
                        if failed_newer_save:
                            session.title = "Unsaved example title"
                            session.venue = "Unsaved example room"
                            with unittest.mock.patch.object(recording, "atomic_write_json",
                                                            side_effect=OSError("Example save failed")):
                                with self.assertRaises(OSError):
                                    session._save_metadata()
                        self.assertEqual(session.meta_path.read_bytes(), before)
                    finally:
                        release.set()
                    saver.result(timeout=10)

                meta = json.loads(session.meta_path.read_text(encoding="utf-8"))
                self.assertEqual(meta["title"], "Required example edit")
                self.assertEqual(meta["venue"], "Required example room")
                self.assertEqual(meta["chunks_received"], int(new_receipt))
                self.assertEqual(len(meta["chunk_index"]), int(new_receipt))
                self.assertEqual(meta["assembled_seq"], int(new_receipt))
                self.assertFalse(session._receipts_unsaved)
                self.assertFalse(session._chunk_part_path(0).exists())
                reloaded = SessionManager(base_dir=base_dir).get_session(session.session_id)
                self.assertEqual(reloaded.title, "Required example edit")
                self.assertEqual(reloaded.venue, "Required example room")
                self.assertEqual(reloaded.chunks_received, int(new_receipt))
                if new_receipt:
                    self.assertEqual(reloaded.audio_path.read_bytes(), b"example audio")
                    self.assertTrue(reloaded.append_chunk_checked(b"other audio", seq=0)["conflict"])
                    self.assertTrue(reloaded.append_chunk_checked(b"example audio", seq=0)["dedup"])


class TestOrphanUploadTempSweep(unittest.TestCase):
    """중단된 업로드의 staging 파일은 시작 시 24시간이 지나면 쓸어낸다 (#37)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)
        self.s = self.mgr.create_session(title="orphan session", project="demo")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _age(self, path: Path, seconds: float) -> None:
        old = time.time() - seconds
        os.utime(path, (old, old))

    def _move_to_staging(self, path: Path) -> Path:
        # Keep the original fixtures and assertions, using the new stage namespace.
        self.s.attachment_staging_dir.mkdir(parents=True, exist_ok=True)
        return path.replace(self.s.attachment_staging_dir / path.name)

    def _leave_attachment_stage(self, filename: str, content: bytes, uuid_hex: str) -> Path:
        # Simulate a process exit after writing but before committing the upload.
        with unittest.mock.patch("uuid.uuid4", return_value=SimpleNamespace(hex=uuid_hex)), \
                unittest.mock.patch.object(Path, "replace", side_effect=SystemExit("interrupted upload")):
            with self.assertRaises(SystemExit):
                self.s.save_attachment_stream(filename, io.BytesIO(content))
        stage = self.s.attachment_staging_dir / f".{sanitize_filename(filename)}.{uuid_hex}.part"
        self.assertEqual(stage.read_bytes(), content)
        return stage

    def test_restart_sweeps_old_staging_temps_but_keeps_fresh_ones(self):
        self.s.attachments_dir.mkdir(parents=True, exist_ok=True)
        old_attach = self.s.attachments_dir / ".report.pdf.deadbeef1234567890abcdef12345678.part"
        old_attach.write_bytes(b"p" * 1024)
        old_attach = self._move_to_staging(old_attach)
        self._age(old_attach, 25 * 3600)
        fresh_attach = self.s.attachments_dir / ".fresh.pdf.abcdef1234567890abcdef1234567890.part"
        fresh_attach.write_bytes(b"p" * 1024)
        fresh_attach = self._move_to_staging(fresh_attach)
        chunks = self.s.session_dir / "chunks"
        chunks.mkdir(parents=True, exist_ok=True)
        old_chunk = chunks / "00000007.part.tmp"
        old_chunk.write_bytes(b"c" * 1024)
        self._age(old_chunk, 25 * 3600)
        fresh_chunk = chunks / "00000008.part.tmp"
        fresh_chunk.write_bytes(b"c" * 1024)
        got = SessionManager(base_dir=self.base_dir).get_session(self.s.session_id)
        self.assertIsNotNone(got)
        self.assertFalse(old_attach.exists())
        self.assertFalse(old_chunk.exists())
        self.assertTrue(fresh_attach.is_file())
        self.assertTrue(fresh_chunk.is_file())

    def test_restart_keeps_completed_attachment_ending_in_part(self):
        self.s.attachments_dir.mkdir(parents=True, exist_ok=True)
        completed = self.s.attachments_dir / "reference.part"
        completed.write_bytes(b"v" * 1024)
        self._age(completed, 25 * 3600)
        old_stage = self.s.attachments_dir / ".reference.part.deadbeef1234567890abcdef12345678.part"
        old_stage.write_bytes(b"p" * 1024)
        old_stage = self._move_to_staging(old_stage)
        self._age(old_stage, 25 * 3600)
        got = SessionManager(base_dir=self.base_dir).get_session(self.s.session_id)
        self.assertIsNotNone(got)
        self.assertTrue(completed.is_file())
        self.assertEqual(completed.read_bytes(), b"v" * 1024)
        self.assertFalse(old_stage.exists())

    def test_completed_part_attachment_is_listed_counted_and_forwarded(self):
        from realminute.recording import _session_extra_inputs
        content = b"synthetic reference bytes"
        completed = self.s.save_attachment_stream("reference.part", io.BytesIO(content))
        self.assertEqual(completed, self.s.attachments_dir / "reference.part")
        staged_name = ".report.pdf.deadbeef1234567890abcdef12345678.part"
        staged_content = b"synthetic staging-shaped completed bytes"
        staged = self.s.save_attachment_stream(staged_name, io.BytesIO(staged_content))
        self.assertEqual(staged, self.s.attachments_dir / staged_name)
        self.assertIn("inputs/attachments/reference.part", self.s.list_attachments())
        self.assertIn(f"inputs/attachments/{staged_name}", self.s.list_attachments())
        self.assertEqual(self.s.attachments_usage(), (2, len(content) + len(staged_content)))
        extras = _session_extra_inputs(self.s)
        self.assertIn(completed.resolve(), extras)
        self.assertIn(staged.resolve(), extras)

    def test_restart_keeps_uploaded_attachment_with_staging_shaped_name(self):
        uuid_hex = "deadbeef1234567890abcdef12345678"
        filename = f".report.pdf.{uuid_hex}.part"
        content = b"synthetic completed attachment"
        completed = self.s.save_attachment_stream(filename, io.BytesIO(content))
        self.assertEqual(completed, self.s.attachments_dir / filename)
        orphan = self._leave_attachment_stage("report.pdf", b"synthetic orphan", uuid_hex)
        self.assertEqual(orphan.name, completed.name)
        self.assertNotEqual(orphan.parent, completed.parent)
        self._age(completed, 25 * 3600)
        self._age(orphan, 25 * 3600)

        with self.assertLogs("realminute.recording", level="INFO") as logs:
            restarted = SessionManager(base_dir=self.base_dir)
        self.assertIsNotNone(restarted.get_session(self.s.session_id))
        self.assertEqual(completed.read_bytes(), content)
        self.assertFalse(orphan.exists())
        self.assertEqual(restarted.orphan_temps_swept, 1)
        self.assertTrue(any("orphan upload temp sweep: removed 1 file(s)" in line
                            for line in logs.output))

    def test_restart_keeps_preexisting_staging_shaped_attachments(self):
        self.s.attachments_dir.mkdir(parents=True, exist_ok=True)
        filenames = (
            ".report.pdf.deadbeef1234567890abcdef12345678.part",
            ".report.pdf.FEEDFACE1234567890ABCDEF12345678.part",
            "reference.part",
            "reference.part.tmp",
            ".attachment-staging",
        )
        completed_files = {}
        for filename in filenames:
            completed = self.s.attachments_dir / filename
            content = f"synthetic existing attachment: {filename}".encode("utf-8")
            completed.write_bytes(content)
            self._age(completed, 25 * 3600)
            completed_files[completed] = content
        orphan = self._leave_attachment_stage(
            "report.pdf", b"synthetic orphan", "deadbeef1234567890abcdef12345678")
        self._age(orphan, 25 * 3600)

        restarted = SessionManager(base_dir=self.base_dir)
        self.assertIsNotNone(restarted.get_session(self.s.session_id))
        for completed, content in completed_files.items():
            with self.subTest(filename=completed.name):
                self.assertEqual(completed.read_bytes(), content)
        self.assertFalse(orphan.exists())
        self.assertEqual(restarted.orphan_temps_swept, 1)

    def test_failed_attachment_reader_removes_only_its_stage(self):
        filename = ".report.pdf.deadbeef1234567890abcdef12345678.part"
        content = b"synthetic completed attachment"
        completed = self.s.save_attachment_stream(filename, io.BytesIO(content))
        reads = []

        def reader(_size):
            stages = list(self.s.attachment_staging_dir.iterdir())
            self.assertEqual(len(stages), 1)
            self.assertEqual(list(self.s.attachments_dir.iterdir()), [completed])
            if reads:
                raise ConnectionError("interrupted upload")
            reads.append(True)
            return b"synthetic partial attachment"

        with self.assertRaises(ConnectionError):
            self.s.save_attachment_stream("report.pdf", reader)
        self.assertEqual(completed.read_bytes(), content)
        self.assertEqual(list(self.s.attachment_staging_dir.iterdir()), [])
        self.assertEqual(list(self.s.attachments_dir.iterdir()), [completed])

    def test_dedicated_staging_sweep_respects_exact_age_boundary(self):
        from realminute.recording import ORPHAN_UPLOAD_TEMP_MAX_AGE_SEC, sweep_orphan_upload_temps

        self.s.attachment_staging_dir.mkdir(parents=True, exist_ok=True)
        now = 1700000000.0
        stages = {}
        for label, delta in (("old", -1), ("boundary", 0), ("fresh", 1)):
            path = self.s.attachment_staging_dir / f".{label}.pdf.{'a' * 32}.part"
            path.write_bytes(b"synthetic stage")
            modified = now - ORPHAN_UPLOAD_TEMP_MAX_AGE_SEC + delta
            os.utime(path, (modified, modified))
            stages[label] = path

        with unittest.mock.patch("realminute.recording.time.time", return_value=now):
            removed = sweep_orphan_upload_temps(self.base_dir)
        self.assertEqual(removed, 1)
        self.assertFalse(stages["old"].exists())
        self.assertEqual(stages["boundary"].read_bytes(), b"synthetic stage")
        self.assertEqual(stages["fresh"].read_bytes(), b"synthetic stage")


class TestShortAudioRecovery(unittest.TestCase):
    """#96: audio file shorter than the assembly journal heals or fails loudly."""

    A, B, C = b"A" * 3, b"B" * 3, b"C" * 3

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)
        self.s = self.mgr.create_session(title="오디오 분실 테스트", project="데모")

    def tearDown(self):
        self.temp_dir.cleanup()

    def reload(self):
        return SessionManager(base_dir=self.base_dir).get_session(self.s.session_id)

    def test_lost_audio_with_retained_parts_heals(self):
        self.s.append_chunk_checked(self.A, seq=0)
        self.s.append_chunk_checked(self.B, seq=1)
        # assembled parts are normally deleted; simulate retained copies
        self.s._store_chunk_part(0, self.A)
        self.s._store_chunk_part(1, self.B)
        self.s.audio_path.unlink()
        res = self.s.append_chunk_checked(self.C, seq=2)
        self.assertFalse(res.get("rejected") or res.get("damaged"))
        self.assertFalse(getattr(self.s, "audio_damaged", ""))
        self.assertEqual(self.s.audio_path.read_bytes(), self.A + self.B + self.C)
        self.assertTrue(self.s.chunk_gate()["ok"])

    def test_lost_audio_without_parts_is_damaged_and_stops(self):
        self.s.append_chunk_checked(self.A, seq=0)
        self.s.append_chunk_checked(self.B, seq=1)
        self.s.audio_path.unlink()  # assembled parts already deleted: unrecoverable
        res = self.s.append_chunk_checked(self.C, seq=2)
        self.assertTrue(res.get("rejected"))
        self.assertTrue(res.get("damaged"))
        self.assertIn("녹음 파일 일부가 손상되었습니다", res.get("error", ""))
        self.assertIn("녹음 파일 일부가 손상되었습니다", self.s.audio_damaged)
        gate = self.s.chunk_gate()
        self.assertTrue(gate["ok"])
        self.assertTrue(gate.get("damaged"))
        again = self.s.append_chunk_checked(b"D" * 3, seq=3)
        self.assertTrue(again.get("damaged"))
        got = self.reload()
        self.assertIn("녹음 파일 일부가 손상되었습니다", got.audio_damaged)
        self.assertTrue(got.chunk_gate()["ok"])
        self.assertTrue(got.chunk_gate().get("damaged"))

    def test_heal_needs_only_missing_suffix_parts(self):
        """#96 review: intact leading chunks need no retained parts to heal."""
        self.s.append_chunk_checked(self.A, seq=0)
        self.s.append_chunk_checked(self.B, seq=1)
        # crash-after-checkpoint-before-part-delete window: only part 1 left
        self.assertFalse(self.s._chunk_part_path(0).exists())
        self.s._store_chunk_part(1, self.B)
        self.s.audio_path.write_bytes(self.A)  # intact AAA prefix survives
        res = self.s.append_chunk_checked(self.C, seq=2)
        self.assertFalse(res.get("rejected") or res.get("damaged"))
        self.assertFalse(getattr(self.s, "audio_damaged", ""))
        self.assertEqual(self.s.audio_path.read_bytes(), self.A + self.B + self.C)
        self.assertTrue(self.s.chunk_gate()["ok"])

    def test_heal_rebuilds_partial_chunk_tail(self):
        """#96 review: a partially surviving chunk heals from its part tail."""
        self.s.append_chunk_checked(self.A, seq=0)
        self.s.append_chunk_checked(self.B, seq=1)
        self.assertFalse(self.s._chunk_part_path(0).exists())
        self.s._store_chunk_part(1, self.B)
        self.s.audio_path.write_bytes(self.A + b"B")  # AAA + first byte of BBB
        res = self.s.append_chunk_checked(self.C, seq=2)
        self.assertFalse(res.get("rejected") or res.get("damaged"))
        self.assertEqual(self.s.audio_path.read_bytes(), self.A + self.B + self.C)

    def test_duplicate_resend_after_damage_is_rejected(self):
        """#96 review: a dedup resend of never-assembled audio is not success."""
        self.s.append_chunk_checked(self.A, seq=0)
        self.s.append_chunk_checked(self.C, seq=2)  # gap at 1: never assembled
        self.s.audio_path.write_bytes(b"A")  # shorter than the journal boundary
        res = self.s.append_chunk_checked(self.C, seq=2)  # same bytes
        self.assertFalse(res.get("dedup"))
        self.assertTrue(res.get("rejected"))
        self.assertTrue(res.get("damaged"))
        self.assertIn("녹음 파일 일부가 손상되었습니다", res.get("error", ""))

    def test_damaged_auto_stop_completes_with_client_total(self):
        """#96 review: final-count confirmation passes for damaged sessions."""
        self.s.append_chunk_checked(self.A, seq=0)
        self.s.append_chunk_checked(self.B, seq=1)
        self.s._stop_without_client()  # auto stop, client has not confirmed
        self.s.audio_path.write_bytes(self.A)  # shortened below the boundary
        second = self.s.append_chunk_checked(self.C, seq=2, recover_auto_stop=True)
        self.assertTrue(second.get("damaged"))  # recorded, then damage found
        third = self.s.append_chunk_checked(b"D" * 3, seq=3, recover_auto_stop=True)
        self.assertTrue(third.get("damaged"))  # rejected without a receipt
        self.assertTrue(self.s.set_expected_chunks(4, 4, "client"))
        gate = self.s.chunk_gate()
        self.assertTrue(gate["ok"])
        self.assertTrue(gate.get("damaged"))
        self.s.stop(duration_seconds=5.0)
        self.assertEqual(self.s.status, "completed")

    def test_undamaged_auto_stop_still_checks_completeness(self):
        """#96 review: the damaged bypass must not loosen healthy sessions."""
        self.s.append_chunk_checked(self.A, seq=0)
        self.s.append_chunk_checked(self.B, seq=1)
        self.s._stop_without_client()
        self.assertFalse(self.s.set_expected_chunks(4, 4, "client"))
        self.assertTrue(self.s.set_expected_chunks(2, 2, "client"))

    def test_failed_heal_preserves_surviving_prefix(self):
        """#96 review: healing must not mutate the audio until rebuilt."""
        import unittest.mock as mock
        self.s.append_chunk_checked(self.A, seq=0)
        self.s.append_chunk_checked(self.B, seq=1)
        self.s._store_chunk_part(0, self.A)
        self.s._store_chunk_part(1, self.B)
        self.s.audio_path.write_bytes(self.A)  # short but usable prefix
        with mock.patch("os.fsync", side_effect=OSError("disk full")):
            self.assertFalse(self.s._ensure_audio_boundary())
        self.assertEqual(self.s.audio_path.read_bytes(), self.A)
        self.assertIn("녹음 파일 일부가 손상되었습니다", self.s.audio_damaged)


class TestLongRecordingGuard20260918(unittest.TestCase):
    """2026-09-18: 종료 깜빡임 보호 — 경고 임계·서버 강제 종료·끝부분 잘라내기.

    원본 파일은 항상 보존하고, 전사는 잘라낸 사본으로 실행한다.
    """

    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.recordings_dir = Path(cls.temp_dir.name)
        cls.server = RecordingServer("127.0.0.1", 0, cls.recordings_dir, bind=False)
        cls.http = meet_http(cls.server)
        cls.call = staticmethod(cls.http.__enter__())

    @classmethod
    def tearDownClass(cls):
        cls.http.__exit__(None, None, None)
        cls.server.shutdown()
        cls.temp_dir.cleanup()

    def _start(self, title="장시간_회의"):
        return self.server.session_manager.create_session(title=title, project="테스트").session_id

    def test_auto_stop_overdue_completes_the_recording(self):
        sid = self._start()
        sess = self.server.session_manager.get_session(sid)
        past = datetime.datetime.now() - datetime.timedelta(seconds=30)
        sess.created_at = past
        sess.recording_started_at = past.isoformat()
        with unittest.mock.patch("realminute.recording.RECORDING_AUTO_STOP_SEC", 5):
            status, res = self.call(
                "POST", f"/api/meetings/chunk?session_id={urllib.parse.quote(sid)}&seq=0",
                b"\x1a\x45\xdf\xa3" + b"\x00" * 50)
        self.assertEqual(status, 200, res)
        self.assertTrue(res.get("auto_stopped"))
        self.assertEqual(res.get("stop_reason"), "auto")
        status, data = self.call("GET", f"/api/meetings/session?id={urllib.parse.quote(sid)}")
        self.assertEqual(data["session"]["status"], "completed")
        self.assertEqual(data["session"]["stop_reason"], "auto")
        meta = json.loads((self.recordings_dir / sid / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["stop_reason"], "auto")

    def _make_tone_tail_fixture(self, dest: Path) -> None:
        cmd = ["ffmpeg", "-y", "-v", "error",
               "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
               "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=65",
               "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1[a]",
               "-map", "[a]", "-c:a", "libopus", "-b:a", "32k", str(dest)]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=120)
        if proc.returncode != 0 or not dest.is_file():
            self.skipTest(f"테스트 음원 생성 실패: {proc.stderr[-300:]}")

    def test_trim_suggest_apply_and_transcribe_uses_trimmed(self):
        sid = self._start(title="긴_녹음_정리")
        audio = Path(self.server.session_manager.get_session(sid).audio_path)
        self._make_tone_tail_fixture(audio)
        original_size = audio.stat().st_size
        status, res = self.call("POST", "/api/meetings/stop",
                                {"session_id": sid, "duration_seconds": 68.0})
        self.assertEqual(status, 200, res)
        status, sug = self.call("POST", "/api/meetings/trim/suggest", {"session_id": sid})
        self.assertEqual(status, 200, sug)
        self.assertTrue(sug.get("ok"), sug)
        self.assertIsNotNone(sug.get("suggested_end_sec"), sug)
        self.assertGreaterEqual(sug["suggested_end_sec"], 1.0)
        self.assertLessEqual(sug["suggested_end_sec"], 6.0)
        status, res = self.call("POST", "/api/meetings/trim",
                                {"session_id": sid, "end_sec": 4.0,
                                  "suggested_from": sug["suggested_end_sec"]})
        self.assertEqual(status, 200, res)
        sess = self.server.session_manager.get_session(sid)
        trimmed = Path(sess.trim_info["trimmed_file"])
        self.assertTrue(trimmed.is_file())
        # 원본은 그대로 둔다.
        self.assertEqual(audio.stat().st_size, original_size)
        self.assertLess(trimmed.stat().st_size, original_size)
        self.assertEqual(sess.effective_audio_path(), trimmed)
        self.assertIn("audio.trimmed", sess.get_transcribe_cli(dry_run=True))
        # 녹음 중 세션의 잘라내기는 거절된다.
        sid2 = self._start(title="진행중_세션")
        status, res = self.call("POST", "/api/meetings/trim",
                                {"session_id": sid2, "end_sec": 4.0})
        self.assertEqual(status, 409, res)


class TestAwareRecordingStartAutoStop(unittest.TestCase):
    """tz-aware recording_started_at이어도 경과·자동 종료가 동작한다 (2026-10-11)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_aware_start_elapsed_and_auto_stop(self):
        from zoneinfo import ZoneInfo
        from realminute.recording import RECORDING_AUTO_STOP_SEC
        session = self.mgr.create_session(
            title="시간대 회의", project="P",
            recording_source="portal_recording", time_zone="Asia/Seoul",
        )
        session.recording_started_at = (
            datetime.datetime.now(ZoneInfo("Asia/Seoul"))
            - datetime.timedelta(seconds=RECORDING_AUTO_STOP_SEC + 60)
        ).isoformat()
        elapsed = session.recording_elapsed_sec()
        self.assertGreaterEqual(elapsed, RECORDING_AUTO_STOP_SEC)
        self.assertTrue(session.auto_stop_if_overdue())
        self.assertEqual(session.status, "completed")
        self.assertEqual(session.stop_reason, "auto")


class TestProjectSourceFields(unittest.TestCase):
    """project_source/project_id: 드롭다운 확정값·기타 입력 전달 (2026-09-17)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_create_session_stores_source_and_id(self):
        session = self.mgr.create_session(
            title="확정값 회의", project="MBWI 상수도 무수수량 저감 사업",
            project_source="fixed", project_id="2026년_MBWI_사업",
        )
        self.assertEqual(session.project_source, "fixed")
        self.assertEqual(session.project_id, "2026년_MBWI_사업")
        data = session.to_dict()
        self.assertEqual(data["project_source"], "fixed")
        self.assertEqual(data["project_id"], "2026년_MBWI_사업")
        # 재시작 복원 후에도 유지된다.
        reloaded = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
        self.assertEqual(reloaded.project_source, "fixed")
        self.assertEqual(reloaded.project_id, "2026년_MBWI_사업")

    def test_invalid_source_normalized_to_empty(self):
        session = self.mgr.create_session(
            title="오류값 회의", project="X", project_source="weird",
        )
        self.assertEqual(session.project_source, "")
        self.assertEqual(session.compute_index()["meeting_kind"], "project")

    def test_session_meeting_meta_carries_source(self):
        session = self.mgr.create_session(
            title="기타 회의", project="신규 사업", project_source="etc",
        )
        meta = session_meeting_meta(session, "2026-09-17")
        self.assertEqual(meta["project"], "신규 사업")
        self.assertEqual(meta["project_source"], "etc")
        self.assertEqual(meta["meeting_date"], "2026-09-17")

    def test_index_prefers_project_id(self):
        session = self.mgr.create_session(
            title="키 회의", project="표시명",
            project_source="fixed", project_id="2026년_MBWI_사업",
        )
        self.assertEqual(
            session.compute_index()["project_key"], "2026년_mbwi_사업"
        )


class TestPrepareWeeklyPlanInput(unittest.TestCase):
    """prepare_weekly_plan_input: 주간계획 md 준비·없으면 None (2026-09-22)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def _write_min_pptx(path: Path, text: str = "주간 텍스트") -> None:
        import zipfile

        slide_xml = (
            '<a:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            f"<a:p><a:t>{text}</a:t></a:p></a:sld>"
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("ppt/slides/slide1.xml", slide_xml)


    def test_weekly_plan_missing_returns_none(self):
        from unittest import mock

        plan_dir = self.base_dir / "empty"
        plan_dir.mkdir()
        session = self.mgr.create_session(title="주간 회의", project="P")
        with mock.patch.dict(os.environ, {
            "MINUTES_WEEKLY_PLAN_DIR": str(plan_dir),
            # 실위키 기본값 간섭 없이 pptx 경로만 본다.
            "MINUTES_WEEKLY_PLAN_SOURCE": "pptx",
        }):
            out = prepare_weekly_plan_input(session, "2026-09-14")
        self.assertIsNone(out)
        self.assertFalse((session.session_dir / "inputs" / "weekly_plan.md").exists())


class TestVenueField(unittest.TestCase):
    """장소(venue): 세션 저장·복원·작성 메타·지시문 전달 (2026-09-18)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_venue_stored_and_carried_to_meta_and_prompt(self):
        session = self.mgr.create_session(
            title="장소 회의", project="P", venue="새벼리 본사 회의실 (화상 병행)",
        )
        self.assertEqual(session.venue, "새벼리 본사 회의실 (화상 병행)")
        data = session.to_dict()
        self.assertEqual(data["venue"], "새벼리 본사 회의실 (화상 병행)")
        reloaded = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
        self.assertEqual(reloaded.venue, "새벼리 본사 회의실 (화상 병행)")
        meta = session_meeting_meta(session, "2026-09-18")
        self.assertEqual(meta["venue"], "새벼리 본사 회의실 (화상 병행)")
        from realminute.job import build_prompt_text
        prompt = build_prompt_text(
            {"usage": "기록형", "style": "미확인", "output": "미확인"},
            meta, 1, session_dir=session.session_dir,
        )
        self.assertIn("회의 장소: 새벼리 본사 회의실 (화상 병행)", prompt)
        # 회귀: venue 없는 기존 세션은 빈 값이며 지시문에 장소 절이 없다.
        legacy = self.mgr.create_session(title="기존 회의", project="P")
        self.assertEqual(legacy.venue, "")
        legacy_meta = session_meeting_meta(legacy, "2026-09-18")
        self.assertEqual(legacy_meta["venue"], "")
        legacy_prompt = build_prompt_text(
            {"usage": "기록형", "style": "미확인", "output": "미확인"},
            legacy_meta, 1, session_dir=legacy.session_dir,
        )
        self.assertNotIn("회의 장소:", legacy_prompt)


class TestAuthorModelField(unittest.TestCase):
    """작성 모델(author_model): 세션 저장·복원·실행기 선택 (2026-09-18)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_author_model_stored_and_reloaded(self):
        session = self.mgr.create_session(
            title="모델 회의", project="P", author_model="opus",
        )
        self.assertEqual(session.author_model, "opus")
        self.assertEqual(session.to_dict()["author_model"], "opus")
        reloaded = SessionManager(base_dir=self.base_dir).get_session(session.session_id)
        self.assertEqual(reloaded.author_model, "opus")
        # 회귀: 미지정 세션은 spark(기본).
        legacy = self.mgr.create_session(title="기존 회의", project="P")
        self.assertEqual(legacy.author_model, "spark")
        bogus = self.mgr.create_session(
            title="오입력 회의", project="P", author_model="gpt",
        )
        self.assertEqual(bogus.author_model, "gpt")

    def test_authoring_runner_for_session(self):
        from realminute.job import (
            ClaudeAuthoringAdapter, build_authoring_runner_for,
        )
        opus_session = self.mgr.create_session(
            title="opus 회의", project="P", author_model="opus",
        )
        self.assertIs(
            type(build_authoring_runner_for(opus_session.author_model)),
            ClaudeAuthoringAdapter,
        )
        spark_session = self.mgr.create_session(title="spark 회의", project="P")
        self.assertNotIsInstance(
            build_authoring_runner_for(spark_session.author_model),
            ClaudeAuthoringAdapter,
        )


class TestAudienceField(unittest.TestCase):
    """공유 대상(audience): 세션 저장·복원 (2026-09-21 제품경계 §3, §6)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_audience_stored_and_reloaded(self):
        session = self.mgr.create_session(
            title="공유 회의", project="P", audience="public",
        )
        self.assertEqual(session.audience, "public")
        self.assertEqual(session.to_dict()["audience"], "public")
        meta = json.loads(
            (session.session_dir / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["audience"], "public")
        reloaded = SessionManager(base_dir=self.base_dir).get_session(
            session.session_id)
        self.assertEqual(reloaded.audience, "public")
        self.assertEqual(reloaded.to_dict()["audience"], "public")

    def test_audience_missing_session_restores_empty(self):
        session = self.mgr.create_session(title="기존 회의", project="P")
        self.assertEqual(session.audience, "")
        meta_path = session.session_dir / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        del meta["audience"]
        meta_path.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        reloaded = SessionManager(base_dir=self.base_dir).get_session(
            session.session_id)
        self.assertEqual(reloaded.audience, "")
        self.assertEqual(reloaded.to_dict()["audience"], "")


class TestPhase2CIntegration(unittest.TestCase):
    """Phase 2-C: 정본 경로 계산, 텔레그램 알림 안전장치, 번들 생성 및 파이프라인 연계 테스트."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()


    def test_trigger_pipeline_bundle_generation_and_write_modes(self):
        """입력 번들 생성·계약 기록·정본 쓰기 거절 검증 + live 작성 연계."""
        session = self.mgr.create_session(title="협력회의", project="IKCA")
        session.add_note(seconds=10.0, text="사업 예산 협의")
        session.stop(duration_seconds=60.0)

        # 1. Dry-run 모드: simulated 번들에만 쓰고 argv 계약 기록. live 번들·JSON·
        #    영수증·프로필·검토 단계를 절대 덮어쓰지 않는다. 모의 문서가 검토본 금지.
        res_dry = trigger_meeting_pipeline_integration(
            session=session,
            transcription_output="[spk_1] 사업 예산 협의 관련 발언",
            dry_run=True,
            write_canonical=False,
            notify_telegram=False,
        )

        sim_bundle = session.session_dir / "simulated_input_bundle.md"
        self.assertTrue(sim_bundle.exists())
        sim_content = sim_bundle.read_text(encoding="utf-8")
        self.assertIn("사업 예산 협의", sim_content)
        # live 산출물 미접촉
        self.assertFalse(session.bundle_path.exists())
        self.assertFalse((session.session_dir / "transcription_bundle.json").exists())
        self.assertEqual(session.last_transcript_receipt, {})
        self.assertEqual(session.review_stage, "idle")
        self.assertEqual(session.minutes_current_version, None)
        self.assertEqual(
            session.doc_profile, {"usage": "기록형", "style": "미확인", "output": "미확인"}
        )

        self.assertFalse(res_dry["canonical_written"])
        self.assertEqual(res_dry["review_stage"], "simulated")
        self.assertIsNone(res_dry["minutes_version"])
        self.assertTrue(res_dry["bundle_path"].endswith("simulated_input_bundle.md"))
        self.assertFalse((session.session_dir / "minutes").exists())

        argv = res_dry["authoring_argv"]
        self.assertIsInstance(argv, list)
        self.assertEqual(argv[1], "run")
        self.assertFalse(argv[2].startswith("-"))
        self.assertIn("--agent", argv)
        self.assertIn("--model", argv)
        self.assertIn(str(session.session_dir.resolve() / ".model-work/simulated_input_bundle.md"), argv)

        # 2. live + 가짜 작성기: 검증 통과 후 검토 대기 + 판본 보존.
        #    전사 실행 경계를 fixture로 대체해 외부 호출 차단.
        with MockTranscription():
            res_live = trigger_meeting_pipeline_integration(
                session=session,
                transcription_output="[spk_1] 사업 예산 협의 완료",
                dry_run=False,
                write_canonical=False,
                notify_telegram=False,
                authoring_runner=FakeAuthoringRunner(),
            )
        self.assertEqual(res_live["review_stage"], "review_pending")
        self.assertEqual(res_live["minutes_version"], 1)
        self.assertTrue(res_live["minutes_sha256"])
        self.assertTrue((session.session_dir / "minutes" / "v1" / "minutes.md").exists())

        # 2. 정본 쓰기 요청은 발행 단계 우회로 거절 (파일을 쓰지 않음)
        with self.assertRaises(ValueError) as ctx:
            trigger_meeting_pipeline_integration(
                session=session,
                transcription_output="[spk_1] 사업 예산 협의 완료",
                dry_run=True,
                write_canonical=True,
                notify_telegram=False,
            )
        self.assertIn("거절", str(ctx.exception))

        # 3. live + 실제 알림 요청도 거절
        with self.assertRaises(ValueError):
            trigger_meeting_pipeline_integration(
                session=session,
                dry_run=False,
                write_canonical=False,
                notify_telegram=True,
            )

    def test_live_auto_reuse_from_verified_transcript(self):
        """재현(검토 6): live 기본 흐름은 검증된 전사를 자동 재사용한다.

        전사 subprocess를 fixture로 대체해 실모델 호출 없이 전 구간을 탄다.
        """
        with MockTranscription():
            fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
            server = RecordingServer(
                "127.0.0.1", 0, self.base_dir, authoring_runner=fake, bind=False
            )

            def transcribe(**extra):
                return _post_meet_transcribe(server, sid, **extra)

            def poll_job(job_id, timeout=120.0):
                deadline = time.time() + timeout
                while time.time() < deadline:
                    job = server.job_store.load(job_id)
                    if job["stage"] in TERMINAL_JOB_STAGES:
                        return job
                    time.sleep(0.5)
                raise AssertionError(f"작업 미종료: {job['stage']}")

            try:
                # 프로젝트 미지정: qw·엔티티 조회 없이 전사만 수행 (빠르고 hermetic)
                session = server.session_manager.create_session(title="재사용회의")
                sid = session.session_id
                session.add_note(seconds=3.0, text="아젠다 확인")
                session.stop(duration_seconds=120.0)

                # 1차 live: 전사 실행 후 작성·검토 대기, 영수증 저장
                code1, t1 = transcribe()
                self.assertEqual(code1, 202)
                job1 = poll_job(t1["job_id"])
                self.assertEqual(job1["stage"], "review_pending")
                self.assertFalse(job1["result"]["transcript_reused"])
                self.assertEqual(job1["result"]["minutes_version"], 1)

                # 2차 live: 같은 입력이면 전사 없이 작성 단계부터 자동 재개
                code2, t2 = transcribe()
                self.assertEqual(code2, 202)
                job2 = poll_job(t2["job_id"])
                self.assertEqual(job2["stage"], "review_pending")
                self.assertTrue(job2["result"]["transcript_reused"])

                # 음성 변조: 영수증 불일치로 전사부터 다시 실행
                session = server.session_manager.get_session(sid)
                with open(session.audio_path, "ab") as f:
                    f.write(b"\x00" * 16)
                code3, t3 = transcribe()
                self.assertEqual(code3, 202)
                job3 = poll_job(t3["job_id"])
                self.assertEqual(job3["stage"], "review_pending")
                self.assertFalse(job3["result"]["transcript_reused"])

                # 명시적 reuse_transcript=false: 영수증이 맞아도 전사부터 실행
                code4, t4 = transcribe(reuse_transcript=False)
                self.assertEqual(code4, 202)
                job4 = poll_job(t4["job_id"])
                self.assertEqual(job4["stage"], "review_pending")
                self.assertFalse(job4["result"]["transcript_reused"])
            finally:
                server.shutdown()


VALID_MINUTES_A = (
    "# 테스트 회의 A\n-테스트 사업\n\n2026-09-13. 테스트 작성;\n\n"
    "## 회의 개요\n- 목적: A 협의 — 쟁점 확인\n- 일시: 2026-09-12 10:00~10:30\n- 장소: 화상회의\n"
    "- 참석자:\n  - 테스트 기관: 홍길동 본부장\n\n"
    "## 주요 결정사항 및 합의사항\n- A 결정을 합의함\n\n"
    "## 향후 계획(안)\n- A 과제 (테스트 기관)\n  - 세부 내용\n\n"
    "## [붙임] 상세회의록\n### 안건 1: A\n- 세부 내용\n"
)

VALID_MINUTES_B = VALID_MINUTES_A.replace("테스트 회의 A", "테스트 회의 B").replace("A 결정", "B 결정")

INVALID_MINUTES = "# 제목만 있는 회의록\n\n내용이 구조를 갖추지 못함\n"


class TestMinutesVersioningAndFailure(unittest.TestCase):
    """판본 보존·검증·작성기 실패 경로 (설계 1·2단계)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _ready_session(self):
        session = self.mgr.create_session(
            title="판본회의", project="IKCA", meeting_date="2026-09-12",
            profile={"usage": "기록형", "style": "민간", "output": "미확인"},
        )
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)
        # 입력 번들 선행 생성 (live 경로에서 실전사 호출 방지).
        # dry-run은 운영 판본을 만들지 않는다.
        trigger_meeting_pipeline_integration(session=session, dry_run=True)
        self.assertFalse((session.session_dir / "minutes").exists())
        return session

    def test_versions_preserved_across_runs(self):
        """두 번 작성해도 v1이 보존되고 v2가 새로 쌓인다. 해시·단계 기록 확인."""
        session = self._ready_session()

        with MockTranscription():
            res1 = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A),
            )
            v1_text = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
            res2 = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_B),
            )
        self.assertEqual(res1["minutes_version"], 1)
        self.assertEqual(res2["minutes_version"], 2)
        self.assertEqual(res2["review_stage"], "review_pending")

        # v1 원본 보존 (덮어쓰기 없음)
        self.assertEqual(
            (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8"),
            v1_text,
        )
        self.assertIn("B 결정", (session.session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8"))
        index = json.loads((session.session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["current_version"], 2)
        self.assertEqual(len(index["versions"]), 2)
        for v in index["versions"]:
            self.assertTrue(v["sha256"])
            self.assertEqual(v["stage"], "review_pending")

    def test_author_failure_preserved_with_evidence(self):
        """작성기 실패 시 판본을 만들지 않고 실패 근거를 보관한다."""
        session = self._ready_session()
        with MockTranscription():
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(succeed=False),
            )
        self.assertEqual(res["review_stage"], "failed")
        self.assertIn("fake authoring failure", res["author_error"])
        self.assertIsNone(res["minutes_version"])

    def test_validation_failure_preserved_with_evidence(self):
        """구조 검증 실패 시 판본은 보존하되 검토 대기로 넘기지 않는다."""
        session = self._ready_session()
        with MockTranscription():
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(minutes_text=INVALID_MINUTES),
            )
        self.assertEqual(res["review_stage"], "validation_failed")
        self.assertTrue(res["validation_errors"])
        self.assertEqual(res["minutes_version"], 1)
        meta = json.loads((session.session_dir / "minutes" / "v1" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["stage"], "validation_failed")
        self.assertTrue(meta["validation_errors"])

    def test_meeting_date_separated_and_profile_defaults(self):
        """생성일과 회의일 분리, 프로필 기본값/미확인 표기."""
        session = self.mgr.create_session(title="날짜회의", meeting_date="2026-09-12")
        meta = json.loads(session.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["meeting_date"], "2026-09-12")
        self.assertNotEqual(meta["created_at"][:10], "2026-09-12")
        profile, needs = normalize_doc_profile(None)
        self.assertEqual(profile["usage"], "기록형")
        self.assertEqual(profile["style"], "미확인")
        self.assertTrue(any("style 미확인" in n for n in needs))

    def test_minutes_validation_rules(self):
        ok, errors = validate_minutes_text(VALID_MINUTES_A)
        self.assertTrue(ok)
        self.assertEqual(errors, [])
        ok2, errors2 = validate_minutes_text(INVALID_MINUTES)
        self.assertFalse(ok2)
        self.assertTrue(errors2)
        bad = VALID_MINUTES_A + "\n## 작업 메모\n- 내부 메모\n"
        ok3, errors3 = validate_minutes_text(bad)
        self.assertFalse(ok3)
        self.assertTrue(any("작업 메모" in e for e in errors3))


class TestReviewPassIntegration(unittest.TestCase):
    """검토·재작성 패스 (SKILL.md 2c): 작성본 보존 + 검토본 새 판본 + 실패 시 작성본 유지."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _ready_session(self, title="검토회의"):
        session = self.mgr.create_session(
            title=title, project="IKCA", meeting_date="2026-09-12",
            profile={"usage": "기록형", "style": "민간", "output": "미확인"},
        )
        session.add_note(seconds=10.0, text="예산 협의")
        session.save_memo_raw("자유 메모 원문")
        session.stop(duration_seconds=60.0)
        trigger_meeting_pipeline_integration(session=session, dry_run=True)
        return session

    def _index(self, session):
        return json.loads((session.session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))

    def test_review_creates_new_version_and_keeps_author_version(self):
        session = self._ready_session()
        fake = FakeReviewRunner(minutes_text=VALID_MINUTES_A)
        with MockTranscription():
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False, authoring_runner=fake,
            )
        self.assertEqual(res["review_stage"], "review_pending")
        self.assertEqual(res["minutes_version"], 2)
        self.assertEqual(res["minutes_versions"], [1, 2])
        review = res["review"]
        self.assertTrue(review["ran"])
        self.assertEqual(review["of_version"], 1)
        self.assertEqual(review["version"], 2)
        self.assertEqual(review["current_version"], 2)
        self.assertTrue(review["changed"])
        self.assertIsNone(review["error"])
        self.assertEqual(review["model"], "fake/review")
        self.assertIn("D4", review["report_text"])
        self.assertIn("minutes-review", review["argv_display"])
        # 검토 호출에는 작성본 기록과 선택 자료가 전달된다
        self.assertEqual(fake.review_calls[0]["source"]["version"], 1)
        self.assertTrue(any(str(p).endswith("memo_raw.txt") for p in fake.review_calls[0]["extra_inputs"]))
        # 작성본 보존, 검토본 별도, index 현재 판본은 검토본
        self.assertEqual(
            (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8"),
            VALID_MINUTES_A.replace("테스트 회의 A", "검토회의"),  # H1은 세션 제목을 따른다
        )
        self.assertIn("(검토) D4", (session.session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8"))
        self.assertEqual(self._index(session)["current_version"], 2)
        meta2 = json.loads((session.session_dir / "minutes" / "v2" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta2["stage"], "review_pending")
        self.assertEqual(meta2["trace"]["review"]["of_version"], 1)
        self.assertEqual(meta2["trace"]["review"]["model"], "fake/review")
        self.assertEqual(meta2["trace"]["review"]["review_skill_files"][-1], "review-checklist.md")
        self.assertIn("D4", meta2["trace"]["review"]["report_text"])
        meta1 = json.loads((session.session_dir / "minutes" / "v1" / "meta.json").read_text(encoding="utf-8"))
        self.assertNotIn("review", meta1["trace"])
        self.assertEqual(session.minutes_current_version, 2)

    def test_review_failure_keeps_author_version_and_is_not_job_failure(self):
        session = self._ready_session()
        with MockTranscription():
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeReviewRunner(minutes_text=VALID_MINUTES_A, review_fail=True),
            )
        self.assertEqual(res["review_stage"], "review_pending")
        self.assertEqual(res["minutes_version"], 1)
        self.assertTrue(res["review"]["ran"])
        self.assertIn("fake review failure", res["review"]["error"])
        self.assertIsNone(res["review"]["version"])
        self.assertFalse((session.session_dir / "minutes" / "v2").exists())
        self.assertEqual(self._index(session)["current_version"], 1)

    def _codex_stub(self, error):
        class _CodexStub:
            calls = 0

            def review(self, *args, **kwargs):
                _CodexStub.calls += 1
                return {"ok": False, "error": error, "review_model": "gpt-5.6-sol"}
        return _CodexStub()

    def test_codex_quota_falls_back_to_author_runner_review(self):
        """codex 사용 한도면 같은 검토를 작성 실행기로 돌린다."""
        from unittest import mock
        session = self._ready_session()
        fake = FakeReviewRunner(minutes_text=VALID_MINUTES_A)
        stub = self._codex_stub("codex exec 종료코드 1: ERROR: You've hit your usage limit. "
                                "Visit https://chatgpt.com/codex/settings/usage … try again at Oct 4th")
        with MockTranscription(), mock.patch("realminute.recording.build_review_runner", return_value=stub):
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False, authoring_runner=fake,
            )
        review = res["review"]
        self.assertEqual(stub.calls, 1)
        self.assertEqual(len(fake.review_calls), 1)
        self.assertEqual(review["version"], 2)
        self.assertEqual(review["model"], "fake/review")
        self.assertIsNone(review["error"])
        self.assertIn("usage limit", review["fallback_from"]["error"])
        self.assertEqual(self._index(session)["current_version"], 2)

    def test_codex_other_failure_does_not_fall_back(self):
        from unittest import mock
        session = self._ready_session()
        fake = FakeReviewRunner(minutes_text=VALID_MINUTES_A)
        stub = self._codex_stub("codex exec 종료코드 2: sandbox error")
        with MockTranscription(), mock.patch("realminute.recording.build_review_runner", return_value=stub):
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False, authoring_runner=fake,
            )
        self.assertEqual(fake.review_calls, [])
        self.assertIn("sandbox error", res["review"]["error"])
        self.assertNotIn("fallback_from", res["review"])
        self.assertEqual(self._index(session)["current_version"], 1)

    def test_invalid_review_output_rolls_current_back_to_author_version(self):
        session = self._ready_session()
        with MockTranscription():
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeReviewRunner(minutes_text=VALID_MINUTES_A, review_invalid=True),
            )
        self.assertEqual(res["review_stage"], "review_pending")
        self.assertEqual(res["minutes_version"], 1)
        self.assertEqual(res["review"]["version"], 2)
        self.assertEqual(res["review"]["current_version"], 1)
        self.assertIn("구조 검증 실패", res["review"]["error"])
        # 검토본은 근거로 남되 현재 판본은 작성본
        self.assertEqual(self._index(session)["current_version"], 1)
        meta2 = json.loads((session.session_dir / "minutes" / "v2" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta2["stage"], "validation_failed")
        self.assertEqual(res["validation_errors"], [])

    def test_transcribe_failure_keeps_full_log_and_kind(self):
        # 작업 기록은 출력 끝 2,000자만 남겨 앞쪽 원인이 잘린다. 전체 출력은 회의 폴더 logs/에 남긴다.
        session = self._ready_session("전사실패")
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=FakeReviewRunner(minutes_text=VALID_MINUTES_A), bind=False)
        head = "[청크 0] 업로드 https://example.invalid/upload?key=SECRET-should-hide 시작\n"
        tail = ('RuntimeError: API 호출 실패 (400, gemini-3.5-transcribe): { "error": { "code": 400, '
                '"message": "Thinking is not enabled for this model", "status": "INVALID_ARGUMENT" } }\n')
        stderr = head + ("x" * 3000) + "\n" + tail

        def failing_run(argv, **kwargs):
            if list(argv[1:4]) != ["-m", "realminute.transcribe", "transcribe"]:
                raise AssertionError("테스트에서 예상하지 않은 subprocess 실행")
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr=stderr)

        try:
            server.job_store.create("tf_job", session.session_id, "minutes", {})
            with unittest.mock.patch("realminute.recording.subprocess",
                                     fake_subprocess(failing_run)):
                server.run_minutes_job(
                    job_id="tf_job", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            rec = server.job_store.load("tf_job")
            self.assertEqual(rec["stage"], "failed")
            self.assertIn("HTTP 400", rec["error"])
            self.assertNotIn("Thinking is not enabled", rec["error"])
            self.assertEqual(rec["result"]["failure_kind"], "rejected")
            self.assertNotIn("[청크 0]", rec["result"]["output_tail"])
            text = Path(rec["result"]["log_path"]).read_text(encoding="utf-8")
            self.assertIn("[청크 0] 업로드", text)
            self.assertIn("Thinking is not enabled", text)
            self.assertNotIn("SECRET-should-hide", text)
            chat = (session.session_dir / "chat" / "messages.jsonl").read_text(encoding="utf-8")
            self.assertIn("운영자 확인이 필요합니다", chat)
        finally:
            server.shutdown()

    def test_review_runs_after_answer_resume(self):
        session = self._ready_session("재개검토")
        fake = FakeReviewRunner(minutes_text=VALID_MINUTES_A, ask_first=True)
        server = RecordingServer("127.0.0.1", 0, self.base_dir, authoring_runner=fake, bind=False)
        try:
            server.job_store.create("rq_job", session.session_id, "minutes", {})
            # 전사는 모의로 대체한다 — 실제 유료 API를 부르지 않는다 (2026-09-16: 429로 실패 발견).
            with MockTranscription():
                server.run_minutes_job(
                    job_id="rq_job", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            waiting = server.job_store.load("rq_job")
            self.assertEqual(waiting["stage"], "awaiting_answer")
            self.assertFalse(fake.review_calls, "질문 대기 중에는 검토를 돌리지 않는다")
            resumed = server.resume_minutes_job("rq_job", [{"id": "q1", "answer": "2026-09-14"}])
            self.assertTrue(resumed["ok"])
            done = server.job_store.load("rq_job")
            self.assertEqual(done["stage"], "review_pending")
            self.assertEqual(done["result"]["minutes_version"], 2)
            self.assertEqual(done["result"]["review"]["of_version"], 1)
            self.assertEqual(len(fake.review_calls), 1)
        finally:
            server.shutdown()


class TestSkillContract(unittest.TestCase):
    """결함 7 스킬 계약 테스트 (형식 검사가 아닌 실행 계약 검증).

    기존 fixture 테스트(접수·저장·보안 범위)와 분리한다:
    (a) 자료 읽기 흔적, (b) 질문·재개 1회 왕복, (c) 파일 산출 회수.
    """

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _live_session(self, title="계약회의"):
        session = self.mgr.create_session(title=title, project="IKCA")
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)
        return session

    def test_audio_check_records_gap_from_received_audio(self):
        """#554: 공백은 일시정지를 뺀 녹음 시간과 서버가 받은 음성의 차이다. 올린 파일·잘라낸 사본은 견주지 않는다."""
        from unittest.mock import patch
        session = self._live_session("공백판정회의")
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        server = RecordingServer("127.0.0.1", 0, self.base_dir, bind=False)
        measured = {"peak_db": -12.0, "silent": False, "spans": [], "received_sec": 29.4}
        try:
            live = server.session_manager.get_session(session.session_id)
            live.recording_source = "portal_recording"
            with patch("realminute.transcribe.measure_audio_check", return_value=dict(measured)):
                server.check_session_audio(live)
            self.assertEqual(live.audio_check["gap_sec"], 31)
            # 기기가 남긴 벽시계가 있으면 그것을 쓴다(녹음 길이는 끊긴 시간을 이미 뺀 값일 수 있다).
            live.mic_events = [{"sec": 300.0, "kind": "hidden", "gap_sec": 40.0}, {"sec": 75.0, "kind": "end"}]
            live.audio_check = {}
            with patch("realminute.transcribe.measure_audio_check", return_value=dict(measured)):
                server.check_session_audio(live)
            self.assertEqual(live.audio_check["gap_sec"], 46)
            live.recording_source = "upload"
            live.audio_check = {}
            with patch("realminute.transcribe.measure_audio_check", return_value=dict(measured)):
                server.check_session_audio(live)
            self.assertNotIn("gap_sec", live.audio_check)
        finally:
            server.shutdown()

    def test_memo_already_in_bundle_is_not_attached_twice(self):
        from realminute.recording import refresh_session_inputs_bundle, _session_extra_inputs
        session = self._live_session()
        session.bundle_path.write_text("# 전사\n", encoding="utf-8")
        (session.session_dir / "transcription_bundle.json").write_text(
            json.dumps({"segments": [{"text": "Synthetic transcript"}]}), encoding="utf-8")
        session.save_memo_raw("자유 메모 원문")
        session.save_attachment_stream("reference.txt", io.BytesIO(b"reference"))
        self.assertIn(session.memo_raw_path.resolve(), _session_extra_inputs(session))
        self.assertTrue(refresh_session_inputs_bundle(session))
        extras = _session_extra_inputs(session)
        self.assertNotIn(session.memo_raw_path.resolve(), extras)
        self.assertTrue(any(p.name == "reference.txt" for p in extras))
        self.assertIn("자유 메모 원문", session.bundle_path.read_text(encoding="utf-8"))
        session.save_memo_raw("변경한 메모")
        self.assertIn(session.memo_raw_path.resolve(), _session_extra_inputs(session))

    def test_office_attachments_reach_the_model_as_text(self):
        """#220: the model's read tool cannot open .hwpx/.docx, so a text copy goes instead."""
        import zipfile
        from realminute.recording import _session_extra_inputs
        session = self._live_session()
        hp = 'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"'
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("Contents/section1.xml", f'<s {hp}><hp:p><hp:run><hp:t>둘째 구역</hp:t></hp:run></hp:p></s>')
            zf.writestr("Contents/section0.xml",
                        f'<s {hp}><hp:p><hp:run><hp:t>안건 1. 예산</hp:t></hp:run></hp:p>'
                        f'<hp:p><hp:run><hp:t>표 앞</hp:t><hp:tbl><hp:tc><hp:p><hp:run><hp:t>칸 글자</hp:t>'
                        f'</hp:run></hp:p></hp:tc></hp:tbl></hp:run></hp:p></s>')
        session.save_attachment_stream("agenda.hwpx", io.BytesIO(buf.getvalue()))
        w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("word/document.xml",
                        f'<w:document {w}><w:body><w:p><w:r><w:t>참석 </w:t></w:r><w:r><w:t>명단</w:t></w:r></w:p></w:body></w:document>')
        session.save_attachment_stream("notes.docx", io.BytesIO(buf.getvalue()))
        session.save_attachment_stream("broken.hwpx", io.BytesIO(b"not a zip"))
        session.save_attachment_stream("ref.pdf", io.BytesIO(b"%PDF-1.4"))

        extras = {p.name: p for p in _session_extra_inputs(session)}
        self.assertIn("agenda.hwpx.txt", extras)
        self.assertNotIn("agenda.hwpx", extras)
        text = extras["agenda.hwpx.txt"].read_text(encoding="utf-8")
        self.assertLess(text.index("안건 1. 예산"), text.index("둘째 구역"))
        self.assertIn("칸 글자", text)
        self.assertIn("표 앞", text)
        self.assertNotIn("표 앞칸 글자", text)
        self.assertIn("참석 명단", extras["notes.docx.txt"].read_text(encoding="utf-8"))
        # Unreadable or other files go as before.
        self.assertIn("broken.hwpx", extras)
        self.assertIn("ref.pdf", extras)
        self.assertEqual(extras["agenda.hwpx.txt"].parent, (session.inputs_dir / "attachment_text").resolve())

    def test_material_read_trace_and_argv_forwarding(self):
        """(a) 선택 자료가 argv·번들·흔적에 누락 없이 전달된다."""
        session = self._live_session()
        session.save_memo_raw("자유 메모 원문")
        session.save_attachment_stream("ref.txt", io.BytesIO("참고".encode("utf-8")))
        session.save_extra_paths(["\\\\공유\\사전"], "사전 검토용")
        fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
        with MockTranscription():
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=fake,
            )
        self.assertEqual(res["review_stage"], "review_pending")
        argv = fake.calls[0]["argv"]
        attached = [argv[i + 1] for i, a in enumerate(argv) if a == "-f"]
        self.assertTrue(any(a.endswith("memo_raw.txt") for a in attached))
        self.assertTrue(any(a.endswith("ref.txt") for a in attached))
        meta = json.loads(
            (session.session_dir / "minutes" / "v1" / "meta.json").read_text(encoding="utf-8"))
        inputs = meta["trace"]["inputs"]
        self.assertTrue(inputs["memo_raw"].endswith("memo_raw.txt"))
        self.assertTrue(any("ref.txt" in a for a in inputs["attachments"]))
        self.assertTrue(inputs["extra_paths"].endswith("extra_paths.json"))
        self.assertIn("skill_version", meta["trace"])
        self.assertIn("skill_files", meta["trace"])

    def test_question_resume_roundtrip(self):
        """(b) 질문 → awaiting_answer → 답변 재개 → 판본 완성."""
        session = self._live_session("재개회의")
        fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A, ask_first=True)
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=fake, bind=False)
        try:
            job = server.job_store.create("q_job", session.session_id, "minutes", {})
            # 전사는 모의로 대체한다 — 실제 유료 API를 부르지 않는다 (2026-09-16: 429로 실패 발견).
            with MockTranscription():
                server.run_minutes_job(
                    job_id="q_job", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            waiting = server.job_store.load("q_job")
            self.assertEqual(waiting["stage"], "awaiting_answer")
            self.assertTrue(waiting["result"]["questions"])
            resumed = server.resume_minutes_job(
                "q_job", [{"id": "q1", "answer": "2026-09-14"}])
            self.assertTrue(resumed["ok"])
            self.assertEqual(resumed["stage"], "review_pending")
            done = server.job_store.load("q_job")
            self.assertTrue(done["result"]["resumed_from_answer"])
            self.assertEqual(done["result"]["resume_count"], 1)
            trace = json.loads(
                (session.session_dir / "minutes" / "v1" / "meta.json")
                .read_text(encoding="utf-8"))["trace"]
            self.assertTrue(trace["questions_asked"])
            self.assertTrue(trace["resumed_from_answer"])
        finally:
            server.shutdown()

    def test_memo_only_change_reuses_transcript(self):
        """S5: 메모·자료만 바뀌면 유료 전사를 다시 호출하지 않는다."""
        session = self._live_session("재사용회의")
        fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=fake, bind=False)
        try:
            with MockTranscription():
                import realminute.recording as recsrv_mod
                transcribe_calls: list = []
                orig_run = recsrv_mod.subprocess.run

                def counting(argv, **kwargs):
                    transcribe_calls.append(list(argv))
                    return orig_run(argv, **kwargs)

                recsrv_mod.subprocess.run = counting
                # 첫 실행으로 전사 영수증 생성
                job1 = server.job_store.create("reuse_j1", session.session_id, "minutes", {})
                server.run_minutes_job(
                    job_id="reuse_j1", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
                first = server.job_store.load("reuse_j1")
                self.assertFalse(first["result"]["transcript_reused"])
                self.assertEqual(len(transcribe_calls), 1)
                # 메모만 보완 → 전사 subprocess 없이 작성 단계부터 재개
                session.add_note(seconds=20.0, text="추가 메모")
                job2 = server.job_store.create("reuse_j2", session.session_id, "minutes", {})
                server.run_minutes_job(
                    job_id="reuse_j2", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=True,
                )
                second = server.job_store.load("reuse_j2")
                self.assertTrue(second["result"]["transcript_reused"])
                self.assertEqual(len(transcribe_calls), 1, "메모 보완에 전사 API를 다시 호출하면 안 됨")
                self.assertEqual(second["result"]["minutes_version"], 2)
        finally:
            server.shutdown()

    def test_silent_audio_memo_only_writes_from_memo(self):
        """소리 없는 녹음은 「메모만으로 작성」으로 전사 없이 쓴다. 지어낸 전사는 지우지 않고 superseded/로 옮긴다."""
        from unittest.mock import patch
        from realminute.recording import MEMO_ONLY_BUNDLE
        session = self._live_session("메모만회의")
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        session.save_memo_blocks([{"id": "b1", "text": "예산 1차 합의", "clock_ts": "", "audio_sec": 10}])
        (session.session_dir / "transcription_bundle.json").write_text(
            json.dumps({"segments": [{"start_sec": 0, "text": "지어낸 대화"}]}, ensure_ascii=False),
            encoding="utf-8")
        session.bundle_path.write_text("# 지어낸 전사\n", encoding="utf-8")
        empty = self.mgr.create_session(title="빈무음회의", project="IKCA")
        empty.stop(duration_seconds=60.0)
        empty.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
        server = RecordingServer("127.0.0.1", 0, self.base_dir, authoring_runner=fake, bind=False)
        silent = {"peak_db": -91.0, "silent": True, "spans": []}
        try:
            with MockTranscription(), \
                    patch("realminute.transcribe.measure_audio_check", return_value=silent):
                import realminute.recording as recsrv_mod
                calls: list = []
                orig_run = recsrv_mod.subprocess.run
                recsrv_mod.subprocess.run = lambda argv, **kw: (calls.append(list(argv)), orig_run(argv, **kw))[1]
                server.job_store.create("memo_j1", session.session_id, "minutes", {})
                server.run_minutes_job(job_id="memo_j1", session_id=session.session_id, dry_run=False,
                                       profile=None, meeting_date=None, reuse_transcript=True, memo_only=True)
                done = server.job_store.load("memo_j1")
                self.assertNotEqual(done["stage"], "failed", done)
                self.assertEqual(calls, [], "메모만으로 쓸 때 전사를 부르면 안 됨")
                live = server.session_manager.get_session(session.session_id)
                self.assertEqual(live.minutes_current_version, 1)
                self.assertEqual(live.last_transcript_receipt.get("mode"), "memo_only")
                bundle = live.bundle_path.read_text(encoding="utf-8")
                self.assertTrue(bundle.startswith(MEMO_ONLY_BUNDLE.split("\n")[0]))
                self.assertIn("예산 1차 합의", bundle)
                self.assertNotIn("지어낸", bundle)
                kept = list((live.session_dir / "superseded").glob("*/transcription_bundle.json"))
                self.assertEqual(len(kept), 1)
                self.assertIn("지어낸 대화", kept[0].read_text(encoding="utf-8"))
                # 메모 없이는 메모만으로도 쓸 것이 없다.
                server.job_store.create("memo_j2", empty.session_id, "minutes", {})
                server.run_minutes_job(job_id="memo_j2", session_id=empty.session_id, dry_run=False,
                                       profile=None, meeting_date=None, reuse_transcript=True, memo_only=True)
                second = server.job_store.load("memo_j2")
                self.assertEqual(second["stage"], "failed")
                self.assertIn("메모만으로도 쓸 내용이 없습니다", second["error"])
                from realminute.job import _prompt_input_lines
                self.assertTrue(any("녹음 없음 — 메모 기반 작성" in line
                                    for line in _prompt_input_lines(live.session_dir, live.bundle_path)))
        finally:
            server.shutdown()

    def test_memo_only_same_second_prepares_preserve_each_bundle(self):
        """Consecutive real jobs archive distinct bytes and retain replacement provenance."""
        from unittest.mock import patch
        from realminute import recording as rec

        class FrozenDatetime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 10, 16, 12, tzinfo=tz)

        session = self._live_session("Synthetic memo archive")
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        transcript = session.session_dir / "transcription_bundle.json"
        transcript.write_bytes(b'{"segments":[{"text":"Synthetic original transcript"}]}')
        session.bundle_path.write_bytes(b"# Synthetic original input\n")
        originals = {p.name: p.read_bytes() for p in (transcript, session.bundle_path)}
        preserved = {p: p.read_bytes() for p in (session.audio_path, session.notes_path)}
        fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
        server = RecordingServer("127.0.0.1", 0, self.base_dir, authoring_runner=fake, bind=False)
        try:
            with MockTranscription(), patch.object(rec.datetime, "datetime", FrozenDatetime), \
                    patch("realminute.transcribe.measure_audio_check", return_value={"silent": True}), \
                    patch.object(rec.subprocess, "Popen", side_effect=AssertionError("No transcription")), \
                    patch("realminute.transcribe.run_transcription_pipeline",
                          side_effect=AssertionError("Use the prepared memo bundle")):
                previous_archives = set()
                for version in (1, 2):
                    live = server.session_manager.get_session(session.session_id)
                    memo = f"Synthetic memo revision {version}"
                    live.save_memo_blocks([{"id": "b1", "text": memo, "audio_sec": 10}])
                    expected = {p.name: p.read_bytes() for p in (transcript, live.bundle_path)}
                    job_id = f"memo_archive_{version}"
                    server.job_store.create(job_id, session.session_id, "minutes", {})
                    server.run_minutes_job(
                        job_id, session.session_id, False, None, None, memo_only=True)
                    done = server.job_store.load(job_id)
                    self.assertEqual(done["stage"], "review_pending", done)
                    result = done["result"]
                    self.assertIs(result["memo_only_used"], True)
                    self.assertIs(result["transcript_reused"], True)
                    self.assertEqual(result["authoring_base_version"], version - 1)
                    self.assertEqual(result["minutes_versions"], [version])
                    self.assertEqual(result["minutes_version"], version)
                    self.assertEqual(result["bundle_sha256"], rec.sha256_text(
                        live.bundle_path.read_text(encoding="utf-8")))
                    archives = set((session.session_dir / "superseded").iterdir())
                    self.assertEqual(len(archives), version)
                    new_archive, = archives - previous_archives
                    self.assertTrue(new_archive.name.startswith("20261016_120000"))
                    self.assertEqual({p.name: p.read_bytes() for p in new_archive.iterdir()}, expected)
                    if version == 1:
                        original_archive = new_archive
                        replacement = {p.name: p.read_bytes() for p in (transcript, live.bundle_path)}
                        for name in originals:
                            self.assertNotEqual(replacement[name], originals[name])
                        version_dir = session.session_dir / "minutes" / "v1"
                        preserved.update({p: p.read_bytes() for p in version_dir.iterdir() if p.is_file()})
                    else:
                        self.assertEqual(expected, replacement)
                        self.assertNotEqual(live.bundle_path.read_bytes(), replacement[live.bundle_path.name])
                    previous_archives = archives
                    server.session_manager = SessionManager(base_dir=self.base_dir)
                    recovered = server.session_manager.get_session(session.session_id)
                    self.assertEqual(recovered.minutes_current_version, version)
                    self.assertEqual(recovered.memo_only_rebuilt_version, 1)
                    self.assertEqual(recovered.last_transcript_receipt["mode"], "memo_only")
                    self.assertEqual(rec._completed_memo_only_replacement(recovered, result), version)
                    self.assertIn(memo, recovered.bundle_path.read_text(encoding="utf-8"))
                    self.assertTrue(rec.transcript_bundle_is_memo_only(recovered))
                    self.assertIsNone(rec.silent_legacy_bundle_error(recovered, version))
                    self.assertEqual({p.name: p.read_bytes() for p in original_archive.iterdir()}, originals)
                    for path, content in preserved.items():
                        self.assertEqual(path.read_bytes(), content)
                self.assertEqual(len(fake.calls), 2)
        finally:
            server.shutdown()

    def test_memo_only_partial_move_retry_preserves_all_evidence_after_restart(self):
        """A real second-file move failure cannot overwrite an earlier archive on retry."""
        from unittest.mock import patch
        from realminute import recording as rec

        class FrozenDatetime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 10, 16, 12, tzinfo=tz)

        session = self._live_session("Synthetic archive retry")
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        session.save_memo_blocks([{"id": "b1", "text": "Synthetic retry memo", "audio_sec": 10}])
        transcript = session.session_dir / "transcription_bundle.json"
        transcript.write_bytes(b'{"segments":[{"text":"Synthetic retained transcript"}]}')
        session.bundle_path.write_bytes(b"# Synthetic retained input\n")
        originals = {p.name: p.read_bytes() for p in (transcript, session.bundle_path)}
        preserved = {p: p.read_bytes() for p in
                     (session.audio_path, session.notes_path, session.memo_blocks_path)}
        fake = FakeAuthoringRunner(succeed=False, minutes_text=VALID_MINUTES_A)
        server = RecordingServer("127.0.0.1", 0, self.base_dir, authoring_runner=fake, bind=False)
        try:
            with MockTranscription(), patch.object(rec.datetime, "datetime", FrozenDatetime), \
                    patch("realminute.transcribe.measure_audio_check", return_value={"silent": True}), \
                    patch.object(rec.subprocess, "Popen", side_effect=AssertionError("No transcription")), \
                    patch("realminute.transcribe.run_transcription_pipeline",
                          side_effect=AssertionError("Use the prepared memo bundle")):
                server.job_store.create("memo_before_failure", session.session_id, "minutes", {})
                server.run_minutes_job(
                    "memo_before_failure", session.session_id, False, None, None, memo_only=True)
                self.assertEqual(server.job_store.load("memo_before_failure")["stage"], "failed")
                live = server.session_manager.get_session(session.session_id)
                self.assertIsNone(live.memo_only_rebuilt_version)
                self.assertIsNone(live.minutes_current_version)
                archive_root = session.session_dir / "superseded"
                original_archive, = archive_root.iterdir()
                self.assertEqual({p.name: p.read_bytes() for p in original_archive.iterdir()}, originals)
                replacement = {p.name: p.read_bytes() for p in (transcript, live.bundle_path)}
                for name in originals:
                    self.assertNotEqual(replacement[name], originals[name])
                moved = []
                replace = Path.replace

                def fail_second_move(src, target):
                    if src == live.bundle_path:
                        raise OSError("Synthetic second archive move failure")
                    result = replace(src, target)
                    if src == transcript:
                        moved.append(Path(target))
                    return result

                with patch.object(Path, "replace", fail_second_move):
                    record, is_new = server.job_runner.submit(
                        session.session_id, "minutes", {"memo_only": True},
                        lambda job_id: lambda: server.run_minutes_job(
                            job_id, session.session_id, False, None, None, memo_only=True))
                    self.assertTrue(is_new)
                    server.job_runner.close(timeout=5)
                failed_id = record["job_id"]
                failed = server.job_store.load(failed_id)
                self.assertEqual(failed["stage"], "failed", failed)
                self.assertIn("서버 내부 오류", failed["error"])
                self.assertEqual(len(moved), 1)
                partial_archive = moved[0].parent
                self.assertNotEqual(partial_archive, original_archive)
                self.assertEqual({p.name: p.read_bytes() for p in partial_archive.iterdir()},
                                 {transcript.name: replacement[transcript.name]})
                self.assertFalse(transcript.exists())
                self.assertEqual(live.bundle_path.read_bytes(), replacement[live.bundle_path.name])
                self.assertEqual(len(fake.calls), 1, "A failed preparation must not reach authoring")
                server.shutdown()
                server = RecordingServer(
                    "127.0.0.1", 0, self.base_dir, authoring_runner=fake, bind=False)
                recovered = server.session_manager.get_session(session.session_id)
                self.assertEqual(server.job_store.load(failed_id)["stage"], "failed")
                self.assertIsNone(recovered.memo_only_rebuilt_version)
                self.assertIsNone(recovered.minutes_current_version)
                self.assertFalse(rec.transcript_bundle_is_memo_only(recovered))
                self.assertIsNotNone(rec.silent_legacy_bundle_error(recovered))
                fake.succeed = True
                server.job_store.create("memo_after_failure", session.session_id, "minutes", {})
                server.run_minutes_job(
                    "memo_after_failure", session.session_id, False, None, None, memo_only=True)
                done = server.job_store.load("memo_after_failure")
                self.assertEqual(done["stage"], "review_pending", done)
                self.assertIs(done["result"]["memo_only_used"], True)
                self.assertEqual(done["result"]["authoring_base_version"], 0)
                self.assertEqual(done["result"]["minutes_versions"], [1])
                retry_archive, = set(archive_root.iterdir()) - {original_archive, partial_archive}
                self.assertEqual({p.name: p.read_bytes() for p in retry_archive.iterdir()},
                                 {session.bundle_path.name: replacement[session.bundle_path.name]})
                self.assertEqual({p.name: p.read_bytes() for p in original_archive.iterdir()}, originals)
                self.assertEqual(moved[0].read_bytes(), replacement[transcript.name])
                server.session_manager = SessionManager(base_dir=self.base_dir)
                recovered = server.session_manager.get_session(session.session_id)
                self.assertEqual(recovered.minutes_current_version, 1)
                self.assertEqual(recovered.memo_only_rebuilt_version, 1)
                self.assertEqual(rec._completed_memo_only_replacement(recovered, done["result"]), 1)
                self.assertTrue(rec.transcript_bundle_is_memo_only(recovered))
                self.assertIsNone(rec.silent_legacy_bundle_error(recovered))
                self.assertEqual(len(fake.calls), 2)
                for path, content in preserved.items():
                    self.assertEqual(path.read_bytes(), content)
        finally:
            server.shutdown()

    def test_silent_audio_blocks_reused_transcript(self):
        """무음 녹음은 남은 전사를 다시 써서 작성하지도 않는다. 대화창 경고는 한 번만."""
        from unittest.mock import patch
        from realminute.recording import SILENT_AUDIO_CHAT
        session = self._live_session("무음회의")
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=fake, bind=False)
        try:
            with MockTranscription():
                import realminute.recording as recsrv_mod
                transcribe_calls: list = []
                orig_run = recsrv_mod.subprocess.run

                def counting(argv, **kwargs):
                    transcribe_calls.append(list(argv))
                    return orig_run(argv, **kwargs)

                recsrv_mod.subprocess.run = counting
                server.job_store.create("silent_j1", session.session_id, "minutes", {})
                server.run_minutes_job(
                    job_id="silent_j1", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
                self.assertEqual(len(transcribe_calls), 1)
                silent = {"peak_db": -91.0, "silent": True, "spans": []}
                with patch("realminute.transcribe.measure_audio_check", return_value=silent):
                    session.audio_check = {}
                    server.job_store.create("silent_j2", session.session_id, "minutes", {})
                    server.run_minutes_job(
                        job_id="silent_j2", session_id=session.session_id, dry_run=False,
                        profile=None, meeting_date=None, reuse_transcript=True,
                    )
                    second = server.job_store.load("silent_j2")
                    self.assertEqual(second["stage"], "failed")
                    self.assertEqual(second["result"]["failure_kind"], "silent")
                    self.assertEqual(len(transcribe_calls), 1, "무음 녹음에 전사를 보내면 안 됨")
                    live = server.session_manager.get_session(session.session_id)
                    self.assertEqual(live.minutes_current_version, 1)
                    self.assertFalse(server.check_session_audio(live))
                chat = (session.session_dir / "chat" / "messages.jsonl").read_text(encoding="utf-8")
                self.assertEqual(chat.count(SILENT_AUDIO_CHAT), 1)
                meta = json.loads(session.meta_path.read_text(encoding="utf-8"))
                self.assertTrue(meta["audio_check"]["silent"])
        finally:
            server.shutdown()

    def test_silent_audio_blocks_revise_until_memo_only_rebuild(self):
        """무음 판정 뒤 낡은 전사로는 수정 판본을 만들지 않고, 메모-only 재작성 뒤에는 수정을 받는다."""
        from unittest.mock import patch
        session = self._live_session("수정무음회의")
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=fake, bind=False)
        silent = {"peak_db": -91.0, "silent": True, "spans": []}
        try:
            with MockTranscription():
                server.job_store.create("rev_silent_m1", session.session_id, "minutes", {})
                server.run_minutes_job(
                    job_id="rev_silent_m1", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            v1_file = session.session_dir / "minutes" / "v1" / "minutes.md"
            self.assertTrue(v1_file.is_file())
            v1_text = v1_file.read_text(encoding="utf-8")
            bundle_before = session.bundle_path.read_text(encoding="utf-8")
            with patch("realminute.transcribe.measure_audio_check", return_value=silent):
                live = server.session_manager.get_session(session.session_id)
                live.audio_check = {}
                server.check_session_audio(live)
                self.assertTrue(live.audio_check.get("silent"))
                calls_before = len(fake.calls)
                # 접수 단계에서 메모-only 재작성을 안내하며 거절한다.
                refused = server.submit_revise_job(session.session_id, "오타를 고쳐줘", None)
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["status"], 422)
                self.assertIn("메모만으로 작성", refused["error"])
                # 실행 단계도 작성기를 부르기 전에 멈추고 낡은 산출물을 그대로 둔다.
                server.job_store.create("rev_silent_r1", session.session_id, "minutes", {})
                server.run_revise_job("rev_silent_r1", session.session_id, "오타를 고쳐줘", None)
                done = server.job_store.load("rev_silent_r1")
                self.assertEqual(done["stage"], "failed")
                self.assertEqual(done["result"]["failure_kind"], "silent")
                self.assertIn("메모만으로 작성", done["error"])
                self.assertEqual(len(fake.calls), calls_before, "무음 낡은 전사로 작성기를 부르면 안 됨")
                self.assertEqual(v1_file.read_text(encoding="utf-8"), v1_text)
                self.assertEqual(session.bundle_path.read_text(encoding="utf-8"), bundle_before)
                # 메모-only로 다시 쓰면(지어낸 전사는 superseded/로 옮김) 수정이 다시 된다.
                live.save_memo_blocks([{"id": "b1", "text": "예산 1차 합의", "clock_ts": "", "audio_sec": 10}])
                server.job_store.create("rev_silent_m2", session.session_id, "minutes", {})
                server.run_minutes_job(
                    job_id="rev_silent_m2", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=True, memo_only=True)
                rebuilt = server.job_store.load("rev_silent_m2")
                self.assertNotEqual(rebuilt["stage"], "failed", rebuilt)
                kept = list((live.session_dir / "superseded").glob("*/transcription_bundle.json"))
                self.assertTrue(kept, "지어낸 전사는 지우지 않고 superseded/에 둔다")
                calls_before_rebuild = len(fake.calls)
                server.job_store.create("rev_silent_r2", session.session_id, "minutes", {})
                server.run_revise_job("rev_silent_r2", session.session_id, "오타를 고쳐줘", None)
                revised = server.job_store.load("rev_silent_r2")
                self.assertNotEqual(revised["stage"], "failed", revised)
                self.assertGreater(len(fake.calls), calls_before_rebuild)
        finally:
            server.shutdown()

    def test_silent_audio_failed_rebuild_keeps_revise_blocked(self):
        """#282 review: 실패·중단된 메모-only 재작성은 번들 표식만 남기고 수정 길을 열지 않는다.

        성공한 재작성 뒤에도 낡은 v1 기준 수정은 막히고, 현재(메모-only 판본) 기준만 된다.
        """
        from unittest.mock import patch
        from realminute.recording import silent_legacy_bundle_error
        session = self._live_session("실패재작성회의")
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=fake, bind=False)
        silent = {"peak_db": -91.0, "silent": True, "spans": []}
        try:
            with MockTranscription():
                server.job_store.create("failrev_m1", session.session_id, "minutes", {})
                server.run_minutes_job(
                    job_id="failrev_m1", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            v1_file = session.session_dir / "minutes" / "v1" / "minutes.md"
            self.assertTrue(v1_file.is_file())
            v1_text = v1_file.read_text(encoding="utf-8")
            with patch("realminute.transcribe.measure_audio_check", return_value=silent):
                live = server.session_manager.get_session(session.session_id)
                live.audio_check = {}
                server.check_session_audio(live)
                self.assertTrue(live.audio_check.get("silent"))
                live.save_memo_blocks([{"id": "b1", "text": "예산 1차 합의",
                                        "clock_ts": "", "audio_sec": 10}])
                calls_before = len(fake.calls)
                # 1) 작성 실패: 번들 표식은 서지만 판본은 없다 → 수정은 막힌다.
                class RaisingRunner(FakeAuthoringRunner):
                    def run(self, argv, bundle_path, profile):
                        raise RuntimeError("가짜 작성 실패")
                server.authoring_runner = RaisingRunner(minutes_text=VALID_MINUTES_A)
                server.job_store.create("failrev_m2", session.session_id, "minutes", {})
                server.run_minutes_job(
                    job_id="failrev_m2", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=True, memo_only=True)
                bad = server.job_store.load("failrev_m2")
                self.assertEqual(bad["stage"], "failed")
                self.assertFalse((live.session_dir / "minutes" / "v2").exists())
                marker = json.loads((live.session_dir / "transcription_bundle.json")
                                    .read_text(encoding="utf-8"))
                self.assertTrue(marker.get("metadata", {}).get("memo_only"))
                server.authoring_runner = fake
                live = server.session_manager.get_session(session.session_id)
                refused = server.submit_revise_job(session.session_id, "오타를 고쳐줘", None)
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["status"], 422)
                server.job_store.create("failrev_r1", session.session_id, "minutes", {})
                server.run_revise_job("failrev_r1", session.session_id, "오타를 고쳐줘", None)
                done = server.job_store.load("failrev_r1")
                self.assertEqual(done["stage"], "failed")
                self.assertEqual(done["result"]["failure_kind"], "silent")
                self.assertEqual(len(fake.calls), calls_before, "실패한 재작성 뒤에 작성기를 부르면 안 됨")
                self.assertEqual(live.minutes_current_version, 1)
                self.assertEqual(v1_file.read_text(encoding="utf-8"), v1_text)
                # 2) 작성 중단: 준비 뒤 취소돼도 판본 없이 표식만 남는다 → 수정은 막힌다.
                server.job_store.create("failrev_m3", session.session_id, "minutes", {})
                server.job_store.update("failrev_m3", stage="cancelled")
                server.run_minutes_job(
                    job_id="failrev_m3", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=True, memo_only=True)
                live = server.session_manager.get_session(session.session_id)
                self.assertFalse((live.session_dir / "minutes" / "v2").exists())
                self.assertEqual(live.minutes_current_version, 1)
                refused = server.submit_revise_job(session.session_id, "오타를 고쳐줘", None)
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["status"], 422)
                server.job_store.create("failrev_r2", session.session_id, "minutes", {})
                server.run_revise_job("failrev_r2", session.session_id, "오타를 고쳐줘", None)
                done = server.job_store.load("failrev_r2")
                self.assertEqual(done["stage"], "failed")
                self.assertEqual(done["result"]["failure_kind"], "silent")
                self.assertEqual(len(fake.calls), calls_before, "중단된 재작성 뒤에 작성기를 부르면 안 됨")
                self.assertEqual(v1_file.read_text(encoding="utf-8"), v1_text)
                # 3) 성공한 재작성 뒤: 현재 기준은 열리고 낡은 v1 기준은 막힌다.
                server.job_store.create("failrev_m4", session.session_id, "minutes", {})
                server.run_minutes_job(
                    job_id="failrev_m4", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=True, memo_only=True)
                rebuilt = server.job_store.load("failrev_m4")
                self.assertNotEqual(rebuilt["stage"], "failed", rebuilt)
                live = server.session_manager.get_session(session.session_id)
                self.assertEqual(live.minutes_current_version, 2)
                self.assertIsNone(silent_legacy_bundle_error(live, None))
                self.assertIsNotNone(silent_legacy_bundle_error(live, 1))
                calls_after_rebuild = len(fake.calls)
                legacy_refused = server.submit_revise_job(session.session_id, "오타를 고쳐줘", 1)
                self.assertFalse(legacy_refused["ok"])
                self.assertEqual(legacy_refused["status"], 422)
                server.job_store.create("failrev_r3", session.session_id, "minutes", {})
                server.run_revise_job("failrev_r3", session.session_id, "오타를 고쳐줘", 1)
                legacy_done = server.job_store.load("failrev_r3")
                self.assertEqual(legacy_done["stage"], "failed")
                self.assertEqual(legacy_done["result"]["failure_kind"], "silent")
                self.assertEqual(len(fake.calls), calls_after_rebuild, "낡은 v1 기준으로 작성기를 부르면 안 됨")
                server.job_store.create("failrev_r4", session.session_id, "minutes", {})
                server.run_revise_job("failrev_r4", session.session_id, "오타를 고쳐줘", None)
                revised = server.job_store.load("failrev_r4")
                self.assertNotEqual(revised["stage"], "failed", revised)
                self.assertGreater(len(fake.calls), calls_after_rebuild)
        finally:
            server.shutdown()

    def test_silent_audio_memo_only_question_resume_allows_revise(self):
        """A memo-only rebuild paused before writing completes after an answer."""
        from unittest.mock import patch
        from realminute.recording import silent_legacy_bundle_error
        session = self._live_session("Memo resume meeting")
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        server = RecordingServer(
            "127.0.0.1", 0, self.base_dir,
            authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A), bind=False)
        silent = {"peak_db": -91.0, "silent": True, "spans": []}
        try:
            with MockTranscription():
                server.job_store.create("memo_resume_v1", session.session_id, "minutes", {})
                server.run_minutes_job(
                    "memo_resume_v1", session.session_id, False, None, None,
                    reuse_transcript=False)
            v1_dir = session.session_dir / "minutes" / "v1"
            preserved = {p: p.read_bytes() for p in
                         (v1_dir / "minutes.md", v1_dir / "meta.json")}
            legacy_bundle = session.bundle_path.read_bytes()
            legacy_json = (session.session_dir / "transcription_bundle.json").read_bytes()
            fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A, ask_first=True)
            server.authoring_runner = fake
            with patch("realminute.transcribe.measure_audio_check", return_value=silent):
                live = server.session_manager.get_session(session.session_id)
                live.audio_check = {}
                server.check_session_audio(live)
                live.save_memo_blocks([
                    {"id": "b1", "text": "Budget agreed", "clock_ts": "", "audio_sec": 10}])
                server.job_store.create("memo_resume_v2", session.session_id, "minutes", {})
                server.run_minutes_job(
                    "memo_resume_v2", session.session_id, False, None, None,
                    reuse_transcript=True, memo_only=True)
                waiting = server.job_store.load("memo_resume_v2")
                self.assertEqual(waiting["stage"], "awaiting_answer")
                self.assertIsNone(waiting["result"]["minutes_version"])
                self.assertIs(waiting["result"]["memo_only_used"], True)
                self.assertIsNone(live.memo_only_rebuilt_version)
                self.assertIsNotNone(silent_legacy_bundle_error(live, 1))
                self.assertFalse((session.session_dir / "minutes" / "v2").exists())
                memo_bundle = live.bundle_path.read_text(encoding="utf-8")
                self.assertIn("Budget agreed", memo_bundle)
                self.assertNotIn("테스트 전사 입력", memo_bundle)
                transcript = json.loads((live.session_dir / "transcription_bundle.json")
                                        .read_text(encoding="utf-8"))
                self.assertEqual(transcript["segments"], [])

                # Reload the persisted pause, then drive the HTTP background callback
                # explicitly so duplicate-answer and completion ordering is deterministic.
                server.session_manager = SessionManager(base_dir=self.base_dir)
                live = server.session_manager.get_session(session.session_id)
                self.assertIsNone(live.memo_only_rebuilt_version)
                answers = [{"id": "q1", "answer": "2026-09-14"}]
                with patch("realminute.recording.threading.Thread") as thread:
                    accepted = server.resume_minutes_job(
                        "memo_resume_v2", answers, background=True)
                    self.assertTrue(accepted["ok"])
                    self.assertTrue(accepted["accepted"])
                    finish = thread.call_args.kwargs["target"]
                    thread.return_value.start.assert_called_once_with()
                    duplicate = server.resume_minutes_job(
                        "memo_resume_v2", answers, background=True)
                    self.assertTrue(duplicate["already"])
                    other_answer = server.resume_minutes_job(
                        "memo_resume_v2", [{"id": "q1", "answer": "A different synthetic date"}], background=True)
                    self.assertFalse(other_answer["ok"])
                    self.assertEqual(other_answer["status"], 409)
                    self.assertEqual(other_answer["block"], "answer-already-submitted")
                    thread.assert_called_once()
                self.assertEqual(len(fake.calls), 1)
                self.assertIsNone(live.memo_only_rebuilt_version)
                resumed = finish()
                self.assertTrue(resumed["ok"])
                self.assertEqual(resumed["stage"], "review_pending")
                done = server.job_store.load("memo_resume_v2")
                self.assertIs(done["result"]["memo_only_used"], True)
                self.assertEqual(done["result"]["minutes_version"], 2)
                self.assertEqual(live.memo_only_rebuilt_version, 2)
                meta = json.loads(live.meta_path.read_text(encoding="utf-8"))
                self.assertEqual(meta["memo_only_rebuilt_version"], 2)

                server.session_manager = SessionManager(base_dir=self.base_dir)
                live = server.session_manager.get_session(session.session_id)
                self.assertEqual(live.minutes_current_version, 2)
                self.assertEqual(live.memo_only_rebuilt_version, 2)
                self.assertIsNone(silent_legacy_bundle_error(live))
                calls_before = len(fake.calls)
                refused = server.submit_revise_job(session.session_id, "Fix a typo", 1)
                self.assertEqual(refused["status"], 422)
                self.assertIn("메모만으로 작성", refused["error"])
                server.job_store.create("memo_resume_legacy", session.session_id, "minutes", {})
                server.run_revise_job("memo_resume_legacy", session.session_id, "Fix a typo", 1)
                blocked = server.job_store.load("memo_resume_legacy")
                self.assertEqual(blocked["stage"], "failed")
                self.assertEqual(blocked["result"]["failure_kind"], "silent")
                self.assertEqual(len(fake.calls), calls_before)

                # Exercise submission and its real execution callback without a worker race.
                with patch.object(server.job_runner, "submit", return_value=(
                        {"job_id": "memo_resume_revise", "stage": "queued"}, True)) as submit:
                    accepted = server.submit_revise_job(session.session_id, "Fix a typo")
                    self.assertEqual(accepted["status"], 202)
                    factory = submit.call_args.args[3]
                server.job_store.create("memo_resume_revise", session.session_id, "minutes", {})
                factory("memo_resume_revise")()
                revised = server.job_store.load("memo_resume_revise")
                self.assertEqual(revised["stage"], "review_pending")
                self.assertEqual(revised["result"]["minutes_version"], 3)
                self.assertEqual(len(fake.calls), calls_before + 1)
                self.assertEqual(live.memo_only_rebuilt_version, 2)
                for path, original in preserved.items():
                    self.assertEqual(path.read_bytes(), original)
                kept = list((session.session_dir / "superseded")
                            .glob("*/transcription_bundle.json"))
                self.assertEqual(len(kept), 1)
                self.assertEqual(kept[0].read_bytes(), legacy_json)
                self.assertEqual((kept[0].parent / session.bundle_path.name).read_bytes(),
                                 legacy_bundle)
        finally:
            server.shutdown()

    def test_silent_audio_answer_resume_requires_completed_memo_only_job(self):
        """Failure, cancellation and a preparation marker cannot grant revision access."""
        from unittest.mock import patch
        from realminute.recording import silent_legacy_bundle_error
        for case in ("failed", "cancelled", "missing_provenance"):
            with self.subTest(case=case):
                session = self._live_session("Memo resume boundary " + case)
                session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
                server = RecordingServer(
                    "127.0.0.1", 0, self.base_dir,
                    authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A), bind=False)
                try:
                    with MockTranscription():
                        server.job_store.create(case + "_v1", session.session_id, "minutes", {})
                        server.run_minutes_job(
                            case + "_v1", session.session_id, False, None, None,
                            reuse_transcript=False)
                    v1_dir = session.session_dir / "minutes" / "v1"
                    preserved = {p: p.read_bytes() for p in
                                 (v1_dir / "minutes.md", v1_dir / "meta.json")}
                    fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A, ask_first=True)
                    server.authoring_runner = fake
                    silent = {"peak_db": -91.0, "silent": True, "spans": []}
                    with patch("realminute.transcribe.measure_audio_check", return_value=silent):
                        live = server.session_manager.get_session(session.session_id)
                        live.audio_check = {}
                        server.check_session_audio(live)
                        live.save_memo_blocks([
                            {"id": "b1", "text": "Budget agreed", "clock_ts": "", "audio_sec": 10}])
                        job_id = case + "_v2"
                        server.job_store.create(job_id, session.session_id, "minutes", {})
                        server.run_minutes_job(
                            job_id, session.session_id, False, None, None,
                            reuse_transcript=True, memo_only=True)
                        waiting = server.job_store.load(job_id)
                        self.assertEqual(waiting["stage"], "awaiting_answer")
                        if case == "missing_provenance":
                            # Simulate an older job record: the prepared bundle still
                            # has memo_only=True, but the job has no explicit provenance.
                            prior = dict(waiting["result"])
                            prior.pop("memo_only_used", None)
                            server.job_store.update(job_id, result=prior)
                        answers = [{"id": "q1", "answer": "2026-09-14"}]
                        if case == "failed":
                            with patch.object(fake, "resume", return_value={
                                    "ok": False, "error": "Synthetic resume failure"}):
                                resumed = server.resume_minutes_job(job_id, answers)
                            self.assertEqual(resumed["stage"], "failed")
                        elif case == "cancelled":
                            def cancel_on_resume(*args, **kwargs):
                                server.job_store.update(job_id, stage="cancelled")
                                return {"ok": True, "output_files": [],
                                        "opencode_session": "fake-sess-1"}
                            with patch.object(fake, "resume", side_effect=cancel_on_resume):
                                resumed = server.resume_minutes_job(job_id, answers)
                            self.assertFalse(resumed["ok"])
                            self.assertEqual(resumed["stage"], "cancelled")
                        else:
                            resumed = server.resume_minutes_job(job_id, answers)
                            self.assertEqual(resumed["stage"], "review_pending")
                            self.assertEqual(resumed["result"]["minutes_version"], 2)
                        if case != "missing_provenance":
                            self.assertFalse((session.session_dir / "minutes" / "v2").exists())
                        server.session_manager = SessionManager(base_dir=self.base_dir)
                        live = server.session_manager.get_session(session.session_id)
                        self.assertIsNone(live.memo_only_rebuilt_version)
                        self.assertIsNotNone(silent_legacy_bundle_error(live))
                        calls_before = len(fake.calls)
                        refused = server.submit_revise_job(session.session_id, "Fix a typo")
                        self.assertEqual(refused["status"], 422)
                        self.assertIn("메모만으로 작성", refused["error"])
                        revise_id = case + "_revise"
                        server.job_store.create(revise_id, session.session_id, "minutes", {})
                        server.run_revise_job(revise_id, session.session_id, "Fix a typo", None)
                        blocked = server.job_store.load(revise_id)
                        self.assertEqual(blocked["stage"], "failed")
                        self.assertEqual(blocked["result"]["failure_kind"], "silent")
                        self.assertEqual(len(fake.calls), calls_before)
                        for path, original in preserved.items():
                            self.assertEqual(path.read_bytes(), original)
                finally:
                    server.shutdown()

    def test_silent_audio_no_write_rebuild_cannot_certify_legacy_outputs(self):
        """Production adapters return all files even when authoring writes nothing."""
        from unittest.mock import patch
        from realminute.job import collect_minutes_outputs
        from realminute.recording import silent_legacy_bundle_error
        session = self._live_session("Synthetic no-write rebuild")
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
        server = RecordingServer(
            "127.0.0.1", 0, self.base_dir, authoring_runner=fake, bind=False)
        try:
            with MockTranscription():
                server.job_store.create("no_write_v1", session.session_id, "minutes", {})
                server.run_minutes_job(
                    "no_write_v1", session.session_id, False, None, None,
                    reuse_transcript=False)
            v1_dir = session.session_dir / "minutes" / "v1"
            preserved = {p: p.read_bytes() for p in
                         (v1_dir / "minutes.md", v1_dir / "meta.json")}
            legacy_bundle = session.bundle_path.read_bytes()
            legacy_json = (session.session_dir / "transcription_bundle.json").read_bytes()
            silent = {"peak_db": -91.0, "silent": True, "spans": []}
            with patch("realminute.transcribe.measure_audio_check", return_value=silent):
                live = server.session_manager.get_session(session.session_id)
                live.audio_check = {}
                server.check_session_audio(live)
                live.save_memo_blocks([
                    {"id": "b1", "text": "Budget agreed", "clock_ts": "", "audio_sec": 10}])

                def no_write(argv, bundle_path, profile):
                    return {"ok": True, "report_text": "Synthetic no-write result",
                            "output_files": collect_minutes_outputs(Path(bundle_path).parent),
                            "questions": [], "opencode_session": "fake-sess-1"}

                with patch.object(fake, "run", side_effect=no_write) as run:
                    server.job_store.create("no_write_v2", session.session_id, "minutes", {})
                    server.run_minutes_job(
                        "no_write_v2", session.session_id, False, None, None,
                        reuse_transcript=True, memo_only=True)
                    done = server.job_store.load("no_write_v2")
                    self.assertEqual(done["stage"], "failed")
                    self.assertIn("스킬 산출 파일 없음", done["result"]["author_error"])
                    self.assertEqual(done["result"]["authoring_base_version"], 1)
                    self.assertEqual(done["result"]["minutes_versions"], [])
                    self.assertIsNone(done["result"]["minutes_version"])
                    self.assertIs(done["result"]["memo_only_used"], True)
                    run.assert_called_once()
                    server.session_manager = SessionManager(base_dir=self.base_dir)
                    live = server.session_manager.get_session(session.session_id)
                    self.assertIsNone(live.memo_only_rebuilt_version)
                    self.assertIsNone(json.loads(live.meta_path.read_text(encoding="utf-8"))
                                      ["memo_only_rebuilt_version"])
                    for base in (None, 1):
                        self.assertIsNotNone(silent_legacy_bundle_error(live, base))
                        refused = server.submit_revise_job(session.session_id, "Fix a typo", base)
                        self.assertEqual(refused["status"], 422)
                        self.assertIn("메모만으로 작성", refused["error"])
                        revise_id = "no_write_revise_" + str(base)
                        server.job_store.create(revise_id, session.session_id, "minutes", {})
                        server.run_revise_job(revise_id, session.session_id, "Fix a typo", base)
                        blocked = server.job_store.load(revise_id)
                        self.assertEqual(blocked["stage"], "failed")
                        self.assertEqual(blocked["result"]["failure_kind"], "silent")
                    run.assert_called_once()
                self.assertFalse((session.session_dir / "minutes" / "v2").exists())
                for path, original in preserved.items():
                    self.assertEqual(path.read_bytes(), original)
                archived = list((session.session_dir / "superseded")
                                .glob("*/transcription_bundle.json"))
                self.assertEqual(len(archived), 1)
                self.assertEqual(archived[0].read_bytes(), legacy_json)
                self.assertEqual((archived[0].parent / session.bundle_path.name).read_bytes(),
                                 legacy_bundle)
        finally:
            server.shutdown()

    def test_silent_audio_no_write_answer_resume_keeps_persisted_baseline(self):
        """A reloaded question-only rebuild cannot adopt preserved v1 on resume."""
        from unittest.mock import patch
        from realminute.job import collect_minutes_outputs
        from realminute.recording import silent_legacy_bundle_error
        for returned_files in (False, True):
            with self.subTest(returned_files=returned_files):
                session = self._live_session("Synthetic no-write resume")
                session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
                server = RecordingServer(
                    "127.0.0.1", 0, self.base_dir,
                    authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A), bind=False)
                try:
                    seed_id = "no_resume_v1_" + str(returned_files)
                    with MockTranscription():
                        server.job_store.create(seed_id, session.session_id, "minutes", {})
                        server.run_minutes_job(
                            seed_id, session.session_id, False, None, None, reuse_transcript=False)
                    v1_dir = session.session_dir / "minutes" / "v1"
                    preserved = {p: p.read_bytes() for p in
                                 (v1_dir / "minutes.md", v1_dir / "meta.json")}
                    fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A, ask_first=True)
                    server.authoring_runner = fake
                    silent = {"peak_db": -91.0, "silent": True, "spans": []}
                    with patch("realminute.transcribe.measure_audio_check", return_value=silent):
                        live = server.session_manager.get_session(session.session_id)
                        live.audio_check = {}
                        server.check_session_audio(live)
                        live.save_memo_blocks([
                            {"id": "b1", "text": "Budget agreed", "clock_ts": "", "audio_sec": 10}])
                        original_run = fake.run

                        def ask_with_all_files(argv, bundle_path, profile):
                            result = original_run(argv, bundle_path, profile)
                            # Match the production adapter's all-existing-files result shape.
                            result["output_files"] = collect_minutes_outputs(Path(bundle_path).parent)
                            return result

                        job_id = "no_resume_v2_" + str(returned_files)
                        with patch.object(fake, "run", side_effect=ask_with_all_files):
                            server.job_store.create(job_id, session.session_id, "minutes", {})
                            server.run_minutes_job(
                                job_id, session.session_id, False, None, None,
                                reuse_transcript=True, memo_only=True)
                        waiting = server.job_store.load(job_id)
                        self.assertEqual(waiting["stage"], "awaiting_answer")
                        self.assertEqual(waiting["result"]["authoring_base_version"], 1)
                        self.assertIs(waiting["result"]["memo_only_used"], True)
                        self.assertEqual(waiting["result"]["minutes_versions"], [])
                        self.assertIsNone(waiting["result"]["minutes_version"])
                        server.session_manager = SessionManager(base_dir=self.base_dir)
                        live = server.session_manager.get_session(session.session_id)
                        self.assertEqual(live.minutes_current_version, 1)
                        self.assertIsNone(live.memo_only_rebuilt_version)

                        def resume_no_write(*args, **kwargs):
                            return {"ok": True, "report_text": "Synthetic no-write resume",
                                    "questions": [], "opencode_session": "fake-sess-1",
                                    "output_files": collect_minutes_outputs(live.session_dir)
                                    if returned_files else []}

                        with patch.object(fake, "resume", side_effect=resume_no_write) as resume:
                            resumed = server.resume_minutes_job(
                                job_id, [{"id": "q1", "answer": "2026-09-14"}])
                            self.assertEqual(resumed["stage"], "failed")
                            self.assertIn("스킬 산출 파일 없음", resumed["result"]["author_error"])
                            self.assertEqual(resumed["result"]["authoring_base_version"], 1)
                            self.assertEqual(resumed["result"]["minutes_versions"], [])
                            resume.assert_called_once()
                        server.session_manager = SessionManager(base_dir=self.base_dir)
                        live = server.session_manager.get_session(session.session_id)
                        self.assertIsNone(live.memo_only_rebuilt_version)
                        calls_before = len(fake.calls)
                        for base in (None, 1):
                            self.assertIsNotNone(silent_legacy_bundle_error(live, base))
                            refused = server.submit_revise_job(session.session_id, "Fix a typo", base)
                            self.assertEqual(refused["status"], 422)
                            revise_id = job_id + "_revise_" + str(base)
                            server.job_store.create(revise_id, session.session_id, "minutes", {})
                            server.run_revise_job(revise_id, session.session_id, "Fix a typo", base)
                            blocked = server.job_store.load(revise_id)
                            self.assertEqual(blocked["stage"], "failed")
                            self.assertEqual(blocked["result"]["failure_kind"], "silent")
                        self.assertEqual(len(fake.calls), calls_before)
                        self.assertFalse((session.session_dir / "minutes" / "v2").exists())
                        for path, original in preserved.items():
                            self.assertEqual(path.read_bytes(), original)
                finally:
                    server.shutdown()

    def test_silent_audio_memo_only_question_dismissal_allows_revise(self):
        """Real adapter output and the dismiss handler retain a completed replacement."""
        from unittest.mock import patch
        from realminute import web
        from realminute.recording import silent_legacy_bundle_error
        session = self._live_session("Synthetic question dismissal")
        session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
        fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
        server = RecordingServer(
            "127.0.0.1", 0, self.base_dir, authoring_runner=fake, bind=False)
        try:
            with MockTranscription():
                server.job_store.create("dismiss_legacy", session.session_id, "minutes", {})
                server.run_minutes_job(
                    "dismiss_legacy", session.session_id, False, None, None,
                    reuse_transcript=False)
            v1_dir = session.session_dir / "minutes" / "v1"
            preserved = {p: p.read_bytes() for p in
                         (v1_dir / "minutes.md", v1_dir / "meta.json")}
            legacy_bundle = session.bundle_path.read_bytes()
            legacy_json = (session.session_dir / "transcription_bundle.json").read_bytes()
            fake._ask_with_files = True
            server.authoring_runner = OpencodeAuthoringAdapter(
                opencode_bin="synthetic-opencode", skill_files=(), review_skill_files=())

            def author_process(argv, **kwargs):
                self.assertEqual(argv[0], "synthetic-opencode")
                if argv[argv.index("--agent") + 1] != "minutes-review":
                    # Only the provider process is replaced. The production adapter
                    # reads questions and returns all files, including preserved v1.
                    fake.run(argv, session.bundle_path, {})
                return subprocess.CompletedProcess(
                    argv, 0, stdout=json.dumps({"type": "text", "sessionID": "fake-sess-1",
                                               "part": {"text": "Synthetic authoring report"}}),
                    stderr="")

            silent = {"peak_db": -91.0, "silent": True, "spans": []}
            with patch("realminute.transcribe.measure_audio_check", return_value=silent), \
                    patch("realminute.job._run_cancellable_subprocess", side_effect=author_process) as process:
                live = server.session_manager.get_session(session.session_id)
                live.audio_check = {}
                server.check_session_audio(live)
                live.save_memo_blocks([
                    {"id": "b1", "text": "Budget agreed", "clock_ts": "", "audio_sec": 10}])
                server.job_store.create("dismiss_rebuild", session.session_id, "minutes", {})
                server.run_minutes_job(
                    "dismiss_rebuild", session.session_id, False, None, None,
                    reuse_transcript=True, memo_only=True)
                waiting = server.job_store.load("dismiss_rebuild")
                self.assertEqual(waiting["stage"], "awaiting_answer")
                self.assertEqual(waiting["result"]["minutes_version"], 2)
                self.assertEqual(waiting["result"]["minutes_versions"], [2])
                self.assertEqual(waiting["result"]["authoring_base_version"], 1)
                self.assertIs(waiting["result"]["memo_only_used"], True)
                self.assertEqual(waiting["result"]["validation_errors"], [])
                self.assertTrue(waiting["result"]["questions"])
                self.assertEqual(process.call_count, 2)
                v2_dir = session.session_dir / "minutes" / "v2"
                preserved.update({p: p.read_bytes() for p in
                                  (v2_dir / "minutes.md", v2_dir / "meta.json")})

                server.session_manager = SessionManager(base_dir=self.base_dir)
                live = server.session_manager.get_session(session.session_id)
                self.assertEqual(live.minutes_current_version, 2)
                self.assertIsNone(live.memo_only_rebuilt_version)
                handler = web.MeetingsHandlerMixin()
                handler.command = "POST"
                handler._meet_backend_or_503 = lambda: server
                handler._meet_read_json = lambda: {"session_id": session.session_id}
                responses = []
                handler._write_json = lambda status, body: responses.append((int(status), body))
                handler._handle_meet_questions_dismiss()
                self.assertEqual(responses[-1], (200, {
                    "ok": True, "session_id": session.session_id, "stage": "review_pending"}))
                done = server.job_store.load("dismiss_rebuild")
                self.assertEqual(done["stage"], "review_pending")
                self.assertEqual(done["result"]["questions"], [])
                self.assertNotIn("pending_resume", done["result"])
                self.assertEqual(process.call_count, 2, "Closing questions must not call a model")

                server.session_manager = SessionManager(base_dir=self.base_dir)
                live = server.session_manager.get_session(session.session_id)
                self.assertEqual(live.memo_only_rebuilt_version, 2)
                self.assertEqual(live.minutes_current_version, 2)
                self.assertEqual(live.pending_questions, [])
                self.assertEqual(json.loads(live.meta_path.read_text(encoding="utf-8"))
                                 ["memo_only_rebuilt_version"], 2)
                self.assertIsNone(silent_legacy_bundle_error(live))
                self.assertIsNone(silent_legacy_bundle_error(live, 2))
                handler._meet_read_json = lambda: {
                    "session_id": session.session_id, "request_text": "Fix a typo", "base_version": 1}
                handler._handle_meet_revise()
                self.assertEqual(responses[-1][0], 422)
                self.assertIn("메모만으로 작성", responses[-1][1]["error"])
                server.job_store.create("dismiss_old_base", session.session_id, "minutes", {})
                server.run_revise_job("dismiss_old_base", session.session_id, "Fix a typo", 1)
                blocked = server.job_store.load("dismiss_old_base")
                self.assertEqual(blocked["stage"], "failed")
                self.assertEqual(blocked["result"]["failure_kind"], "silent")
                self.assertEqual(process.call_count, 2)

                fake._ask_with_files = False
                for base, version in ((None, 3), (2, 4)):
                    payload = {"session_id": session.session_id, "request_text": "Fix a typo"}
                    if base is not None:
                        payload["base_version"] = base
                    handler._meet_read_json = lambda: payload
                    job_id = "dismiss_revise_" + str(version)
                    with patch.object(server.job_runner, "submit", return_value=(
                            {"job_id": job_id, "stage": "queued"}, True)) as submit:
                        handler._handle_meet_revise()
                        self.assertEqual(responses[-1][0], 202)
                        factory = submit.call_args.args[3]
                    server.job_store.create(job_id, session.session_id, "minutes", {})
                    factory(job_id)()
                    revised = server.job_store.load(job_id)
                    self.assertEqual(revised["stage"], "review_pending")
                    self.assertEqual(revised["result"]["minutes_version"], version)
                    self.assertEqual(revised["result"]["revise_base_version"], 2)
                self.assertEqual(process.call_count, 6)
                self.assertEqual(live.memo_only_rebuilt_version, 2)
                for path, original in preserved.items():
                    self.assertEqual(path.read_bytes(), original)
                archived = list((session.session_dir / "superseded")
                                .glob("*/transcription_bundle.json"))
                self.assertEqual(len(archived), 1)
                self.assertEqual(archived[0].read_bytes(), legacy_json)
                self.assertEqual((archived[0].parent / session.bundle_path.name).read_bytes(),
                                 legacy_bundle)
        finally:
            server.shutdown()

    def test_silent_audio_edited_memo_only_question_dismissal(self):
        """Edits before dismissal preserve source proof; damaged or unrelated edits do not."""
        from unittest.mock import patch
        from realminute import web
        for case in ("edited", "twice_edited", "changed_source", "missing_source",
                     "changed_edit", "legacy_parent", "changed_parent_hash"):
            with self.subTest(case=case):
                session = self._live_session("Synthetic edited memo dismissal " + case)
                if case == "edited":
                    session.agenda = "Synthetic budget review"
                    session.meeting_purpose = "research"
                    session._save_metadata()
                session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
                fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
                server = RecordingServer(
                    "127.0.0.1", 0, self.base_dir, authoring_runner=fake, bind=False)
                try:
                    seed_id = "edited_seed_" + case
                    with MockTranscription():
                        server.job_store.create(seed_id, session.session_id, "minutes", {})
                        server.run_minutes_job(
                            seed_id, session.session_id, False, None, None, reuse_transcript=False)
                    minutes_dir = session.session_dir / "minutes"
                    preserved = {p: p.read_bytes() for p in
                                 (minutes_dir / "v1" / "minutes.md", minutes_dir / "v1" / "meta.json")}
                    legacy_bundle = session.bundle_path.read_bytes()
                    legacy_json = (session.session_dir / "transcription_bundle.json").read_bytes()
                    silent = {"peak_db": -91.0, "silent": True, "spans": []}
                    with patch("realminute.transcribe.measure_audio_check", return_value=silent):
                        live = server.session_manager.get_session(session.session_id)
                        live.audio_check = {}
                        server.check_session_audio(live)
                        live.save_memo_blocks([
                            {"id": "b1", "text": "Budget agreed", "clock_ts": "", "audio_sec": 10}])
                        fake._ask_with_files = True
                        job_id = "edited_rebuild_" + case
                        server.job_store.create(job_id, session.session_id, "minutes", {})
                        server.run_minutes_job(
                            job_id, session.session_id, False, None, None,
                            reuse_transcript=True, memo_only=True)
                        waiting = server.job_store.load(job_id)
                        self.assertEqual(waiting["stage"], "awaiting_answer")
                        self.assertEqual(waiting["result"]["minutes_version"], 2)
                        self.assertEqual(waiting["result"]["authoring_base_version"], 1)
                        self.assertEqual(waiting["result"]["validation_errors"], [])
                        source = minutes_dir / "v2" / "minutes.md"
                        body = source.read_text(encoding="utf-8")
                        preserved.update({p: p.read_bytes() for p in
                                          (source, source.with_name("meta.json"))})
                        calls_before = len(fake.calls)
                        current = 2
                        for edit_number in range(2 if case == "twice_edited" else 1):
                            before, after = ("A 결정", "B 결정") if edit_number == 0 else ("B 결정", "C 결정")
                            body = body.replace(before, after)
                            edited = server.backfill_user_edit(session.session_id, current, body)
                            self.assertTrue(edited["ok"], edited)
                            self.assertEqual(edited["version"], current + 1)
                            self.assertEqual(edited["record"]["stage"], "user_edited")
                            self.assertEqual(edited["record"]["base_version"], current)
                            current += 1
                            edit_file = minutes_dir / f"v{current}" / "minutes.md"
                            preserved.update({p: p.read_bytes() for p in
                                              (edit_file, edit_file.with_name("meta.json"))})
                        self.assertEqual(server.job_store.load(job_id)["stage"], "awaiting_answer")
                        self.assertIsNone(live.memo_only_rebuilt_version)
                        index_path = minutes_dir / "index.json"
                        if case == "changed_source":
                            source.write_text(body, encoding="utf-8")
                        elif case == "missing_source":
                            source.unlink()
                        elif case == "changed_edit":
                            edit_file.write_text(body.replace("B 결정", "C 결정"), encoding="utf-8")
                        elif case in ("legacy_parent", "changed_parent_hash"):
                            index = json.loads(index_path.read_text(encoding="utf-8"))
                            record = next(r for r in index["versions"] if r["version"] == current)
                            if case == "legacy_parent":
                                legacy = next(r for r in index["versions"] if r["version"] == 1)
                                record["base_version"] = 1
                                record["trace"]["user_edit"] = {
                                    "base_version": 1, "base_sha256": legacy["sha256"]}
                            else:
                                record["trace"]["user_edit"]["base_sha256"] = "0" * 64
                            index_path.write_text(json.dumps(index), encoding="utf-8")

                        # Reopening the meeting must retain the edited current version,
                        # while the job still identifies v2 as its memo-only output.
                        server.session_manager = SessionManager(base_dir=self.base_dir)
                        live = server.session_manager.get_session(session.session_id)
                        self.assertEqual(live.minutes_current_version, current)
                        handler = web.MeetingsHandlerMixin()
                        handler.command = "POST"
                        handler._meet_backend_or_503 = lambda: server
                        handler._meet_read_json = lambda: {"session_id": session.session_id}
                        responses = []
                        handler._write_json = lambda status, payload: responses.append(
                            (int(status), payload))
                        handler._handle_meet_questions_dismiss()
                        self.assertEqual(responses[-1][0], 200)
                        done = server.job_store.load(job_id)
                        self.assertEqual(done["stage"], "review_pending")
                        self.assertEqual(done["result"]["minutes_version"], 2)
                        self.assertEqual(done["result"]["questions"], [])
                        self.assertNotIn("pending_resume", done["result"])
                        self.assertEqual(len(fake.calls), calls_before)
                        server.session_manager = SessionManager(base_dir=self.base_dir)
                        live = server.session_manager.get_session(session.session_id)
                        valid = case in ("edited", "twice_edited")
                        self.assertEqual(live.memo_only_rebuilt_version, 2 if valid else None)
                        self.assertEqual(live.minutes_current_version, current)
                        self.assertEqual(live.pending_questions, [])
                        self.assertEqual(json.loads(live.meta_path.read_text(encoding="utf-8"))
                                         ["memo_only_rebuilt_version"], 2 if valid else None)
                        for base in ((1,) if valid else (None, 1, 2, current)):
                            refused = server.submit_revise_job(session.session_id, "Fix a typo", base)
                            self.assertEqual(refused["status"], 422)
                            blocked_id = job_id + "_blocked_" + str(base)
                            server.job_store.create(blocked_id, session.session_id, "minutes", {})
                            server.run_revise_job(blocked_id, session.session_id, "Fix a typo", base)
                            blocked = server.job_store.load(blocked_id)
                            self.assertEqual(blocked["stage"], "failed")
                            self.assertEqual(blocked["result"]["failure_kind"], "silent")
                        self.assertEqual(len(fake.calls), calls_before)
                        if valid:
                            fake._ask_with_files = False
                            for offset, base in enumerate((None, 2, current), start=1):
                                revise_id = job_id + "_revise_" + str(offset)
                                with patch.object(server.job_runner, "submit", return_value=(
                                        {"job_id": revise_id, "stage": "queued"}, True)) as submit:
                                    accepted = server.submit_revise_job(
                                        session.session_id, "Fix a typo", base)
                                    self.assertEqual(accepted["status"], 202)
                                    factory = submit.call_args.args[3]
                                server.job_store.create(revise_id, session.session_id, "minutes", {})
                                factory(revise_id)()
                                revised = server.job_store.load(revise_id)
                                self.assertEqual(revised["stage"], "review_pending")
                                self.assertEqual(revised["result"]["minutes_version"], current + offset)
                                self.assertEqual(revised["result"]["revise_base_version"],
                                                 current if base is None else base)
                            self.assertEqual(len(fake.calls), calls_before + 3)
                            self.assertEqual(live.memo_only_rebuilt_version, 2)
                        if case == "edited":
                            # Compose purpose revision with the real rebuild/edit/dismiss
                            # flow, retaining the ordinary revision assertions above.
                            base = live.minutes_current_version
                            latest = minutes_dir / f"v{base}" / "minutes.md"
                            preserved.update({p: p.read_bytes() for p in
                                              (latest, latest.with_name("meta.json"))})
                            edited = server.backfill_user_edit(
                                session.session_id, base,
                                latest.read_text(encoding="utf-8").replace("A 결정", "B 결정"))
                            self.assertTrue(edited["ok"], edited)
                            base = edited["version"]
                            corrected = minutes_dir / f"v{base}" / "minutes.md"
                            preserved.update({p: p.read_bytes() for p in
                                              (corrected, corrected.with_name("meta.json"))})
                            server.session_manager = SessionManager(base_dir=self.base_dir)
                            live = server.session_manager.get_session(session.session_id)
                            self.assertEqual(live.agenda, "Synthetic budget review")
                            self.assertEqual(live.meeting_purpose, "research")
                            self.assertEqual(live.memo_only_rebuilt_version, 2)
                            calls_before_purpose = len(fake.calls)
                            # Purpose override cannot bypass either the silent-legacy
                            # guard or main's stale-current-version guard.
                            refused = server.submit_revise_job(
                                session.session_id, "Reorganize", 1, "progress")
                            self.assertEqual(refused["status"], 422)
                            for blocked_base in (1, 2):
                                blocked_id = job_id + "_purpose_blocked_" + str(blocked_base)
                                server.job_store.create(blocked_id, session.session_id, "minutes", {})
                                server.run_revise_job(
                                    blocked_id, session.session_id, "Reorganize", blocked_base, "progress")
                                blocked = server.job_store.load(blocked_id)
                                self.assertEqual(blocked["stage"], "failed")
                                if blocked_base == 1:
                                    self.assertEqual(blocked["result"]["failure_kind"], "silent")
                            self.assertEqual(len(fake.calls), calls_before_purpose)
                            purpose_id = job_id + "_purpose"
                            with patch.object(server.job_runner, "submit", return_value=(
                                    {"job_id": purpose_id, "stage": "queued"}, True)) as submit:
                                accepted = server.submit_revise_job(
                                    session.session_id, "Reorganize", base, "progress")
                                self.assertEqual(accepted["status"], 202)
                                self.assertEqual(submit.call_args.args[2]["meeting_purpose"], "progress")
                                factory = submit.call_args.args[3]
                            server.job_store.create(purpose_id, session.session_id, "minutes", {})
                            with patch("realminute.recording.subprocess.Popen",
                                       side_effect=AssertionError("No transcription during revision")):
                                factory(purpose_id)()
                            revised = server.job_store.load(purpose_id)
                            self.assertEqual(revised["stage"], "review_pending")
                            self.assertEqual(revised["result"]["revise_base_version"], base)
                            self.assertEqual(revised["result"]["minutes_version"], base + 1)
                            self.assertEqual(len(fake.calls), calls_before_purpose + 1)
                            argv = fake.calls[-1]["argv"]
                            self.assertIn("사용자가 선택한 성격은 progress", argv[2])
                            self.assertIn("Synthetic budget review", argv[2])
                            self.assertIn("직접 수정한 사실", argv[2])
                            self.assertIn(str(corrected), argv)
                            self.assertEqual(live.meeting_purpose, "research")
                            self.assertEqual(live.memo_only_rebuilt_version, 2)
                        for path, original in preserved.items():
                            if valid or path.parent.name == "v1":
                                self.assertEqual(path.read_bytes(), original)
                        archived = list((session.session_dir / "superseded")
                                        .glob("*/transcription_bundle.json"))
                        self.assertEqual(len(archived), 1)
                        self.assertEqual(archived[0].read_bytes(), legacy_json)
                        self.assertEqual((archived[0].parent / session.bundle_path.name).read_bytes(),
                                         legacy_bundle)
                finally:
                    server.shutdown()

    def test_silent_audio_question_dismissal_serializes_edit_persistence(self):
        """An admitted edit and dismissal cannot split index/current/proof persistence."""
        from unittest.mock import patch
        from realminute import recording as rec, web
        for boundary in ("edit_index", "proof_index", "proof_save"):
            with self.subTest(boundary=boundary):
                session = self._live_session("Synthetic concurrent dismissal " + boundary)
                session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
                fake = FakeAuthoringRunner(minutes_text=VALID_MINUTES_A)
                server = RecordingServer(
                    "127.0.0.1", 0, self.base_dir, authoring_runner=fake, bind=False)
                try:
                    with MockTranscription():
                        server.job_store.create("concurrent_seed", session.session_id, "minutes", {})
                        server.run_minutes_job(
                            "concurrent_seed", session.session_id, False, None, None,
                            reuse_transcript=False)
                    minutes_dir = session.session_dir / "minutes"
                    legacy_json = (session.session_dir / "transcription_bundle.json").read_bytes()
                    legacy_bundle = session.bundle_path.read_bytes()
                    silent = {"peak_db": -91.0, "silent": True, "spans": []}
                    with patch("realminute.transcribe.measure_audio_check", return_value=silent):
                        live = server.session_manager.get_session(session.session_id)
                        live.audio_check = {}
                        server.check_session_audio(live)
                        live.save_memo_blocks([
                            {"id": "b1", "text": "Budget agreed", "clock_ts": "", "audio_sec": 10}])
                        fake._ask_with_files = True
                        job_id = "concurrent_rebuild"
                        server.job_store.create(job_id, session.session_id, "minutes", {})
                        server.run_minutes_job(
                            job_id, session.session_id, False, None, None,
                            reuse_transcript=True, memo_only=True)
                        waiting = server.job_store.load(job_id)
                        self.assertEqual(waiting["stage"], "awaiting_answer")
                        self.assertEqual(waiting["result"]["minutes_version"], 2)
                        self.assertIsNone(live.memo_only_rebuilt_version)
                        preserved = {p: p.read_bytes() for version in (1, 2)
                                     for p in (minutes_dir / f"v{version}" / "minutes.md",
                                               minutes_dir / f"v{version}" / "meta.json")}
                        body = (minutes_dir / "v2" / "minutes.md").read_text(
                            encoding="utf-8").replace("A 결정", "B 결정")
                        handler = web.MeetingsHandlerMixin()
                        handler.command = "POST"
                        handler._meet_backend_or_503 = lambda: server
                        handler._meet_read_json = lambda: {"session_id": session.session_id}
                        responses, edits, errors = [], [], []
                        handler._write_json = lambda status, payload: responses.append(
                            (int(status), payload))
                        entered, release, proof_active = (
                            threading.Event(), threading.Event(), threading.Event())
                        index_path = minutes_dir / "index.json"
                        original_read = Path.read_text
                        original_edit = rec.save_user_edit_version
                        original_proof = rec._completed_memo_only_replacement
                        original_save = live._save_metadata

                        def pause():
                            entered.set()
                            if not release.wait(timeout=10):
                                raise AssertionError("concurrent dismissal was not released")

                        def paused_edit(*args, **kwargs):
                            record = original_edit(*args, **kwargs)
                            if boundary == "edit_index":
                                # Real index v3 is saved; in-memory/session current is still v2.
                                pause()
                            return record

                        def observed_proof(*args, **kwargs):
                            proof_active.set()
                            try:
                                return original_proof(*args, **kwargs)
                            finally:
                                proof_active.clear()

                        def paused_read(path, *args, **kwargs):
                            text = original_read(path, *args, **kwargs)
                            if (boundary == "proof_index" and proof_active.is_set()
                                    and threading.current_thread() is worker and path == index_path):
                                # Retain the real v1/v2 snapshot before proof reads current.
                                pause()
                            return text

                        def paused_save():
                            if (boundary == "proof_save" and threading.current_thread() is worker
                                    and live.memo_only_rebuilt_version == 2):
                                pause()
                            return original_save()

                        def concurrent_request():
                            try:
                                if boundary == "edit_index":
                                    edits.append(server.backfill_user_edit(session.session_id, 2, body))
                                else:
                                    handler._handle_meet_questions_dismiss()
                            except Exception as exc:
                                errors.append(exc)

                        worker = threading.Thread(target=concurrent_request, daemon=True)
                        calls_before = len(fake.calls)
                        with patch.object(rec, "save_user_edit_version", paused_edit), \
                                patch.object(rec, "_completed_memo_only_replacement", observed_proof), \
                                patch.object(Path, "read_text", paused_read), \
                                patch.object(live, "_save_metadata", paused_save):
                            try:
                                worker.start()
                                self.assertTrue(entered.wait(timeout=10))
                                index = json.loads(index_path.read_text(encoding="utf-8"))
                                if boundary == "edit_index":
                                    self.assertEqual(index["current_version"], 3)
                                    self.assertEqual(live.minutes_current_version, 2)
                                    job_before = server.job_store.load(job_id)
                                    meta_before = live.meta_path.read_bytes()
                                    questions_before = (live.session_dir / "minutes/pending_questions.json").read_bytes()
                                    handler._handle_meet_questions_dismiss()
                                    self.assertEqual(responses[-1][0], 409)
                                    self.assertEqual(server.job_store.load(job_id), job_before)
                                    self.assertEqual(live.meta_path.read_bytes(), meta_before)
                                    self.assertEqual((live.session_dir / "minutes/pending_questions.json").read_bytes(),
                                                     questions_before)
                                else:
                                    self.assertEqual(index["current_version"], 2)
                                    self.assertEqual(live.minutes_current_version, 2)
                                    self.assertEqual([r["version"] for r in index["versions"]], [1, 2])
                                    self.assertIsNone(json.loads(live.meta_path.read_text(encoding="utf-8"))
                                                      ["memo_only_rebuilt_version"])
                                    refused = server.backfill_user_edit(session.session_id, 2, body)
                                    self.assertEqual(refused["status"], 409)
                                    self.assertFalse((minutes_dir / "v3").exists())
                            finally:
                                release.set()
                                worker.join(timeout=10)
                            self.assertFalse(worker.is_alive())
                            self.assertEqual(errors, [])
                        if boundary == "edit_index":
                            self.assertTrue(edits[0]["ok"], edits)
                            handler._handle_meet_questions_dismiss()
                        else:
                            edited = server.backfill_user_edit(session.session_id, 2, body)
                            self.assertTrue(edited["ok"], edited)
                        preserved.update({p: p.read_bytes() for p in
                                          (minutes_dir / "v3" / "minutes.md", minutes_dir / "v3" / "meta.json")})
                        self.assertEqual(responses[-1][0], 200)
                        self.assertEqual(len(fake.calls), calls_before)
                        done = server.job_store.load(job_id)
                        self.assertEqual(done["stage"], "review_pending")
                        self.assertNotIn("pending_resume", done["result"])
                        server.session_manager = SessionManager(base_dir=self.base_dir)
                        live = server.session_manager.get_session(session.session_id)
                        self.assertEqual(live.minutes_current_version, 3)
                        self.assertEqual(live.memo_only_rebuilt_version, 2)
                        self.assertEqual(live.pending_questions, [])
                        self.assertEqual((minutes_dir / "v3" / "minutes.md").read_text(
                            encoding="utf-8"), body.rstrip() + "\n")
                        refused = server.submit_revise_job(session.session_id, "Fix a typo", 1)
                        self.assertEqual(refused["status"], 422)
                        server.job_store.create("concurrent_legacy", session.session_id, "minutes", {})
                        server.run_revise_job("concurrent_legacy", session.session_id, "Fix a typo", 1)
                        self.assertEqual(server.job_store.load("concurrent_legacy")["result"]["failure_kind"],
                                         "silent")
                        self.assertEqual(len(fake.calls), calls_before)
                        fake._ask_with_files = False
                        for version, base in ((4, None), (5, 3)):
                            revise_id = "concurrent_revise_" + str(version)
                            with patch.object(server.job_runner, "submit", return_value=(
                                    {"job_id": revise_id, "stage": "queued"}, True)) as submit:
                                accepted = server.submit_revise_job(session.session_id, "Fix a typo", base)
                                self.assertEqual(accepted["status"], 202)
                                factory = submit.call_args.args[3]
                            server.job_store.create(revise_id, session.session_id, "minutes", {})
                            factory(revise_id)()
                            revised = server.job_store.load(revise_id)
                            self.assertEqual(revised["stage"], "review_pending")
                            self.assertEqual(revised["result"]["minutes_version"], version)
                            self.assertEqual(revised["result"]["revise_base_version"], 3)
                        self.assertEqual(len(fake.calls), calls_before + 2)
                        self.assertEqual(live.memo_only_rebuilt_version, 2)
                        for path, original in preserved.items():
                            self.assertEqual(path.read_bytes(), original)
                        archived = list((session.session_dir / "superseded").glob("*/transcription_bundle.json"))
                        self.assertEqual(len(archived), 1)
                        self.assertEqual(archived[0].read_bytes(), legacy_json)
                        self.assertEqual((archived[0].parent / session.bundle_path.name).read_bytes(),
                                         legacy_bundle)
                finally:
                    server.shutdown()

    def test_silent_audio_question_dismissal_requires_valid_completed_replacement(self):
        """Dismissal cannot certify cancelled, unvalidated, or unproven output."""
        from unittest.mock import patch
        from realminute import web
        for case in ("cancelled", "invalid", "missing_provenance", "missing_baseline", "changed_file"):
            with self.subTest(case=case):
                session = self._live_session("Synthetic dismissal boundary " + case)
                session.audio_path.write_bytes(b"\x1aE\xdf\xa3" + b"\x00" * 64)
                server = RecordingServer(
                    "127.0.0.1", 0, self.base_dir,
                    authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A), bind=False)
                try:
                    with MockTranscription():
                        seed_id = "dismiss_seed_" + case
                        server.job_store.create(seed_id, session.session_id, "minutes", {})
                        server.run_minutes_job(
                            seed_id, session.session_id, False, None, None, reuse_transcript=False)
                    fake = FakeAuthoringRunner(
                        minutes_text=INVALID_MINUTES if case == "invalid" else VALID_MINUTES_A,
                        ask_with_files=True)
                    server.authoring_runner = fake
                    silent = {"peak_db": -91.0, "silent": True, "spans": []}
                    with patch("realminute.transcribe.measure_audio_check", return_value=silent):
                        live = server.session_manager.get_session(session.session_id)
                        live.audio_check = {}
                        server.check_session_audio(live)
                        live.save_memo_blocks([
                            {"id": "b1", "text": "Budget agreed", "clock_ts": "", "audio_sec": 10}])
                        job_id = "dismiss_boundary_" + case
                        server.job_store.create(job_id, session.session_id, "minutes", {})
                        server.run_minutes_job(
                            job_id, session.session_id, False, None, None,
                            reuse_transcript=True, memo_only=True)
                        waiting = server.job_store.load(job_id)
                        self.assertEqual(waiting["stage"], "awaiting_answer")
                        self.assertEqual(waiting["result"]["minutes_version"], 2)
                        if case == "cancelled":
                            self.assertTrue(server.cancel_minutes_job(session.session_id)["ok"])
                        elif case in ("missing_provenance", "missing_baseline"):
                            result = dict(waiting["result"])
                            result.pop("memo_only_used" if case == "missing_provenance"
                                       else "authoring_base_version")
                            server.job_store.update(job_id, result=result)
                        elif case == "changed_file":
                            (session.session_dir / "minutes" / "v2" / "minutes.md").write_text(
                                "# Synthetic changed file\n", encoding="utf-8")
                        server.session_manager = SessionManager(base_dir=self.base_dir)
                        handler = web.MeetingsHandlerMixin()
                        handler.command = "POST"
                        handler._meet_backend_or_503 = lambda: server
                        handler._meet_read_json = lambda: {"session_id": session.session_id}
                        responses = []
                        handler._write_json = lambda status, body: responses.append((int(status), body))
                        handler._handle_meet_questions_dismiss()
                        self.assertEqual(responses[-1][0], 200)
                        if case == "cancelled":
                            self.assertEqual(server.job_store.load(job_id)["stage"], "cancelled")
                        if case == "invalid":
                            self.assertEqual(responses[-1][1]["stage"], "validation_failed")
                        server.session_manager = SessionManager(base_dir=self.base_dir)
                        live = server.session_manager.get_session(session.session_id)
                        self.assertIsNone(live.memo_only_rebuilt_version)
                        calls_before = len(fake.calls)
                        for base in (None, 1, 2):
                            refused = server.submit_revise_job(session.session_id, "Fix a typo", base)
                            self.assertEqual(refused["status"], 422)
                            revise_id = job_id + "_" + str(base)
                            server.job_store.create(revise_id, session.session_id, "minutes", {})
                            server.run_revise_job(revise_id, session.session_id, "Fix a typo", base)
                            blocked = server.job_store.load(revise_id)
                            self.assertEqual(blocked["stage"], "failed")
                            self.assertEqual(blocked["result"]["failure_kind"], "silent")
                        self.assertEqual(len(fake.calls), calls_before)
                finally:
                    server.shutdown()

    def test_execution_trace_four_kinds(self):
        """S6: 판본·작업 기록에 흔적 4종이 모두 남는다."""
        session = self._live_session("흔적회의")
        with MockTranscription():
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A),
            )
        self.assertEqual(res["review_stage"], "review_pending")
        meta = json.loads(
            (session.session_dir / "minutes" / "v1" / "meta.json").read_text(encoding="utf-8"))
        trace = meta["trace"]
        self.assertTrue(trace["skill_version"])       # 1. 스킬 판본
        self.assertIn("bundle", trace["inputs"])      # 2. 입력 위치
        self.assertTrue(meta["files"])                # 3. 출력 파일 목록
        for key in ("transcript_reused", "questions_asked", "resumed_from_answer"):
            self.assertIn(key, trace)                 # 4. 수행 흔적
        index = json.loads(
            (session.session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["versions"][0]["trace"]["skill_version"],
                         trace["skill_version"])


class TestRestartRecovery(unittest.TestCase):
    """서버 재시작 후 유실·덮어쓰기 방지 및 불명확 작업 보존."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_transcribing_session_marked_unclear_on_reload(self):
        """실행 중 종료된 전사는 자동 재호출하지 않고 불명확으로 보존."""
        mgr = SessionManager(base_dir=self.base_dir)
        session = mgr.create_session(title="재시작회의", project="NIDF")
        session.transcribe_status = "transcribing"
        session._save_metadata()

        reloaded = SessionManager(base_dir=self.base_dir)
        restored = reloaded.get_session(session.session_id)
        self.assertIsNotNone(restored)
        self.assertEqual(restored.transcribe_status, "unclear_retry_needed")
        self.assertEqual(restored.title, "재시작회의")

    def test_job_store_recover_incomplete(self):
        """진행 중이던 작업 기록은 재시작 시 불명확/재시도 필요로 보존.

        단, 소유 프로세스가 살아 있는 다른 서버의 작업은 건드리지 않는다.
        """
        store = JobStore(self.base_dir / "_jobs")
        live = store.create("minutes_sid1_abc", "sid1", "minutes", {"dry_run": True})
        store.update(live["job_id"], stage="running")
        dead = store.create("minutes_sid2_def", "sid2", "minutes", {"dry_run": True})
        # 죽은 소유 프로세스를 가장: 존재할 수 없는 pid로 교체
        store.update(dead["job_id"], stage="running", owner_pid=2**30, claimed_by=2**30)

        recovered = store.recover_incomplete(reason="테스트 재시작")
        self.assertEqual([r["job_id"] for r in recovered], [dead["job_id"]])
        reloaded = store.load(dead["job_id"])
        self.assertEqual(reloaded["stage"], "unclear_retry_needed")
        self.assertIn("자동 재실행", reloaded["error"])
        # 살아 있는 소유자의 작업과 완료된 작업은 손대지 않음
        self.assertEqual(store.load(live["job_id"])["stage"], "running")

    def test_default_authoring_runner_is_real_adapter(self):
        """재현(검토 2): 서버 기본값은 실제 어댑터 — 실행 없이 규격만 확인."""
        server = RecordingServer("127.0.0.1", 0, self.base_dir)
        try:
            self.assertIsInstance(server.authoring_runner, OpencodeAuthoringAdapter)
            self.assertEqual(server.authoring_runner.model, "opencode/muse-spark-1.3")
        finally:
            server.job_runner.close(timeout=5.0)
            server.server_close()

    def test_shutdown_cleans_up_worker(self):
        """재현(검토 4): 종료 시 워커 정리."""
        server = RecordingServer("127.0.0.1", 0, self.base_dir)
        server.job_runner.close(timeout=5.0)
        self.assertTrue(server.job_runner.closed)
        self.assertFalse(server.job_runner._thread.is_alive())
        with self.assertRaises(RuntimeError):
            server.job_runner.submit("s1", "minutes", {}, lambda jid: lambda: None)
        server.server_close()


class TestRecordingServerDoesNotListen(unittest.TestCase):
    def test_default_and_false_build_and_true_creates_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            refused = Path(tmp) / "refused"
            with self.assertRaises(ValueError):
                RecordingServer("127.0.0.1", 0, refused, bind=True)
            self.assertFalse(refused.exists())
            for name, kwargs in (("default", {}), ("off", {"bind": False})):
                server = RecordingServer("127.0.0.1", 0, Path(tmp) / name, **kwargs)
                server.shutdown()
                server.server_close()


class TestPortalEmbeddedBackend(unittest.TestCase):
    """포털 내장 백엔드: 호스트 프로세스에서 세션·작업 로직만 쓴다.

    유료 호출은 하지 않는다. 정본 경로 해석 실패는 예외로 끝내고 워크트리
    경로로 대체하지 않는다.
    """

    def test_unbound_backend_shares_session_logic_without_socket(self):
        from realminute.recording import resolve_default_recordings_dir  # noqa: F401
        with tempfile.TemporaryDirectory(prefix="ax-rec-embed-") as tmp:
            server = RecordingServer("127.0.0.1", 0, Path(tmp), bind=False)
            try:
                self.assertFalse(hasattr(server, "socket"))
                session = server.session_manager.create_session(title="내장 확인")
                session.append_chunk_checked(b"\x1a\x45\xdf\xa3")["bytes_written"]
                session.stop(duration_seconds=1.0)
                self.assertEqual(session.status, "completed")
                self.assertEqual(session.chunks_received, 1)
                server.server_close()
            finally:
                server.shutdown()

    def _with_env(self, **values):
        """환경변수를 잠시 바꿨다가 되돌리는 컨텍스트."""
        import contextlib

        @contextlib.contextmanager
        def ctx():
            saved = {k: os.environ.get(k) for k in values}
            try:
                for k, v in values.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                yield
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        return ctx()


class TestTranscribeTimeout(unittest.TestCase):
    """2026-09-14 결함 수정 회귀: 고정 600초가 장문 오디오를 죽이지 않는다."""

    def test_unknown_duration_falls_back_to_floor(self):
        self.assertEqual(
            transcribe_timeout_for("/nonexistent-audio-404.m4a"), 600)

    def test_long_audio_scales_with_duration(self):
        with unittest.mock.patch(
                "realminute.transcribe.get_audio_duration_sec", return_value=2920.0):
            self.assertEqual(
                transcribe_timeout_for("dummy.m4a"), 2920 * 4 + 600)

    def test_short_audio_keeps_floor(self):
        with unittest.mock.patch(
                "realminute.transcribe.get_audio_duration_sec", return_value=0.0):
            self.assertEqual(transcribe_timeout_for("dummy.m4a"), 600)

    def test_headerless_webm_uses_session_duration(self):
        """2026-09-22 결함 회귀: 헤더에 길이가 없으면 세션 기록으로 잰다.

        포털 녹음 webm은 ffprobe가 N/A를 내고, 그때 하한 600초로 떨어져
        2시간 11분 회의 재전사가 17청크 중 5청크에서 강제 종료됐다.
        """
        with unittest.mock.patch(
                "realminute.transcribe.get_audio_duration_sec", return_value=None), \
             unittest.mock.patch(
                "realminute.transcribe.measure_audio_duration_sec") as scan:
            self.assertEqual(
                transcribe_timeout_for("portal.webm", 7877.504),
                int(7877.504 * 4 + 600))
            scan.assert_not_called()

    def test_headerless_webm_without_session_record_scans(self):
        """세션 기록도 없으면 디코딩 스캔으로 잰다 (업로드 파일 대비)."""
        with unittest.mock.patch(
                "realminute.transcribe.get_audio_duration_sec", return_value=None), \
             unittest.mock.patch(
                "realminute.transcribe.measure_audio_duration_sec",
                return_value=7877.5) as scan:
            self.assertEqual(
                transcribe_timeout_for("portal.webm", 0), int(7877.5 * 4 + 600))
            scan.assert_called_once()


class TestSpeakerMappingInputs(unittest.TestCase):
    """2026-09-14: 화자 매핑 힌트 저장·검증·번들 반영."""

    def test_clean_speaker_mapping(self):
        self.assertEqual(clean_speaker_mapping(None), (None, True))
        self.assertEqual(clean_speaker_mapping("  "), (None, True))
        self.assertEqual(clean_speaker_mapping("spk_1=새벼리")[0], "spk_1=새벼리")
        self.assertEqual(clean_speaker_mapping("x" * 2001)[1], False)

    def test_store_and_bundle_section(self):
        import tempfile
        from pathlib import Path as _P
        with tempfile.TemporaryDirectory() as tmp:
            session = RecordingSession(
                session_id="s", session_dir=_P(tmp) / "s", title="t", project="")
            stored = store_optional_inputs(session, None, None, None, "", "spk_1=새벼리")
            self.assertTrue(session.speaker_mapping_path.is_file())
            self.assertIn("speaker_mapping", stored)
            session.bundle_path.write_text("# 번들\n", encoding="utf-8")
            (session.session_dir / "transcription_bundle.json").write_text(
                json.dumps({"segments": [{"text": "Synthetic transcript"}]}), encoding="utf-8")
            from realminute.recording import refresh_session_inputs_bundle
            self.assertTrue(refresh_session_inputs_bundle(session))
            bundle = session.bundle_path.read_text(encoding="utf-8")
            self.assertIn("spk_1=새벼리", bundle)


class TestQuestionSingleRound(unittest.TestCase):
    """2026-09-17 pass-through: 질문은 1라운드로 종결한다.

    첫 라운드 질문은 awaiting_answer로 대기하지만, 답변 재개 뒤에 새로 나온
    질문은 차단하지 않고 확인 필요 항목으로만 기록한다.
    """

    def test_first_round_questions_still_wait(self):
        from realminute.recording import _collect_authoring_result
        with tempfile.TemporaryDirectory() as tmp:
            session = SimpleNamespace(session_dir=Path(tmp))
            needs: list = []
            collected = _collect_authoring_result(
                choice=authoring_choices.CATALOG["spark"],
                session=session,
                run_res={"ok": True, "report_text": "r", "questions": [
                    {"id": "q1", "question": "회의 일시를 알려주세요"}],
                    "opencode_session": "s", "output_files": []},
                doc_profile={}, meeting_date=None, needs_confirmation=needs,
                skill_version="v", transcript_reused=False,
                resumed_from_answer=False,
            )
            self.assertEqual(collected["review_stage"], "awaiting_answer")
            self.assertEqual(len(collected["questions"]), 1)

    def test_resume_round_questions_are_demoted(self):
        from realminute.recording import _collect_authoring_result
        with tempfile.TemporaryDirectory() as tmp:
            session = SimpleNamespace(session_dir=Path(tmp))
            needs: list = []
            collected = _collect_authoring_result(
                choice=authoring_choices.CATALOG["spark"],
                session=session,
                run_res={"ok": True, "report_text": "r", "questions": [
                    {"id": "q9", "question": "추가 확인 사항"}],
                    "opencode_session": "s", "output_files": []},
                doc_profile={}, meeting_date=None, needs_confirmation=needs,
                skill_version="v", transcript_reused=False,
                resumed_from_answer=True,
            )
            self.assertEqual(collected["questions"], [])
            self.assertNotEqual(collected["review_stage"], "awaiting_answer")
            self.assertTrue(any("재개 후 추가 질문" in n for n in needs))

    def test_old_versions_are_not_counted_as_new_output(self):
        """에이전트가 아무것도 쓰지 않고 끝나면 옛 판본을 산출물로
        회수하지 않고 '산출 파일 없음' 실패로 남긴다."""
        from realminute.recording import _collect_authoring_result
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = Path(tmp) / "minutes" / "v1"
            old_dir.mkdir(parents=True)
            (old_dir / "minutes.md").write_text("# 옛 판본\n", encoding="utf-8")
            session = SimpleNamespace(session_dir=Path(tmp), minutes_current_version=1)
            needs: list = []
            collected = _collect_authoring_result(
                choice=authoring_choices.CATALOG["spark"],
                session=session,
                run_res={"ok": True, "report_text": "준비 중", "questions": [],
                         "opencode_session": "s", "output_files": []},
                doc_profile={}, meeting_date=None, needs_confirmation=needs,
                skill_version="v", transcript_reused=True,
                resumed_from_answer=False,
            )
            self.assertEqual(collected["output_files"], [])
            self.assertIn("스킬 산출 파일 없음", str(collected["author_error"]))
            # #220: the failure names the next step, so nobody re-transcribes.
            self.assertIn("「다시 작성」", str(collected["author_error"]))
            self.assertEqual(collected["review_stage"], "failed")

    def _unwritten_run(self, tmp, runner):
        from realminute.recording import _collect_authoring_result
        session = SimpleNamespace(
            session_dir=Path(tmp), bundle_path=Path(tmp) / "bundle.md",
            minutes_current_version=0,
        )
        return _collect_authoring_result(
            choice=authoring_choices.CATALOG["spark"],
            session=session,
            run_res={"ok": True, "report_text": "", "questions": [],
                     "opencode_session": "ses_1", "output_files": []},
            doc_profile={}, meeting_date=None, needs_confirmation=[],
            skill_version="v", transcript_reused=False,
            resumed_from_answer=False, runner=runner,
        )

    def test_unwritten_session_is_continued_once(self):
        """2026-10-13: 작성 모델이 파일 없이 턴을 끝내면 같은 세션에 한 번 이어 보낸다."""
        calls = []

        class Runner:
            def continue_unwritten(self, bundle_path, profile, meta, session_id, extra_inputs=()):
                calls.append(session_id)
                return {"ok": True, "report_text": "", "questions": [
                    {"id": "q1", "question": "회의 일시를 알려주세요"}],
                    "opencode_session": session_id}

        with tempfile.TemporaryDirectory() as tmp:
            collected = self._unwritten_run(tmp, Runner())
        self.assertEqual(calls, ["ses_1"])
        self.assertEqual(collected["review_stage"], "awaiting_answer")
        self.assertIsNone(collected["author_error"])

    def test_unwritten_session_continue_picks_up_written_file(self):
        class Runner:
            def continue_unwritten(self, bundle_path, profile, meta, session_id, extra_inputs=()):
                vdir = Path(bundle_path).parent / "minutes" / "v1"
                vdir.mkdir(parents=True)
                (vdir / "minutes.md").write_text("# 회의\n", encoding="utf-8")
                return {"ok": True, "report_text": "", "questions": [],
                        "opencode_session": session_id}

        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch(
            "realminute.recording._build_execution_trace", return_value={},
        ), unittest.mock.patch(
            "realminute.recording.register_skill_outputs", return_value=[],
        ) as register:
            collected = self._unwritten_run(tmp, Runner())
        self.assertEqual(register.call_count, 1)
        self.assertEqual([f["version"] for f in collected["output_files"]], [1])
        self.assertNotIn("스킬 산출 파일 없음", str(collected["author_error"]))

    def test_unwritten_session_still_empty_after_continue_fails(self):
        calls = []

        class Runner:
            def continue_unwritten(self, bundle_path, profile, meta, session_id, extra_inputs=()):
                calls.append(session_id)
                return {"ok": False, "error": "작성 실행 시간 초과 (600s)"}

        with tempfile.TemporaryDirectory() as tmp:
            collected = self._unwritten_run(tmp, Runner())
        self.assertEqual(len(calls), 1)
        self.assertIn("스킬 산출 파일 없음", str(collected["author_error"]))
        self.assertIn("이어쓰기 실패: 작성 실행 시간 초과", str(collected["author_error"]))

    def test_unwritten_continue_abort_stops_collection(self):
        class Runner:
            def continue_unwritten(self, *args, **kwargs):
                return {"ok": False, "aborted": True, "error": "사용자 취소"}

        with tempfile.TemporaryDirectory() as tmp:
            collected = self._unwritten_run(tmp, Runner())
        self.assertTrue(collected.get("aborted"))
        self.assertEqual(collected["author_error"], "사용자 취소")


class TestVersionedConfirmQuestions(unittest.TestCase):
    """T3 새 계약: 판본+질문 동시 → 판본 등록·검토 실행·awaiting·질문 노출.

    전사는 모두 모의로 대체한다. 실제 모델·유료 API를 부르지 않는다.
    """

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _live_session(self, title="확인질문회의"):
        session = self.mgr.create_session(title=title, project="IKCA")
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)
        return session

    def test_version_with_questions_registers_and_reviews_and_waits(self):
        session = self._live_session()
        fake = FakeReviewRunner(minutes_text=VALID_MINUTES_A, ask_with_files=True)
        with MockTranscription():
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=fake,
            )
        # 산출 파일이 있으면 질문과 무관하게 판본 등록 → 검토 진행
        self.assertEqual(res["review_stage"], "awaiting_answer")
        self.assertEqual(res["minutes_version"], 2)
        self.assertEqual(res["minutes_versions"], [1, 2])
        self.assertTrue(res["review"]["ran"])
        # 검토 뒤 질문 파일을 다시 읽어 질문으로 삼는다
        self.assertEqual(len(res["questions"]), 1)
        self.assertEqual(res["questions"][0]["id"], "q1")
        self.assertEqual(session.minutes_current_version, 2)
        self.assertEqual(len(session.pending_questions), 1)

    def test_finished_review_can_clear_all_writer_questions(self):
        class ResolvedReview(FakeReviewRunner):
            def review(self, bundle_path, *args, **kwargs):
                result = super().review(bundle_path, *args, **kwargs)
                (Path(bundle_path).parent / "minutes/pending_questions.json").write_text(
                    json.dumps({"questions": []}), encoding="utf-8")
                return result

        session = self._live_session("Synthetic resolved questions")
        fake = ResolvedReview(minutes_text=VALID_MINUTES_A, ask_with_files=True)
        with MockTranscription():
            result = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False, authoring_runner=fake,
            )
        self.assertEqual(result["review_stage"], "review_pending")
        self.assertEqual(result["minutes_version"], 2)
        self.assertEqual(result["questions"], [])
        self.assertEqual(session.pending_questions, [])

    def test_user_requests_and_answers_reach_every_review_entry(self):
        """수정 요청 → 검토만 다시 → 수정 요청을 이어도 검토가 답변·요청 원문을 받는다.

        수정 요청 경로의 검토가 확인 답변과 요청문을 받지 못하면
        사용자 요청(섹션 이름·묶음 구성)과 답변을 되돌린다.
        """
        session = self._live_session("요청승계회의")
        sid = session.session_id
        sdir = Path(session.session_dir)
        fake = FakeReviewRunner(minutes_text=VALID_MINUTES_A, ask_with_files=True)
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=fake, bind=False)
        answers = [{"question": "회의 일시를 알려주세요", "answer": "2026-09-22"}]
        first, second = "항목명을 주요 내용으로 바꿔줘", "추진 일정과 사업 구성 2단으로 구성해줘"
        try:
            server.job_store.create("rq_job", sid, "minutes", {})
            with MockTranscription():
                server.run_minutes_job(
                    job_id="rq_job", session_id=sid, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            self.assertTrue(server.resume_minutes_job(
                "rq_job", [{"id": "q1", "answer": "2026-09-22"}])["ok"])
            fake._ask_with_files = False

            # 1) 수정 요청: 포털이 대화 기록을 남기기 전에 작업이 돌아도 요청이 실린다.
            fake.review_fail = True  # 작성본을 검토 안 된 상태로 남겨 2)에서 검토만 다시 한다
            server.job_store.create("rq_rev1", sid, "minutes", {})
            server.run_revise_job("rq_rev1", sid, first, None)
            meta = fake.review_calls[-1]["meeting_meta"]
            self.assertEqual(meta["confirmed_answers"], answers)
            self.assertEqual(meta["user_requests"], [first])
            _mmj_for_review_env.append_chat_message(
                sdir, role="user", kind="revise_request", text=first)

            # 2) 검토만 다시: 결과에 답변을 이어 남겨야 다음 수정 요청이 받는다.
            fake.review_fail = False
            target = max(int(d.name[1:]) for d in (sdir / "minutes").iterdir()
                         if d.is_dir() and d.name[1:].isdigit())
            server.job_store.create("rq_review", sid, "minutes", {})
            server.run_review_only_job(
                "rq_review", sid, target, server._version_file_sha(session, target))
            meta = fake.review_calls[-1]["meeting_meta"]
            self.assertEqual(meta["confirmed_answers"], answers)
            self.assertEqual(meta["user_requests"], [first])
            self.assertEqual(
                server.job_store.load("rq_review")["result"]["confirmed_answers"], answers)

            # 3) 다음 수정 요청: 앞선 요청과 답변이 모두 검토에 실린다.
            _mmj_for_review_env.append_chat_message(
                sdir, role="user", kind="revise_request", text=second)
            server.job_store.create("rq_rev2", sid, "minutes", {})
            server.run_revise_job("rq_rev2", sid, second, None)
            meta = fake.review_calls[-1]["meeting_meta"]
            self.assertEqual(meta["confirmed_answers"], answers)
            self.assertEqual(meta["user_requests"], [first, second])
        finally:
            server.shutdown()

    def test_answer_with_version_creates_next_version_without_reasking(self):
        session = self._live_session("답변판본회의")
        fake = FakeReviewRunner(
            minutes_text=VALID_MINUTES_A, ask_with_files=True,
            followup_questions=[{"id": "q2", "question": "장소를 알려주세요"}],
        )
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=fake, bind=False)
        try:
            server.job_store.create("vq_job", session.session_id, "minutes", {})
            with MockTranscription():
                server.run_minutes_job(
                    job_id="vq_job", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            waiting = server.job_store.load("vq_job")
            self.assertEqual(waiting["stage"], "awaiting_answer")
            self.assertEqual(waiting["result"]["minutes_version"], 2)
            resumed = server.resume_minutes_job(
                "vq_job", [{"id": "q1", "answer": "2026-09-22"}])
            self.assertTrue(resumed["ok"])
            # 판본 있는 재개는 판본 재개 문구로 실행해 새 판본을 쌓는다
            resume_call = next(c for c in fake.calls if c.get("resume"))
            self.assertEqual(resume_call["current_version"], 2)
            self.assertEqual(resume_call["next_version"], 3)
            self.assertEqual(fake.review_calls[-1]["meeting_meta"]["confirmed_answers"], [
                {"question": "회의 일시를 알려주세요", "answer": "2026-09-22"}
            ])
            done = server.job_store.load("vq_job")
            # 검토 실행기가 질문을 다시 써도 답변 라운드는 끝난다.
            self.assertEqual(done["stage"], "review_pending")
            self.assertEqual(done["result"]["questions"], [])
            self.assertEqual(session.pending_questions, [])
            self.assertEqual(json.loads((session.session_dir / "minutes/pending_questions.json").read_text())["questions"], [])
            self.assertEqual(done["result"]["minutes_version"], 4)
            self.assertFalse(any(
                "재개 후 추가 질문" in n
                for n in (done["result"]["needs_confirmation"] or [])))
        finally:
            server.shutdown()

    def test_start_resets_stale_pending_questions(self):
        session = self._live_session("초기화회의")
        stale = {"questions": [{"id": "q0", "question": "묵은 질문"}]}
        (session.session_dir / "minutes").mkdir(exist_ok=True)
        (session.session_dir / "minutes/pending_questions.json").write_text(
            json.dumps(stale), encoding="utf-8")
        with MockTranscription():
            res = trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A),
            )
        self.assertEqual(res["review_stage"], "review_pending")
        current = json.loads(
            (session.session_dir / "minutes/pending_questions.json").read_text(encoding="utf-8"))
        self.assertEqual(current, {"questions": []})

    def test_dismiss_returns_to_version_stage(self):
        session = self._live_session("닫기회의")
        fake = FakeReviewRunner(minutes_text=VALID_MINUTES_A, ask_with_files=True)
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=fake, bind=False)
        try:
            server.job_store.create("vd_job", session.session_id, "minutes", {})
            with MockTranscription():
                server.run_minutes_job(
                    job_id="vd_job", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            self.assertEqual(server.job_store.load("vd_job")["stage"], "awaiting_answer")
            res = server.dismiss_minutes_questions(session.session_id)
            self.assertTrue(res["ok"])
            self.assertEqual(res["stage"], "review_pending")
            # 서버가 가진 세션 복사본을 다시 읽는다 (self.mgr 복사본은 갱신되지 않음)
            session = server.session_manager.get_session(session.session_id)
            self.assertEqual(session.pending_questions, [])
            self.assertEqual(session.review_stage, "review_pending")
            current = json.loads(
                (session.session_dir / "minutes/pending_questions.json").read_text(encoding="utf-8"))
            self.assertEqual(current, {"questions": []})
            self.assertEqual(server.job_store.load("vd_job")["stage"], "review_pending")
            self.assertEqual(server.job_store.load("vd_job")["result"]["questions"], [])
        finally:
            server.shutdown()

    def test_dismiss_without_version_is_400(self):
        session = self._live_session("판본없음회의")
        server = RecordingServer("127.0.0.1", 0, self.base_dir, bind=False)
        try:
            res = server.dismiss_minutes_questions(session.session_id)
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], 400)
        finally:
            server.shutdown()

    def test_cancel_clears_pending_questions_file(self):
        # 2026-09-18 회귀: 취소가 메모리·메타데이터만 비우고 파일을 남기면
        # 등재 실행기가 묵은 질문으로 대기 탐에 빠진다.
        session = self._live_session("취소파일회의")
        stale = {"questions": [{"id": "q9", "question": "묵은 질문"}]}
        (session.session_dir / "minutes").mkdir(exist_ok=True)
        (session.session_dir / "minutes/pending_questions.json").write_text(
            json.dumps(stale), encoding="utf-8")
        session.pending_questions = [{"id": "q9", "question": "묵은 질문"}]
        session.review_stage = "awaiting_answer"
        session._save_metadata()
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=object(), bind=False)
        try:
            server.job_store.create("cx_job", session.session_id, "minutes", {})
            res = server.cancel_minutes_job(session.session_id)
            self.assertTrue(res["ok"], res)
            session = server.session_manager.get_session(session.session_id)
            self.assertEqual(session.pending_questions, [])
            self.assertEqual(session.review_stage, "cancelled")
            current = json.loads(
                (session.session_dir / "minutes/pending_questions.json").read_text(encoding="utf-8"))
            self.assertEqual(current, {"questions": []})
            self.assertEqual(server.job_store.load("cx_job")["stage"], "cancelled")
        finally:
            server.shutdown()

    def test_cancel_during_authoring_drops_late_result(self):
        # #82 회귀: 작성 호출 안에 멈춘 작업자를 취소해도, 늦게 돌아온
        # 작성 결과는 세션에 남지 않아야 한다 (판본 없음·cancelled 유지).
        import realminute.recording as rec

        entered = threading.Event()
        release = threading.Event()

        def fast_transcribe(argv, **kwargs):
            args = list(argv)
            out_md = args[args.index("--output-md") + 1]
            out_json = args[args.index("--output-json") + 1]
            Path(out_md).write_text("# bundle\n", encoding="utf-8")
            Path(out_json).write_text(json.dumps({"segments": [{"text": "테스트 전사 내용", "start_sec": 0.0}]}), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

        class BlockingRunner(FakeAuthoringRunner):
            def __init__(self):
                super().__init__(minutes_text="")

            def request_cancel(self, session_dir):
                return {"ok": True}

            def cancel(self, session_dir, opencode_session):
                return {"ok": True, "aborted": False, "rejected_questions": []}

            def run(self, argv, bundle_path, profile):
                entered.set()
                assert release.wait(timeout=60), "authoring never released"
                return super().run(argv, bundle_path, profile)

        session = self._live_session("작성중취소회의")
        runner = BlockingRunner()
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=runner, bind=False)
        try:
            real_sub = rec.subprocess
            rec.subprocess = fake_subprocess(fast_transcribe)
            try:
                server.job_store.create("cx_late_job", session.session_id, "minutes", {})
                worker = threading.Thread(
                    target=server.run_minutes_job,
                    args=("cx_late_job", session.session_id, False, None, None),
                    kwargs={"reuse_transcript": False},
                    daemon=True,
                )
                worker.start()
                self.assertTrue(entered.wait(timeout=60), "worker never reached authoring")
                time.sleep(0.3)
                out = server.cancel_minutes_job(session.session_id)
                self.assertTrue(out.get("ok"), out)
                release.set()
                worker.join(timeout=60)
                self.assertFalse(worker.is_alive(), "worker did not finish")
                job = server.job_store.load("cx_late_job")
                live = server.session_manager.get_session(session.session_id)
                self.assertEqual(job["stage"], "cancelled")
                self.assertEqual(live.review_stage, "cancelled")
                self.assertFalse(live.minutes_current_version)
                self.assertFalse(
                    (live.session_dir / "minutes" / "v1" / "minutes.md").is_file())
            finally:
                rec.subprocess = real_sub
        finally:
            server.shutdown()

    def test_cancel_during_authoring_preserves_user_edit(self):
        # #82 검토 반영: 취소한 작성 호출이 아직 도는 동안의 백필은 거절하고,
        # 늦은 결과를 정리한 뒤 다시 누른 백필은 살아남는다. 보고·추론 제목도
        # 늦은 결과가 아닌 쪽으로 되돌린다.
        import realminute.recording as rec

        entered = threading.Event()
        release = threading.Event()

        def fast_transcribe(argv, **kwargs):
            args = list(argv)
            out_md = args[args.index("--output-md") + 1]
            out_json = args[args.index("--output-json") + 1]
            Path(out_md).write_text("# bundle\n", encoding="utf-8")
            Path(out_json).write_text(json.dumps({"segments": [{"text": "테스트 전사 내용", "start_sec": 0.0}]}), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

        class BlockingRunner(FakeAuthoringRunner):
            def __init__(self):
                super().__init__(minutes_text="")

            def request_cancel(self, session_dir):
                return {"ok": True}

            def cancel(self, session_dir, opencode_session):
                return {"ok": True, "aborted": False, "rejected_questions": []}

            def run(self, argv, bundle_path, profile):
                entered.set()
                assert release.wait(timeout=60), "authoring never released"
                return super().run(argv, bundle_path, profile)

        session = self._live_session("회의")
        sid = session.session_id
        with MockTranscription():
            trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(),
            )
        self.assertTrue((session.session_dir / "minutes" / "v1" / "minutes.md").is_file())
        session.last_report_text = "PRE-REPORT-MARKER"
        session._save_metadata()
        v1_text = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
        user_text = v1_text.replace("# 테스트 회의", "# 사용자 수정 회의", 1).replace(
            "테스트 결정을 합의함", "테스트 결정을 합의함(사용자 수정)", 1)

        runner = BlockingRunner()
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=runner, bind=False)
        try:
            real_sub = rec.subprocess
            rec.subprocess = fake_subprocess(fast_transcribe)
            try:
                server.job_store.create("cx_user_edit_job", sid, "minutes", {})
                worker = threading.Thread(
                    target=server.run_minutes_job,
                    args=("cx_user_edit_job", sid, False, None, None),
                    kwargs={"reuse_transcript": False},
                    daemon=True,
                )
                worker.start()
                self.assertTrue(entered.wait(timeout=60), "worker never reached authoring")
                time.sleep(0.3)
                out = server.cancel_minutes_job(sid)
                self.assertTrue(out.get("ok"), out)
                early = server.backfill_user_edit(sid, 1, user_text)
                self.assertEqual(early.get("status"), 409, early)
                release.set()
                worker.join(timeout=60)
                self.assertFalse(worker.is_alive(), "worker did not finish")
                edit = server.backfill_user_edit(sid, 1, user_text)
                self.assertTrue(edit.get("ok"), edit)
                self.assertEqual(edit.get("version"), 2)
                job = server.job_store.load("cx_user_edit_job")
                live = server.session_manager.get_session(sid)
                self.assertEqual(job["stage"], "cancelled")
                self.assertEqual(live.review_stage, "cancelled")
                # 그 잡의 늦은 v2는 정리되고, 그 뒤 백필한 사용자 판본 v2가 남는다.
                self.assertEqual(live.minutes_current_version, 2)
                v2_text = (live.session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8")
                self.assertIn("사용자 수정", v2_text)
                self.assertFalse((live.session_dir / "minutes" / "v3").exists())
                index = json.loads(
                    (live.session_dir / "minutes" / "index.json").read_text(encoding="utf-8"))
                self.assertEqual(index["current_version"], 2)
                self.assertEqual(sorted(v["version"] for v in index["versions"]), [1, 2])
                # 늦은 결과가 남긴 보고·추론 제목은 사용자 수정 기준으로 되돌린다.
                self.assertEqual(live.last_report_text, "PRE-REPORT-MARKER")
                self.assertEqual(live.title, "사용자 수정 회의")
            finally:
                rec.subprocess = real_sub
        finally:
            server.shutdown()

    def test_cancel_during_authoring_failure_preserves_user_edit(self):
        # #82 검토 반영: 작성 호출이 실패로 끝나는 예외 경로에서도, 도는 동안의
        # 백필은 거절하고 정리 뒤 다시 누른 백필은 살아남는다.
        import realminute.recording as rec

        entered = threading.Event()
        release = threading.Event()

        def fast_transcribe(argv, **kwargs):
            args = list(argv)
            out_md = args[args.index("--output-md") + 1]
            out_json = args[args.index("--output-json") + 1]
            Path(out_md).write_text("# bundle\n", encoding="utf-8")
            Path(out_json).write_text(json.dumps({"segments": [{"text": "테스트 전사 내용", "start_sec": 0.0}]}), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

        class FailingRunner(FakeAuthoringRunner):
            def __init__(self):
                super().__init__(minutes_text="")

            def request_cancel(self, session_dir):
                return {"ok": True}

            def cancel(self, session_dir, opencode_session):
                return {"ok": True, "aborted": False, "rejected_questions": []}

            def run(self, argv, bundle_path, profile):
                entered.set()
                assert release.wait(timeout=60), "authoring never released"
                raise RuntimeError("fake authoring exploded")

        session = self._live_session("회의")
        sid = session.session_id
        with MockTranscription():
            trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(),
            )
        self.assertTrue((session.session_dir / "minutes" / "v1" / "minutes.md").is_file())
        session.last_report_text = "PRE-REPORT-MARKER"
        session._save_metadata()
        v1_text = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
        user_text = v1_text.replace("# 테스트 회의", "# 사용자 수정 회의", 1).replace(
            "테스트 결정을 합의함", "테스트 결정을 합의함(사용자 수정)", 1)

        runner = FailingRunner()
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=runner, bind=False)
        try:
            real_sub = rec.subprocess
            rec.subprocess = fake_subprocess(fast_transcribe)
            try:
                server.job_store.create("cx_user_edit_fail_job", sid, "minutes", {})
                worker = threading.Thread(
                    target=server.run_minutes_job,
                    args=("cx_user_edit_fail_job", sid, False, None, None),
                    kwargs={"reuse_transcript": False},
                    daemon=True,
                )
                worker.start()
                self.assertTrue(entered.wait(timeout=60), "worker never reached authoring")
                time.sleep(0.3)
                out = server.cancel_minutes_job(sid)
                self.assertTrue(out.get("ok"), out)
                early = server.backfill_user_edit(sid, 1, user_text)
                self.assertEqual(early.get("status"), 409, early)
                release.set()
                worker.join(timeout=60)
                self.assertFalse(worker.is_alive(), "worker did not finish")
                edit = server.backfill_user_edit(sid, 1, user_text)
                self.assertTrue(edit.get("ok"), edit)
                job = server.job_store.load("cx_user_edit_fail_job")
                live = server.session_manager.get_session(sid)
                self.assertEqual(job["stage"], "cancelled")
                self.assertEqual(live.review_stage, "cancelled")
                self.assertEqual(live.minutes_current_version, 2)
                v2_text = (live.session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8")
                self.assertIn("사용자 수정", v2_text)
                self.assertEqual(live.last_report_text, "PRE-REPORT-MARKER")
                self.assertEqual(live.title, "사용자 수정 회의")
            finally:
                rec.subprocess = real_sub
        finally:
            server.shutdown()

    def test_cancelled_writer_keeps_preselected_version_away_from_user_edit(self):
        # #82 세 번째 검토: 작성 실행기는 취소 전에 고른 판본 자리(v2)에 나중에 쓴다.
        # 그 사이 백필이 같은 v2를 사용자 판본으로 받으면 늦은 쓰기가 사용자 본문을
        # 덮고, 정리가 그 v2를 잡 산출로 지운다. 쓰는 중에는 백필을 받지 않는다.
        import realminute.recording as rec
        from realminute.job import next_minutes_version

        entered = threading.Event()
        release = threading.Event()

        def fast_transcribe(argv, **kwargs):
            args = list(argv)
            out_md = args[args.index("--output-md") + 1]
            out_json = args[args.index("--output-json") + 1]
            Path(out_md).write_text("# bundle\n", encoding="utf-8")
            Path(out_json).write_text(json.dumps({"segments": [{"text": "테스트 전사 내용", "start_sec": 0.0}]}), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

        class PreselectedRunner(FakeAuthoringRunner):
            """Writes to the version chosen before it blocks, like the real runner."""

            def request_cancel(self, session_dir):
                return {"ok": True}

            def cancel(self, session_dir, opencode_session):
                return {"ok": True, "aborted": False, "rejected_questions": []}

            def run(self, argv, bundle_path, profile):
                minutes_dir = Path(bundle_path).parent / "minutes"
                version = next_minutes_version(minutes_dir)
                entered.set()
                assert release.wait(timeout=60), "authoring never released"
                target = minutes_dir / f"v{version}" / "minutes.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                text = "# 늦은 작성 결과\n\n## 회의 개요\n- 목적: 늦은 결과\n"
                target.write_text(text, encoding="utf-8")
                return {
                    "ok": True, "report_text": "LATE-REPORT",
                    "output_files": [{
                        "version": version, "name": "minutes.md", "kind": "main",
                        "rel": f"minutes/v{version}/minutes.md", "path": str(target.resolve()),
                        "sha256": __import__("hashlib").sha256(text.encode("utf-8")).hexdigest(),
                    }],
                    "opencode_session": "fake-sess-late",
                }

        session = self._live_session("회의")
        sid = session.session_id
        with MockTranscription():
            trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(),
            )
        v1_text = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
        user_text = v1_text.replace("테스트 결정을 합의함", "테스트 결정을 합의함(사용자 수정)", 1)

        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=PreselectedRunner(), bind=False)
        try:
            real_sub = rec.subprocess
            rec.subprocess = fake_subprocess(fast_transcribe)
            try:
                server.job_store.create("cx_preselected_job", sid, "minutes", {})
                worker = threading.Thread(
                    target=server.run_minutes_job,
                    args=("cx_preselected_job", sid, False, None, None),
                    kwargs={"reuse_transcript": False},
                    daemon=True,
                )
                worker.start()
                self.assertTrue(entered.wait(timeout=60), "worker never reached authoring")
                out = server.cancel_minutes_job(sid)
                self.assertTrue(out.get("ok"), out)
                early = server.backfill_user_edit(sid, 1, user_text)
                self.assertEqual(early.get("status"), 409, early)
                self.assertFalse((session.session_dir / "minutes" / "v2").exists())
                release.set()
                worker.join(timeout=60)
                self.assertFalse(worker.is_alive(), "worker did not finish")
                minutes_dir = session.session_dir / "minutes"
                self.assertFalse((minutes_dir / "v2").exists(), "late result was not dropped")
                edit = server.backfill_user_edit(sid, 1, user_text)
                self.assertTrue(edit.get("ok"), edit)
                self.assertEqual(edit.get("version"), 2)
                live = server.session_manager.get_session(sid)
                self.assertEqual((minutes_dir / "v2" / "minutes.md").read_text(encoding="utf-8").rstrip(),
                                 user_text.rstrip())
                meta = json.loads((minutes_dir / "v2" / "meta.json").read_text(encoding="utf-8"))
                self.assertEqual(meta["origin"], "user_edit")
                self.assertEqual(live.minutes_current_version, 2)
                self.assertEqual(server.job_store.load("cx_preselected_job")["stage"], "cancelled")
            finally:
                rec.subprocess = real_sub
        finally:
            server.shutdown()

    def _cancelled_cleanup_fixture(self):
        session = self._live_session("회의")
        with MockTranscription():
            trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(),
            )
        session.review_stage = "cancelled"
        session.last_report_text = "PRE-REPORT-MARKER"
        session._save_metadata()
        text = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(
            encoding="utf-8")
        body = text.replace("# 테스트 회의", "# 사용자 수정 회의", 1).replace(
            "테스트 결정을 합의함", "테스트 결정을 합의함(사용자 수정)", 1)
        body = body.rstrip() + "\n"
        server = RecordingServer("127.0.0.1", 0, self.base_dir, bind=False)
        live = server.session_manager.get_session(session.session_id)
        return server, live, body

    def _assert_cleanup_kept_edit(self, session, body):
        minutes_dir = session.session_dir / "minutes"
        self.assertEqual((minutes_dir / "v2" / "minutes.md").read_text(
            encoding="utf-8"), body)
        record = json.loads((minutes_dir / "v2" / "meta.json").read_text(
            encoding="utf-8"))
        self.assertEqual(record["origin"], "user_edit")
        index = json.loads((minutes_dir / "index.json").read_text(encoding="utf-8"))
        self.assertEqual([v["version"] for v in index["versions"]], [1, 2])
        self.assertEqual(index["current_version"], 2)
        self.assertEqual(session.minutes_current_version, 2)
        self.assertEqual(session.review_stage, "cancelled")
        self.assertEqual(session.title, "사용자 수정 회의")
        self.assertEqual(session.last_report_text, "PRE-REPORT-MARKER")
        metadata = json.loads(session.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(metadata["minutes_current_version"], 2)
        self.assertEqual(metadata["review_stage"], "cancelled")
        self.assertEqual(metadata["title"], session.title)

    def test_cancel_cleanup_excludes_backfill_after_index_read(self):
        # Pause the failed-authoring cleanup after reading its index. An edit
        # must be rejected here, then succeed when retried after cleanup.
        import realminute.recording as rec

        server, live, body = self._cancelled_cleanup_fixture()
        entered = threading.Event()
        release = threading.Event()
        errors = []
        index_path = live.session_dir / "minutes" / "index.json"
        original_write = rec.atomic_write_json

        def paused_write(path, value):
            if Path(path) == index_path:
                entered.set()
                if not release.wait(timeout=10):
                    raise AssertionError("cleanup index write was not released")
            return original_write(path, value)

        def cleanup():
            try:
                server._drop_late_minutes_versions(
                    live, {1}, 1, "PRE-REPORT-MARKER", live.title)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=cleanup, daemon=True)
        try:
            with unittest.mock.patch.object(rec, "atomic_write_json", paused_write):
                try:
                    worker.start()
                    self.assertTrue(entered.wait(timeout=10))
                    edit = server.backfill_user_edit(live.session_id, 1, body)
                    self.assertFalse(edit["ok"], edit)
                    self.assertEqual(edit["status"], 409)
                    self.assertFalse((index_path.parent / "v2").exists())
                finally:
                    release.set()
                    worker.join(timeout=10)
                self.assertFalse(worker.is_alive())
                self.assertEqual(errors, [])
            edit = server.backfill_user_edit(live.session_id, 1, body)
            self.assertTrue(edit["ok"], edit)
            self._assert_cleanup_kept_edit(live, body)
        finally:
            server.shutdown()

    def test_cancel_cleanup_waits_for_backfill_body_and_session_save(self):
        # Both the unregistered-directory window and session persistence must
        # remain inside edit.lock, so cleanup sees only a complete saved edit.
        import realminute.recording as rec
        import realminute.job as job

        for boundary in ("body", "session"):
            with self.subTest(boundary=boundary):
                server, live, body = self._cancelled_cleanup_fixture()
                entered = threading.Event()
                release = threading.Event()
                contended_or_done = threading.Event()
                cleanup_done = threading.Event()
                errors = []
                edits = []
                original_text_write = job.atomic_write_text
                original_save = live._save_metadata
                original_acquire = rec.SessionLock.acquire
                v2_dir = live.session_dir / "minutes" / "v2"
                edit_lock = live.session_dir / "edit.lock"

                def pause_edit():
                    entered.set()
                    if not release.wait(timeout=10):
                        raise AssertionError("backfill was not released")

                def paused_text_write(path, text):
                    result = original_text_write(path, text)
                    if boundary == "body" and Path(path) == v2_dir / "minutes.md":
                        pause_edit()
                    return result

                def paused_save():
                    if boundary == "session" and threading.current_thread() is editor:
                        pause_edit()
                    return original_save()

                def observed_acquire(lock):
                    acquired = original_acquire(lock)
                    if (threading.current_thread() is cleaner
                            and lock.lock_path == edit_lock and not acquired):
                        contended_or_done.set()
                    return acquired

                def edit():
                    try:
                        edits.append(server.backfill_user_edit(live.session_id, 1, body))
                    except Exception as exc:
                        errors.append(exc)

                def cleanup():
                    try:
                        server._drop_late_minutes_versions(
                            live, {1}, 1, "PRE-REPORT-MARKER", live.title)
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        cleanup_done.set()
                        contended_or_done.set()

                editor = threading.Thread(target=edit, daemon=True)
                cleaner = threading.Thread(target=cleanup, daemon=True)
                try:
                    with unittest.mock.patch.object(job, "atomic_write_text", paused_text_write), \
                            unittest.mock.patch.object(live, "_save_metadata", paused_save), \
                            unittest.mock.patch.object(rec.SessionLock, "acquire", observed_acquire):
                        try:
                            editor.start()
                            self.assertTrue(entered.wait(timeout=10))
                            self.assertTrue((v2_dir / "minutes.md").is_file())
                            if boundary == "body":
                                self.assertFalse((v2_dir / "meta.json").exists())
                            cleaner.start()
                            self.assertTrue(contended_or_done.wait(timeout=10))
                            self.assertFalse(cleanup_done.is_set(),
                                             "cleanup bypassed the unfinished edit")
                            self.assertTrue((v2_dir / "minutes.md").is_file())
                        finally:
                            release.set()
                            editor.join(timeout=10)
                            if cleaner.ident is not None:
                                cleaner.join(timeout=10)
                        self.assertFalse(editor.is_alive())
                        self.assertFalse(cleaner.is_alive())
                        self.assertEqual(errors, [])
                    self.assertEqual(len(edits), 1)
                    self.assertTrue(edits[0]["ok"], edits[0])
                    self._assert_cleanup_kept_edit(live, body)
                finally:
                    server.shutdown()

    def test_cancel_during_transcription_resets_transcribe_status(self):
        # 2026-10-12 회귀: 전사 중 취소가 transcribe_status를 transcribing에
        # 남기면 진행 중 작업도 없이 화면이 전사 중으로 멈춘다.
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=object(), bind=False)
        try:
            session = server.session_manager.create_session(
                title="취소전사회의", project="IKCA")
            session.add_note(seconds=10.0, text="예산 협의")
            session.stop(duration_seconds=60.0)
            # 같은 서버에서 전사 실행 중(워커 스레드 동작 중)으로 둔다.
            session.transcribe_status = "transcribing"
            session._save_metadata()
            server.job_store.create("cx_transcribing", session.session_id, "minutes", {})
            res = server.cancel_minutes_job(session.session_id)
            self.assertTrue(res["ok"], res)
            session = server.session_manager.get_session(session.session_id)
            self.assertEqual(session.review_stage, "cancelled")
            self.assertEqual(
                server.job_store.load("cx_transcribing")["stage"], "cancelled")
            self.assertEqual(session.transcribe_status, "cancelled")
            self.assertIsNone(
                server.job_store.find_active(session.session_id, "minutes"))
            reloaded = SessionManager(base_dir=self.base_dir).get_session(
                session.session_id)
            self.assertEqual(reloaded.transcribe_status, "cancelled")
        finally:
            server.shutdown()

    def test_cancel_after_transcription_keeps_completed(self):
        # 전사가 끝난 뒤(작성 중) 취소는 전사 완료 표시를 유지한다.
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=object(), bind=False)
        try:
            session = server.session_manager.create_session(
                title="작성취소회의", project="IKCA")
            session.add_note(seconds=10.0, text="예산 협의")
            session.stop(duration_seconds=60.0)
            session.transcribe_status = "completed"
            session._save_metadata()
            server.job_store.create("cx_authoring", session.session_id, "minutes", {})
            res = server.cancel_minutes_job(session.session_id)
            self.assertTrue(res["ok"], res)
            session = server.session_manager.get_session(session.session_id)
            self.assertEqual(session.review_stage, "cancelled")
            self.assertEqual(session.transcribe_status, "completed")
        finally:
            server.shutdown()

    def test_cancel_during_publish_reports_non_cancellable(self):
        # #179 회귀: 게시(ingest) 작업 실행 중 취소는 '진행 중 작업 없음'이 아니라
        # 게시 진행 중이라 취소할 수 없다는 409를 돌려준다.
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=object(), bind=False)
        try:
            session = server.session_manager.create_session(
                title="게시취소회의", project="IKCA")
            session.add_note(seconds=10.0, text="예산 협의")
            session.stop(duration_seconds=60.0)
            server.job_store.create("cx_ingest", session.session_id, "ingest", {})
            res = server.cancel_minutes_job(session.session_id)
            self.assertFalse(res["ok"], res)
            self.assertEqual(res["status"], 409, res)
            self.assertNotEqual(res.get("error"), "취소할 진행 중 작업이 없습니다.", res)
            self.assertIn("발행", res.get("error") or "", res)
            self.assertIn("ublish", res.get("error") or "", res)
            record = server.job_store.load("cx_ingest")
            self.assertIsNotNone(
                server.job_store.find_active(session.session_id, "ingest"), record)
        finally:
            server.shutdown()

    def test_late_transcribe_failure_keeps_cancelled(self):
        # #105 회귀: 전사 중 취소한 뒤 늦게 도착한 전사 실패(예외·비정상 종료)가
        # 취소 상태를 실패 표시로 덮지 않아야 한다.
        import realminute.recording as rec

        for mode in ("nonzero", "exception"):
            with self.subTest(mode=mode):
                entered = threading.Event()
                release = threading.Event()

                def blocking_run(argv, **kwargs):
                    args = list(argv)
                    entered.set()
                    self.assertTrue(release.wait(timeout=60), "transcribe never released")
                    if mode == "nonzero":
                        return subprocess.CompletedProcess(
                            args, 1, stdout="boom", stderr="API 호출 실패 (500, x)")
                    raise RuntimeError("boom-transcribe")

                class CancellableRunner:
                    def request_cancel(self, session_dir):
                        return {"ok": True}

                    def cancel(self, session_dir, opencode_session):
                        return {"ok": True, "aborted": False, "rejected_questions": []}

                session = self._live_session("전사중취소실패회의")
                server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                         authoring_runner=CancellableRunner(), bind=False)
                try:
                    real_sub = rec.subprocess
                    rec.subprocess = fake_subprocess(blocking_run)
                    try:
                        server.job_store.create("cx_late_fail", session.session_id, "minutes", {})
                        worker = threading.Thread(
                            target=server.run_minutes_job,
                            args=("cx_late_fail", session.session_id, False, None, None),
                            kwargs={"reuse_transcript": False},
                            daemon=True,
                        )
                        worker.start()
                        self.assertTrue(entered.wait(timeout=60), "worker never reached transcribe")
                        time.sleep(0.3)
                        out = server.cancel_minutes_job(session.session_id)
                        self.assertTrue(out.get("ok"), out)
                        release.set()
                        worker.join(timeout=60)
                        self.assertFalse(worker.is_alive(), "worker did not finish")
                        job = server.job_store.load("cx_late_fail")
                        live = server.session_manager.get_session(session.session_id)
                        self.assertEqual(job["stage"], "cancelled")
                        self.assertEqual(live.review_stage, "cancelled")
                        self.assertEqual(live.transcribe_status, "cancelled")
                    finally:
                        rec.subprocess = real_sub
                finally:
                    server.shutdown()

    def test_late_transcribe_success_keeps_cancelled(self):
        # #152 회귀: 전사 중 취소한 뒤 늦게 도착한 전사 성공이
        # 취소 상태를 완료 표시로 덮지 않아야 한다.
        import realminute.recording as rec

        entered = threading.Event()
        release = threading.Event()

        def blocking_run(argv, **kwargs):
            args = list(argv)
            entered.set()
            self.assertTrue(release.wait(timeout=60), "transcribe never released")
            return subprocess.CompletedProcess(
                args, 0, stdout="ok-transcript", stderr="")

        class CancellableRunner:
            def request_cancel(self, session_dir):
                return {"ok": True}

            def cancel(self, session_dir, opencode_session):
                return {"ok": True, "aborted": False, "rejected_questions": []}

        session = self._live_session("전사중취소성공회의")
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=CancellableRunner(), bind=False)
        try:
            real_sub = rec.subprocess
            rec.subprocess = fake_subprocess(blocking_run)
            try:
                server.job_store.create("cx_late_ok", session.session_id, "minutes", {})
                worker = threading.Thread(
                    target=server.run_minutes_job,
                    args=("cx_late_ok", session.session_id, False, None, None),
                    kwargs={"reuse_transcript": False},
                    daemon=True,
                )
                worker.start()
                self.assertTrue(entered.wait(timeout=60), "worker never reached transcribe")
                time.sleep(0.3)
                out = server.cancel_minutes_job(session.session_id)
                self.assertTrue(out.get("ok"), out)
                release.set()
                worker.join(timeout=60)
                self.assertFalse(worker.is_alive(), "worker did not finish")
                job = server.job_store.load("cx_late_ok")
                live = server.session_manager.get_session(session.session_id)
                self.assertEqual(job["stage"], "cancelled")
                self.assertEqual(live.review_stage, "cancelled")
                self.assertEqual(live.transcribe_status, "cancelled")
            finally:
                rec.subprocess = real_sub
        finally:
            server.shutdown()

    def test_cancel_after_reuse_completed_keeps_completed(self):
        # #152 후속(Codex 지적): 재사용 전사의 completed 저장·방송 뒤에 취소가
        # 오면 취소는 completed를 유지해야 한다. 늦은 성공 가드(공유 분기)가
        # reuse 완료까지 cancelled로 덮으면 안 된다.
        session = self._live_session("재사용후취소회의")
        server = RecordingServer("127.0.0.1", 0, self.base_dir,
                                 authoring_runner=FakeAuthoringRunner(), bind=False)
        real_broadcast = server.broadcaster.broadcast
        published = threading.Event()
        release = threading.Event()
        events: list = []

        def gated_broadcast(event, payload):
            if isinstance(payload, dict):
                events.append((event, payload.get("status"), payload.get("job_id")))
            if (event == "transcribe_status" and isinstance(payload, dict)
                    and payload.get("job_id") == "cx_reuse_cancel"
                    and payload.get("status") == "completed"):
                real_broadcast(event, payload)
                published.set()
                self.assertTrue(release.wait(timeout=60), "cancel never happened")
                return None
            return real_broadcast(event, payload)

        try:
            with MockTranscription():
                server.job_store.create("cx_reuse_first", session.session_id, "minutes", {})
                server.run_minutes_job(
                    job_id="cx_reuse_first", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            first = server.job_store.load("cx_reuse_first")
            self.assertFalse(first["result"]["transcript_reused"])
            server.broadcaster.broadcast = gated_broadcast
            try:
                server.job_store.create("cx_reuse_cancel", session.session_id, "minutes", {})
                worker = threading.Thread(
                    target=server.run_minutes_job,
                    args=("cx_reuse_cancel", session.session_id, False, None, None),
                    kwargs={"reuse_transcript": True},
                    daemon=True,
                )
                worker.start()
                self.assertTrue(published.wait(timeout=60), "reuse never published completed")
                out = server.cancel_minutes_job(session.session_id)
                self.assertTrue(out.get("ok"), out)
                mid = server.session_manager.get_session(session.session_id)
                self.assertEqual(mid.transcribe_status, "completed")
                release.set()
                worker.join(timeout=60)
                self.assertFalse(worker.is_alive(), "worker did not finish")
                job = server.job_store.load("cx_reuse_cancel")
                live = server.session_manager.get_session(session.session_id)
                self.assertEqual(job["stage"], "cancelled")
                self.assertEqual(live.review_stage, "cancelled")
                self.assertEqual(live.transcribe_status, "completed")
                completed = [e for e in events
                             if e[0] == "transcribe_status" and e[1] == "completed"
                             and e[2] == "cx_reuse_cancel"]
                self.assertEqual(len(completed), 1)
                self.assertFalse([e for e in events
                                  if e[2] == "cx_reuse_cancel" and e[1] == "cancelled"])
            finally:
                server.broadcaster.broadcast = real_broadcast
        finally:
            server.shutdown()

    def test_session_meeting_meta_carries_project_id(self):
        session = self.mgr.create_session(
            title="위키회의", project="EID",
            project_source="fixed", project_id="2026년_MBWI_사업",
        )
        meta = session_meeting_meta(session)
        self.assertEqual(meta["project_id"], "2026년_MBWI_사업")
        self.assertEqual(meta["project_source"], "fixed")


class TestRecordingTimeEvidence(unittest.TestCase):
    """2026-09-17 녹음 시각 근거: 세션 저장·복원과 지시문 전달.

    실제 모델·유료 API를 부르지 않는다. `run_minutes_job` 호출은
    `MockTranscription()` 안에서만, ffprobe 호출은 모의한다.
    """

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_portal_recording_run_carries_time_evidence_to_prompt(self):
        session = self.mgr.create_session(
            title="근거회의", project="IKCA",
            recording_source="portal_recording",
        )
        self.assertEqual(session.recording_source, "portal_recording")
        self.assertEqual(
            session.recording_started_at, session.created_at.isoformat()
        )
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=3670.0)
        fake = FakeAuthoringRunner()
        server = RecordingServer(
            "127.0.0.1", 0, self.base_dir,
            authoring_runner=fake, bind=False,
        )
        try:
            # 서버 측 복원본에도 근거가 유지된다.
            restored = server.session_manager.get_session(session.session_id)
            self.assertEqual(restored.recording_source, "portal_recording")
            self.assertEqual(
                restored.recording_started_at,
                session.created_at.isoformat(),
            )
            server.job_store.create("ev_job", session.session_id, "minutes", {})
            with MockTranscription():
                server.run_minutes_job(
                    job_id="ev_job", session_id=session.session_id,
                    dry_run=False, profile=None, meeting_date=None,
                    reuse_transcript=False,
                )
            record = server.job_store.load("ev_job")
            self.assertEqual(record["stage"], "review_pending")
            prompt = fake.calls[0]["argv"][2]
            self.assertIn("포털 직접 녹음", prompt)
            self.assertIn(session.created_at.isoformat(), prompt)
            self.assertIn("01:01:10", prompt)
            self.assertIn("3670초", prompt)
        finally:
            server.shutdown()

    def test_upload_meta_roundtrip(self):
        session = self.mgr.create_session(
            title="올린회의", project="IKCA",
            recording_source="upload",
            source_file_modified_at="2026-09-17T10:00:00+00:00",
            audio_creation_time="2026-09-16T09:00:00.000000Z",
        )
        stored = json.loads(
            (Path(session.session_dir) / "metadata.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(stored["recording_source"], "upload")
        self.assertEqual(
            stored["source_file_modified_at"], "2026-09-17T10:00:00+00:00"
        )
        self.assertEqual(
            stored["audio_creation_time"], "2026-09-16T09:00:00.000000Z"
        )
        reloaded = SessionManager(base_dir=self.base_dir).get_session(
            session.session_id
        )
        self.assertEqual(reloaded.recording_source, "upload")
        self.assertEqual(
            reloaded.source_file_modified_at, "2026-09-17T10:00:00+00:00"
        )
        self.assertEqual(
            reloaded.audio_creation_time, "2026-09-16T09:00:00.000000Z"
        )
        meta = session_meeting_meta(reloaded)
        self.assertEqual(meta["recording_source"], "upload")
        self.assertEqual(
            meta["source_file_modified_at"], "2026-09-17T10:00:00+00:00"
        )

    def test_legacy_metadata_without_new_fields_restores(self):
        s_dir = self.base_dir / "20200101_000000_옛회의"
        s_dir.mkdir(parents=True)
        (s_dir / "metadata.json").write_text(
            json.dumps({
                "session_id": "20200101_000000_옛회의",
                "title": "옛회의",
                "project": "",
                "created_at": "2020-01-01T00:00:00",
            }),
            encoding="utf-8",
        )
        reloaded = SessionManager(base_dir=self.base_dir).get_session(
            "20200101_000000_옛회의"
        )
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.recording_source, "")
        self.assertIsNone(reloaded.recording_started_at)
        self.assertIsNone(reloaded.source_file_modified_at)
        self.assertIsNone(reloaded.audio_creation_time)
        meta = session_meeting_meta(reloaded)
        self.assertEqual(meta["recording_source"], "")

    def test_parse_file_modified_at(self):
        from realminute.recording import parse_file_modified_at
        self.assertEqual(
            parse_file_modified_at("2026-09-17T10:00:00Z"),
            datetime.datetime.fromisoformat("2026-09-17T10:00:00+00:00").astimezone().isoformat(timespec="seconds"),
        )
        # Without a meeting time zone the server's local zone applies, whatever it is set to.
        self.assertEqual(
            parse_file_modified_at("2026-09-17T19:00:00+09:00"),
            datetime.datetime.fromisoformat("2026-09-17T19:00:00+09:00").astimezone().isoformat(timespec="seconds"),
        )
        for bad in ("not-a-date", "", None, 12345):
            self.assertIsNone(parse_file_modified_at(bad))

    def test_get_audio_creation_time_mocked(self):
        import realminute.recording as rs_mod
        good = subprocess.CompletedProcess(
            args=["ffprobe"], returncode=0,
            stdout="2026-09-16T09:00:00.000000Z\n", stderr="",
        )
        with unittest.mock.patch.object(
            rs_mod.subprocess, "run", return_value=good
        ):
            self.assertEqual(
                rs_mod.get_audio_creation_time(Path("/tmp/fixture.m4a")),
                datetime.datetime.fromisoformat("2026-09-16T09:00:00+00:00").astimezone().isoformat(timespec="seconds"),
            )
        failed = subprocess.CompletedProcess(
            args=["ffprobe"], returncode=1, stdout="", stderr="err",
        )
        with unittest.mock.patch.object(
            rs_mod.subprocess, "run", return_value=failed
        ):
            self.assertIsNone(
                rs_mod.get_audio_creation_time(Path("/tmp/fixture.m4a"))
            )
        with unittest.mock.patch.object(
            rs_mod.subprocess, "run", side_effect=OSError("no ffprobe")
        ):
            self.assertIsNone(
                rs_mod.get_audio_creation_time(Path("/tmp/fixture.m4a"))
            )


class TestGlossaryHarvestForRecords(unittest.TestCase):
    """단어집 2단계: 답변 재개 판본의 학습 회수·합계·채팅 기록.

    실제 단어집 저장소·위키·캐시를 건드리지 않는다(모듈 기본 none).
    `harvest_glossary_learned`는 patch해서 쓴다.
    """

    def test_harvest_aggregates_and_chats(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = SimpleNamespace(session_dir=Path(tmp), session_id="sess1")
            from realminute.recording import _harvest_glossary_for_records

            def _fake(sdir, version, sid):
                if version == 2:
                    return {"learned": 2, "skipped": 0, "lint": {}}
                return {"learned": 0, "error": "boom"}

            with unittest.mock.patch(
                "realminute.recording.harvest_glossary_learned", side_effect=_fake
            ) as harvest_mock:
                res = _harvest_glossary_for_records(
                    session, [{"version": 2}, {"version": 3}])
            self.assertEqual(
                [c.args[1] for c in harvest_mock.call_args_list], [2, 3])
            self.assertEqual(res["learned"], 2)
            self.assertEqual(res["versions"], [2, 3])
            self.assertEqual(len(res["errors"]), 1)
            self.assertIn("v3", res["errors"][0])
            chat = Path(tmp) / "chat" / "messages.jsonl"
            self.assertTrue(chat.is_file())
            self.assertIn("단어집에 표기 2건 학습", chat.read_text(encoding="utf-8"))

    def test_harvest_zero_writes_no_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = SimpleNamespace(session_dir=Path(tmp), session_id="sess1")
            from realminute.recording import _harvest_glossary_for_records
            with unittest.mock.patch(
                "realminute.recording.harvest_glossary_learned",
                return_value={"learned": 0},
            ):
                res = _harvest_glossary_for_records(session, [{"version": 2}])
            self.assertEqual(res, {"learned": 0, "versions": [2], "errors": []})
            self.assertFalse((Path(tmp) / "chat" / "messages.jsonl").exists())


class TestReviewGlossaryTentative(unittest.TestCase):
    """단어집 3단계: 검토본 glossary_learned.json의 미확정 학습.

    가짜 실행기(FakeReviewRunner)로 검토본이 등록·통과되면
    `_harvest_review_glossary`가 1회 불리고 `review["glossary_tentative"]`가
    그 반환값이다(changed와 무관). 구조 검증 실패 분기에서는 불리지 않는다.
    도우미는 patch해 호출만 세므로 실제 단어집 저장소를 건드리지 않는다.
    """

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _ready_session(self, title="검토단어집"):
        session = self.mgr.create_session(
            title=title, project="IKCA", meeting_date="2026-09-12",
            profile={"usage": "기록형", "style": "민간", "output": "미확인"},
        )
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)
        trigger_meeting_pipeline_integration(session=session, dry_run=True)
        return session

    def test_changed_review_harvests_once(self):
        import realminute.recording as recording_server
        session = self._ready_session()
        calls: list = []

        def _fake_harvest(sess, reviewed_version):
            calls.append(reviewed_version)
            return {"learned": 1, "lint": {}}

        with MockTranscription():
            with unittest.mock.patch.object(
                recording_server, "_harvest_review_glossary",
                side_effect=_fake_harvest,
            ):
                res = trigger_meeting_pipeline_integration(
                    session=session, transcription_output="x", dry_run=False,
                    authoring_runner=FakeReviewRunner(minutes_text=VALID_MINUTES_A),
                )
        self.assertEqual(res["review_stage"], "review_pending")
        self.assertTrue(res["review"]["changed"])
        self.assertEqual(calls, [2])
        self.assertEqual(
            res["review"]["glossary_tentative"],
            {"learned": 1, "lint": {}},
        )

    def test_unchanged_review_still_harvests(self):
        import realminute.recording as recording_server
        session = self._ready_session()
        calls: list = []

        def _fake_harvest(sess, reviewed_version):
            calls.append(reviewed_version)
            return {"learned": 0}

        with MockTranscription():
            with unittest.mock.patch.object(
                recording_server, "_harvest_review_glossary",
                side_effect=_fake_harvest,
            ):
                res = trigger_meeting_pipeline_integration(
                    session=session, transcription_output="x", dry_run=False,
                    authoring_runner=FakeReviewRunner(
                        minutes_text=VALID_MINUTES_A,
                        review_text=VALID_MINUTES_A.replace("테스트 회의 A", "검토단어집")),
                )
        self.assertEqual(res["review_stage"], "review_pending")
        self.assertFalse(res["review"]["changed"])
        self.assertEqual(calls, [2])
        self.assertEqual(
            res["review"]["glossary_tentative"], {"learned": 0})

    def test_invalid_review_does_not_harvest(self):
        import realminute.recording as recording_server
        session = self._ready_session()
        with MockTranscription():
            with unittest.mock.patch.object(
                recording_server, "_harvest_review_glossary",
                return_value={"learned": 1},
            ) as harvest_mock:
                res = trigger_meeting_pipeline_integration(
                    session=session, transcription_output="x", dry_run=False,
                    authoring_runner=FakeReviewRunner(
                        minutes_text=VALID_MINUTES_A, review_invalid=True),
                )
        self.assertFalse(harvest_mock.called)
        self.assertNotIn("glossary_tentative", res["review"])

    def test_harvest_calls_learn_with_tentative_review(self):
        import realminute.recording as recording_server
        with tempfile.TemporaryDirectory() as tmp:
            session = SimpleNamespace(
                session_dir=Path(tmp), session_id="sess9")
            seen: dict = {}

            def _fake_learn(sdir, version, sid, **kwargs):
                seen["args"] = (sdir, version, sid)
                seen["kwargs"] = kwargs
                return {"learned": 2, "lint": {}}

            with unittest.mock.patch.object(
                recording_server, "harvest_glossary_learned",
                side_effect=_fake_learn,
            ):
                rep = recording_server._harvest_review_glossary(session, 2)
            self.assertEqual(rep, {"learned": 2, "lint": {}})
            self.assertEqual(seen["args"], (Path(tmp), 2, "sess9"))
            self.assertEqual(seen["kwargs"].get("status"), "tentative")
            self.assertEqual(seen["kwargs"].get("origin"), "review")
            self.assertEqual(seen["kwargs"].get("weight"), 5)
            chat = Path(tmp) / "chat" / "messages.jsonl"
            self.assertTrue(chat.is_file())
            self.assertIn(
                "검토가 바로잡은 표기 2건",
                chat.read_text(encoding="utf-8"),
            )


class TestDescribeTranscribeFailure(unittest.TestCase):
    """전사 실패 원인은 종료코드가 아니라 사람이 읽을 문장으로 남는다(2026-10-02)."""

    def test_chunk_loop_names_minute_range(self) -> None:
        from realminute.recording import describe_transcribe_failure
        out = "RuntimeError: 청크 2 전사 미완료 종료(MAX_TOKENS): 잘림 방지를 위해 실패 처리합니다."
        msg = describe_transcribe_failure(out)
        self.assertIn("16분~24분", msg)
        self.assertNotIn("MAX_TOKENS", msg)

    def test_known_causes_and_fallback(self) -> None:
        from realminute.recording import describe_transcribe_failure
        self.assertIn("사용 한도", describe_transcribe_failure("HTTP 429 할당량 초과"))
        self.assertIn("연결", describe_transcribe_failure("[청크 전사] 네트워크 오류(URLError)"))
        self.assertIn("오류로 멈췄", describe_transcribe_failure("Traceback ... KeyError: 'x'"))

    def test_broken_response_and_http_status(self) -> None:
        # 2026-10-07: 응답이 깨진 것은 재시도 없이 멈춘 경우라 "세 번 시도함"으로 안내하지 않는다.
        from realminute.recording import describe_transcribe_failure
        cut = describe_transcribe_failure(
            "RuntimeError: 전사 응답 JSON이 잘려 파싱에 실패했습니다(finishReason=STOP, 길이 8026자).")
        self.assertIn("끊겨", cut)
        self.assertNotIn("세 번", cut)
        busy = describe_transcribe_failure(
            "RuntimeError: API 호출 실패 (503, gemini-3.5-transcribe): { \"error\": ... }")
        self.assertIn("HTTP 503", busy)
        self.assertIn("일시", busy)
        denied = describe_transcribe_failure("RuntimeError: API 호출 실패 (400, gemini-3.5-transcribe): bad")
        self.assertIn("HTTP 400", denied)
        self.assertIn("거부", denied)

    def test_failure_kinds(self) -> None:
        from realminute.recording import TRANSCRIBE_RETRYABLE_KINDS, classify_transcribe_failure
        rejected = classify_transcribe_failure(
            'RuntimeError: API 호출 실패 (400, gemini-3.5-transcribe): { "error": { "code": 400, '
            '"message": "Thinking is not enabled for this model", "status": "INVALID_ARGUMENT" } }')
        self.assertEqual(rejected[0], "rejected")
        self.assertIn("HTTP 400", rejected[1])
        self.assertNotIn("Thinking is not enabled", rejected[1])
        cases = {
            "transient": "RuntimeError: API 호출 실패 (503, gemini-3.5-transcribe): x",
            "quota": "HTTP 429 할당량 초과",
            "broken": "RuntimeError: 전사 응답 JSON이 잘려 파싱에 실패했습니다",
            "loop": "RuntimeError: 청크 1 전사 미완료 종료(MAX_TOKENS)",
            "unknown": "Traceback ... KeyError: 'x'",
            "silent": "❌ 녹음 파일에 소리가 없습니다(최대 음량 -91dB).",
        }
        for kind, out in cases.items():
            self.assertEqual(classify_transcribe_failure(out)[0], kind, out)
        self.assertEqual(TRANSCRIBE_RETRYABLE_KINDS, {"transient", "quota"})

    def test_recovered_retry_does_not_decide_the_kind(self) -> None:
        from realminute.recording import classify_transcribe_failure
        recovered_429 = "[청크 전사] 429 쿼터 초과 — 59초 후 재시도 (1/6)\n"
        recovered_net = "[청크 전사] 네트워크 오류(TimeoutError: x) — 15초 후 재시도 (1/3)\n"
        stopped_400 = ('RuntimeError: API 호출 실패 (400, gemini-3.5-transcribe): { "error": { "code": 400, '
                       '"message": "Request contains an invalid argument.", "status": "INVALID_ARGUMENT" } }')
        for notice in (recovered_429, recovered_net):
            kind, text = classify_transcribe_failure(notice + stopped_400)
            self.assertEqual(kind, "rejected")
            self.assertIn("HTTP 400", text)
        exhausted = recovered_429 * 6 + "RuntimeError: HTTP 429 할당량 초과: 즉시 중단합니다."
        self.assertEqual(classify_transcribe_failure(exhausted)[0], "quota")
        self.assertEqual(classify_transcribe_failure(
            recovered_net + "ConnectionResetError: [Errno 104] Connection reset by peer")[0], "transient")

    def test_unrelated_traceback_numbers_and_prior_retries_do_not_claim_quota(self):
        from realminute.recording import classify_transcribe_failure
        for text in ("ValueError: provider path contains 429 and timed out",
                     "[청크 전사] 네트워크 오류(TimeoutError) — 재시도\nTraceback (most recent call last):\nValueError: invalid vocabulary provider 429"):
            self.assertEqual(classify_transcribe_failure(text)[0], "unknown")

    def test_next_step_follows_kind(self) -> None:
        from realminute.recording import transcribe_failure_next_step
        self.assertIn("다시 작성", transcribe_failure_next_step("transient"))
        self.assertIn("한도", transcribe_failure_next_step("quota"))
        self.assertIn("운영자", transcribe_failure_next_step("rejected"))
        self.assertIn("운영자", transcribe_failure_next_step("unknown"))


class TestSpeechLanguageEngine(unittest.TestCase):
    """대화 언어가 전사 엔진을 고르고, 엔진이 바뀌면 옛 전사를 재사용하지 않는다."""

    def test_engine_args(self) -> None:
        from realminute.recording import normalize_meeting_language, transcribe_engine_args
        self.assertEqual(transcribe_engine_args("ko"), [])
        self.assertEqual(transcribe_engine_args(""), [])
        self.assertEqual(transcribe_engine_args("ko-mn"),
                         ["--engine", "llm", "--languages", "ko,mn"])
        self.assertEqual(normalize_meeting_language("이상값"), "ko")

    def test_multiple_languages_reach_the_engine_and_prompt(self) -> None:
        from realminute.recording import normalize_meeting_language, transcribe_engine_args
        from realminute.speech_languages import LANGUAGE_NAMES, clean_meeting_language
        from realminute.transcribe import build_llm_transcribe_prompt
        self.assertEqual(normalize_meeting_language(" RU+UZ+KO "), "ko-uz-ru")
        for code, name in LANGUAGE_NAMES.items():
            with self.subTest(code=code):
                selection = normalize_meeting_language("ko-" + code)
                args = transcribe_engine_args(selection)
                self.assertEqual(args, [] if code == "ko" else
                                 ["--engine", "llm", "--languages", selection.replace("-", ",")])
                self.assertIn(name, build_llm_transcribe_prompt([code]))
        self.assertEqual(transcribe_engine_args("uz"), ["--engine", "llm", "--languages", "uz"])
        for value in ("xx", "ko-xx", "ko--uz", ["ko", "uz"], 123):
            self.assertIsNone(clean_meeting_language(value))

    def test_spaced_separators_accepted(self) -> None:
        from realminute.speech_languages import clean_meeting_language
        for value in ("ko, en", "ko,en", "ko - en", "ko + en", " KO , EN "):
            self.assertEqual(clean_meeting_language(value), "ko-en")

    def test_engine_change_blocks_transcript_reuse(self) -> None:
        import hashlib
        from realminute.recording import RecordingSession, RecordingServer
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "s1"
            d.mkdir()
            session = RecordingSession("s1", d, title="t", project="", speech_language="ko-mn")
            session.audio_path.write_bytes(b"audio")
            (d / "transcription_bundle.json").write_text("{}", encoding="utf-8")
            digest = hashlib.sha256(b"audio").hexdigest()
            check = RecordingServer._verified_transcript_available
            # 엔진 기록이 없는 옛 영수증 = 전사 전용 모델 결과 → 몽골어 회의엔 재사용 불가
            session.last_transcript_receipt = {"mode": "live", "audio_sha256": digest}
            self.assertFalse(check(None, session))
            session.last_transcript_receipt["engine"] = "llm"
            self.assertTrue(check(None, session))
            session.speech_language = "ko"
            self.assertFalse(check(None, session))
            session.speech_language = "ko-uz"
            self.assertFalse(check(None, session))  # Legacy LLM receipt means ko-mn.
            session.last_transcript_receipt["speech_language"] = "ko-uz"
            self.assertTrue(check(None, session))
            session.speech_language = "ko-uz-ru"
            self.assertFalse(check(None, session))  # Same engine, different languages.
            session.speech_language = "uz-ko"
            self.assertTrue(check(None, session))  # Order alone does not change input.



class TestLowTranscriptHold(unittest.TestCase):
    """Use partial text automatically; an empty or silent transcript still waits."""

    def _server_and_session(self, tmp):
        from realminute.recording import RecordingServer, RecordingSession
        d = Path(tmp) / "s1"
        d.mkdir()
        session = RecordingSession("s1", d, title="t", project="")
        session.audio_path.write_bytes(b"audio")
        (d / "transcription_bundle.json").write_text(
            json.dumps({"segments": [{"start_sec": 0.0, "text": "가" * 100}]}), encoding="utf-8")
        session.last_transcript_receipt = {"mode": "live", "audio_sha256": "h", "engine": "transcribe"}
        server = RecordingServer.__new__(RecordingServer)
        server.job_store = unittest.mock.MagicMock()
        server.broadcaster = unittest.mock.MagicMock()
        server._chat = unittest.mock.MagicMock()
        return server, session

    def test_low_transcript_continues_with_warning_without_manual_ack(self) -> None:
        low = {"active_min": 20.0, "chars": 100, "per_min": 5, "windows": [], "low": True,
               "reasons": ["overall"]}
        with tempfile.TemporaryDirectory() as tmp:
            server, session = self._server_and_session(tmp)
            with unittest.mock.patch("realminute.transcribe.transcript_density", return_value=low):
                self.assertFalse(server._hold_for_low_transcript("j1", session))
                server.job_store.update.assert_not_called()
                self.assertNotEqual(session.review_stage, "transcript_low")
                self.assertEqual(session.recording_issues[0]["outcome"], "partial")
                self.assertIn("계속", server._chat.call_args.args[3])
                session.last_transcript_receipt["engine"] = "llm"
                self.assertFalse(server._hold_for_low_transcript("j2", session))

    def test_unmeasurable_or_ok_does_not_hold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, session = self._server_and_session(tmp)
            with unittest.mock.patch("realminute.transcribe.transcript_density", return_value=None):
                self.assertFalse(server._hold_for_low_transcript("j1", session))
            ok = {"active_min": 10.0, "chars": 3000, "per_min": 300, "windows": [], "low": False,
                  "reasons": []}
            with unittest.mock.patch("realminute.transcribe.transcript_density", return_value=ok):
                self.assertFalse(server._hold_for_low_transcript("j2", session))
            server.job_store.update.assert_not_called()


    def test_hold_records_transcript_low_issue(self) -> None:
        """#217: automatic continuation keeps the low-density ranges in the minutes note."""
        low = {"active_min": 20.0, "chars": 100, "per_min": 5,
               "windows": [{"start_sec": 0.0, "end_sec": 600.0, "low": True}],
               "low": True, "reasons": ["overall"]}
        with tempfile.TemporaryDirectory() as tmp:
            server, session = self._server_and_session(tmp)
            with unittest.mock.patch("realminute.transcribe.transcript_density", return_value=low):
                self.assertFalse(server._hold_for_low_transcript("j1", session))
            self.assertEqual(len(session.recording_issues), 1)
            issue = session.recording_issues[0]
            self.assertEqual(issue["kind"], "transcript_low")
            self.assertEqual(issue["outcome"], "partial")
            self.assertEqual(issue["ranges"], [["00:00:00", "00:10:00"]])

    def test_empty_hold_names_the_likely_cause(self) -> None:
        """#217: an essentially empty transcript names the likely cause."""
        low = {"active_min": 0.1, "chars": 0, "per_min": 0, "windows": [],
               "low": True, "reasons": ["overall"]}
        with tempfile.TemporaryDirectory() as tmp:
            server, session = self._server_and_session(tmp)
            (session.session_dir / "transcription_bundle.json").write_text(json.dumps({"segments": []}))
            session.mic_info = {"label": "Demo Mic"}
            session.mic_events = [{"sec": 2.0, "kind": "ended"}]
            with unittest.mock.patch("realminute.transcribe.transcript_density", return_value=low):
                self.assertTrue(server._hold_for_low_transcript("j1", session))
            self.assertIn("유력한 원인", server._chat.call_args.args[3])


class TestTrimMissingBlocksTranscribe(unittest.TestCase):
    """승인된 잘라내기 사본이 사라지거나 바뀌면 원본으로 전사하지 않고 멈춘다."""

    def _trim_lost_session(self):
        import hashlib
        session = self.mgr.create_session(title="trim-broken", project="P")
        session.audio_path.write_bytes(b"O" * 100)
        session.notes_path.write_text("[00:00:10] test note\n", encoding="utf-8")
        session.stop(duration_seconds=60.0)
        trimmed = session.session_dir / "audio.trimmed.webm"
        trimmed.write_bytes(b"T" * 40)
        session.trim_info = {
            "end_sec": 40.0,
            "trimmed_file": str(trimmed.resolve()),
            "trimmed_sha256": hashlib.sha256(b"T" * 40).hexdigest(),
        }
        session._save_metadata()
        return session, trimmed

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_missing_trimmed_copy_refuses_original(self) -> None:
        from realminute.recording import RecordingServer
        session, trimmed = self._trim_lost_session()
        trimmed.unlink()
        check = session.verify_effective_audio()
        self.assertFalse(check["ok"])
        self.assertEqual(check["mode"], "trim-missing")
        server = RecordingServer("127.0.0.1", 0, self.base_dir, bind=False)
        try:
            server.job_store.create("trim_job", session.session_id, "minutes", {})

            def _must_not_run(argv, **kwargs):
                raise AssertionError("transcribe must not run on the original")

            with unittest.mock.patch(
                "realminute.recording.subprocess",
                fake_subprocess(_must_not_run),
            ):
                server.run_minutes_job(
                    job_id="trim_job", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            rec = server.job_store.load("trim_job")
            self.assertEqual(rec["stage"], "failed")
            self.assertIn("다시 정", rec["error"])
        finally:
            server.shutdown()

    def test_changed_trimmed_copy_refuses_original(self) -> None:
        from realminute.recording import RecordingServer
        session, trimmed = self._trim_lost_session()
        trimmed.write_bytes(b"X" * 40)
        check = session.verify_effective_audio()
        self.assertFalse(check["ok"])
        self.assertEqual(check["mode"], "trim-changed")
        server = RecordingServer("127.0.0.1", 0, self.base_dir, bind=False)
        try:
            server.job_store.create("trim_job2", session.session_id, "minutes", {})

            def _must_not_run(argv, **kwargs):
                raise AssertionError("transcribe must not run on a changed copy")

            with unittest.mock.patch(
                "realminute.recording.subprocess",
                fake_subprocess(_must_not_run),
            ):
                server.run_minutes_job(
                    job_id="trim_job2", session_id=session.session_id, dry_run=False,
                    profile=None, meeting_date=None, reuse_transcript=False,
                )
            rec = server.job_store.load("trim_job2")
            self.assertEqual(rec["stage"], "failed")
            self.assertIn("다시 정", rec["error"])
        finally:
            server.shutdown()

    def _run_job(self, session, job_id, dry_run, patch_verify=None):
        from realminute.recording import RecordingServer
        server = RecordingServer("127.0.0.1", 0, self.base_dir, bind=False)
        try:
            server.job_store.create(job_id, session.session_id, "minutes", {})

            def _must_not_run(argv, **kwargs):
                raise AssertionError("transcribe must not run")

            def _go():
                server.run_minutes_job(
                    job_id=job_id, session_id=session.session_id,
                    dry_run=dry_run, profile=None, meeting_date=None,
                    reuse_transcript=False,
                )

            with unittest.mock.patch(
                "realminute.recording.subprocess",
                fake_subprocess(_must_not_run),
            ):
                if patch_verify is not None:
                    with unittest.mock.patch.object(
                        type(session), "verify_effective_audio", patch_verify
                    ):
                        _go()
                else:
                    _go()
            return server.job_store.load(job_id)
        finally:
            server.shutdown()

    def test_verifier_exception_blocks_transcribe(self) -> None:
        session, trimmed = self._trim_lost_session()
        trimmed.write_bytes(b"X" * 40)

        def _boom(self_):
            raise MemoryError("hashing failed")

        rec = self._run_job(session, "trim_exc", False, patch_verify=_boom)
        self.assertEqual(rec["stage"], "failed")
        self.assertIn("다시 정", rec["error"])

    def test_dry_run_damaged_copy_preserves_live_state(self) -> None:
        for name, damage in (("missing", lambda t: t.unlink()),
                             ("changed", lambda t: t.write_bytes(b"X" * 40))):
            with self.subTest(name):
                session, trimmed = self._trim_lost_session()
                session.transcribe_status = "completed"
                session._save_metadata()
                damage(trimmed)
                files = {p: p.read_bytes() for p in session.session_dir.glob("*.json")}
                rec = self._run_job(session, f"trim_dry_{name}", True)
                self.assertEqual(rec["stage"], "failed")
                self.assertIn("다시 정", rec["error"])
                self.assertEqual(session.transcribe_status, "completed")
                reloaded = self.mgr.get_session(session.session_id)
                self.assertEqual(reloaded.transcribe_status, "completed")
                for p, data in files.items():
                    self.assertEqual(p.read_bytes(), data)




class TestTrashRestoreValidation(unittest.TestCase):
    """휴지통 복원 실패가 데이터를 고아로 만들지 않는다(#94)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.mgr = SessionManager(base_dir=self.base_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _trashed_session(self):
        session = self.mgr.create_session(title="QA 회의", project="QA")
        session.append_chunk_checked(b"audio-bytes-123", seq=0)
        sid = session.session_id
        self.assertTrue(self.mgr.delete_session(sid)["ok"])
        trash_dir = sorted((self.base_dir / "_trash").glob(f"{sid}__*"))[-1]
        return sid, trash_dir

    def test_failed_restore_keeps_trash_backup(self):
        """읽을 수 없는 휴지통 항목(metadata.json 없음)의 복원 시도는 백업을 그 자리에 둔다.

        내용이 깨진 metadata.json은 거절하지 않고 손상 세션으로 등록한다(#35, #147).
        """
        sid, trash_dir = self._trashed_session()
        (trash_dir / "metadata.json").unlink()
        res = self.mgr.restore_session(sid)
        self.assertFalse(res["ok"])
        self.assertTrue(trash_dir.is_dir())
        self.assertEqual(
            sorted(d.name for d in (self.base_dir / "_trash").iterdir()),
            [trash_dir.name],
        )
        self.assertFalse((self.base_dir / sid).exists())
        self.assertIsNone(self.mgr.get_session(sid))
        res2 = self.mgr.restore_session(sid)
        self.assertFalse(res2["ok"])
        self.assertTrue(trash_dir.is_dir())
        self.assertFalse((self.base_dir / sid).exists())
        self.assertIsNone(self.mgr.get_session(sid))

    def test_corrupt_trash_listed_and_sweepable(self):
        """손상된 휴지통 항목은 목록에 보이고 보관 기한이 지나면 쓸린다."""
        from realminute.recording import RecordingServer
        sid, trash_dir = self._trashed_session()
        (trash_dir / "metadata.json").write_text("{corrupt json!!!", encoding="utf-8")
        items = self.mgr.list_trash()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].get("session_id"), sid)
        srv = RecordingServer.__new__(RecordingServer)
        srv.recordings_dir = self.base_dir
        purged = srv.sweep_expired_trash(retention_days=-1)
        self.assertEqual(purged, [trash_dir.name])
        self.assertFalse(trash_dir.exists())

    def test_healthy_restore_still_works(self):
        """정상 휴지통 항목의 복원은 등록까지 마친다."""
        sid, trash_dir = self._trashed_session()
        res = self.mgr.restore_session(sid)
        self.assertTrue(res["ok"])
        self.assertIsNotNone(self.mgr.get_session(sid))
        self.assertEqual(self.mgr.list_trash(), [])

    def _trashed_transcribing_session(self, purge_after_days=90):
        """전사 중이던 휴지통 항목을 만든다 — 복원 검사가 덧쓰면 안 되는 상태."""
        sid, trash_dir = self._trashed_session()
        meta_path = trash_dir / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["transcribe_status"] = "transcribing"
        meta["purge_after"] = (
            datetime.datetime.now() + datetime.timedelta(days=purge_after_days)
        ).isoformat()
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return sid, trash_dir, meta_path.read_bytes()

    def test_restore_preflight_does_not_mutate_trash_backup(self):
        """이동 전 검사가 휴지통 백업을 덧쓰지 않는다."""
        sid, trash_dir, before = self._trashed_transcribing_session()
        res = self.mgr.restore_session(sid)
        self.assertTrue(res["ok"])
        # 최종 위치에서 정규화 저장이 일어나 live 기준으로 굳는다.
        live_meta = json.loads((self.base_dir / sid / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(live_meta.get("transcribe_status"), "unclear_retry_needed")
        self.assertNotIn("deleted_at", live_meta)
        self.assertNotIn("purge_after", live_meta)
        for key in ("audio_file", "effective_audio_file", "notes_file", "bundle_file"):
            self.assertNotIn("_trash", str(live_meta.get(key) or ""))
        # 휴지통 사본이 아니라 복원된 세션의 상태로 등록된다.
        self.assertEqual(self.mgr.get_session(sid).transcribe_status, "unclear_retry_needed")
        self.assertEqual(self.mgr.list_trash(), [])

    def test_restore_post_move_load_failure_preserves_trash_deadline(self):
        """A failed writable load keeps the original 90-day trash deadline."""
        sid, trash_dir, _ = self._trashed_transcribing_session(purge_after_days=90)
        meta_path = trash_dir / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["duration_seconds"] = "invalid"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        before = meta_path.read_bytes()
        deadline = datetime.datetime.fromisoformat(meta["purge_after"])

        # Readonly loading accepts this metadata, but the final interrupted-
        # transcription save fails while formatting the invalid duration.
        self.assertIsNotNone(self.mgr._load_session_dir(trash_dir, readonly=True))
        with unittest.mock.patch.object(
            self.mgr, "_load_session_dir", wraps=self.mgr._load_session_dir,
        ) as loader:
            res = self.mgr.restore_session(sid)
        self.assertFalse(res["ok"])
        self.assertEqual(loader.call_args_list, [
            unittest.mock.call(trash_dir, readonly=True),
            unittest.mock.call(self.base_dir / sid),
        ])
        self.assertTrue(trash_dir.is_dir())
        self.assertFalse((self.base_dir / sid).exists())
        self.assertIsNone(self.mgr.get_session(sid))
        self.assertEqual(meta_path.read_bytes(), before)
        restored_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(restored_meta["deleted_at"], meta["deleted_at"])
        self.assertEqual(restored_meta["purge_after"], meta["purge_after"])
        self.assertEqual(restored_meta["transcribe_status"], "transcribing")
        self.assertEqual(self.mgr.list_trash()[0]["session_id"], sid)
        self.assertFalse(self.mgr.restore_session(sid)["ok"])
        self.assertEqual(meta_path.read_bytes(), before)

        srv = RecordingServer.__new__(RecordingServer)
        srv.recordings_dir = self.base_dir
        # Advance beyond the fallback's 30 days, but stay before the explicit
        # deadline. Without restored metadata, the fallback purges this backup.
        with unittest.mock.patch(
            "realminute.recording.datetime.datetime", wraps=datetime.datetime,
        ) as clock:
            clock.now.return_value = deadline - datetime.timedelta(days=45)
            self.assertEqual(srv.sweep_expired_trash(retention_days=30), [])
            self.assertTrue(trash_dir.is_dir())
            clock.now.return_value = deadline + datetime.timedelta(days=1)
            self.assertEqual(srv.sweep_expired_trash(retention_days=30), [trash_dir.name])
        self.assertFalse(trash_dir.exists())

    def test_restore_move_failure_preserves_trash_deadline(self):
        """이동이 실패해도 휴지통 백업의 원래 보관 기한이 남는다."""
        sid, trash_dir, before = self._trashed_transcribing_session(purge_after_days=90)
        with unittest.mock.patch(
            "realminute.recording.shutil.move",
            side_effect=OSError("disk gone"),
        ):
            res = self.mgr.restore_session(sid)
        self.assertFalse(res["ok"])
        self.assertTrue(trash_dir.is_dir())
        self.assertFalse((self.base_dir / sid).exists())
        self.assertIsNone(self.mgr.get_session(sid))
        # 검사·실패 과정에서 백업이 덧써지지 않았으므로 기한이 그대로다.
        self.assertEqual((trash_dir / "metadata.json").read_bytes(), before)
        meta = json.loads((trash_dir / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(meta.get("transcribe_status"), "transcribing")
        deadline = datetime.datetime.fromisoformat(meta["purge_after"])
        self.assertGreater(deadline, datetime.datetime.now() + datetime.timedelta(days=30))
        # 기본 30일 보관으로는 쓸리지 않는다 — 기한이 지워졌다면 폴더 기준
        # 대체 기한으로 일찍 지워질 수 있었다.
        srv = RecordingServer.__new__(RecordingServer)
        srv.recordings_dir = self.base_dir
        self.assertEqual(srv.sweep_expired_trash(retention_days=30), [])
        self.assertTrue(trash_dir.is_dir())

    def _sweeper(self):
        srv = RecordingServer.__new__(RecordingServer)
        srv.recordings_dir = self.base_dir
        return srv

    def _trashed_transcribing_session_with_job(self):
        """A transcribing backup that also carries one of its job records."""
        session = self.mgr.create_session(title="QA 회의", project="QA")
        session.append_chunk_checked(b"audio-bytes-123", seq=0)
        sid = session.session_id
        jobs_root = self.base_dir / "_jobs"
        jobs_root.mkdir(parents=True, exist_ok=True)
        (jobs_root / "job_demo.json").write_text(
            json.dumps({"session_id": sid, "status": "done"}), encoding="utf-8")
        self.assertTrue(self.mgr.delete_session(sid)["ok"])
        trash_dir = sorted((self.base_dir / "_trash").glob(f"{sid}__*"))[-1]
        self.assertTrue((trash_dir / "_jobs" / "job_demo.json").is_file())
        meta_path = trash_dir / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["transcribe_status"] = "transcribing"
        meta["purge_after"] = (
            datetime.datetime.now() + datetime.timedelta(days=90)).isoformat()
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return sid, trash_dir, meta_path.read_bytes()

    def test_restore_rollback_survives_failed_metadata_writes(self):
        """With every metadata write failing (ENOSPC), the backup still goes
        back to the trash untouched, keeps its deadline and can be retried."""
        import errno
        sid, trash_dir, before = self._trashed_transcribing_session_with_job()
        full = OSError(errno.ENOSPC, "No space left on device")
        with unittest.mock.patch(
            "realminute.recording.atomic_write_json", side_effect=full,
        ), unittest.mock.patch(
            "realminute.recording.atomic_write_bytes", side_effect=full,
        ):
            res = self.mgr.restore_session(sid)
        self.assertFalse(res["ok"])
        self.assertTrue(trash_dir.is_dir())
        self.assertFalse((self.base_dir / sid).exists())
        self.assertIsNone(self.mgr.get_session(sid))
        self.assertEqual([i["session_id"] for i in self.mgr.list_trash()], [sid])
        self.assertEqual((trash_dir / "metadata.json").read_bytes(), before)
        # The job record stays with the backup instead of leaking to _jobs/.
        self.assertTrue((trash_dir / "_jobs" / "job_demo.json").is_file())
        self.assertFalse((self.base_dir / "_jobs" / "job_demo.json").exists())
        chat = trash_dir / "chat" / "messages.jsonl"
        self.assertNotIn("복원됨", chat.read_text(encoding="utf-8") if chat.is_file() else "")
        # The explicit 90-day deadline still governs, not the 30-day fallback.
        self.assertEqual(self._sweeper().sweep_expired_trash(retention_days=30), [])
        self.assertTrue(trash_dir.is_dir())
        # Once storage recovers the same entry restores normally.
        res = self.mgr.restore_session(sid)
        self.assertTrue(res["ok"], res)
        self.assertIsNotNone(self.mgr.get_session(sid))
        self.assertTrue((self.base_dir / "_jobs" / "job_demo.json").is_file())
        self.assertEqual(self.mgr.list_trash(), [])

    def test_restore_rollback_moves_back_even_if_metadata_rewrite_fails(self):
        """A loader that replaced metadata and then failed must not keep the
        backup out of the trash when restoring the snapshot also fails."""
        sid, trash_dir, _ = self._trashed_transcribing_session_with_job()
        real_loader = self.mgr._load_session_dir

        def rewrite_then_fail(s_dir, *, readonly=False):
            if readonly:
                return real_loader(s_dir, readonly=True)
            (Path(s_dir) / "metadata.json").write_text("{}", encoding="utf-8")
            return None

        with unittest.mock.patch.object(
            self.mgr, "_load_session_dir", side_effect=rewrite_then_fail,
        ), unittest.mock.patch(
            "realminute.recording.atomic_write_bytes",
            side_effect=OSError("read-only file system"),
        ):
            res = self.mgr.restore_session(sid)
        self.assertFalse(res["ok"])
        self.assertTrue(trash_dir.is_dir())
        self.assertFalse((self.base_dir / sid).exists())
        self.assertEqual([i["session_id"] for i in self.mgr.list_trash()], [sid])
        self.assertTrue((trash_dir / "_jobs" / "job_demo.json").is_file())

    def test_restore_keeps_original_deadline_after_partial_loader_write(self):
        """First metadata save succeeds (drops retention), then the loader and
        the rollback saves fail: the original 90-day deadline must still hold."""
        sid, trash_dir, before = self._trashed_transcribing_session_with_job()
        orig = json.loads(before.decode("utf-8"))
        real_loader = self.mgr._load_session_dir

        def save_then_fail(s_dir, *, readonly=False):
            if readonly:
                return real_loader(s_dir, readonly=True)
            meta_path = Path(s_dir) / "metadata.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta.pop("deleted_at", None)
            meta.pop("purge_after", None)
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            return None

        with unittest.mock.patch.object(
            self.mgr, "_load_session_dir", side_effect=save_then_fail,
        ), unittest.mock.patch(
            "realminute.recording.atomic_write_bytes",
            side_effect=OSError("read-only file system"),
        ):
            res = self.mgr.restore_session(sid)
        self.assertFalse(res["ok"])
        self.assertTrue(trash_dir.is_dir())
        meta = json.loads((trash_dir / "metadata.json").read_text(encoding="utf-8"))
        self.assertNotIn("purge_after", meta)
        side = json.loads((trash_dir / "restore_retention.json").read_text(encoding="utf-8"))
        self.assertEqual(side.get("purge_after"), orig["purge_after"])
        self.assertEqual(side.get("deleted_at"), orig.get("deleted_at"))
        files = sorted(p.name for p in trash_dir.rglob("*") if p.is_file())
        # Without the sidecar a zero-day fallback would delete this entry now;
        # with it the entry sits at day ~0 of 90 and survives a sweep (and a
        # sweep run well before day 90).
        self.assertEqual(self._sweeper().sweep_expired_trash(retention_days=0), [])
        self.assertEqual(self._sweeper().sweep_expired_trash(retention_days=30), [])
        self.assertTrue(trash_dir.is_dir())
        self.assertEqual(sorted(p.name for p in trash_dir.rglob("*") if p.is_file()), files)

    def test_failed_restore_retry_keeps_original_deadline_sidecar(self):
        """A second restore of an entry whose metadata already lost its
        deadline must not overwrite the sidecar, even when that retry fails."""
        sid, trash_dir, before = self._trashed_transcribing_session_with_job()
        orig = json.loads(before.decode("utf-8"))
        real_loader = self.mgr._load_session_dir

        def save_then_fail(s_dir, *, readonly=False):
            if readonly:
                return real_loader(s_dir, readonly=True)
            meta_path = Path(s_dir) / "metadata.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta.pop("deleted_at", None)
            meta.pop("purge_after", None)
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            return None

        with unittest.mock.patch.object(
            self.mgr, "_load_session_dir", side_effect=save_then_fail,
        ), unittest.mock.patch(
            "realminute.recording.atomic_write_bytes",
            side_effect=OSError("read-only file system"),
        ):
            self.assertFalse(self.mgr.restore_session(sid)["ok"])
        audio = {p.name: p.read_bytes() for p in trash_dir.rglob("*.webm")}
        with unittest.mock.patch(
            "realminute.recording.shutil.move", side_effect=OSError("disk full"),
        ):
            self.assertFalse(self.mgr.restore_session(sid)["ok"])
        side = json.loads((trash_dir / "restore_retention.json").read_text(encoding="utf-8"))
        self.assertEqual(side.get("purge_after"), orig["purge_after"])
        self.assertEqual(side.get("deleted_at"), orig.get("deleted_at"))
        # A fresh manager (restart) still honours the original deadline.
        self.assertEqual(self._sweeper().sweep_expired_trash(retention_days=0), [])
        self.assertEqual({p.name: p.read_bytes() for p in trash_dir.rglob("*.webm")}, audio)

    def test_restore_rollback_move_failure_does_not_raise(self):
        """If moving the directory back fails too, restore reports failure and
        the bytes stay on disk."""
        sid, trash_dir = self._trashed_session()
        import shutil as _shutil
        real_move = _shutil.move
        calls = []

        def move_then_fail(src, dst, *a, **k):
            calls.append((src, dst))
            if len(calls) == 1:
                return real_move(src, dst, *a, **k)
            raise OSError("rename back failed")

        with unittest.mock.patch.object(
            self.mgr, "_load_session_dir",
            side_effect=lambda d, readonly=False: object() if readonly else None,
        ), unittest.mock.patch(
            "realminute.recording.shutil.move", side_effect=move_then_fail,
        ):
            res = self.mgr.restore_session(sid)
        self.assertFalse(res["ok"])
        self.assertEqual(len(calls), 2)
        self.assertTrue((self.base_dir / sid / "metadata.json").is_file())


class TestAbortedJobCompletion(unittest.TestCase):
    """A runner abort without an HTTP cancellation must finish the job record."""

    def test_runner_failure_reason_reaches_initial_resume_and_revision_job_records(self):
        for entry in ("initial", "resume", "revision"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                runner = unittest.mock.MagicMock()
                failed = {"ok": False, "error": "Synthetic runner timeout", "opencode_session": "ses_demo"}
                runner.run.return_value = failed
                runner.resume.return_value = failed
                runner.revise.return_value = failed
                server = RecordingServer("127.0.0.1", 0, Path(tmp), authoring_runner=runner, bind=False)
                try:
                    session = server.session_manager.create_session(title="Synthetic failure")
                    session.stop(duration_seconds=60)
                    session.bundle_path.write_text("Synthetic transcript", encoding="utf-8")
                    session.audio_path.write_bytes(b"synthetic audio")
                    (session.session_dir / "transcription_bundle.json").write_text("{}")
                    (session.session_dir / "transcription_bundle.json").write_text(
                        json.dumps({"segments": [{"text": "Synthetic transcript"}]}), encoding="utf-8")
                    session.last_transcript_receipt = {"audio_sha256": __import__("hashlib").sha256(b"synthetic audio").hexdigest(), "engine": "transcribe", "mode": "live"}
                    server.job_store.create("demo-failure", session.session_id, "minutes", {})
                    if entry == "resume":
                        server.job_store.update("demo-failure", stage="awaiting_answer", result={"pending_resume": {"opencode_session": "ses_demo", "profile": {}, "meeting_meta": {}}})
                        server.resume_minutes_job("demo-failure", [{"id": "q1", "answer": "Synthetic answer"}])
                    elif entry == "revision":
                        server.run_revise_job("demo-failure", session.session_id, "Synthetic revision", None)
                    else:
                        with MockTranscription(), unittest.mock.patch.object(server, "_hold_for_low_transcript", return_value=False):
                            server.run_minutes_job("demo-failure", session.session_id, False, None, None, reuse_transcript=True)
                    record = server.job_store.load("demo-failure")
                    self.assertEqual(record["stage"], "failed")
                    self.assertIn("Synthetic runner timeout", record["error"])
                finally:
                    server.shutdown()

    def test_abort_finishes_initial_resume_and_revision_jobs(self):
        for entry in ("initial", "resume", "revision", "already_cancelled"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                runner = unittest.mock.MagicMock()
                abort = {"ok": False, "aborted": True, "opencode_session": "ses_demo"}
                runner.run.return_value = abort
                runner.resume.return_value = abort
                runner.revise.return_value = abort
                server = RecordingServer("127.0.0.1", 0, Path(tmp), authoring_runner=runner, bind=False)
                try:
                    session = server.session_manager.create_session(title="Demo meeting", project="")
                    session.stop(duration_seconds=60)
                    session.bundle_path.write_text("Synthetic transcript", encoding="utf-8")
                    server.job_store.create("demo-job", session.session_id, "minutes", {})
                    session.audio_path.write_bytes(b"synthetic audio")
                    (session.session_dir / "transcription_bundle.json").write_text("{}", encoding="utf-8")
                    (session.session_dir / "transcription_bundle.json").write_text(
                        json.dumps({"segments": [{"text": "Synthetic transcript"}]}), encoding="utf-8")
                    receipt = {"audio_sha256": __import__("hashlib").sha256(b"synthetic audio").hexdigest(),
                               "engine": "transcribe", "mode": "live"}
                    session.last_transcript_receipt = dict(receipt)
                    marker = {"at": "2026-01-01T00:00:00", "aborted": True}
                    if entry == "already_cancelled":
                        server.job_store.update("demo-job", stage="cancelled", result={"cancelled": marker})
                    if entry == "resume":
                        server.job_store.update("demo-job", stage="awaiting_answer", result={
                            "pending_resume": {"opencode_session": "ses_demo", "profile": {}, "meeting_meta": {}}})
                        server.resume_minutes_job("demo-job", [{"id": "q1", "answer": "Synthetic answer"}])
                    elif entry == "revision":
                        server.run_revise_job("demo-job", session.session_id, "Revise the demo", None)
                    else:
                        with MockTranscription(), unittest.mock.patch.object(server, "_hold_for_low_transcript", return_value=False):
                            server.run_minutes_job("demo-job", session.session_id, False, None, None, reuse_transcript=True)
                    record = server.job_store.load("demo-job")
                    self.assertEqual(session.last_transcript_receipt, receipt)
                    self.assertEqual(record["stage"], "cancelled")
                    self.assertIsNone(server.job_store.find_active(session.session_id, "minutes"))
                    if entry == "already_cancelled":
                        # A job cancelled before authoring never starts the paid call.
                        runner.run.assert_not_called()
                    else:
                        self.assertEqual(record["result"]["opencode_session"], "ses_demo")
                    self.assertFalse((session.session_dir / "minutes" / "index.json").exists())
                    if entry == "already_cancelled":
                        self.assertEqual(record["result"]["cancelled"], marker)
                    else:
                        self.assertEqual(session.review_stage, "cancelled")
                        self.assertEqual(json.loads((session.session_dir / "metadata.json").read_text())["review_stage"], "cancelled")
                finally:
                    server.shutdown()


class TestRecordingAudioQualityIssues(unittest.TestCase):
    """#219 소리 문제 기록(recording_issues): 검증·저장·전사 번들 옮기기."""

    def _session(self, folder: Path) -> RecordingSession:
        return RecordingSession(
            session_id="sess-quality",
            session_dir=folder / "sess-quality",
            title="품질 회의",
            project="",
        )

    def test_clean_recording_issues_keeps_valid_only(self) -> None:
        from realminute.recording import clean_recording_issues
        kept = clean_recording_issues([
            {"kind": "quiet_audio", "label": "소리 작음 → 자동으로 키워 전사함",
             "detail": "전체 음량 -48 LUFS", "ranges": [],
             "fallback": "loudnorm으로 키워 전사함", "outcome": "fixed",
             "at": "2026-10-14T00:00:00"},
            {"kind": "mystery", "label": "x", "detail": "y",
             "ranges": [], "fallback": "", "outcome": "fixed", "at": ""},
            {"kind": "noisy_audio", "label": "", "detail": "y",
             "ranges": [], "fallback": "", "outcome": "fixed", "at": ""},
        ])
        self.assertEqual([item["kind"] for item in kept], ["quiet_audio"])

    def test_add_issue_dedupes_and_survives_metadata_roundtrip(self) -> None:
        from realminute.recording import SessionManager
        with tempfile.TemporaryDirectory() as tmp:
            session = self._session(Path(tmp))
            first = session.add_recording_issue(
                "quiet_audio", label="소리 작음 → 자동으로 키워 전사함",
                detail="전체 음량 -48 LUFS로 말소리가 작음", fallback="loudnorm으로 키워 전사함",
                outcome="fixed")
            again = session.add_recording_issue(
                "quiet_audio", label="소리 작음 → 자동으로 키워 전사함",
                detail="전체 음량 -48 LUFS로 말소리가 작음", fallback="loudnorm으로 키워 전사함",
                outcome="fixed")
            self.assertEqual(first, again)
            self.assertEqual(len(session.recording_issues), 1)
            reloaded = SessionManager(Path(tmp))._load_session_dir(
                session.session_dir, readonly=True)
            self.assertEqual(reloaded.recording_issues, session.recording_issues)
            self.assertEqual(
                json.loads((session.session_dir / "metadata.json").read_text())["recording_issues"],
                session.recording_issues)
            self.assertEqual(session.to_dict()["recording_issues"], session.recording_issues)

    def test_apply_transcript_audio_issues_copies_bundle_record(self) -> None:
        from realminute.recording import apply_transcript_audio_issues
        with tempfile.TemporaryDirectory() as tmp:
            session = self._session(Path(tmp))
            bundle_meta = {
                "recording_issues": [
                    {"kind": "noisy_audio", "label": "잡음 큼 → 잡음 줄여 전사함",
                     "detail": "말 사이 잡음 -43dB", "ranges": [],
                     "fallback": "잡음 줄여 전사함", "outcome": "fixed", "at": ""},
                ],
                "audio_cleanup": {"used_cleaned": True, "cleaned_file": "audio.cleaned.m4a"},
            }
            added = apply_transcript_audio_issues(session, bundle_meta)
            self.assertEqual(len(added), 1)
            self.assertEqual(session.recording_issues[0]["kind"], "noisy_audio")
            # 같은 번들을 다시 읽어도 중복 기록하지 않는다.
            self.assertEqual(apply_transcript_audio_issues(session, bundle_meta), [])
            self.assertEqual(len(session.recording_issues), 1)


    def test_retranscribe_replaces_transcript_issues_keeps_audio_gap(self) -> None:
        from realminute.recording import apply_transcript_audio_issues
        with tempfile.TemporaryDirectory() as tmp:
            session = self._session(Path(tmp))
            session.add_recording_issue(
                "transcript_low", label="전사 분량 부족",
                detail="전사된 분량이 적습니다(말소리 1분당 20자).",
                ranges=[["00:00", "00:05"]], outcome="unresolved")
            session.add_recording_issue(
                "audio_gap", label="녹음 일부 빠짐 · 네트워크 끊김",
                detail="네트워크가 끊겨 3–5번 조각이 빠진 채로 작성합니다.",
                ranges=[["00:00:03", "00:00:06"]], outcome="partial")
            self.assertEqual(len(session.recording_issues), 2)
            before = list(session.recording_issues)
            for metadata in ({}, {"recording_issues": "noisy"},
                             {"recording_issues": [None]},
                             {"recording_issues": [{"kind": "quiet_audio"}]}):
                self.assertEqual(apply_transcript_audio_issues(session, metadata), [])
                self.assertEqual(session.recording_issues, before)
            added = apply_transcript_audio_issues(session, {"recording_issues": []})
            self.assertEqual(added, [])
            self.assertEqual([item["kind"] for item in session.recording_issues], ["audio_gap"])
            before = list(session.recording_issues)
            self.assertEqual(apply_transcript_audio_issues(session, {}), [])
            self.assertEqual(apply_transcript_audio_issues(session, {"recording_issues": "noisy"}), [])
            self.assertEqual(session.recording_issues, before)
            added = apply_transcript_audio_issues(session, {"recording_issues": [
                {"kind": "quiet_audio", "label": "소리 작음",
                 "detail": "Synthetic quiet clip", "ranges": [], "fallback": "",
                 "outcome": "partial", "at": ""},
            ]})
            self.assertEqual([item["kind"] for item in added], ["quiet_audio"])
            self.assertEqual(
                sorted(item["kind"] for item in session.recording_issues),
                ["audio_gap", "quiet_audio"])

    def test_issue_outcome_updates_partial_to_fixed_via_bundle(self) -> None:
        from realminute.recording import SessionManager, apply_transcript_audio_issues
        with tempfile.TemporaryDirectory() as tmp:
            session = self._session(Path(tmp))
            partial_meta = {
                "recording_issues": [
                    {"kind": "quiet_audio", "label": "소리 작음",
                     "detail": "전체 음량 -48 LUFS로 말소리가 작음",
                     "ranges": [], "fallback": "",
                     "outcome": "partial", "at": "2026-10-14T00:00:00"},
                ],
            }
            fixed_meta = {
                "recording_issues": [
                    {"kind": "quiet_audio", "label": "소리 작음 → 자동으로 키워 전사함",
                     "detail": "전체 음량 -48 LUFS로 말소리가 작음",
                     "ranges": [], "fallback": "loudnorm으로 키워 전사함",
                     "outcome": "fixed", "at": "2026-10-14T00:00:01"},
                ],
            }
            apply_transcript_audio_issues(session, partial_meta)
            self.assertEqual(session.recording_issues[0]["outcome"], "partial")
            added = apply_transcript_audio_issues(session, fixed_meta)
            self.assertEqual(len(session.recording_issues), 1)
            self.assertEqual(session.recording_issues[0]["outcome"], "fixed")
            self.assertEqual(len(added), 1)
            reloaded = SessionManager(Path(tmp))._load_session_dir(
                session.session_dir, readonly=True)
            self.assertEqual(reloaded.recording_issues[0]["outcome"], "fixed")
            self.assertEqual(reloaded.recording_issues, session.recording_issues)

    def test_repeated_multi_issue_import_updates_outcome_at_limit(self) -> None:
        from realminute.recording import RECORDING_ISSUES_MAX, apply_transcript_audio_issues
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = self._session(root)
            quiet = {"kind": "quiet_audio", "label": "소리 작음",
                     "detail": "Synthetic quiet clip", "ranges": [], "fallback": "",
                     "outcome": "partial", "at": "2026-10-14T00:00:00"}
            silence = {"kind": "long_silence", "label": "00:40–00:55 소리 없음",
                       "detail": "Synthetic silence range", "ranges": [["00:40", "00:55"]],
                       "fallback": "", "outcome": "unresolved", "at": "2026-10-14T00:00:00"}
            bundle = {"recording_issues": [quiet, silence]}
            self.assertEqual(len(apply_transcript_audio_issues(session, bundle)), 2)
            initial = list(session.recording_issues)
            for _ in range(9):
                self.assertEqual(apply_transcript_audio_issues(session, bundle), [])
                self.assertEqual(session.recording_issues, initial)
            # Fill the cap with different ranges; identical imports must still
            # leave room for a change to a matching, non-final quiet record.
            for index in range(RECORDING_ISSUES_MAX - 2):
                session.add_recording_issue(
                    "audio_gap", label="녹음 일부 빠짐", detail="Synthetic separate gap",
                    ranges=[(f"{index + 1:02d}:00", f"{index + 1:02d}:20")])
            self.assertEqual(len(session.recording_issues), RECORDING_ISSUES_MAX)
            unchanged = [item for item in session.recording_issues if item["kind"] != "quiet_audio"]
            fixed = dict(quiet, label="소리 작음 → 자동으로 키워 전사함",
                         detail="Synthetic cleaned clip", fallback="loudnorm",
                         outcome="fixed", at="2026-10-14T00:00:01")
            added = apply_transcript_audio_issues(session, {"recording_issues": [fixed, silence]})
            self.assertEqual(len(added), 1)
            self.assertIn(added[0], session.recording_issues)
            self.assertEqual(added[0]["outcome"], "fixed")
            self.assertEqual(len(session.recording_issues), RECORDING_ISSUES_MAX)
            quiet_records = [item for item in session.recording_issues if item["kind"] == "quiet_audio"]
            self.assertEqual(quiet_records, added)
            self.assertEqual([item for item in session.recording_issues if item["kind"] != "quiet_audio"],
                             unchanged)
            self.assertEqual(sum(item["ranges"] == silence["ranges"]
                                 for item in session.recording_issues), 1)
            persisted = json.loads(session.meta_path.read_text(encoding="utf-8"))["recording_issues"]
            self.assertEqual(persisted, session.recording_issues)
            reloaded = SessionManager(root)._load_session_dir(session.session_dir, readonly=True)
            self.assertEqual(reloaded.recording_issues, persisted)
            self.assertEqual(reloaded.to_dict()["recording_issues"], persisted)
            self.assertEqual(session_meeting_meta(reloaded)["recording_issues"], persisted)
            self.assertEqual(apply_transcript_audio_issues(
                reloaded, {"recording_issues": [fixed, silence]}), [])

    def test_legacy_multi_issue_duplicates_update_and_reload_at_limit(self) -> None:
        from realminute.recording import RECORDING_ISSUES_MAX, apply_transcript_audio_issues
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = self._session(root)
            quiet = {"kind": "quiet_audio", "label": "소리 작음",
                     "detail": "Synthetic quiet clip", "ranges": [], "fallback": "",
                     "outcome": "partial", "at": "2026-10-14T00:00:00"}
            silence = {"kind": "long_silence", "label": "소리 없음",
                       "detail": "Synthetic silence range", "ranges": [["00:40", "00:55"]],
                       "fallback": "", "outcome": "unresolved", "at": "2026-10-14T00:00:00"}
            # Model the already-persisted history produced by ten old imports.
            session.recording_issues = [dict(item) for _ in range(RECORDING_ISSUES_MAX // 2)
                                        for item in (quiet, silence)]
            session._save_metadata()
            session = SessionManager(root)._load_session_dir(session.session_dir, readonly=True)
            self.assertEqual(len(session.recording_issues), RECORDING_ISSUES_MAX)
            fixed = dict(quiet, label="소리 작음 → 자동으로 키워 전사함",
                         fallback="loudnorm", outcome="fixed")
            bundle = {"recording_issues": [fixed, silence]}
            added = apply_transcript_audio_issues(session, bundle)
            self.assertEqual(len(added), 1)
            self.assertEqual(len(session.recording_issues), 2)
            self.assertIn(added[0], session.recording_issues)
            self.assertEqual(added[0]["outcome"], "fixed")
            reloaded = SessionManager(root)._load_session_dir(session.session_dir, readonly=True)
            self.assertEqual(reloaded.recording_issues, session.recording_issues)
            self.assertEqual(reloaded.to_dict()["recording_issues"], session.recording_issues)
            self.assertEqual(apply_transcript_audio_issues(reloaded, bundle), [])

    def test_new_issue_at_limit_keeps_newest_record_after_reload(self) -> None:
        from realminute.recording import RECORDING_ISSUES_MAX
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = self._session(root)
            for index in range(RECORDING_ISSUES_MAX):
                session.add_recording_issue(
                    "long_silence", label="소리 없음", detail="Synthetic separate silence",
                    ranges=[(f"{index:02}:00", f"{index:02}:20")])
            oldest = session.recording_issues[0]
            newest = session.add_recording_issue(
                "quiet_audio", label="소리 작음", detail="Synthetic quiet clip", outcome="fixed")
            self.assertEqual(len(session.recording_issues), RECORDING_ISSUES_MAX)
            self.assertEqual(session.recording_issues[-1], newest)
            self.assertNotIn(oldest, session.recording_issues)
            reloaded = SessionManager(root)._load_session_dir(session.session_dir, readonly=True)
            self.assertEqual(reloaded.recording_issues, session.recording_issues)
            self.assertEqual(reloaded.to_dict()["recording_issues"][-1], newest)


class TestSharedRunnerProgressIsolation187(unittest.TestCase):
    """#187 검토: 공유 실행기의 진행 콜백이 회의 사이에 엇갈리지 않는다.

    두 차선 작업이 같은 authoring_runner를 쓰므로, 묶기·유료 호출·정리를
    함께 직렬화하지 않으면 B의 묶기가 A의 콜백을 덮어써 A의 진행 문장이 B의
    작업 기록에 찍힌다. 공유 실행기로 그 엇갈림을 재현한다.
    """

    def test_progress_callback_never_crosses_meetings(self):
        from realminute.job import JobStore
        from realminute.recording import RecordingServer

        class SharedRunner:
            def __init__(self):
                self.progress_callback = None

        with tempfile.TemporaryDirectory() as tmp:
            server = RecordingServer(
                "127.0.0.1", 0, Path(tmp),
                authoring_runner=SharedRunner(), bind=False,
            )
            try:
                server.job_store.create("job-a-187", "sess-a", "minutes", {})
                server.job_store.create("job-b-187", "sess-b", "minutes", {})
                entered_a = threading.Event()
                errors: list = []

                def work_a():
                    try:
                        with server._bind_progress("job-a-187"):
                            entered_a.set()
                            time.sleep(0.5)  # B가 묶기를 시도할 틈
                            cb = server.authoring_runner.progress_callback
                            self.assertIsNotNone(cb)
                            assert cb is not None
                            cb("text-A")
                            time.sleep(0.1)
                            res_a = (server.job_store.load("job-a-187") or {}).get("result") or {}
                            res_b = (server.job_store.load("job-b-187") or {}).get("result") or {}
                            self.assertEqual(res_a.get("progress_text"), "text-A")
                            self.assertNotIn("progress_text", res_b)
                    except Exception as exc:
                        errors.append(exc)

                def work_b():
                    try:
                        self.assertTrue(entered_a.wait(timeout=10))
                        with server._bind_progress("job-b-187"):
                            cb = server.authoring_runner.progress_callback
                            self.assertIsNotNone(cb)
                            assert cb is not None
                            cb("text-B")
                    except Exception as exc:
                        errors.append(exc)

                ta = threading.Thread(target=work_a)
                tb = threading.Thread(target=work_b)
                ta.start()
                tb.start()
                ta.join(timeout=10)
                tb.join(timeout=10)
                self.assertFalse(ta.is_alive())
                self.assertFalse(tb.is_alive())
                self.assertEqual(errors, [])
                final_a = (server.job_store.load("job-a-187") or {}).get("result") or {}
                final_b = (server.job_store.load("job-b-187") or {}).get("result") or {}
                self.assertEqual(final_a.get("progress_text"), "text-A")
                self.assertEqual(final_b.get("progress_text"), "text-B")
            finally:
                server.job_runner.close(timeout=5.0)
                server.server_close()


class TestMinutesQueueContinuation187(unittest.TestCase):
    """Exercise the real minutes job with deterministic lane and shutdown gates."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = RecordingServer(
            "127.0.0.1", 0, Path(self.tmp.name),
            authoring_runner=SimpleNamespace(), bind=False,
        )
        self.addCleanup(self.server.server_close)
        self.session = self.server.session_manager.create_session(title="Demo queue handoff")
        self.session.add_note(seconds=5, text="Review the synthetic demo schedule.")
        self.session.stop(duration_seconds=120)
        # Stub expensive boundaries, keeping run_minutes_job and its authoring
        # phase, job persistence, session ownership and queue views real.
        for method in ("check_session_audio", "_hold_for_low_transcript", "_watch_transcribe_progress"):
            patcher = unittest.mock.patch.object(self.server, method, return_value=False)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = unittest.mock.patch(
            "realminute.recording.trigger_meeting_pipeline_integration",
            return_value={"review_stage": "review_pending"},
        )
        self.pipeline = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = unittest.mock.patch("realminute.recording.transcribe_timeout_for", return_value=600)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.server.shutdown)

    def _minutes_factory(self, job_id):
        return lambda: self.server.run_minutes_job(
            job_id, self.session.session_id, False, None, None,
            reuse_transcript=False,
        )

    def test_handoff_wait_is_active_visible_and_joins_duplicate_submission(self):
        from realminute import web
        from realminute.job import SessionLock

        runner = self.server.job_runner
        store = self.server.job_store
        author_started = threading.Event()
        release_author = threading.Event()
        handed_off = threading.Event()
        transcribe_free = threading.Event()
        original_handoff = runner.handoff_to_lane

        def busy_author(job_id):
            def run():
                author_started.set()
                if not release_author.wait(timeout=10):
                    raise AssertionError("Author gate was not released")
                store.update(job_id, stage="review_pending")
            return run

        def handoff(*args):
            result = original_handoff(*args)
            handed_off.set()
            return result

        def next_transcription(job_id):
            def run():
                store.update(job_id, stage="review_pending")
                transcribe_free.set()
            return run

        with MockTranscription(), unittest.mock.patch.object(runner, "handoff_to_lane", side_effect=handoff):
            try:
                runner.submit("demo-busy-author", "minutes", {"kind": "revise"}, busy_author)
                self.assertTrue(author_started.wait(timeout=5))
                record, _ = runner.submit(
                    self.session.session_id, "minutes", {"reuse_transcript": False}, self._minutes_factory,
                )
                self.assertTrue(handed_off.wait(timeout=5))
                # A subsequent job proves the upstream worker finished its
                # cleanup, without guessing how long a handoff takes.
                runner.submit("demo-next-transcription", "minutes", {}, next_transcription)
                self.assertTrue(transcribe_free.wait(timeout=5))
                job_id = record["job_id"]
                waiting = store.load(job_id)
                self.assertEqual(waiting["stage"], "queued")
                self.assertNotIn("transcribed", [entry["stage"] for entry in waiting["stages"]])
                self.assertEqual(store.find_active(self.session.session_id, "minutes")["job_id"], job_id)
                self.assertEqual(self.session.transcribe_status, "completed")
                self.assertEqual(self.pipeline.call_count, 0)

                handler = web.MeetingsHandlerMixin()
                handler.command = "GET"
                handler._meet_backend_or_503 = lambda: self.server
                responses = []
                handler._write_json = lambda status, body: responses.append(body)
                queue_info = handler._meet_active_queue(self.server, self.session.session_id)
                self.assertEqual((queue_info["lane"], queue_info["position"], queue_info["stage"]),
                                 ("author", 1, "queued"))
                payload = handler._meet_job_payload(self.server, waiting)
                self.assertEqual((payload["job"]["stage"], payload["job"]["queue_lane"],
                                  payload["job"]["queue_position"]), ("queued", "author", 1))
                handler._handle_meet_recovery_status({"session_id": [self.session.session_id]})
                self.assertEqual((responses[-1]["phase"], responses[-1]["action"],
                                  responses[-1]["job_id"]), ("queued", "wait", job_id))
                self.assertEqual(responses[-1]["queue"]["position"], 1)

                duplicate, is_new = runner.submit(
                    self.session.session_id, "minutes", {"reuse_transcript": False},
                    lambda jid: self.fail("Duplicate submission created another execution"),
                )
                self.assertFalse(is_new)
                self.assertEqual(duplicate["job_id"], job_id)
                lock = SessionLock(self.session.session_dir / "job.lock")
                self.addCleanup(lock.release)
                self.assertFalse(lock.acquire(), "Queued authoring must retain the session lock")
                release_author.set()
                runner.close(timeout=5)
                self.assertEqual(store.load(job_id)["stage"], "review_pending")
                self.assertEqual(self.pipeline.call_count, 1)
                self.assertIsNone(runner.queue_info(job_id))
                self.assertTrue(lock.acquire(), "Finished authoring must release the session lock")
                lock.release()
            finally:
                release_author.set()
                runner.close(timeout=5)

    def test_pending_replacement_before_handoff_does_not_strand_author_lane(self):
        from realminute.job import SessionLock

        runner = self.server.job_runner
        store = self.server.job_store
        busy = self.server.session_manager.create_session(title="Demo busy author")
        other = self.server.session_manager.create_session(title="Demo next author")
        for session in (self.session, busy, other):
            session.audio_path.write_bytes(b"synthetic audio")
        for session in (busy, other):
            session.add_note(seconds=5, text="Review the synthetic demo schedule.")
            session.stop(duration_seconds=120)
        busy_started = threading.Event()
        release_busy = threading.Event()
        before_handoff = threading.Event()
        allow_handoff = threading.Event()
        handoff_returned = threading.Event()
        original_returned = threading.Event()
        upstream_free = threading.Event()
        replacement_authored = threading.Event()
        other_authored = threading.Event()
        published = threading.Event()
        original_handoff = runner.handoff_to_lane
        handoffs = {}

        def author(**kwargs):
            session = kwargs["session"]
            if session.session_id == busy.session_id:
                busy_started.set()
                if not release_busy.wait(timeout=30):
                    raise AssertionError("Busy author was not released")
            elif session.session_id == self.session.session_id:
                replacement_authored.set()
            elif session.session_id == other.session_id:
                other_authored.set()
            return {"review_stage": "review_pending"}

        def handoff(job_id, session_id, target_lane, fn):
            if session_id == self.session.session_id and runner._job_lane.get(job_id) == "transcribe":
                # This gate is after the real pipeline's final cancellation
                # check, while the unrelated author still owns its worker.
                before_handoff.set()
                if not allow_handoff.wait(timeout=30):
                    raise AssertionError("Original handoff was not released")
                result = original_handoff(job_id, session_id, target_lane, fn)
                handoffs[job_id] = result
                handoff_returned.set()
                return result
            return original_handoff(job_id, session_id, target_lane, fn)

        def minutes_factory(session):
            def factory(job_id):
                def run():
                    try:
                        self.server.run_minutes_job(
                            job_id, session.session_id, False, None, None,
                            reuse_transcript=False,
                        )
                    finally:
                        if session is self.session:
                            original_returned.set()
                return run
            return factory

        def checkpoint(job_id):
            def run():
                store.update(job_id, stage="done")
                upstream_free.set()
            return run

        def publish(job_id):
            def run():
                lock = SessionLock(self.session.session_dir / "job.lock")
                try:
                    if not lock.acquire():
                        raise AssertionError("Publishing inherited a leaked file lock")
                    store.update(job_id, stage="done")
                    published.set()
                finally:
                    lock.release()
            return run

        self.pipeline.side_effect = author
        original = None
        with MockTranscription(), unittest.mock.patch.object(runner, "handoff_to_lane", side_effect=handoff):
            try:
                busy_job, _ = runner.submit(busy.session_id, "minutes", {}, minutes_factory(busy))
                self.assertTrue(busy_started.wait(timeout=5))
                original, _ = runner.submit(
                    self.session.session_id, "minutes", {}, minutes_factory(self.session),
                )
                self.assertTrue(before_handoff.wait(timeout=5))
                self.assertTrue(self.server._verified_transcript_available(self.session))
                cancelled = self.server.cancel_minutes_job(self.session.session_id)
                self.assertTrue(cancelled["ok"], cancelled)
                self.assertEqual(cancelled["job_id"], original["job_id"])
                marker = store.load(original["job_id"])["result"]["cancelled"]

                # Use the real resubmission endpoint and receipt verifier so
                # routing the replacement to author is part of the regression.
                status, response = _post_meet_transcribe(
                    self.server, self.session.session_id, reuse_transcript=True)
                self.assertEqual(status, 202)
                self.assertTrue(response["is_new"])
                replacement_id = response["job_id"]
                self.assertNotEqual(replacement_id, original["job_id"])
                self.assertTrue(store.load(replacement_id)["request"]["transcription_free"])
                self.assertEqual(store.load(replacement_id)["stage"], "queued")
                info = runner.queue_info(replacement_id)
                self.assertEqual((info["lane"], info["position"], info["ahead"]), ("author", 1, 1))
                self.assertNotIn(replacement_id, runner._session_blocked)
                with runner._lock:
                    self.assertEqual(runner._running["author"], busy_job["job_id"])
                    self.assertIn(replacement_id, runner._pending["author"])
                    self.assertIn(self.session.session_id, runner._sessions_running)
                _, again = _post_meet_transcribe(
                    self.server, self.session.session_id, reuse_transcript=True)
                self.assertFalse(again["is_new"])
                self.assertEqual(again["job_id"], replacement_id)

                lock = SessionLock(self.session.session_dir / "job.lock")
                self.addCleanup(lock.release)
                self.assertFalse(lock.acquire(), "Original must retain its file lock until it finishes")
                allow_handoff.set()
                self.assertTrue(handoff_returned.wait(timeout=5))
                self.assertFalse(handoffs[original["job_id"]])
                # A later transcription proves all upstream worker cleanup
                # finished before releasing B; shutdown is not the escape.
                runner.submit("demo-upstream-checkpoint", "minutes", {}, checkpoint)
                self.assertTrue(upstream_free.wait(timeout=5))
                self.assertFalse(release_busy.is_set())
                self.assertFalse(replacement_authored.is_set())
                self.assertEqual(store.load(original["job_id"])["stage"], "cancelled")
                self.assertEqual(store.load(original["job_id"])["result"]["cancelled"], marker)
                self.assertNotIn(self.session.session_id, runner._sessions_running)
                self.assertTrue(lock.acquire(), "Inline cancellation must release the original file lock")
                lock.release()

                # The following meeting goes through transcription and queues
                # its real authoring continuation behind the replacement.
                other_job, _ = runner.submit(other.session_id, "minutes", {}, minutes_factory(other))
                publication, _ = runner.submit(self.session.session_id, "ingest", {}, publish)
                release_busy.set()
                self.assertTrue(replacement_authored.wait(timeout=5), "Replacement authoring was stranded")
                self.assertTrue(other_authored.wait(timeout=5), "Another meeting's authoring was stranded")
                self.assertTrue(published.wait(timeout=5), "Same-session publishing was stranded")
                runner.close(timeout=5)
                self.assertEqual(store.load(replacement_id)["stage"], "review_pending")
                self.assertTrue(store.load(replacement_id)["result"]["transcript_reused"])
                self.assertEqual(store.load(other_job["job_id"])["stage"], "review_pending")
                self.assertEqual(store.load(publication["job_id"])["stage"], "done")
                self.assertEqual(store.load(original["job_id"])["stage"], "cancelled")
                self.assertEqual(self.pipeline.call_count, 3)
                self.assertTrue(lock.acquire(), "Completion must release every file lock")
                lock.release()
                self.assertEqual(runner._sessions_running, set())
                self.assertEqual(runner._handoff_takeover, set())
                self.assertEqual(runner._handed_off, set())
                self.assertEqual(runner._job_lane, {})
                for thread in runner._threads.values():
                    self.assertFalse(thread.is_alive())
            finally:
                allow_handoff.set()
                release_busy.set()
                if original is not None and original_returned.wait(timeout=5):
                    # Unwind the broken ordering after an assertion failure,
                    # so a regression cannot leave daemon workers waiting.
                    if handoffs.get(original["job_id"]):
                        with runner._lock:
                            runner._sessions_running.discard(self.session.session_id)
                runner.close(timeout=5)

    def test_close_during_transcription_finishes_inline_and_releases_publish(self):
        from realminute.job import SessionLock

        runner = self.server.job_runner
        store = self.server.job_store
        transcribing = threading.Event()
        release_transcription = threading.Event()
        authoring = threading.Event()
        release_authoring = threading.Event()
        published = threading.Event()
        closing = threading.Event()
        author_threads = []
        original_stop_author = runner._queues["author"].put_nowait

        def stop_author(item):
            original_stop_author(item)
            closing.set()

        def transcribe(argv, **kwargs):
            transcribing.set()
            if not release_transcription.wait(timeout=10):
                raise AssertionError("Transcription gate was not released")
            return MockTranscription.run(argv, **kwargs)

        def author(**kwargs):
            author_threads.append(threading.current_thread().name)
            authoring.set()
            if not release_authoring.wait(timeout=10):
                raise AssertionError("Authoring gate was not released")
            return {"review_stage": "review_pending"}

        def publish(job_id):
            def run():
                store.update(job_id, stage="done")
                published.set()
            return run

        self.pipeline.side_effect = author
        closer = threading.Thread(target=runner.close, kwargs={"timeout": 10})
        with (MockTranscription(),
              unittest.mock.patch("realminute.recording.subprocess.run", side_effect=transcribe),
              unittest.mock.patch.object(runner._queues["author"], "put_nowait", side_effect=stop_author)):
            try:
                record, _ = runner.submit(self.session.session_id, "minutes", {}, self._minutes_factory)
                self.assertTrue(transcribing.wait(timeout=5))
                publication, _ = runner.submit(self.session.session_id, "ingest", {}, publish)
                closer.start()
                self.assertTrue(closing.wait(timeout=5))
                # Ensure the empty author lane has consumed its sentinel before
                # transcription finishes: the previously stranded ordering.
                runner._threads["author"].join(timeout=5)
                self.assertFalse(runner._threads["author"].is_alive())
                release_transcription.set()
                self.assertTrue(authoring.wait(timeout=5), "Shutdown stranded the authoring continuation")
                self.assertEqual(author_threads, ["minutes-job-worker-transcribe"])
                self.assertEqual(list(runner._pending["author"]), [])
                self.assertFalse(published.is_set(), "Publishing overlapped the same session's authoring")
                lock = SessionLock(self.session.session_dir / "job.lock")
                self.addCleanup(lock.release)
                self.assertFalse(lock.acquire())
                release_authoring.set()
                closer.join(timeout=5)
                self.assertFalse(closer.is_alive(), "close did not finish after transcription and authoring")
                for thread in runner._threads.values():
                    thread.join(timeout=5)
                    self.assertFalse(thread.is_alive())
                self.assertTrue(published.is_set())
                self.assertEqual(store.load(record["job_id"])["stage"], "review_pending")
                self.assertEqual(store.load(publication["job_id"])["stage"], "done")
                self.assertEqual(self.pipeline.call_count, 1)
                self.assertIsNone(runner.queue_info(record["job_id"]))
                self.assertNotIn(self.session.session_id, runner._sessions_running)
                self.assertTrue(lock.acquire(), "Shutdown retained a completed session's file lock")
                lock.release()
            finally:
                release_transcription.set()
                release_authoring.set()
                if closer.ident is not None:
                    closer.join(timeout=5)
                runner.close(timeout=5)


class TestRecordingIssues(unittest.TestCase):
    """#217 녹음 문제 기록: 시간 구간·원인 판정·수용·영속."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mgr = SessionManager(base_dir=Path(tmp.name))

    def test_compact_loss_report_is_complete_bounded_and_strict(self):
        import base64
        from realminute.recording import unrecoverable_chunk_seqs
        bits = bytes([0x55]) * 12500
        encoded = base64.b64encode(bits).decode("ascii")
        body = {"unrecoverable_bitmap": encoded}
        self.assertLess(len(json.dumps(body)), 64 * 1024)
        self.assertEqual(unrecoverable_chunk_seqs(body), list(range(0, 100000, 2)))
        for invalid in (None, True, "", "!!!", "é", "A" * 16672):
            with self.subTest(invalid=str(invalid)[:10]), self.assertRaises(ValueError):
                unrecoverable_chunk_seqs({"unrecoverable_bitmap": invalid})
        with self.assertRaises(ValueError):
            unrecoverable_chunk_seqs({**body, "unrecoverable_chunks": [1]})

    def test_real_webm_survives_an_interior_gap_and_uses_the_actual_media_reader(self):
        from realminute.recording import gap_audio_usable
        from realminute.transcribe import resolve_audio_duration_sec
        session = self.mgr.create_session(title="Demo usable surviving media")
        media = synthetic_webm_chunks(3)
        for seq in (0, 2):
            session.append_chunk_checked(media[seq], seq=seq)
        session.set_expected_chunks(3, 3)
        gate = session.stop(check_chunks=True, gap_ack=[1])
        self.assertTrue(gate["ok"], gate)
        self.assertEqual(session.effective_audio_path().read_bytes(), media[0] + media[2])
        self.assertEqual(session.audio_path.read_bytes(), media[0])
        self.assertTrue(gap_audio_usable(session.effective_audio_path()))
        self.assertGreater(resolve_audio_duration_sec(session.effective_audio_path()), 0)
        meta = json.loads(session.meta_path.read_text())
        self.assertEqual(meta["audio_gap_ack"]["media_sha256"], meta["audio_gap_ack"]["audio_sha256"])

    def test_checked_gap_stop_repairs_missing_changed_and_undecodable_copies(self):
        import hashlib
        for damage in ("missing", "changed", "legacy-undecodable"):
            with self.subTest(damage=damage):
                session = self.mgr.create_session(title="Demo checked gap copy repair")
                media = synthetic_webm_chunks(3)
                for seq in (0, 2):
                    session.append_chunk_checked(media[seq], seq=seq)
                session.set_expected_chunks(3, 3)
                self.assertTrue(session.stop(duration_seconds=120.0, check_chunks=True, gap_ack=[1])["ok"])
                stopped_at = session.stopped_at
                if damage == "missing":
                    session.gap_audio_path.unlink()
                else:
                    bad = b"synthetic undecodable gap copy"
                    session.gap_audio_path.write_bytes(bad)
                    if damage == "legacy-undecodable":
                        session.audio_gap_ack["audio_sha256"] = hashlib.sha256(bad).hexdigest()
                        session.audio_gap_ack.pop("media_sha256")
                self.assertFalse(session.verify_effective_audio()["ok"])
                gate = session.stop(duration_seconds=120.0, check_chunks=True, gap_ack=[1])
                self.assertTrue(gate["ok"], gate)
                self.assertTrue(session.verify_effective_audio()["ok"])
                self.assertEqual(session.effective_audio_path().read_bytes(), media[0] + media[2])
                self.assertEqual(session.stopped_at, stopped_at)
                self.assertEqual(session.duration_seconds, 120.0)
                meta = json.loads(session.meta_path.read_text())
                self.assertEqual(meta["audio_gap_ack"]["media_sha256"],
                                 hashlib.sha256(media[0] + media[2]).hexdigest())

    def test_placeholder_audio_and_legacy_hash_only_copies_are_not_certified(self):
        import hashlib
        session = self.mgr.create_session(title="Demo unreadable surviving media")
        for seq in (0, 2):
            session.append_chunk_checked(b"synthetic placeholder", seq=seq)
        session.set_expected_chunks(3, 3)
        gate = session.stop(check_chunks=True, gap_ack=[1])
        self.assertFalse(gate["ok"], gate)
        self.assertEqual(gate["block"], "gap-unusable")
        self.assertEqual(session.status, "recording")
        self.assertEqual(session.audio_gap_ack, {})
        self.assertFalse(session.gap_audio_path.exists())
        bad = b"synthetic legacy placeholder"
        session.gap_audio_path.write_bytes(bad)
        session.audio_gap_ack = {"missing": [1], "receipt_count": 2,
                                 "audio_sha256": hashlib.sha256(bad).hexdigest()}
        self.assertFalse(session.verify_effective_audio()["ok"])

    def test_missing_ranges_group_into_hhmmss(self):
        from realminute.recording import missing_time_ranges
        self.assertEqual(missing_time_ranges([10, 11, 12, 13, 14, 15]),
                         [["00:00:10", "00:00:16"]])
        self.assertEqual(missing_time_ranges([750, 751, 752, 845]),
                         [["00:12:30", "00:12:33"], ["00:14:05", "00:14:06"]])
        self.assertEqual(missing_time_ranges([]), [])

    def test_cause_prefers_device_evidence_else_unknown(self):
        from realminute.recording import audio_gap_cause
        kind, label, _ = audio_gap_cause(
            [10, 11], {"send_failures": [10, 11, 99]})
        self.assertEqual(kind, "network")
        self.assertIn("네트워크", label)
        kind, label, _ = audio_gap_cause([10, 11], {"device_offline": True})
        self.assertEqual(kind, "network")
        kind, label, _ = audio_gap_cause([10, 11], {"tab_closed": True})
        self.assertEqual(kind, "device")
        kind, _, _ = audio_gap_cause(
            [10, 11], {}, mic_events=[{"sec": 3.0, "kind": "ended"}])
        self.assertEqual(kind, "device")
        kind, _, _ = audio_gap_cause([10, 11], {}, rejected=[10, 40])
        self.assertEqual(kind, "server")
        kind, label, detail = audio_gap_cause([10, 11], {})
        self.assertEqual(kind, "unknown")
        self.assertIn("원인 미상", label)
        self.assertIn("원인을 알 수 없으나", detail)

    def test_clean_issues_drops_malformed(self):
        from realminute.recording import clean_recording_issues
        good = {"kind": "audio_gap", "label": "L", "detail": "D",
                "ranges": [["00:00:10", "00:00:16"]],
                "fallback": "F", "outcome": "partial", "at": "t"}
        self.assertEqual(clean_recording_issues([good]), [good])
        self.assertEqual(clean_recording_issues("nope"), [])
        for bad in (
                {**good, "kind": "bogus"},
                {**good, "outcome": "bogus"},
                {**good, "label": "  "},
                {**good, "ranges": [["00:00:10"]]},
                {**good, "ranges": "00:00:10"},
                "text",
        ):
            self.assertEqual(clean_recording_issues([bad]), [], bad)

    def test_accept_is_idempotent_and_persists(self):
        session = self.mgr.create_session(title="수용 거듭", project="테스트")
        for i in list(range(4)) + [6, 7]:
            session.append_chunk_checked(synthetic_webm_chunks()[i], seq=i)
        first = session.accept_audio_gaps([5], {"tab_closed": True})
        self.assertEqual(first["kind"], "audio_gap")
        self.assertEqual(first["ranges"], [["00:00:05", "00:00:06"]])
        self.assertEqual(first["label"], "녹음 일부 빠짐")
        self.assertTrue(first["detail"].startswith("녹음되지 않은 구간: 중간 1곳 1초."), first["detail"])
        self.assertIn("탭이 닫혀", first["detail"])
        second = session.accept_audio_gaps([5], {"tab_closed": True})
        self.assertEqual(second, first)
        self.assertEqual(len(session.recording_issues), 1)
        self.assertEqual(session.audio_gap_ack["missing"], [5])
        meta = json.loads(session.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(len(meta["recording_issues"]), 1)
        reloaded = self.mgr._load_session_dir(session.session_dir)
        self.assertEqual(len(reloaded.recording_issues), 1)
        self.assertEqual(reloaded.to_dict()["recording_issues"][0]["kind"], "audio_gap")
        self.assertEqual(session_meeting_meta(session)["recording_issues"][0]["kind"],
                         "audio_gap")

    def test_accept_with_gaps_allows_client_overwrite_of_auto_total(self):
        session = self.mgr.create_session(title="자동 뒤 확정", project="테스트")
        session.append_chunk_checked(synthetic_webm_chunks()[0], seq=0)
        session.expected_chunks = 1
        session.expected_source = "auto"
        self.assertFalse(session.set_expected_chunks(3, 3, "client"))
        session.accept_audio_gaps([1, 2], {})
        self.assertTrue(session.set_expected_chunks(3, 3, "client", accept_gaps=True))
        self.assertEqual((session.expected_chunks, session.expected_source), (3, "client"))

    def test_gap_fill_recovers_only_accepted_seqs_before_transcript(self):
        session = self.mgr.create_session(title="늦은 메우기", project="테스트")
        for i in [0, 2]:
            session.append_chunk_checked(synthetic_webm_chunks()[i], seq=i)
        session.expected_chunks = 3
        session.expected_source = "client"
        session.accept_audio_gaps([1], {})
        session.stop(duration_seconds=3.0)
        res = session.append_chunk_checked(synthetic_webm_chunks()[1], seq=1,
                                           recover_auto_stop=True)
        self.assertTrue(res.get("recovered"), res)
        self.assertEqual(session.chunk_gate()["missing"], [])
        other = self.mgr.create_session(title="늦은 거부", project="테스트")
        other.append_chunk_checked(synthetic_webm_chunks()[0], seq=0)
        other.stop(duration_seconds=1.0)
        res = other.append_chunk_checked(synthetic_webm_chunks()[1], seq=1,
                                         recover_auto_stop=True)
        self.assertTrue(res.get("stopped"), res)
        self.assertFalse(res.get("recovered"), res)

    def test_rendered_minutes_note_lists_ranges_only(self):
        from realminute.recording import recording_state_lines
        note = "\n".join(recording_state_lines([{
            "kind": "audio_gap", "label": "녹음 일부 빠짐 · 네트워크 끊김",
            "detail": "네트워크가 끊겨 10–15번 조각이 서버에 도착하지 않아 빠진 채로 작성합니다.",
            "ranges": [["00:00:10", "00:00:16"]],
            "fallback": "이어보내기 재시도 후 빠진 구간을 제외하고 계속",
            "outcome": "partial", "at": "t"}]))
        self.assertTrue(note.startswith("- 녹음 일부 빠짐 · 네트워크 끊김. 네트워크가"))
        self.assertIn("00:00:10–00:00:16", note)


if __name__ == "__main__":
    unittest.main()


class TestCancelledModelWait187(unittest.TestCase):
    """Cancellation during the paid-model wait must stop every author runner."""

    def test_cancel_during_model_wait_skips_author_and_releases_ownership(self):
        from realminute import job, recording
        from realminute.job import SessionLock

        for author_model, shared_callback in (("opus", False), ("opus", True), ("spark", False)):
            with self.subTest(author_model=author_model, shared_callback=shared_callback), tempfile.TemporaryDirectory() as tmp:
                default_runner = SimpleNamespace(
                    run=unittest.mock.Mock(return_value={"ok": False, "error": "Synthetic author boundary"}),
                    _progress_local=threading.local(),
                )
                if shared_callback:
                    del default_runner._progress_local
                    default_runner.progress_callback = None
                server = RecordingServer(
                    "127.0.0.1", 0, Path(tmp), authoring_runner=default_runner, bind=False,
                )
                runner, store = server.job_runner, server.job_store
                session = server.session_manager.create_session(
                    title="Demo cancelled model wait", author_model=author_model,
                )
                session.add_note(seconds=5, text="Review the synthetic demo schedule.")
                session.stop(duration_seconds=120)
                holder_entered = threading.Event()
                release_holder = threading.Event()
                model_waiting = threading.Event()
                upstream_free = threading.Event()
                next_author_done = threading.Event()
                same_session_published = threading.Event()
                real_paid_call = job.call_paid_model
                real_model_lock = job.PAID_MODEL_LOCK

                class ObservedModelLock:
                    def acquire(self, *args, **kwargs):
                        if threading.current_thread().name == "minutes-job-worker-author":
                            # Observe the acquisition attempt, after any
                            # misplaced pre-lock cancellation check would run.
                            model_waiting.set()
                        return real_model_lock.acquire(*args, **kwargs)

                    def release(self):
                        real_model_lock.release()

                    def __enter__(self):
                        self.acquire()
                        return self

                    def __exit__(self, *exc):
                        self.release()

                observed_lock = ObservedModelLock()

                def hold_model():
                    holder_entered.set()
                    if not release_holder.wait(timeout=30):
                        raise AssertionError("Model holder was not released")

                def publisher(job_id):
                    def run():
                        real_paid_call(hold_model)
                        store.update(job_id, stage="done")
                    return run

                def checkpoint(event, *, check_file_lock=False):
                    def factory(job_id):
                        def run():
                            lock = SessionLock(session.session_dir / "job.lock")
                            try:
                                if check_file_lock and not lock.acquire():
                                    raise AssertionError("Cancelled author retained its file lock")
                                real_paid_call(lambda: None)
                                store.update(job_id, stage="done")
                                event.set()
                            finally:
                                lock.release()
                        return run
                    return factory

                def upstream_checkpoint(job_id):
                    def run():
                        store.update(job_id, stage="done")
                        upstream_free.set()
                    return run

                with (MockTranscription(),
                      unittest.mock.patch.object(server, "check_session_audio", return_value=False),
                      unittest.mock.patch.object(server, "_hold_for_low_transcript", return_value=False),
                      unittest.mock.patch.object(server, "_watch_transcribe_progress", return_value=False),
                      unittest.mock.patch.object(recording, "transcribe_timeout_for", return_value=600),
                      unittest.mock.patch.object(recording, "resolve_canonical_meeting_paths", return_value={
                          "raw_bundle_path": Path(tmp) / "raw" / "bundle.md",
                          "wiki_minutes_path": Path(tmp) / "wiki" / "minutes.md",
                      }),
                      unittest.mock.patch.object(job, "PAID_MODEL_LOCK", observed_lock),
                      unittest.mock.patch.object(recording, "PAID_MODEL_LOCK", observed_lock),
                      unittest.mock.patch.object(job.ClaudeAuthoringAdapter, "run", return_value={
                          "ok": False, "error": "Synthetic Opus boundary",
                      }) as opus_call):
                    try:
                        holder, _ = runner.submit("demo-model-holder", "ingest", {}, publisher)
                        self.assertTrue(holder_entered.wait(timeout=5))
                        record, _ = runner.submit(
                            session.session_id, "minutes", {},
                            lambda job_id: lambda: server.run_minutes_job(
                                job_id, session.session_id, False, None, None, reuse_transcript=False,
                            ),
                        )
                        self.assertTrue(model_waiting.wait(timeout=5))
                        runner.submit("demo-upstream-free", "minutes", {}, upstream_checkpoint)
                        self.assertTrue(upstream_free.wait(timeout=5))
                        job_id = record["job_id"]
                        self.assertEqual(store.load(job_id)["stage"], "authoring")
                        self.assertEqual(runner.queue_info(job_id)["lane"], "author")
                        self.assertIn(session.session_id, runner._sessions_running)
                        attempts = store.load(job_id)["attempts"]
                        receipt = dict(session.last_transcript_receipt)
                        self.assertTrue(receipt)
                        lock = SessionLock(session.session_dir / "job.lock")
                        self.assertFalse(lock.acquire(), "Waiting author must retain its file lock")
                        lock.release()
                        default_runner.run.assert_not_called()
                        opus_call.assert_not_called()

                        cancelled = server.cancel_minutes_job(session.session_id)
                        self.assertTrue(cancelled["ok"], cancelled)
                        marker = store.load(job_id)["result"]["cancelled"]
                        self.assertFalse(release_holder.is_set())
                        runner.submit("demo-next-author", "minutes", {"kind": "revise"},
                                      checkpoint(next_author_done))
                        runner.submit(session.session_id, "ingest", {},
                                      checkpoint(same_session_published, check_file_lock=True))
                        release_holder.set()
                        # Both must finish before shutdown, so close's inline
                        # fallback cannot hide retained ownership or a lock.
                        self.assertTrue(next_author_done.wait(timeout=5))
                        self.assertTrue(same_session_published.wait(timeout=5))
                        runner.close(timeout=5)
                        default_runner.run.assert_not_called()
                        opus_call.assert_not_called()
                        self.assertEqual(store.load(holder["job_id"])["stage"], "done")
                        self.assertEqual(store.load(job_id)["stage"], "cancelled")
                        self.assertEqual(store.load(job_id)["result"]["cancelled"], marker)
                        self.assertEqual(store.load(job_id)["attempts"], attempts)
                        self.assertEqual(session.review_stage, "cancelled")
                        self.assertEqual(session.last_transcript_receipt, receipt)
                        self.assertFalse((session.session_dir / "minutes" / "index.json").exists())
                        self.assertIsNone(runner.queue_info(job_id))
                        self.assertEqual(runner._sessions_running, set())
                        self.assertEqual(runner._handoff_takeover, set())
                        self.assertEqual(runner._handed_off, set())
                        self.assertEqual(runner._job_lane, {})
                        if shared_callback:
                            self.assertIsNone(default_runner.progress_callback)
                        for thread in runner._threads.values():
                            self.assertFalse(thread.is_alive())
                    finally:
                        release_holder.set()
                        server.shutdown()
                        server.server_close()


class TestCancelledHandoffContinuation187(unittest.TestCase):
    """A job cancelled while waiting in the author lane must stay cancelled."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = RecordingServer(
            "127.0.0.1", 0, Path(self.tmp.name),
            authoring_runner=SimpleNamespace(), bind=False,
        )
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.session = self.server.session_manager.create_session(title="Demo cancelled handoff")
        self.session.add_note(seconds=5, text="Review the synthetic demo schedule.")
        self.session.stop(duration_seconds=120)

    def test_cancel_while_waiting_skips_density_prompt_and_authoring(self):
        runner = self.server.job_runner
        store = self.server.job_store
        author_started = threading.Event()
        release_author = threading.Event()
        handed_off = threading.Event()
        original_handoff = runner.handoff_to_lane

        def busy_author(job_id):
            def run():
                author_started.set()
                if not release_author.wait(timeout=10):
                    raise AssertionError("Author gate was not released")
                store.update(job_id, stage="review_pending")
            return run

        def handoff(*args):
            result = original_handoff(*args)
            handed_off.set()
            return result

        def low_density(job_id, session):
            session.review_stage = "transcript_low"
            session._save_metadata()
            return True

        with (MockTranscription(),
              unittest.mock.patch.object(self.server, "check_session_audio", return_value=False),
              unittest.mock.patch.object(self.server, "_watch_transcribe_progress", return_value=False),
              unittest.mock.patch.object(self.server, "_hold_for_low_transcript",
                                         side_effect=low_density) as hold,
              unittest.mock.patch("realminute.recording.trigger_meeting_pipeline_integration",
                                  return_value={"review_stage": "review_pending"}) as pipeline,
              unittest.mock.patch("realminute.recording.transcribe_timeout_for", return_value=600),
              unittest.mock.patch.object(runner, "handoff_to_lane", side_effect=handoff)):
            try:
                runner.submit("demo-busy-author", "minutes", {"kind": "revise"}, busy_author)
                self.assertTrue(author_started.wait(timeout=5))
                record, _ = runner.submit(
                    self.session.session_id, "minutes", {"reuse_transcript": False},
                    lambda job_id: (lambda: self.server.run_minutes_job(
                        job_id, self.session.session_id, False, None, None,
                        reuse_transcript=False)),
                )
                self.assertTrue(handed_off.wait(timeout=5))
                job_id = record["job_id"]
                store.update(job_id, stage="cancelled")
                release_author.set()
                runner.close(timeout=5)
                self.assertEqual(store.load(job_id)["stage"], "cancelled")
                hold.assert_not_called()
                pipeline.assert_not_called()
                self.assertNotEqual(getattr(self.session, "review_stage", ""), "transcript_low")
                self.assertNotIn(self.session.session_id, runner._sessions_running)
                from realminute.job import SessionLock

                lock = SessionLock(self.session.session_dir / "job.lock")
                try:
                    self.assertTrue(lock.acquire(), "Cancelled continuation leaked its inherited file lock")
                finally:
                    lock.release()
                self.assertEqual(store.load(job_id)["attempts"], 1)
                self.assertNotIn("running", [entry["stage"] for entry in store.load(job_id)["stages"][2:]])
                self.assertEqual(runner._handoff_takeover, set())
                self.assertEqual(runner._handed_off, set())
                for thread in runner._threads.values():
                    self.assertFalse(thread.is_alive())
            finally:
                release_author.set()
                runner.close(timeout=5)


def _pid_gone(pid: int, wait: float = 5.0) -> bool:
    """프로세스가 사라졌거나 좀비(종료됨)이면 True."""
    end = time.time() + wait
    while time.time() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            if Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] == "Z":
                return True
        except OSError:
            return True
        time.sleep(0.1)
    return False


class TestReliableJobCancel(unittest.TestCase):
    """#305·#306: 작업 취소가 대기·전사·작성 어느 단계에서도 확실히 끝난다."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _server(self, runner=None):
        return RecordingServer("127.0.0.1", 0, self.base_dir,
                               authoring_runner=runner if runner is not None else object(),
                               bind=False)

    def _live_session(self, server, title="취소안정회의"):
        session = server.session_manager.create_session(title=title, project="IKCA")
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)
        return session

    # --- 프로세스 실행 도우미 ---------------------------------------
    def test_run_cancellable_terminates_process_group_on_cancel(self):
        import sys
        import realminute.recording as rec
        scratch = Path(tempfile.mkdtemp(dir=self.temp_dir.name))
        pid_file = scratch / "child.pid"
        code = (
            "import subprocess,sys,time;"
            "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']);"
            f"open({str(pid_file)!r},'w').write(str(c.pid));time.sleep(120)"
        )
        flag = {"cancel": False}
        timer = threading.Timer(1.5, lambda: flag.update(cancel=True))
        timer.start()
        t0 = time.time()
        with self.assertRaises(rec.TranscribeCancelled):
            rec._run_cancellable([sys.executable, "-c", code], timeout=60,
                                 should_cancel=lambda: flag["cancel"], poll=0.2, grace=2.0)
        timer.cancel()
        self.assertLess(time.time() - t0, 15)
        self.assertTrue(pid_file.exists())
        self.assertTrue(_pid_gone(int(pid_file.read_text())), "자식 프로세스가 남음")

    def test_run_cancellable_returns_output_and_keeps_total_timeout(self):
        import sys
        import realminute.recording as rec
        done = rec._run_cancellable([sys.executable, "-c", "print('hi')"], timeout=30, poll=0.2)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "hi"))
        with self.assertRaises(subprocess.TimeoutExpired):
            rec._run_cancellable([sys.executable, "-c", "import time;time.sleep(60)"],
                                 timeout=1, poll=0.2, grace=1.0)

    def test_run_cancellable_stall_watchdog(self):
        import sys
        import realminute.recording as rec
        progress = Path(tempfile.mkdtemp(dir=self.temp_dir.name)) / "progress.json"
        code = f"import time;open({str(progress)!r},'w').write('{{\"done\":4,\"total\":5}}');time.sleep(120)"
        t0 = time.time()
        with self.assertRaises(rec.TranscribeStalled) as ctx:
            rec._run_cancellable([sys.executable, "-c", code], timeout=60,
                                 progress_path=progress, stall_sec=1, poll=0.2, grace=2.0)
        self.assertLess(time.time() - t0, 20)
        self.assertIn("멈춰", str(ctx.exception))
        self.assertIn("no progress", str(ctx.exception))

    def test_run_cancellable_no_stall_without_progress_file(self):
        import sys
        import realminute.recording as rec
        done = rec._run_cancellable(
            [sys.executable, "-c", "import time;time.sleep(1.5);print('ok')"], timeout=30,
            progress_path=Path(self.temp_dir.name) / "never.json", stall_sec=1, poll=0.2)
        self.assertEqual(done.returncode, 0)

    def test_stall_seconds_env(self):
        import realminute.recording as rec
        with unittest.mock.patch.dict(os.environ, {rec.TRANSCRIBE_STALL_ENV: "90"}):
            self.assertEqual(rec.transcribe_stall_seconds(), 90)
        with unittest.mock.patch.dict(os.environ, {rec.TRANSCRIBE_STALL_ENV: "0"}):
            self.assertEqual(rec.transcribe_stall_seconds(), 0)
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop(rec.TRANSCRIBE_STALL_ENV, None)
            self.assertEqual(rec.transcribe_stall_seconds(), 20 * 60)

    # --- 작업 단위 통합 ---------------------------------------------
    def _run_job_in_thread(self, server, job_id, session):
        worker = threading.Thread(
            target=server.run_minutes_job,
            args=(job_id, session.session_id, False, None, None),
            kwargs={"reuse_transcript": False}, daemon=True)
        worker.start()
        return worker

    def test_cancel_during_transcription_kills_the_subprocess(self):
        import sys
        import realminute.recording as rec
        server = self._server()
        try:
            session = self._live_session(server)
            pid_file = Path(tempfile.mkdtemp(dir=self.temp_dir.name)) / "tr.pid"
            code = f"import os,time;open({str(pid_file)!r},'w').write(str(os.getpid()));time.sleep(120)"
            server.job_store.create("cx_kill", session.session_id, "minutes", {})
            with unittest.mock.patch.object(rec, "transcribe_command",
                                            return_value=[sys.executable, "-c", code]):
                worker = self._run_job_in_thread(server, "cx_kill", session)
                end = time.time() + 30
                while not pid_file.exists() and time.time() < end:
                    time.sleep(0.1)
                self.assertTrue(pid_file.exists(), "transcribe subprocess never started")
                out = server.cancel_minutes_job(session.session_id)
                self.assertTrue(out["ok"], out)
                worker.join(timeout=30)
                self.assertFalse(worker.is_alive(), "worker still blocked after cancel")
            self.assertTrue(_pid_gone(int(pid_file.read_text())), "전사 프로세스가 남음")
            job = server.job_store.load("cx_kill")
            live = server.session_manager.get_session(session.session_id)
            self.assertEqual(job["stage"], "cancelled")
            self.assertEqual(live.review_stage, "cancelled")
            self.assertEqual(live.transcribe_status, "cancelled")
        finally:
            server.shutdown()

    def test_stalled_transcription_fails_the_job_with_clear_error(self):
        import sys
        import realminute.recording as rec
        server = self._server()
        try:
            session = self._live_session(server, "정체회의")
            code = (
                "import os,time;"
                f"open(os.environ[{rec.TRANSCRIBE_PROGRESS_ENV!r}],'w').write('{{\"done\":4,\"total\":5}}');"
                "time.sleep(120)"
            )
            server.job_store.create("cx_stall", session.session_id, "minutes", {})
            with unittest.mock.patch.object(rec, "transcribe_command",
                                            return_value=[sys.executable, "-c", code]), \
                    unittest.mock.patch.dict(os.environ, {rec.TRANSCRIBE_STALL_ENV: "1"}):
                worker = self._run_job_in_thread(server, "cx_stall", session)
                worker.join(timeout=60)
                self.assertFalse(worker.is_alive(), "stalled transcription was not stopped")
            job = server.job_store.load("cx_stall")
            self.assertEqual(job["stage"], "failed")
            self.assertIn("멈춰", job["error"])
            self.assertIn("no progress", job["error"])
            live = server.session_manager.get_session(session.session_id)
            self.assertEqual(live.transcribe_status, "failed")
            self.assertIsNone(server.job_store.find_active(session.session_id, "minutes"))
        finally:
            server.shutdown()

    def test_cancelled_while_queued_job_fn_bails_out(self):
        """#305: 대기 중 취소된 잡의 실행 함수가 늦게 불려도 전사·상태 변경을 하지 않는다."""
        import realminute.recording as rec
        server = self._server()
        try:
            session = self._live_session(server, "대기취소회의")
            server.job_store.create("cx_queued", session.session_id, "minutes", {})
            out = server.cancel_minutes_job(session.session_id)
            self.assertTrue(out["ok"], out)
            before = server.session_manager.get_session(session.session_id)
            status_before = before.transcribe_status
            with unittest.mock.patch.object(
                    rec, "_run_cancellable", side_effect=AssertionError("must not run")):
                server.run_minutes_job("cx_queued", session.session_id, False, None, None)
                server.run_revise_job("cx_queued", session.session_id, "수정", 1)
            job = server.job_store.load("cx_queued")
            self.assertEqual(job["stage"], "cancelled")
            after = server.session_manager.get_session(session.session_id)
            self.assertEqual(after.transcribe_status, status_before)
            self.assertEqual(after.review_stage, "cancelled")
        finally:
            server.shutdown()

    def test_cancel_is_idempotent(self):
        server = self._server()
        try:
            session = self._live_session(server, "중복취소회의")
            none_yet = server.cancel_minutes_job(session.session_id)
            self.assertFalse(none_yet["ok"])
            self.assertEqual(none_yet["status"], 409)
            server.job_store.create("cx_twice", session.session_id, "minutes", {})
            first = server.cancel_minutes_job(session.session_id)
            second = server.cancel_minutes_job(session.session_id)
            self.assertTrue(first["ok"], first)
            self.assertTrue(second["ok"], second)
            self.assertEqual(second["stage"], "cancelled")
            self.assertEqual(second["job_id"], "cx_twice")
            self.assertEqual(server.job_store.load("cx_twice")["stage"], "cancelled")
        finally:
            server.shutdown()

    def test_cancel_after_a_newer_finished_job_is_not_idempotent_success(self):
        server = self._server()
        try:
            session = self._live_session(server, "새작업회의")
            server.job_store.create("cx_old", session.session_id, "minutes", {})
            server.cancel_minutes_job(session.session_id)
            time.sleep(0.01)
            server.job_store.create("cx_new", session.session_id, "minutes", {})
            server.job_store.update("cx_new", stage="review_pending")
            res = server.cancel_minutes_job(session.session_id)
            self.assertFalse(res["ok"], res)
            self.assertEqual(res["status"], 409)
        finally:
            server.shutdown()

    def test_cancel_closes_job_when_authoring_server_is_unavailable(self):
        """작성 중(opencode 세션 있음) 취소에서 실행기 abort가 실패해도 잡은 cancelled로 닫힌다."""
        class DeadRunner:
            def request_cancel(self, session_dir):
                pass

            def cancel(self, session_dir, opencode_session):
                return {"ok": False, "error": "상주 실행기 사용 불가: down"}

        server = self._server(DeadRunner())
        try:
            session = self._live_session(server, "작성취소회의2")
            server.job_store.create("cx_dead", session.session_id, "minutes", {})
            server.job_store.update("cx_dead", stage="authoring",
                                    result={"opencode_session": "ses_x"})
            res = server.cancel_minutes_job(session.session_id)
            self.assertTrue(res["ok"], res)
            job = server.job_store.load("cx_dead")
            self.assertEqual(job["stage"], "cancelled")
            self.assertIn("down", job["result"]["cancelled"]["abort_error"])
            self.assertEqual(
                server.session_manager.get_session(session.session_id).review_stage, "cancelled")
        finally:
            server.shutdown()

    def test_cancel_with_subprocess_runner_closes_running_job(self):
        """상주 실행기가 없는 경로(object())에서도 실행 중 잡을 오류 400 없이 취소한다."""
        server = self._server(object())
        try:
            session = self._live_session(server, "서브프로세스취소회의")
            server.job_store.create("cx_sub", session.session_id, "minutes", {})
            server.job_store.update("cx_sub", stage="authoring")
            res = server.cancel_minutes_job(session.session_id)
            self.assertTrue(res["ok"], res)
            self.assertEqual(server.job_store.load("cx_sub")["stage"], "cancelled")
        finally:
            server.shutdown()

    def test_cancel_while_awaiting_answer_is_consistent(self):
        server = self._server()
        try:
            session = self._live_session(server, "답변대기취소회의")
            session.pending_questions = [{"id": "q1", "question": "x"}]
            session._save_metadata()
            server.job_store.create("cx_ask", session.session_id, "minutes", {})
            server.job_store.update("cx_ask", stage="awaiting_answer",
                                    result={"questions": [{"id": "q1"}]})
            res = server.cancel_minutes_job(session.session_id)
            self.assertTrue(res["ok"], res)
            live = server.session_manager.get_session(session.session_id)
            self.assertEqual(live.review_stage, "cancelled")
            self.assertEqual(live.pending_questions, [])
            self.assertIsNone(server.job_store.find_active(session.session_id, "minutes"))
        finally:
            server.shutdown()

    def test_new_job_clears_stale_runner_cancel_flag(self):
        """전사 중 취소가 남긴 실행기 플래그가 다음 작성을 즉시 중단시키지 않는다."""
        cleared = []

        class FlagRunner:
            def request_cancel(self, session_dir):
                pass

            def clear_cancel(self, session_dir):
                cleared.append(str(session_dir))

        server = self._server(FlagRunner())
        try:
            session = self._live_session(server, "플래그회의")
            server.job_store.create("cx_flag", session.session_id, "minutes", {})
            with MockTranscription():
                server.run_minutes_job("cx_flag", session.session_id, False, None, None,
                                       reuse_transcript=False)
            self.assertTrue(cleared, "새 작업 시작 시 취소 플래그를 지우지 않음")
        finally:
            server.shutdown()


class TestOpusReviseAndResumeCancel182(unittest.TestCase):
    """#182: opus 세션의 수정은 opus 실행기로 가고, 재개도 묵은 취소 플래그를 지운다."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _server(self, runner):
        return RecordingServer("127.0.0.1", 0, self.base_dir,
                               authoring_runner=runner, bind=False)

    def _live_session(self, server, title="opus수정회의", author_model="opus"):
        session = server.session_manager.create_session(title=title, author_model=author_model)
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)
        return session

    def test_revise_uses_opus_runner_for_opus_session(self):
        default_revise = unittest.mock.Mock(return_value={"ok": False, "error": "default"})
        default_runner = SimpleNamespace(
            revise=default_revise,
            run=unittest.mock.Mock(),
            request_cancel=lambda session_dir: None,
            clear_cancel=lambda session_dir: None,
        )
        opus_run = unittest.mock.Mock(return_value={
            "ok": False, "aborted": True, "cancelled": True, "error": "사용자 취소",
        })
        opus_runner = SimpleNamespace(run=opus_run)
        server = self._server(default_runner)
        try:
            session = self._live_session(server)
            server.job_store.create("rev_opus", session.session_id, "minutes", {})
            with unittest.mock.patch.object(server, "check_session_audio", return_value=False), \
                    unittest.mock.patch("realminute.recording.silent_legacy_bundle_error",
                                        return_value=None), \
                    unittest.mock.patch("realminute.authoring_choices.build_authoring_runner_for",
                                        return_value=opus_runner) as factory:
                server.run_revise_job("rev_opus", session.session_id, "오타를 고쳐줘", 1)
            default_revise.assert_not_called()
            factory.assert_called_once_with("opus")
            opus_run.assert_called_once()
            argv = opus_run.call_args[0][0]
            self.assertEqual(argv[0], "claude" if isinstance(argv, list) else argv)
            self.assertIn("오타를 고쳐줘", argv[2])
            self.assertEqual(server.job_store.load("rev_opus")["stage"], "cancelled")
        finally:
            server.shutdown()

    def test_revise_keeps_default_runner_for_spark_session(self):
        default_revise = unittest.mock.Mock(return_value={
            "ok": False, "aborted": True, "cancelled": True, "error": "사용자 취소",
        })
        default_runner = SimpleNamespace(
            revise=default_revise,
            run=unittest.mock.Mock(),
            request_cancel=lambda session_dir: None,
            clear_cancel=lambda session_dir: None,
        )
        server = self._server(default_runner)
        try:
            session = self._live_session(server, "기본수정회의", author_model="spark")
            server.job_store.create("rev_spark", session.session_id, "minutes", {})
            with unittest.mock.patch.object(server, "check_session_audio", return_value=False), \
                    unittest.mock.patch("realminute.recording.silent_legacy_bundle_error",
                                        return_value=None), \
                    unittest.mock.patch("realminute.authoring_choices.build_authoring_runner_for",
                                        side_effect=AssertionError("opus 경로를 타면 안 됨")):
                server.run_revise_job("rev_spark", session.session_id, "오타를 고쳐줘", 1)
            default_revise.assert_called_once()
            self.assertEqual(server.job_store.load("rev_spark")["stage"], "cancelled")
        finally:
            server.shutdown()

    def test_resume_clears_stale_runner_cancel_flag(self):
        """전사 중 취소가 남긴 플래그가 뒤이은 답변 재개를 즉시 중단시키지 않는다."""
        flags = {"cancel": False}
        runner = SimpleNamespace(
            resume=unittest.mock.Mock(return_value={
                "ok": True, "report_text": "", "output_files": [],
                "questions": [], "opencode_session": None,
            }),
            request_cancel=lambda session_dir: flags.update(cancel=True),
            clear_cancel=lambda session_dir: flags.update(cancel=False),
        )
        server = self._server(runner)
        try:
            session = self._live_session(server, "재개플래그회의", author_model="spark")
            server.job_store.create("rs_flag", session.session_id, "minutes", {})
            server.job_store.update("rs_flag", stage="awaiting_answer", result={
                "questions": [{"id": "q1", "question": "회의 일시를 알려주세요"}],
                "pending_resume": {
                    "opencode_session": None, "profile": {},
                    "meeting_meta": {"title": session.title},
                    "extra_inputs": [],
                },
                "confirmed_answers": [],
            })
            # 전사 중 취소가 실행기 플래그만 남기고 간 상태.
            runner.request_cancel(session.session_dir)
            self.assertTrue(flags["cancel"])
            out = server.resume_minutes_job("rs_flag", [{"id": "q1", "answer": "2026-09-14"}])
            self.assertTrue(out["ok"], out)
            self.assertFalse(flags["cancel"], "재개 시작 시 묵은 취소 플래그를 지우지 않음")
            runner.resume.assert_called_once()
        finally:
            server.shutdown()


class TestResumeCancelRace182(unittest.TestCase):
    """#182 review: 진행 중 취소는 답변 재개 접수가 지우면 안 된다.

    취소는 상주 실행기 플래그를 세운 뒤 `cancelled`를 기록한다. 그 사이에
    재개가 끼어들어 플래그를 무조건 지우면 취소된 턴이 그대로 다시 시작돼
    멈추지 않는다. 재개 접수와 취소 발행은 직렬화되어야 한다.
    """

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _server(self, runner):
        return RecordingServer("127.0.0.1", 0, self.base_dir,
                               authoring_runner=runner, bind=False)

    def _live_session(self, server, title="재개경합회의"):
        session = server.session_manager.create_session(title=title, author_model="spark")
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)
        return session

    def test_concurrent_cancel_survives_resume_admission(self):
        """발행 직전 취소 + 동시 재개: 재개는 플래그를 건드리지 않고 물러난다."""
        state = {"flag": False}
        resume_mock = unittest.mock.Mock(return_value={
            "ok": True, "report_text": "", "output_files": [],
            "questions": [], "opencode_session": None,
        })

        def _request_cancel(session_dir):
            state["flag"] = True

        def _clear_cancel(session_dir):
            state["flag"] = False

        def _cancel(session_dir, opencode_session):
            return {"ok": True, "aborted": True, "rejected_questions": []}

        runner = SimpleNamespace(
            resume=resume_mock,
            request_cancel=_request_cancel,
            clear_cancel=_clear_cancel,
            cancel=_cancel,
        )
        server = self._server(runner)
        orig_update = server.job_store.update
        orig_clear = server._clear_stale_cancel_flag
        try:
            session = self._live_session(server)
            server.job_store.create("rs_race", session.session_id, "minutes", {})
            server.job_store.update("rs_race", stage="awaiting_answer", result={
                "questions": [{"id": "q1", "question": "회의 일시를 알려주세요"}],
                "pending_resume": {
                    "opencode_session": None, "profile": {},
                    "meeting_meta": {"title": session.title},
                    "extra_inputs": [],
                },
                "confirmed_answers": [],
            })
            # 취소 발행을 일시 정지한다: 플래그는 섰고 runner.cancel은 끝났지만
            # `cancelled` 기록 전이다 — 리뷰가 지목한 바로 그 엇갈림이다.
            publishing = threading.Event()
            release = threading.Event()

            def _gated_update(job_id, **fields):
                if job_id == "rs_race" and fields.get("stage") == "cancelled":
                    publishing.set()
                    self.assertTrue(release.wait(timeout=15), "취소 발행이 풀리지 않음")
                return orig_update(job_id, **fields)

            cleared_while_paused = []
            server.job_store.update = _gated_update  # type: ignore[method-assign]

            def _spy_clear(a_session):
                cleared_while_paused.append(True)
                return orig_clear(a_session)

            server._clear_stale_cancel_flag = _spy_clear  # type: ignore[method-assign]
            cancel_out: dict = {}

            def _do_cancel():
                cancel_out["res"] = server.cancel_minutes_job(session.session_id)

            worker = threading.Thread(target=_do_cancel, daemon=True)
            worker.start()
            self.assertTrue(publishing.wait(timeout=15), "취소가 발행 지점에 닿지 않음")
            self.assertTrue(state["flag"], "취소는 발행 전에 실행기 플래그를 세워야 한다")
            resume_out: dict = {}

            def _do_resume():
                resume_out["res"] = server.resume_minutes_job(
                    "rs_race", [{"id": "q1", "answer": "2026-09-14"}])

            rival = threading.Thread(target=_do_resume, daemon=True)
            rival.start()
            # 발행이 멈춘 동안 재개는 플래그를 지우지도 실행기를 돌리지도 못한다.
            # 구 코드는 1초 안에 접수·실행까지 끝내므로, 3초 관측이면 엇갈림이
            # 있으면 반드시 드러난다. 고친 코드는 잠금에 막혀 계속 살아 있다.
            rival.join(timeout=3)
            self.assertTrue(rival.is_alive(), "재개가 취소 발행을 기다리지 않고 접수됨")
            self.assertEqual(cleared_while_paused, [], "대기 중 재개가 현행 취소 플래그를 지움")
            self.assertTrue(state["flag"], "대기 중 재개가 현행 취소 플래그를 지움")
            resume_mock.assert_not_called()
            release.set()
            worker.join(timeout=15)
            rival.join(timeout=15)
            self.assertTrue(cancel_out["res"]["ok"], cancel_out)
            self.assertFalse(rival.is_alive(), "재개 스레드가 끝나지 않음")
            self.assertFalse(resume_out["res"]["ok"], resume_out)
            self.assertIn("답변 대기 상태가 아닙니다", str(resume_out["res"].get("error")))
            resume_mock.assert_not_called()
            self.assertEqual(cleared_while_paused, [], "취소 뒤 재개가 플래그를 지우면 안 된다")
            self.assertTrue(state["flag"], "취소 플래그가 재개에 지워지면 안 된다")
            self.assertEqual(server.job_store.load("rs_race")["stage"], "cancelled")
        finally:
            server.job_store.update = orig_update  # type: ignore[method-assign]
            server._clear_stale_cancel_flag = orig_clear  # type: ignore[method-assign]
            server.shutdown()


class TestUserEditConflictRebase(unittest.TestCase):
    """#189: 낡은 기준 판본의 409는 새 판본으로 다시 저장할 수 있게 현재
    판본과 현재 본문을 함께 돌려준다. 초안은 화면이 보관한다."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _server(self):
        return RecordingServer("127.0.0.1", 0, self.base_dir, bind=False)

    def _session_with_v1(self):
        mgr = SessionManager(base_dir=self.base_dir)
        session = mgr.create_session(title="충돌회의", project="IKCA")
        session.add_note(seconds=10.0, text="예산 협의")
        session.stop(duration_seconds=60.0)
        with MockTranscription():
            trigger_meeting_pipeline_integration(
                session=session, transcription_output="x", dry_run=False,
                authoring_runner=FakeAuthoringRunner(minutes_text=VALID_MINUTES_A),
            )
        return session

    def test_conflict_returns_current_version_and_text(self):
        session = self._session_with_v1()
        server = self._server()
        try:
            v1 = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
            first = server.backfill_user_edit(
                session.session_id, 1, v1.replace("A 결정", "A 결정(1차)", 1))
            self.assertTrue(first.get("ok"), first)
            self.assertEqual(first.get("version"), 2)
            stale = server.backfill_user_edit(
                session.session_id, 1, v1.replace("A 결정", "A 결정(2차)", 1))
            self.assertEqual(stale.get("status"), 409, stale)
            self.assertFalse(stale.get("ok"), stale)
            self.assertEqual(stale.get("current_version"), 2, stale)
            v2 = (session.session_dir / "minutes" / "v2" / "minutes.md").read_text(encoding="utf-8")
            self.assertEqual(stale.get("current_minutes"), v2, stale)
        finally:
            server.shutdown()

    def test_rebase_onto_current_version_saves(self):
        """409 뒤 새 기준 판본으로 다시 저장하면 막다른 409가 아니라 새 판본이 된다."""
        session = self._session_with_v1()
        server = self._server()
        try:
            v1 = (session.session_dir / "minutes" / "v1" / "minutes.md").read_text(encoding="utf-8")
            mine = v1.replace("A 결정", "A 결정(내 편집)", 1)
            self.assertTrue(server.backfill_user_edit(session.session_id, 1, mine).get("ok"))
            stale = server.backfill_user_edit(
                session.session_id, 1, v1.replace("A 결정", "A 결정(남의 편집)", 1))
            self.assertEqual(stale.get("status"), 409, stale)
            rebased = server.backfill_user_edit(
                session.session_id, stale.get("current_version"),
                stale.get("current_minutes").replace("A 결정(내 편집)", "A 결정(내 편집+재확인)", 1))
            self.assertTrue(rebased.get("ok"), rebased)
            self.assertEqual(rebased.get("version"), 3, rebased)
            v3 = (session.session_dir / "minutes" / "v3" / "minutes.md").read_text(encoding="utf-8")
            self.assertIn("내 편집+재확인", v3)
        finally:
            server.shutdown()

    def test_empty_oversized_and_negative_inputs_rejected(self):
        """0·음수·극대 입력은 본문을 읽기 전에 완전한 거절 응답으로 끝난다."""
        session = self._session_with_v1()
        server = self._server()
        try:
            sid = session.session_id
            empty = server.backfill_user_edit(sid, 1, "   \n  ")
            self.assertEqual(empty.get("status"), 400, empty)
            self.assertTrue(empty.get("error"), empty)
            huge = server.backfill_user_edit(sid, 1, "# t\n" + "가" * server.USER_EDIT_MAX_CHARS)
            self.assertEqual(huge.get("status"), 413, huge)
            self.assertTrue(huge.get("error"), huge)
            negative = server.backfill_user_edit(sid, -1, VALID_MINUTES_A)
            self.assertEqual(negative.get("status"), 409, negative)
            self.assertEqual(negative.get("current_version"), 1, negative)
            self.assertTrue(negative.get("current_minutes"), negative)
            # 거절된 입력은 판본을 만들지 않는다.
            self.assertFalse((session.session_dir / "minutes" / "v2").exists())
        finally:
            server.shutdown()
