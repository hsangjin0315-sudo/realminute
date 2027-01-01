import { test } from "node:test";
import assert from "node:assert/strict";
import { donutArcs, donutCenter } from "./progress-donut-core.ts";

const L = ["음성 접수", "음성 전사", "작성·검토", "완료"];

test("donut: past steps full, current step only as far as counted", () => {
  const arcs = donutArcs(4, 1, { done: 3, total: 12 });
  assert.deepEqual(arcs.map((a) => a.fill), [1, 0.25, 0, 0]);
  assert.equal(arcs[1].current, true);
});

test("donut: without a count the current step stays empty", () => {
  assert.deepEqual(donutArcs(4, 2, null).map((a) => a.fill), [1, 1, 0, 0]);
});

test("donut: the last step fills the whole ring", () => {
  assert.deepEqual(donutArcs(4, 3).map((a) => a.fill), [1, 1, 1, 1]);
});

test("donut center: percent only from a real count, otherwise the step", () => {
  assert.equal(donutCenter(L, 1, { done: 5, total: 20 }).big, "25%");
  assert.equal(donutCenter(L, 2, null).big, "3/4");
  assert.equal(donutCenter(L, 2, null).small, "작성·검토 단계");
  assert.equal(donutCenter(L, 3).big, "완료");
  assert.equal(donutCenter(L, 1, { done: 0, total: 0 }).big, "2/4");
});
