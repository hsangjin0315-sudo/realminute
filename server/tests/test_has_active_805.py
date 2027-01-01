#!/usr/bin/env python3
"""has_active covers jobs waiting for the user's answer."""
from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from realminute.job import JobStore
from realminute.pretranscribe import PRETRANSCRIBE_ENV, PretranscribeWorker


def test_has_active_covers_awaiting_answer():
    with tempfile.TemporaryDirectory() as tmp:
        store = JobStore(Path(tmp) / "_jobs")
        store.create("job-wait-1", "sess-1", "minutes", {"kind": "new"})
        store.update("job-wait-1", stage="awaiting_answer",
                     result={"questions": [{"id": "q1", "question": "Q?"}]})
        active = store.find_active("sess-1", "minutes")
        assert active is not None and active["stage"] == "awaiting_answer"
        assert store.has_active() is True


def test_pretranscribe_yields_busy_while_answer_pending():
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        store = JobStore(base / "_jobs")
        store.create("job-wait-1", "sess-1", "minutes", {"kind": "new"})
        store.update("job-wait-1", stage="awaiting_answer",
                     result={"questions": [{"id": "q1", "question": "Q?"}]})
        worker = PretranscribeWorker(
            session_manager=SimpleNamespace(sessions={}),
            job_store=store,
            recordings_dir=base,
            transcriber=lambda: object(),
            engine_for=lambda lang: "x",
        )
        with mock.patch.dict("os.environ", {PRETRANSCRIBE_ENV: "1"}):
            assert worker.run_once() == "busy"
