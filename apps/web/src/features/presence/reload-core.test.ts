import { test } from "node:test";
import assert from "node:assert/strict";
import { QUIET_MS, canReload, reloadBlockers, staleness, type ReloadState } from "./reload-core.ts";

const idle: ReloadState = {
  recording: false, outboxChunks: false, composing: false, unsavedInfo: false, unsavedMemo: false, minutesEdit: false, dialogOpen: false,
  lastInputAt: null, now: 100_000,
};

test("an idle screen may reload", () => {
  assert.equal(canReload(idle), true);
  assert.equal(canReload({ ...idle, lastInputAt: idle.now - QUIET_MS }), true, "the last input was 3 s ago");
});

test("each condition alone blocks the reload", () => {
  const cases: [Partial<ReloadState>, string][] = [
    [{ recording: true }, "recording"],
    [{ outboxChunks: true }, "outboxChunks"],
    [{ composing: true }, "composing"],
    [{ unsavedInfo: true }, "unsavedInfo"],
    [{ unsavedMemo: true }, "unsavedMemo"],
    [{ minutesEdit: true }, "minutesEdit"],
    [{ dialogOpen: true }, "dialogOpen"],
    [{ lastInputAt: idle.now - QUIET_MS + 1 }, "typing"],
  ];
  for (const [patch, blocker] of cases) {
    const s = { ...idle, ...patch };
    assert.equal(canReload(s), false, blocker);
    assert.deepEqual(reloadBlockers(s), [blocker]);
  }
});

test("a screen is stale only when the server's number is higher", () => {
  assert.equal(staleness(2, 2, null), "fresh");
  assert.equal(staleness(1, 2, null), "fresh");
  assert.equal(staleness(undefined, 2, null), "fresh", "an older server without the number");
  assert.equal(staleness("3", 2, null), "fresh");
  assert.equal(staleness(Number.NaN, 2, null), "fresh");
  assert.equal(staleness(3, 2, null), "auto");
});

test("loop guard: one automatic reload per server number per tab", () => {
  assert.equal(staleness(3, 2, "3"), "manual", "already reloaded for 3");
  assert.equal(staleness(4, 2, "3"), "auto", "a newer server number may reload once more");
  assert.equal(staleness(3, 2, undefined), "manual", "storage that cannot be read never loops");
});
