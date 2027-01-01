// Issue 508: a transcribe job killed by a server restart must read as
// interrupted with a retry hint, never as audio-only/completed, while a
// re-queued retry still reads as waiting/in-progress.
import assert from "node:assert/strict";
import { test } from "node:test";
import { badgeOf, describeSession } from "./policy.ts";

test("restart 508: interrupted transcribe is not audio-only", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    status_bucket: "failed",
    review_stage: "idle",
    transcribe_status: "unclear_retry_needed",
    minutes_current_version: 0,
    duration_seconds: 600,
  };
  assert.deepEqual(badgeOf(row), { text: "문제 발생", tone: "danger" });
  assert.equal(describeSession(row, 60), "전사 중단 · 다시 시도");
});

test("restart 508: preserved minutes stay visible on the interrupted transcribe", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    status_bucket: "failed",
    review_stage: "idle",
    transcribe_status: "unclear_retry_needed",
    minutes_current_version: 2,
    duration_seconds: 600,
  };
  assert.equal(describeSession(row, 60), "전사 중단 · 다시 시도 (기존 판본 v2 보존)");
});

test("restart 508: queued retry after the interruption waits instead of reading interrupted", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    status_bucket: "failed",
    review_stage: "idle",
    transcribe_status: "unclear_retry_needed",
    minutes_current_version: 0,
    duration_seconds: 600,
    queue: { lane: "transcribe", position: 1, depth: 1, ahead: 1, running: false, stage: "queued" },
  };
  assert.deepEqual(badgeOf(row), { text: "진행 중", tone: "progress" });
});
