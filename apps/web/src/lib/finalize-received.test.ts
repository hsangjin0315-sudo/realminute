import test from "node:test";
import assert from "node:assert/strict";
import { canFinalizeReceived, stoppedByText } from "./policy.ts";
import type { Session } from "../types.ts";

const s = (extra: Partial<Session>): Session => ({ session_id: "demo", ...extra }) as Session;

test("stoppedByText: the owner ending the stalled recording is not called someone else", () => {
  const text = stoppedByText(s({ stopped_by: { id: "owner@example.com", name: "Owner" }, stopped_by_owner: true }));
  assert.match(text, /녹음한 사람이 직접 끝냈습니다/);
  assert.doesNotMatch(text, /Owner|다른 사람/);
});

test("stoppedByText: someone else is named", () => {
  const text = stoppedByText(s({ stopped_by: { id: "other@example.com", name: "Other" }, stopped_by_owner: false }));
  assert.equal(text, "녹음 기기와 연결이 끊겨 Other님이 녹음을 끝냈습니다.");
});

test("stoppedByText: nothing without a recorded person", () => {
  assert.equal(stoppedByText(s({})), "");
  assert.equal(stoppedByText(s({ stopped_by: {} })), "");
});

test("canFinalizeReceived: only when the server says it is open on a completed session", () => {
  assert.equal(canFinalizeReceived(s({ status: "completed", finalize_received_open: true })), true);
  assert.equal(canFinalizeReceived(s({ status: "completed", finalize_received_open: false })), false);
  assert.equal(canFinalizeReceived(s({ status: "recording", finalize_received_open: true })), false);
  assert.equal(canFinalizeReceived(s({ status: "completed" })), false);
  assert.equal(canFinalizeReceived(null), false);
});
