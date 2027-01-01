from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

from realminute.recording import GapAudioUnusable, SessionManager, audio_gap_span, gap_audio_usable, recording_state_lines
from realminute.recording.session import OPS_RECOVERY_LEDGER
from synthetic_gap_audio import synthetic_webm_chunks

import test_intake
import test_web

AUDIO = synthetic_webm_chunks(72)


def ledger(base: Path) -> list:
    path = base / OPS_RECOVERY_LEDGER
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class GapSpanTextTest(unittest.TestCase):
    def test_positions_and_wording(self):
        cases = [
            ([0, 1, 2], 20, "녹음되지 않은 구간: 앞 3초"),
            ([19], 20, "녹음되지 않은 구간: 뒤 1초"),
            ([5, 6], 20, "녹음되지 않은 구간: 중간 1곳 2초"),
            ([3, 4, 8, 9, 10], 20, "녹음되지 않은 구간: 중간 2곳 합계 5초"),
            ([0, 1, 2, 5, 6, 9, 10, 11, 19], 20, "녹음되지 않은 구간: 앞 3초, 중간 2곳 합계 5초, 뒤 1초"),
            (list(range(12)), 12, "녹음되지 않은 구간: 전체 12초"),
        ]
        for missing, total, text in cases:
            with self.subTest(missing=missing):
                span = audio_gap_span(missing, total)
                self.assertEqual(span.text, text)
                self.assertFalse(span.over_limit)

    def test_limit_counts_every_position_and_is_exclusive_at_sixty_seconds(self):
        for lost, over, text in (
                (59, False, "녹음되지 않은 구간: 중간 1곳 59초"),
                (60, False, "녹음되지 않은 구간: 중간 1곳 1분"),
                (61, True, "녹음되지 않은 구간: 중간 1곳 1분 1초")):
            with self.subTest(lost=lost):
                span = audio_gap_span(list(range(5, 5 + lost)), 80)
                self.assertEqual((span.seconds, span.over_limit, span.text), (lost, over, text))
                self.assertEqual(span.label, "녹음 1분 1초 빠짐" if over else "녹음 일부 빠짐")
        mixed = audio_gap_span(list(range(0, 30)) + list(range(40, 50)) + list(range(59, 80)), 80)
        self.assertEqual((mixed.seconds, mixed.over_limit), (61, True))
        self.assertEqual(mixed.text, "녹음되지 않은 구간: 앞 30초, 중간 1곳 10초, 뒤 21초")


class GapLimitSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.mgr = SessionManager(self.base)

    def tearDown(self):
        self.tmp.cleanup()

    def recorded(self, received, total):
        session = self.mgr.create_session(title="Synthetic gap limit", project="demo")
        for seq in received:
            session.append_chunk_checked(AUDIO[seq], seq=seq)
        session.expected_chunks = total
        session.expected_source = "client"
        return session

    def test_sixty_seconds_stays_automatic_without_an_operator_record(self):
        session = self.recorded(list(range(5)) + list(range(65, 70)), 70)
        issue = session.accept_audio_gaps(list(range(5, 65)), {"send_failures": list(range(5, 65))})
        self.assertEqual(issue["label"], "녹음 일부 빠짐")
        self.assertTrue(issue["detail"].startswith("녹음되지 않은 구간: 중간 1곳 1분. 네트워크"), issue["detail"])
        self.assertEqual(issue["outcome"], "partial")
        self.assertIn("네트워크", issue["detail"])
        self.assertEqual(ledger(self.base), [])

    def test_over_limit_is_told_and_recorded_once_per_declaration(self):
        session = self.recorded(list(range(5)) + list(range(66, 70)), 70)
        lost = list(range(5, 66))
        issue = session.accept_audio_gaps(lost, {"tab_closed": True})
        self.assertEqual(issue["label"], "녹음 1분 1초 빠짐")
        self.assertTrue(issue["detail"].startswith(
            "녹음되지 않은 구간: 중간 1곳 1분 1초. 녹음되지 않은 구간이 1분 기준을 넘습니다(합계 1분 1초)."),
            issue["detail"])
        self.assertEqual(issue["fallback"], "운영자가 복구할 수 있게 기록")
        self.assertEqual(issue["outcome"], "partial", "the minutes still proceed past the limit")
        session.accept_audio_gaps(lost, {"tab_closed": True})
        records = ledger(self.base)
        self.assertEqual(len(records), 1, records)
        self.assertEqual({k: records[0][k] for k in ("kind", "session_id", "missing_seconds", "ranges", "cause")},
                         {"kind": "audio_gap_over_limit", "session_id": session.session_id,
                          "missing_seconds": 61, "ranges": [["00:00:05", "00:01:06"]], "cause": "device"})
        self.assertTrue(records[0]["at"])
        line = "\n".join(recording_state_lines(session.recording_issues))
        self.assertIn(issue["label"], line)
        self.assertIn("녹음되지 않은 구간: 중간 1곳 1분 1초", line)
        self.assertIn("1분 기준을 넘습니다", line)

    def test_successive_declarations_are_summed_into_one_issue(self):
        session = self.recorded([0, 1] + list(range(35, 40)) + list(range(71, 72)), 72)
        first = session.accept_audio_gaps(list(range(2, 35)), {})
        self.assertEqual(first["label"], "녹음 일부 빠짐")
        self.assertEqual(ledger(self.base), [])
        second = session.accept_audio_gaps(list(range(40, 71)), {})
        gaps = [i for i in session.recording_issues if i["kind"] == "audio_gap"]
        self.assertEqual(gaps, [second], "one badge describes the whole loss")
        self.assertEqual(second["label"], "녹음 1분 4초 빠짐")
        self.assertTrue(second["detail"].startswith("녹음되지 않은 구간: 중간 2곳 합계 1분 4초."), second["detail"])
        self.assertEqual(len(ledger(self.base)), 1)

    def test_whole_loss_still_records_the_operator_and_shows_the_loss(self):
        session = self.recorded([], 70)
        with self.assertRaises(GapAudioUnusable):
            session.accept_audio_gaps(list(range(70)), {})
        issue = [i for i in session.recording_issues if i["kind"] == "audio_gap"][-1]
        self.assertEqual(issue["label"], "녹음 빠짐 · 작성 멈춤")
        self.assertTrue(issue["detail"].startswith("녹음되지 않은 구간: 전체 1분 10초. 녹음되지 않은 구간이 1분 기준을"),
                        issue["detail"])
        self.assertIn("회의록 작성을 멈췄습니다", issue["detail"])
        self.assertEqual(issue["outcome"], "unresolved")
        self.assertEqual([r["session_id"] for r in ledger(self.base)], [session.session_id])

    def stopped_with(self, received, total, lost):
        session = self.recorded(received, total)
        session.set_expected_chunks(total, total, "client", unrecoverable=lost)
        stopped = session.stop(duration_seconds=float(total), check_chunks=True, gap_ack=lost, gap_evidence={})
        self.assertTrue(stopped.get("ok"), stopped)
        self.assertEqual(session.status, "completed")
        self.assertTrue(gap_audio_usable(session.effective_audio_path()), "the remaining audio decodes")
        return [i for i in session.recording_issues if i["kind"] == "audio_gap"][-1]

    def test_front_loss_keeps_making_minutes_from_the_remaining_audio(self):
        issue = self.stopped_with(list(range(3, 10)), 10, [0, 1, 2])
        self.assertEqual((issue["label"], issue["outcome"]), ("녹음 일부 빠짐", "partial"))
        self.assertTrue(issue["detail"].startswith("녹음되지 않은 구간: 앞 3초."), issue["detail"])
        self.assertEqual(ledger(self.base), [])

    def test_front_loss_at_and_past_the_limit(self):
        issue = self.stopped_with(list(range(60, 70)), 70, list(range(60)))
        self.assertEqual(issue["label"], "녹음 일부 빠짐")
        self.assertTrue(issue["detail"].startswith("녹음되지 않은 구간: 앞 1분."), issue["detail"])
        self.assertEqual(ledger(self.base), [])
        issue = self.stopped_with(list(range(61, 72)), 72, list(range(61)))
        self.assertEqual((issue["label"], issue["outcome"]), ("녹음 1분 1초 빠짐", "partial"))
        self.assertEqual(len(ledger(self.base)), 1)

    def test_front_middle_and_back_loss_together(self):
        lost = [0, 1, 2, 5, 6, 9, 10, 19]
        issue = self.stopped_with([n for n in range(20) if n not in lost], 20, lost)
        self.assertTrue(issue["detail"].startswith("녹음되지 않은 구간: 앞 3초, 중간 2곳 합계 4초, 뒤 1초."),
                        issue["detail"])

    def test_front_loss_when_chunks_split_inside_clusters(self):
        stream = b"".join(AUDIO[:12])
        size = -(-len(stream) // 12)
        pieces = [stream[i * size:(i + 1) * size] for i in range(12)]
        session = self.mgr.create_session(title="Synthetic split chunks", project="demo")
        for seq in range(3, 12):
            session.append_chunk_checked(pieces[seq], seq=seq)
        session.set_expected_chunks(12, 12, "client", unrecoverable=[0, 1, 2])
        stopped = session.stop(duration_seconds=12.0, check_chunks=True, gap_ack=[0, 1, 2], gap_evidence={})
        self.assertTrue(stopped.get("ok"), stopped)
        self.assertTrue(gap_audio_usable(session.effective_audio_path()))

    def test_late_fill_recounts_the_remaining_loss_and_a_full_fill_is_not_reported_as_over(self):
        session = self.recorded(list(range(5)) + list(range(66, 70)), 70)
        session.set_expected_chunks(70, 70, "client", unrecoverable=list(range(5, 66)))
        stopped = session.stop(duration_seconds=70.0, check_chunks=True, gap_ack=list(range(5, 66)),
                               gap_evidence={"tab_closed": True})
        self.assertTrue(stopped.get("ok"), stopped)
        for seq in (5, 6):
            session.append_chunk_checked(AUDIO[seq], seq=seq, recover_auto_stop=True)
        issue = [i for i in session.recording_issues if i["kind"] == "audio_gap"]
        self.assertEqual(len(issue), 1, issue)
        self.assertEqual(issue[0]["label"], "녹음 일부 빠짐")
        self.assertTrue(issue[0]["detail"].startswith("녹음되지 않은 구간: 중간 1곳 59초. 녹음 중 탭이 닫혀"),
                        issue[0]["detail"])
        for seq in range(7, 66):
            session.append_chunk_checked(AUDIO[seq], seq=seq, recover_auto_stop=True)
        note = "\n".join(recording_state_lines(session.recording_issues))
        self.assertIn("녹음 복구됨", note)
        self.assertNotIn("기준", note)
        self.assertEqual(len(ledger(self.base)), 1, "the operator record stays for the declaration that was made")

    def test_a_torn_ledger_does_not_stop_the_minutes(self):
        record = json.dumps({"summary": "녹음되지 않은 구간"}, ensure_ascii=False).encode()
        (self.base / OPS_RECOVERY_LEDGER).write_bytes(record[:15])
        session = self.recorded(list(range(5)) + list(range(66, 70)), 70)
        session.set_expected_chunks(70, 70, "client", unrecoverable=list(range(5, 66)))
        stopped = session.stop(duration_seconds=70.0, check_chunks=True, gap_ack=list(range(5, 66)), gap_evidence={})
        self.assertTrue(stopped.get("ok"), stopped)
        self.assertEqual(session.status, "completed")
        lines = (self.base / OPS_RECOVERY_LEDGER).read_bytes().split(b"\n")
        self.assertEqual(lines[0], record[:15], "the torn line is left as it was")
        self.assertEqual(json.loads(lines[1])["session_id"], session.session_id)


class _GapStopServer(unittest.TestCase):
    setUpClass = test_web.WebSmokeTest.__dict__["setUpClass"]
    tearDownClass = test_web.WebSmokeTest.__dict__["tearDownClass"]
    request = test_web.WebSmokeTest.request

    def base(self) -> Path:
        return Path(self.backend.session_manager.base_dir)

    def records_for(self, sid):
        return [r for r in ledger(self.base()) if r["session_id"] == sid]


class DirectStopGapLimitTest(_GapStopServer):
    def stop(self, sid, **extra):
        body = {"session_id": sid, "chunk_total": 72, "chunk_produced": 72, "duration_seconds": 72.0, **extra}
        return self.request("POST", "/api/meetings/stop", body=json.dumps(body).encode(),
                            headers={"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})

    def test_device_declaration_over_the_limit_finishes_and_records_once(self):
        sess = self.backend.session_manager.create_session(title="Direct gap limit", project="demo")
        for seq in range(11):
            status, raw = self.request("POST", f"/api/meetings/chunk?session_id={quote(sess.session_id)}&seq={seq}",
                                       body=AUDIO[seq], headers={"X-Requested-With": "XMLHttpRequest",
                                                                 "Content-Type": "application/octet-stream"})
            self.assertEqual(status, 200, raw)
        for _ in range(2):
            status, raw = self.stop(sess.session_id, unrecoverable_chunks=list(range(11, 72)))
            self.assertEqual(status, 200, raw)
            payload = json.loads(raw)
            self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(sess.status, "completed")
        issue = payload["session"]["recording_issues"][0]
        self.assertEqual(issue["label"], "녹음 1분 1초 빠짐")
        self.assertTrue(issue["detail"].startswith("녹음되지 않은 구간: 뒤 1분 1초."), issue["detail"])
        self.assertIsNone(test_web._Host._meet_transcribe_blocked(object.__new__(test_web._Host), sess),
                          "the minutes are not held back by the limit")
        self.assertEqual(len(self.records_for(sess.session_id)), 1)

    def test_device_declared_front_loss_finishes(self):
        sess = self.backend.session_manager.create_session(title="Direct front loss", project="demo")
        for seq in range(61, 72):
            status, raw = self.request("POST", f"/api/meetings/chunk?session_id={quote(sess.session_id)}&seq={seq}",
                                       body=AUDIO[seq], headers={"X-Requested-With": "XMLHttpRequest",
                                                                 "Content-Type": "application/octet-stream"})
            self.assertEqual(status, 200, raw)
        status, raw = self.stop(sess.session_id, unrecoverable_chunks=list(range(61)))
        self.assertEqual(status, 200, raw)
        self.assertEqual(sess.status, "completed")
        self.assertEqual(json.loads(raw)["session"]["recording_issues"][0]["label"], "녹음 1분 1초 빠짐")
        self.assertEqual(len(self.records_for(sess.session_id)), 1)


class StopRefusalLogTest(_GapStopServer):
    def test_a_refused_stop_logs_the_session_id_only(self):
        sess = self.backend.session_manager.create_session(title="Synthetic refusal title", project="demo")
        for seq in (0, 2):
            status, raw = self.request("POST", f"/api/meetings/chunk?session_id={quote(sess.session_id)}&seq={seq}",
                                       body=AUDIO[seq], headers={"X-Requested-With": "XMLHttpRequest",
                                                                 "Content-Type": "application/octet-stream"})
            self.assertEqual(status, 200, raw)
        body = {"session_id": sess.session_id, "chunk_total": 3, "chunk_produced": 3, "duration_seconds": 3.0}
        with self.assertLogs("realminute.web", level="WARNING") as logs:
            status, raw = self.request("POST", "/api/meetings/stop", body=json.dumps(body).encode(),
                                       headers={"X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json"})
        self.assertEqual(status, 409, raw)
        self.assertNotIn(sess.session_id, json.loads(raw)["error"])
        refused = [line for line in logs.output if "stop refused" in line]
        self.assertEqual(len(refused), 1, logs.output)
        self.assertIn(f"session={sess.session_id} block=chunk-gap missing=[1]", refused[0])
        self.assertNotIn("Synthetic refusal title", refused[0].replace(sess.session_id, ""))


class CloudRelayGapLimitTest(_GapStopServer):
    def setUp(self):
        self.state = tempfile.TemporaryDirectory()
        self.fake = test_intake.FakeIntake()
        self.puller = test_intake.Puller(
            test_intake.INTAKE, "pull-token", f"http://127.0.0.1:{self.server.server_address[1]}",
            Path(self.state.name), http=self.fake, log=lambda _m: None)

    def tearDown(self):
        self.state.cleanup()

    def test_worker_declaration_over_the_limit_finishes_and_records_once(self):
        self.fake.record("rec-0072", {"title": "Cloud gap limit", "speech_language": "ko", "mime_type": "audio/webm"})
        kept = list(range(5)) + list(range(66, 72))
        for seq in kept:
            self.fake.piece("rec-0072", seq, AUDIO[seq])
        self.fake.seal_recording("rec-0072", {"after": "stop", "duration_seconds": 72.0, "produced": 72})
        bits = bytearray(9)
        for seq in range(5, 66):
            bits[seq // 8] |= 1 << (seq % 8)
        self.fake.items["rec-0072"]["seal"].update(parts=72, unrecoverable_bitmap=base64.b64encode(bytes(bits)).decode())
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "done", result)
        sess = self.backend.session_manager.get_session(result["session_id"])
        self.assertEqual(sess.status, "completed")
        issue = [i for i in sess.recording_issues if i["kind"] == "audio_gap"][-1]
        self.assertEqual(issue["label"], "녹음 1분 1초 빠짐")
        self.assertTrue(issue["detail"].startswith("녹음되지 않은 구간: 중간 1곳 1분 1초."), issue["detail"])
        sess.accept_audio_gaps(list(range(5, 66)), {})
        self.assertEqual(len(self.records_for(sess.session_id)), 1)

    def test_worker_declared_front_loss_finishes(self):
        self.fake.record("rec-0073", {"title": "Cloud front loss", "speech_language": "ko", "mime_type": "audio/webm"})
        for seq in range(3, 10):
            self.fake.piece("rec-0073", seq, AUDIO[seq])
        self.fake.seal_recording("rec-0073", {"after": "stop", "duration_seconds": 10.0, "produced": 10})
        self.fake.items["rec-0073"]["seal"].update(parts=10, unrecoverable_chunks=[0, 1, 2])
        result = self.puller.pull_once()[0]
        self.assertEqual(result["outcome"], "done", result)
        sess = self.backend.session_manager.get_session(result["session_id"])
        self.assertEqual(sess.status, "completed")
        issue = [i for i in sess.recording_issues if i["kind"] == "audio_gap"][-1]
        self.assertTrue(issue["detail"].startswith("녹음되지 않은 구간: 앞 3초."), issue["detail"])
        self.assertEqual(self.records_for(sess.session_id), [])


if __name__ == "__main__":
    unittest.main()
