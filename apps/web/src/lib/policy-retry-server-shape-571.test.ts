// Issue 571 follow-up: badgeOf must give an active queued retry precedence,
// using the payload shape the server actually sends after the accept-time
// reset. The endpoint resets only review_stage to idle; transcribe_status and
// status_bucket keep the old terminal values while the new job waits/runs, so
// the badge has to read the attached queue entry, not the bucket.
import assert from "node:assert/strict";
import { test } from "node:test";
import { badgeOf, describeSession } from "./policy.ts";

test("retry 571: queued retry after cancel reads waiting, server-shaped", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    status_bucket: "active",
    review_stage: "idle",
    transcribe_status: "cancelled",
    minutes_current_version: 0,
    duration_seconds: 120,
    queue: { lane: "transcribe", position: 1, depth: 1, ahead: 1, running: false, stage: "queued" },
  };
  assert.equal(describeSession(row, 60), "대기 1번째 · 앞: 전사 1건 · 녹음 완료");
  assert.deepEqual(badgeOf(row), { text: "진행 중", tone: "progress" });
});

test("retry 571: queued retry after transcribe failure reads waiting, server-shaped", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    status_bucket: "failed",
    review_stage: "idle",
    transcribe_status: "failed",
    minutes_current_version: 0,
    duration_seconds: 120,
    queue: { lane: "transcribe", position: 2, depth: 2, ahead: 2, running: true, stage: "queued" },
  };
  assert.equal(describeSession(row, 60), "대기 2번째 · 앞: 전사 2건 · 녹음 완료");
  assert.deepEqual(badgeOf(row), { text: "진행 중", tone: "progress" });
});

test("retry 571: running retry after failure progresses, server-shaped", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    status_bucket: "failed",
    review_stage: "idle",
    transcribe_status: "failed",
    minutes_current_version: 0,
    duration_seconds: 120,
    queue: { lane: "transcribe", position: 0, depth: 0, running: true, stage: "running" },
  };
  assert.equal(describeSession(row, 60), "전사 중");
  assert.deepEqual(badgeOf(row), { text: "진행 중", tone: "progress" });
});

test("retry 571: terminal text and badge stay when no new job is attached", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    status_bucket: "failed",
    review_stage: "cancelled",
    transcribe_status: "cancelled",
    minutes_current_version: 0,
    duration_seconds: 120,
    queue: null,
  };
  assert.equal(describeSession(row, 60), "취소됨");
  assert.deepEqual(badgeOf(row), { text: "회의록 작성 취소", tone: "neutral" });
});

test("retry 571: stageless running queue without a job stage keeps the old reading", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    status_bucket: "active",
    review_stage: "idle",
    transcribe_status: "completed",
    minutes_current_version: 0,
    duration_seconds: 600,
    queue: { lane: "transcribe", position: 0, depth: 0, running: true },
  };
  assert.equal(describeSession(row, 60), "녹음 완료");
  assert.deepEqual(badgeOf(row), { text: "녹음만", tone: "neutral" });
});

test("retry 571: awaiting-answer queue keeps the answer badge", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    status_bucket: "awaiting",
    review_stage: "awaiting_answer",
    transcribe_status: "completed",
    minutes_current_version: 0,
    duration_seconds: 120,
    queue: { lane: "transcribe", position: 0, depth: 0, running: true, stage: "awaiting_answer" },
  };
  assert.deepEqual(badgeOf(row), { text: "답변 필요", tone: "warn" });
});
