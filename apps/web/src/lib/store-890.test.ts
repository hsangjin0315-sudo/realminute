import assert from "node:assert/strict";
import test from "node:test";
import { createStore, valueEqual } from "./store.ts";

test("a set that changes nothing does not notify subscribers", () => {
  const store = createStore({ title: "Example", count: 2 });
  let calls = 0;
  store.subscribe(() => { calls += 1; });
  store.set({ title: "Example" });
  assert.equal(calls, 0);
  store.set({});
  assert.equal(calls, 0);
  store.set((s) => ({ count: s.count }));
  assert.equal(calls, 0);
  store.set({ count: 3 });
  assert.equal(calls, 1);
  assert.equal(store.get().count, 3);
});

test("an identical array patch does not notify, a changed one does", () => {
  const store = createStore({ coeditors: ["Ana", "Bo"], note: "hi" });
  let calls = 0;
  store.subscribe(() => { calls += 1; });
  store.set({ coeditors: ["Ana", "Bo"] });
  assert.equal(calls, 0);
  store.set({ coeditors: ["Ana", "Bo", "Cy"] });
  assert.equal(calls, 1);
  store.set({ coeditors: ["Ana", "Bo", "Cy"] });
  assert.equal(calls, 1);
});

test("selector results compare by value, not by reference", () => {
  assert.equal(valueEqual(2, 2), true);
  assert.equal(valueEqual(2, 3), false);
  assert.equal(valueEqual(["a", "b"], ["a", "b"]), true);
  assert.equal(valueEqual(["a"], ["a", "b"]), false);
  assert.equal(valueEqual({ a: 1 }, { a: 1 }), false);
  assert.equal(valueEqual(Number.NaN, Number.NaN), true);
});
