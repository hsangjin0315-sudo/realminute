from __future__ import annotations

import http.client
import json
import threading
import time
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from realminute import job, web
from realminute.fake_models import FakeAuthoringRunner
from realminute.recording import RecordingServer
from realminute.recording import server as recording_server
from reference_consent_fixture import reference_consent_given
from test_web import _Host


@pytest.fixture
def completed_meeting(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("MINUTES_PRETRANSCRIBE", "0")
    monkeypatch.setattr(job, "MINUTES_REVIEW_RUNNER", "")
    author = FakeAuthoringRunner()
    backend = RecordingServer("127.0.0.1", 0, tmp_path / "recordings", authoring_runner=author, bind=False)
    monkeypatch.setattr(web, "_MEET_BACKEND", backend)
    monkeypatch.setattr(backend, "check_session_audio", lambda session: False)
    session = backend.session_manager.create_session(
        title="Example meeting", title_source="explicit", meeting_date="2026-10-29"
    )
    session.audio_path.write_bytes(b"Example synthetic audio")
    session.stop(duration_seconds=120)
    http_server = ThreadingHTTPServer(("127.0.0.1", 0), _Host)
    serving = threading.Thread(target=http_server.serve_forever, daemon=True)
    serving.start()

    def request(path, data=None, **headers):
        with closing(http.client.HTTPConnection("127.0.0.1", http_server.server_port, timeout=5)) as conn:
            method = "GET" if data is None else "POST"
            conn.request(method, f"/api/meetings/{path}",
                         None if data is None else json.dumps({"session_id": session.session_id, **data}),
                         headers={"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest",
                                  **headers})
            response = conn.getresponse()
            return response.status, json.load(response)

    try:
        yield session, author, request, backend
    finally:
        http_server.shutdown()
        http_server.server_close()
        serving.join(timeout=5)
        backend.shutdown()


def wait_for_job(request, record):
    for _ in range(150):
        status, payload = request(f"job?job_id={record['job_id']}")
        assert status == 200
        result = payload["job"]
        if result["stage"] not in ("queued", "running", "authoring", "transcribed"):
            return result
        time.sleep(0.02)
    pytest.fail(f"Job did not finish: {result}")


def asr_output(argv, text):
    bundle = Path(argv[argv.index("--output-md") + 1])
    transcript = Path(argv[argv.index("--output-json") + 1])
    bundle.write_text("# Example transcript\n\n## [detail]\n\n**[spk_1] 00:00:00 ~ 00:01:30**\n" + text + "\n",
                      encoding="utf-8")
    transcript.write_text(json.dumps({
        "segments": [{"speaker": "spk_1", "start": "00:00:00", "end": "00:01:30",
                      "start_sec": 0, "end_sec": 90, "text": text}],
        "metadata": {},
    }), encoding="utf-8")
    return CompletedProcess(argv, 0, stdout="", stderr="")


def make_completed(session, request, monkeypatch):
    monkeypatch.setattr(recording_server, "_run_cancellable",
                        lambda argv, **_: asr_output(argv, "Example recorded discussion. " * 20))
    status, record = request("transcribe", {"dry_run": False})
    assert status == 202, record
    initial = wait_for_job(request, record)
    assert initial["stage"] == "review_pending", initial
    vnum = initial["result"]["minutes_version"]
    idx_path = session.session_dir / "minutes" / "index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    for v in idx.get("versions", []):
        v.setdefault("trace", {})["review"] = {"ok": True}
    idx_path.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
    chat_dir = session.session_dir / "chat"
    chat_dir.mkdir(exist_ok=True)
    (chat_dir / "messages.jsonl").write_text(
        json.dumps({"id": "m1", "ts": "2026-10-29T00:00:00", "role": "user",
                    "kind": "message", "text": "hello"}) + "\n", encoding="utf-8")
    return vnum


def test_failed_retranscription_stays_visible_on_completed_meeting(completed_meeting, monkeypatch):
    session, _author, request, _backend = completed_meeting
    vnum = make_completed(session, request, monkeypatch)

    def fail_asr(argv, **_):
        Path(argv[argv.index("--output-md") + 1]).write_text("Half of the result", encoding="utf-8")
        return CompletedProcess(argv, 1, stdout="", stderr="Example failure")

    monkeypatch.setattr(recording_server, "_run_cancellable", fail_asr)
    status, record = request("transcribe", {"operation": "transcript_only"})
    assert status == 202, record
    failed = wait_for_job(request, record)
    assert failed["stage"] == "failed", failed

    status, data = request(f"recovery/status?session_id={session.session_id}&version=current")
    assert status == 200, data
    assert data["phase"] == "minutes_failed", data
    assert data["reason_code"] in ("retranscribe_failed", "retranscribe_interrupted"), data
    assert data["job_id"] == failed["job_id"], data
    assert data["target_version"] == vnum, data
    assert "v1" in data["action_detail"] or str(vnum) in data["action_detail"], data
    assert "다시 전사" in data["action_detail"], data
    assert data["action"] in ("retranscribe", "ops"), data


def test_interrupted_retranscription_stays_visible_on_completed_meeting(completed_meeting, monkeypatch):
    session, _author, request, backend = completed_meeting
    vnum = make_completed(session, request, monkeypatch)
    jid = "job_1553_unclear_example"
    backend.job_store.create(jid, session.session_id, "minutes",
                             {"operation": "transcript_only", "speech_language": "ko"})
    backend.job_store.update(jid, stage="unclear_retry_needed",
                             error="서버 재시작 전 실행 중이던 작업 — 전사·작성 완료 여부 불명확. 유료 호출 자동 재실행을 하지 않음.")
    status, data = request(f"recovery/status?session_id={session.session_id}&version=current")
    assert status == 200, data
    assert data["phase"] == "minutes_failed", data
    assert data["reason_code"] == "retranscribe_interrupted", data
    assert data["job_id"] == jid, data
    assert data["target_version"] == vnum, data
    assert data["action"] == "retranscribe", data
