// Issue 571: retrying minutes work after cancel/failure must read as
// waiting/in-progress while the new job runs, not as the stale terminal
// state. The server still reports review_stage cancelled/failed until the
// worker starts, so the row helpers must let the attached queue entry win.
import assert from "node:assert/strict";
import { test } from "node:test";
import { badgeOf, describeSession } from "./policy.ts";

test("retry 571: queued retry after cancel waits instead of reading cancelled", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    review_stage: "cancelled",
    transcribe_status: "cancelled",
    minutes_current_version: 0,
    duration_seconds: 120,
    queue: { lane: "transcribe", position: 1, depth: 1, ahead: 1, running: false, stage: "queued" },
  };
  assert.equal(describeSession(row, 60), "대기 1번째 · 앞: 전사 1건 · 녹음 완료");
  assert.deepEqual(badgeOf(row), { text: "진행 중", tone: "progress" });
});

test("retry 571: running retry after failure progresses instead of reading failed", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    review_stage: "failed",
    transcribe_status: "completed",
    minutes_current_version: 0,
    duration_seconds: 120,
    queue: { lane: "transcribe", position: 0, depth: 0, running: true, stage: "running" },
  };
  assert.equal(describeSession(row, 60), "전사 중");
  assert.deepEqual(badgeOf(row), { text: "진행 중", tone: "progress" });
});

test("retry 571: old transcribe failure hides while the retry is queued", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    review_stage: "failed",
    transcribe_status: "failed",
    minutes_current_version: 0,
    duration_seconds: 120,
    queue: { lane: "transcribe", position: 2, depth: 2, ahead: 2, running: true, stage: "queued" },
  };
  assert.equal(describeSession(row, 60), "대기 2번째 · 앞: 전사 2건 · 녹음 완료");
});

test("retry 571: preserved minutes stay visible on the queued retry", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    review_stage: "failed",
    transcribe_status: "completed",
    minutes_current_version: 2,
    duration_seconds: 120,
    queue: { lane: "transcribe", position: 1, depth: 1, ahead: 1, running: false, stage: "queued" },
  };
  assert.equal(describeSession(row, 60), "대기 1번째 · 앞: 전사 1건 · 작성 완료 (판본 v2)");
});

test("retry 571: terminal text stays when no new job is attached", () => {
  assert.equal(describeSession({ session_id: "s", status: "completed", review_stage: "cancelled" } as any), "취소됨");
  assert.equal(describeSession({ session_id: "s", status: "completed", review_stage: "failed" } as any), "문제 발생");
  assert.equal(
    describeSession({ session_id: "s", status: "completed", review_stage: "failed", transcribe_status: "failed" } as any),
    "전사 실패",
  );
});
