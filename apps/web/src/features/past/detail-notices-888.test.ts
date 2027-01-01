import { describe, it } from "node:test";
import assert from "node:assert/strict";
import type { Session } from "../../types.ts";
import { visibleDetailNotices } from "./detail-notices.ts";

const base = (extra: Partial<Session> = {}): Session =>
  ({ session_id: "m", title: "demo", status: "completed", ...extra }) as Session;

const stalled = (): Session => base({ status: "recording", recording_stalled: true, audio_silence_sec: 90 });
const finalize = (): Session => base({ finalize_received_open: true });
const unsafeSilent = (): Session => base({ audio_check: { silent: true } });
const hold = (): Session => base({ review_stage: "transcript_low" });
const withIssues = (): Session => base({
  recording_issues: [{
    kind: "audio_gap", label: "빠진 구간", detail: "들을 수 없음",
    ranges: [["00:00:10", "00:00:16"]], fallback: "", outcome: "unresolved", at: "",
  }],
});
const withDropout = (): Session => base({ audio_check: { spans: [[60, 150]] } });

describe("header notices lead with what needs action", () => {
  it("no notices for a plain meeting", () => {
    assert.deepEqual(visibleDetailNotices(base()), []);
    assert.deepEqual(visibleDetailNotices(null), []);
  });

  it("a single notice leads alone", () => {
    assert.deepEqual(visibleDetailNotices(finalize()), ["finalize"]);
    assert.deepEqual(visibleDetailNotices(hold()), ["hold"]);
  });

  it("an actionable notice leads over informational ones", () => {
    const order = visibleDetailNotices({ ...finalize(), ...withDropout(), ...withIssues() });
    assert.equal(order[0], "finalize");
    assert.deepEqual([...order].sort(), ["dropout", "finalize", "issues"]);
  });

  it("trash and stall outrank lower warnings", () => {
    assert.deepEqual(visibleDetailNotices({ ...withIssues(), status: "deleted" })[0], "deleted");
    const both = visibleDetailNotices({ ...withDropout(), ...stalled() });
    assert.equal(both[0], "stalled");
  });

  it("an unusable silent recording outranks plain issues", () => {
    const order = visibleDetailNotices({ ...unsafeSilent(), ...withIssues() });
    assert.equal(order[0], "unsafe");
  });

  it("memo-only silent audio is informational, dropout needs no action", () => {
    assert.deepEqual(visibleDetailNotices({ ...unsafeSilent(), last_transcript_receipt: { mode: "memo_only" } }), ["silent"]);
    assert.deepEqual(visibleDetailNotices(withDropout()), ["dropout"]);
  });
});
