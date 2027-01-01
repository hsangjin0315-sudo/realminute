import assert from "node:assert/strict";
import { test } from "node:test";
import { BriefRequestTracker, shareBriefContextKey } from "./share-brief.ts";

test("BriefRequestTracker: 최신 요청의 응답만 살린다", () => {
  const tracker = new BriefRequestTracker();
  const first = tracker.next();
  assert.equal(tracker.isCurrent(first), true);
  assert.equal(tracker.current(), first);
  const second = tracker.next();
  assert.equal(tracker.isCurrent(first), false);
  assert.equal(tracker.isCurrent(second), true);
  assert.equal(tracker.current(), second);
});

test("shareBriefContextKey: 계정 전환 시에도 컨텍스트 키가 바뀐다", () => {
  const base = shareBriefContextKey("s1", 2, { id: "u1", who: "a@example.com", screen: "tab-1" });
  const otherUser = shareBriefContextKey("s1", 2, { id: "u2", who: "b@example.com", screen: "tab-1" });
  const reconnected = shareBriefContextKey("s1", 2, { id: "u1", who: "a@example.com", screen: "tab-2" });
  const signedOut = shareBriefContextKey("s1", 2, null);
  assert.notEqual(base, otherUser);
  assert.equal(base, reconnected);
  assert.notEqual(base, signedOut);
});
