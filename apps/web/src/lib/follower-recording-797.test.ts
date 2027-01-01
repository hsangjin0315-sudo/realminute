import assert from "node:assert/strict";
import { test } from "node:test";
import { followerRecordingLabel, recordingElapsedSec } from "./policy.ts";

test("follower label shows recorder name with live recording", () => {
  const label = followerRecordingLabel({
    session_id: "a",
    status: "recording",
    owner_name: "지민",
  });
  assert.equal(label, "지민님이 녹음 중");
});

test("follower label falls back to bare recording without owner", () => {
  assert.equal(
    followerRecordingLabel({ session_id: "a", status: "recording" }),
    "녹음 중",
  );
});

test("follower label shows paused and stalled states with owner", () => {
  assert.equal(
    followerRecordingLabel({ session_id: "a", status: "recording", paused: true, owner_name: "지민" }),
    "지민님이 일시정지 중",
  );
  const stalled = followerRecordingLabel({
    session_id: "a",
    status: "recording",
    recording_stalled: true,
    audio_silence_sec: 185,
    owner_name: "지민",
  });
  assert.match(stalled, /지민님이 녹음 중 · 업로드 끊김/);
  assert.match(stalled, /\(3분 5초째\)/);
});

test("follower label covers relay backlog and sealed states", () => {
  assert.match(
    followerRecordingLabel({
      session_id: "a",
      status: "recording",
      relay_behind_parts: 130,
      owner_name: "지민",
    }),
    /서버로 옮기는 중/,
  );
  assert.match(
    followerRecordingLabel({ session_id: "a", status: "recording", relay_sealed: true }),
    /마치는 중/,
  );
});

test("recordingElapsedSec clamps and rejects bad input", () => {
  const now = Date.parse("2026-10-26T12:00:00+09:00");
  const start = new Date(now - 754 * 1000).toISOString();
  assert.equal(recordingElapsedSec(start, now), 754);
  assert.equal(recordingElapsedSec(new Date(now + 60_000).toISOString(), now), 0);
  assert.equal(recordingElapsedSec(undefined, now), null);
  assert.equal(recordingElapsedSec("", now), null);
  assert.equal(recordingElapsedSec("not-a-date", now), null);
});
