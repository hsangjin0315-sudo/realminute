// 클라우드 묶음 전송 규칙 시험.
import { test } from "node:test";
import assert from "node:assert/strict";
import { BUNDLE_CHUNKS, BUNDLE_MS, bundleWaitMs, takeBundle } from "./bundle.ts";

const mk = (n: number, at?: number) => Array.from({ length: n }, (_, seq) => ({ seq, at }));

test("takeBundle: 10개 미만이고 10초 안이면 기다린다", () => {
  const q = mk(9);
  assert.deepEqual(takeBundle(q, 1000, false), []);
  assert.equal(q.length, 9);
  assert.equal(bundleWaitMs(q, 1000), BUNDLE_MS);
});

test("takeBundle: 10개가 차면 바로, 밀린 줄은 10개씩 꺼낸다", () => {
  const q = mk(25);
  assert.equal(takeBundle(q, 0, false).length, BUNDLE_CHUNKS);
  assert.equal(takeBundle(q, 0, false).length, BUNDLE_CHUNKS);
  assert.deepEqual(takeBundle(q, 0, false), []);  // 남은 5개는 때를 기다린다
  assert.equal(q.length, 5);
});

test("takeBundle: 가장 오래된 조각이 10초 되면 있는 만큼 보낸다", () => {
  const q = mk(3);
  takeBundle(q, 0, false);  // at 찍기
  assert.deepEqual(takeBundle(q, BUNDLE_MS - 1, false), []);
  assert.equal(bundleWaitMs(q, BUNDLE_MS - 1), 1);
  assert.equal(takeBundle(q, BUNDLE_MS, false).length, 3);
  assert.equal(bundleWaitMs(q, BUNDLE_MS), null);
});

test("takeBundle: flush면 모자라도 바로 보낸다", () => {
  const q = mk(2);
  assert.equal(takeBundle(q, 0, true).length, 2);
  assert.deepEqual(takeBundle(q, 0, true), []);
});
