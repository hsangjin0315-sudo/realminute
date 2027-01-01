import json
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from realminute.intake import Puller, _capture_bound
from test_intake import FakeIntake, INTAKE

CUTOFF = "2026-01-01T12:00:00+00:00"
BEFORE = "2026-01-01T11:59:00Z"
AFTER = "2026-01-01T12:01:00Z"


@pytest.mark.parametrize("receipt,stop,bound", [
    (BEFORE, {}, BEFORE),
    (AFTER, {}, None),
    (None, {"recording_finish_at": CUTOFF, "recording_finish_prefix": 1,
            "recording_finish_captured_before": BEFORE}, BEFORE),
    (AFTER, {"recording_finish_at": AFTER, "recording_finish_prefix": 1,
             "recording_finish_captured_before": BEFORE}, None),
    ("malformed", {"recording_finish_at": CUTOFF, "recording_finish_prefix": True,
                   "recording_finish_captured_before": BEFORE}, None),
])
def test_relay_capture_evidence_bounds(receipt, stop, bound):
    assert _capture_bound(0, receipt, stop, CUTOFF) == bound


@pytest.mark.parametrize("ambiguous", [True, False])
def test_cloud_finish_preserves_ambiguous_tail_and_skips_automatic_work(ambiguous):
    worker = FakeIntake()
    item = "recording-finish-1234"
    worker.record(item, {"title": "Example"})
    worker.piece(item, 0, b"safe")
    worker.piece(item, 1, b"tail")
    worker.seal_recording(item, {"kind": "recording", "after": "transcribe", "produced": 2})
    actions = []
    accepted = []
    stops = []

    def http(method, url, body=None, headers=None):
        path = urlsplit(url).path
        if url.startswith(INTAKE):
            status, raw = worker(method, url, body, headers)
            if "/parts?" in url and status == 200:
                data = json.loads(raw)
                for part in data["parts"]:
                    part["received_before"] = AFTER if ambiguous and part["seq"] else BEFORE
                raw = json.dumps(data).encode()
            return status, raw
        actions.append(path)
        if path.endswith("/start"):
            return 200, b'{"ok":true,"session_id":"example-recording"}'
        if path.endswith("/chunk"):
            query = parse_qs(urlsplit(url).query)
            if query.get("recording_finish_at") != [CUTOFF] or query.get("captured_before") != [BEFORE]:
                return 409, json.dumps({"block": "finish-cutoff", "recording_finish_requested": {"at": CUTOFF}}).encode()
            accepted.append(int(query["seq"][0]))
        if path.endswith("/stop"):
            stops.append(json.loads(body))
        return 200, json.dumps({"ok": True, "recording_finish_requested": {"at": CUTOFF}}).encode()

    with tempfile.TemporaryDirectory() as folder:
        puller = Puller(INTAKE, "pull-token", "http://example", Path(folder), http=http)
        try:
            result = puller._take(item)
            assert result["outcome"] == ("held" if ambiguous else "done")
            assert accepted == ([0] if ambiguous else [0, 1])
            assert len(stops) == 1
            assert stops[0]["chunk_produced"] == len(accepted)
            assert stops[0]["recording_finish_unverified"] is ambiguous
            assert stops[0]["recording_finish_at"] == CUTOFF
            assert (item in worker.items) is ambiguous
            if ambiguous:
                assert worker.items[item]["pieces"][1] == b"tail"
                assert puller._take(item)["outcome"] == "held"
                assert len(stops) == 1
            assert "/api/meetings/transcribe" not in actions
            assert "/api/meetings/discard" not in actions
        finally:
            if puller._pool:
                puller._pool.shutdown()


def test_mark_that_crossed_a_declared_gap_does_not_confirm_missing_sound(tmp_path):
    item = "example-gap-1234"
    worker = FakeIntake()
    worker.record(item, {"title": "Example gap"})
    worker.piece(item, 0, b"prefix")
    worker.piece(item, 2, b"preserve")
    worker.seal_recording(item, {"kind": "recording", "after": "transcribe", "produced": 3})
    worker.items[item]["seal"].update(parts=3, unrecoverable_chunks=[1])
    submitted = []

    def http(method, url, body=None, headers=None):
        if url.startswith(INTAKE):
            return worker(method, url, body, headers)
        if url.endswith("/start"):
            return 200, b'{"session_id":"example-gap"}'
        if url.endswith("/stop"):
            submitted.append(json.loads(body))
        assert not url.endswith("/transcribe")
        return 200, json.dumps({"ok": True, "recording_finish_requested": {"at": CUTOFF}}).encode()

    puller = Puller(INTAKE, "pull-token", "http://example", tmp_path, http=http)
    try:
        assert puller._take(item)["outcome"] == "held"
        assert len(submitted) == 1
        assert submitted[0]["chunk_total"] == submitted[0]["chunk_produced"] == 1
        assert submitted[0]["recording_finish_unverified"] is True
        assert "unrecoverable_chunks" not in submitted[0]
        assert worker.items[item]["pieces"] == {0: b"prefix", 2: b"preserve"}
    finally:
        if puller._pool:
            puller._pool.shutdown()
