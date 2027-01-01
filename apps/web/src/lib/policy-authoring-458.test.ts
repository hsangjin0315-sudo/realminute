// Issue 458: the meeting list row must read in-progress while a fresh minutes
// job is authoring (transcription done, no minutes yet). The server used to
// leave review_stage "idle" for the whole run, and the row helpers ignored
// the running job attached as queue.stage, so the row rendered as a finished
// audio-only meeting ("녹음 완료" / "녹음만") and dropped out of live polling.
import assert from "node:assert/strict";
import { test } from "node:test";
import { badgeOf, describeSession } from "./policy.ts";
import { isLive } from "../features/past/past-store.ts";

test("authoring row 458: fresh authoring reads in-progress, not audio-only", () => {
  // GET /api/meetings/sessions row while the minutes job is authoring.
  const row: any = {
    session_id: "demo",
    status: "completed",
    duration_seconds: 600,
    transcribe_status: "completed",
    review_stage: "idle",
    minutes_current_version: null,
    queue: { lane: "author", position: 0, depth: 0, running: true, stage: "authoring" },
  };
  assert.equal(describeSession(row, 60), "회의록 작성·검토 중");
  assert.deepEqual(badgeOf(row), { text: "진행 중", tone: "progress" });
  assert.equal(isLive(row), true);
});

test("authoring row 458: review_stage authoring alone reads in-progress", () => {
  const row: any = {
    session_id: "demo",
    status: "completed",
    duration_seconds: 600,
    transcribe_status: "completed",
    review_stage: "authoring",
    minutes_current_version: null,
    queue: null,
  };
  assert.equal(describeSession(row, 60), "회의록 작성·검토 중");
  assert.deepEqual(badgeOf(row), { text: "진행 중", tone: "progress" });
  assert.equal(isLive(row), true);
});

test("authoring row 458: idle rows without a running job are untouched", () => {
  const idle: any = {
    session_id: "demo",
    status: "completed",
    duration_seconds: 600,
    transcribe_status: "completed",
    review_stage: "idle",
    minutes_current_version: null,
    queue: null,
  };
  assert.equal(describeSession(idle, 60), "녹음 완료");
  assert.deepEqual(badgeOf(idle), { text: "녹음만", tone: "neutral" });
  assert.equal(isLive(idle), false);
  // A running queue entry without a job stage keeps the old reading.
  const stageless: any = {
    ...idle,
    queue: { lane: "transcribe", position: 0, depth: 0, running: true },
  };
  assert.equal(describeSession(stageless, 60), "녹음 완료");
  assert.deepEqual(badgeOf(stageless), { text: "녹음만", tone: "neutral" });
  assert.equal(isLive(stageless), false);
});
