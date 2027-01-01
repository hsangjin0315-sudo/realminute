import { describe, it } from "node:test";
import assert from "node:assert/strict";
import type { Session } from "../types.ts";
import { canEndPausedRecording } from "./policy.ts";

const row = (extra: Partial<Session>) => ({ session_id: "s1", status: "recording", ...extra }) as Session;

describe("canEndPausedRecording", () => {
  it("is on only while the server says a saved backup covers a paused recording", () => {
    assert.equal(canEndPausedRecording(row({ paused_end_allowed: true })), true);
    assert.equal(canEndPausedRecording(row({ paused_end_allowed: false })), false);
    assert.equal(canEndPausedRecording(row({})), false);
    assert.equal(canEndPausedRecording(row({ status: "completed", paused_end_allowed: true })), false);
    assert.equal(canEndPausedRecording(null), false);
  });
});
