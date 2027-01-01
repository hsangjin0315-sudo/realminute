import assert from "node:assert/strict";
import { test } from "node:test";
import { createCancelGuard } from "./cancel-guard.ts";

test("cancel guard: 보내는 중에는 두 번째 누름을 막고, 끝나면 다시 허용한다", () => {
  const g = createCancelGuard(() => 0);
  assert.equal(g.begin(), true);
  assert.equal(g.busy(), true);
  assert.equal(g.begin(), false);
  g.end(false);
  assert.equal(g.busy(), false);
  assert.equal(g.begin(), true);
});

test("cancel guard: 취소 성공 직후의 늦은 '일하는 중' 응답만 잠시 무시한다", () => {
  let t = 1000;
  const g = createCancelGuard(() => t, 3000);
  assert.equal(g.shouldIgnoreStage("running"), false);
  g.begin();
  g.end(true);
  assert.equal(g.shouldIgnoreStage("running"), true);
  assert.equal(g.shouldIgnoreStage("authoring"), true);
  assert.equal(g.shouldIgnoreStage("cancelled"), false);
  assert.equal(g.shouldIgnoreStage("failed"), false);
  assert.equal(g.shouldIgnoreStage(undefined), false);
  t += 3001;
  assert.equal(g.shouldIgnoreStage("running"), false);
});

test("cancel guard: 취소가 실패하면 상태 응답을 무시하지 않는다", () => {
  const g = createCancelGuard(() => 0);
  g.begin();
  g.end(false);
  assert.equal(g.shouldIgnoreStage("running"), false);
});
