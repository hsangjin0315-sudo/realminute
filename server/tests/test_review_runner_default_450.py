#!/usr/bin/env python3
"""#450: pytest runs never reach the real review model through the default runner.

The production default review runner is the real Codex adapter, so a test
that drives authoring/review without pinning a fake runner would invoke the
real model. Under pytest the default must resolve to the passed-in runner
instead; the real adapter stays available only through explicit injection.
"""
from __future__ import annotations

import os
import unittest

import realminute.job as job


class TestDefaultReviewRunnerStaysOffRealModel(unittest.TestCase):
    def test_default_build_returns_author_runner(self):
        if os.environ.get("MINUTES_ALLOW_REAL_MODEL") == "1":
            self.skipTest("real-model opt-in run")
        sentinel = object()
        self.assertIs(job.build_review_runner(sentinel), sentinel)

    def test_explicit_codex_mode_still_available(self):
        runner = job.build_review_runner(object(), mode="codex", codex_bin="/tmp/sess/codex")
        self.assertIs(type(runner), job.CodexReviewAdapter)
