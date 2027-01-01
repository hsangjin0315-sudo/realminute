import assert from "node:assert/strict";
import { test } from "node:test";
import { describeSession } from "./policy.ts";

test("describeSession: paused recording shows 일시정지 중", () => {
  assert.equal(
    describeSession({ session_id: "a", status: "recording", paused: true }),
    "일시정지 중",
  );
});

test("describeSession: pause wins over stall and relay backlog (#601)", () => {
  const stalled = {
    session_id: "a",
    status: "recording",
    paused: true,
    recording_stalled: true,
    audio_silence_sec: 185,
  };
  assert.equal(describeSession(stalled), "일시정지 중");
  const backlog = {
    session_id: "a",
    status: "recording",
    paused: true,
    recording_relay: "cloud",
    relay_behind_parts: 130,
    audio_silence_sec: 300,
  };
  assert.equal(describeSession(backlog), "일시정지 중");
});
