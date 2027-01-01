import assert from "node:assert/strict";
import test from "node:test";
import {
  LIST_CACHE_MAX_ENTRIES,
  Limiter,
  TtlCache,
  filterSignature,
  listCacheKey,
  loadList,
  saveList,
  type StorageLike,
} from "./swr-cache.ts";

class MemStorage implements StorageLike {
  map = new Map<string, string>();
  get length() { return this.map.size; }
  key(i: number) { return [...this.map.keys()][i] ?? null; }
  getItem(k: string) { return this.map.get(k) ?? null; }
  setItem(k: string, v: string) { this.map.set(k, v); }
  removeItem(k: string) { this.map.delete(k); }
}

const F = { q: "", kind: "all", status: "all", sort: "date_desc" };

test("filterSignature ignores key order", () => {
  assert.equal(filterSignature({ a: 1, b: 2 }), filterSignature({ b: 2, a: 1 }));
  assert.notEqual(filterSignature({ a: 1 }), filterSignature({ a: 2 }));
});

test("cache key is scoped by filter and by user", () => {
  const a = listCacheKey("a@example.com", F);
  assert.notEqual(a, listCacheKey("b@example.com", F));
  assert.notEqual(a, listCacheKey("a@example.com", { ...F, kind: "x" }));
  assert.equal(a, listCacheKey(" A".concat("@EXAMPLE.COM "), F));
  assert.ok(listCacheKey("", F).includes(":-:"));
});

test("save then load round-trips only for the same key", () => {
  const st = new MemStorage();
  const k1 = listCacheKey("a@example.com", F);
  const k2 = listCacheKey("a@example.com", { ...F, kind: "x" });
  assert.equal(saveList(st, k1, [{ id: 1 }], 5, 1000), true);
  assert.deepEqual(loadList(st, k1, 2000), { rows: [{ id: 1 }], total: 5, savedAt: 1000 });
  assert.equal(loadList(st, k2, 2000), null);
  assert.equal(loadList(st, listCacheKey("b@example.com", F), 2000), null);
});

test("entry copied under another key is rejected", () => {
  const st = new MemStorage();
  const k1 = listCacheKey("a@example.com", F);
  const k2 = listCacheKey("b@example.com", F);
  saveList(st, k1, [1], 1, 0);
  st.setItem(k2, st.getItem(k1)!);
  assert.equal(loadList(st, k2, 1), null);
});

test("expired and corrupt entries are dropped", () => {
  const st = new MemStorage();
  const k = listCacheKey("a@example.com", F);
  saveList(st, k, [1], 1, 0);
  assert.equal(loadList(st, k, 10_000, 5_000), null);
  assert.equal(st.getItem(k), null);
  st.setItem(k, "{not json");
  assert.equal(loadList(st, k, 1), null);
  st.setItem(k, JSON.stringify({ key: k, rows: "x", total: 1, savedAt: 0 }));
  assert.equal(loadList(st, k, 1), null);
});

test("oversize payload is not saved and removes the old copy", () => {
  const st = new MemStorage();
  const k = listCacheKey("a@example.com", F);
  assert.equal(saveList(st, k, [1], 1, 0), true);
  assert.equal(saveList(st, k, ["x".repeat(500)], 1, 1, 300), false);
  assert.equal(st.getItem(k), null);
});

test("only the newest entries are kept", () => {
  const st = new MemStorage();
  for (let i = 0; i < LIST_CACHE_MAX_ENTRIES + 3; i++) {
    saveList(st, listCacheKey("a@example.com", { ...F, kind: `k${i}` }), [i], 1, i + 1);
  }
  assert.equal(st.length, LIST_CACHE_MAX_ENTRIES);
  assert.equal(loadList(st, listCacheKey("a@example.com", { ...F, kind: "k0" }), 100), null);
  assert.notEqual(loadList(st, listCacheKey("a@example.com", { ...F, kind: `k${LIST_CACHE_MAX_ENTRIES + 2}` }), 100), null);
});

test("storage exceptions never escape", () => {
  const boom: StorageLike = {
    length: 0,
    key() { throw new Error("denied"); },
    getItem() { throw new Error("denied"); },
    setItem() { throw new Error("quota"); },
    removeItem() { throw new Error("denied"); },
  };
  assert.equal(saveList(boom, "k", [1], 1, 0), false);
  assert.equal(loadList(boom, "k", 0), null);
  assert.equal(saveList(null, "k", [1], 1, 0), false);
  assert.equal(loadList(null, "k", 0), null);
});

test("TtlCache expires entries", () => {
  let t = 0;
  const c = new TtlCache<string>(30_000, 20, () => t);
  c.set("a", "x");
  t = 29_999;
  assert.equal(c.get("a"), "x");
  t = 60_000;
  assert.equal(c.get("a"), undefined);
  assert.equal(c.size, 0);
});

test("TtlCache evicts least recently used beyond max", () => {
  const c = new TtlCache<number>(1000, 3, () => 0);
  c.set("a", 1); c.set("b", 2); c.set("c", 3);
  c.get("a");
  c.set("d", 4);
  assert.equal(c.get("b"), undefined);
  assert.equal(c.get("a"), 1);
  assert.equal(c.size, 3);
});

test("TtlCache.take removes the entry", () => {
  const c = new TtlCache<number>(1000, 3, () => 0);
  c.set("a", 1);
  assert.equal(c.take("a"), 1);
  assert.equal(c.get("a"), undefined);
});

test("Limiter runs at most 2 at a time, drops oldest queued, swallows errors", async () => {
  const lim = new Limiter(2, 3);
  let running = 0, peak = 0;
  const done: number[] = [];
  const gates: (() => void)[] = [];
  const mk = (n: number) => async () => {
    running++; peak = Math.max(peak, running);
    await new Promise<void>((r) => gates.push(r));
    running--; done.push(n);
    if (n === 5) throw new Error("fail");
  };
  for (let i = 1; i <= 7; i++) lim.schedule(mk(i));
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(lim.active, 2);
  while (gates.length || lim.active) {
    gates.shift()?.();
    await new Promise((r) => setTimeout(r, 0));
  }
  assert.equal(peak, 2);
  // 1 and 2 start immediately (schedule pumps synchronously... tasks start on a microtask),
  // so the queue is trimmed to the newest 3 before they are taken.
  assert.equal(done.length, 5);
});
