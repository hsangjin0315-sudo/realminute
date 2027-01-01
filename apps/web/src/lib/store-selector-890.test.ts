import assert from "node:assert/strict";
import test from "node:test";
import { renderHook } from "./hook-render.ts";
import { createStore, useStore } from "./store.ts";

test("a selector that reads a different entry sees the new value without a store change", () => {
  const store = createStore({ values: { a: 1, b: 2 }, tick: 0 });
  const hook = renderHook<"a" | "b", number>((id) => useStore(store, (s) => s.values[id]), "a");
  assert.equal(hook.current, 1);
  hook.update("b");
  assert.equal(hook.current, 2);
  hook.update("a");
  assert.equal(hook.current, 1);
  hook.unmount();
});

test("switching between a selector and the whole store shows the current value", () => {
  const store = createStore({ values: { a: 1 }, tick: 0 });
  const hook = renderHook<boolean, unknown>((whole) => (whole ? useStore(store) : useStore(store, (s) => s.tick)), false);
  assert.equal(hook.current, 0);
  hook.update(true);
  assert.deepEqual(hook.current, store.get());
  hook.update(false);
  assert.equal(hook.current, 0);
  hook.unmount();
});

test("an unrelated store change does not re-render a selector reader", () => {
  const store = createStore({ watched: "keep", tick: 0 });
  let renders = 0;
  const hook = renderHook(() => {
    renders += 1;
    return useStore(store, (s) => s.watched);
  }, undefined);
  assert.equal(hook.current, "keep");
  store.set({ tick: 1 });
  assert.equal(renders, 1);
  assert.equal(hook.current, "keep");
  store.set({ watched: "changed" });
  assert.equal(renders, 2);
  assert.equal(hook.current, "changed");
  hook.unmount();
});

test("a derived array selector keeps a stable snapshot across unrelated changes", () => {
  const store = createStore({ blocks: [{ text: "a" }, { text: " " }], tick: 0 });
  const seen: unknown[] = [];
  const hook = renderHook(() => {
    const count = useStore(store, (s) => s.blocks.filter((b) => b.text.trim()).length);
    seen.push(count);
    return count;
  }, undefined);
  assert.equal(hook.current, 1);
  store.set({ tick: 7 });
  assert.equal(seen.length, 1);
  hook.unmount();
});
