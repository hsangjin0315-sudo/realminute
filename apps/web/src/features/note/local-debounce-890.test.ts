import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import { liveStore } from "../../lib/live.ts";
import { clearLocalNote } from "./local-note.ts";
import { bindLocal, bindNote, flushLocalNote, noteMemo, noteStore } from "./note-store.ts";

const keys = ["window", "localStorage", "document", "HTMLTextAreaElement", "HTMLInputElement"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

let store: Map<string, string>;
let writes: number;

beforeEach(() => {
  store = new Map();
  writes = 0;
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    setTimeout: (fn: () => void, ms = 0) => (ms >= 5000 ? 0 : setTimeout(fn, 0)),
    clearTimeout: (id: unknown) => clearTimeout(id as never), addEventListener() {},
  } });
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => {
      if (k === "ax-meetings-local-note") writes += 1;
      store.set(k, String(v));
    },
    removeItem: (k: string) => { store.delete(k); },
    get length() { return store.size; },
    key: (i: number) => [...store.keys()][i] ?? null,
  } });
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    activeElement: null, addEventListener() {}, visibilityState: "visible",
  } });
  Object.defineProperty(globalThis, "HTMLTextAreaElement", { configurable: true, value: class {} });
  Object.defineProperty(globalThis, "HTMLInputElement", { configurable: true, value: class {} });
  liveStore.set({ link: "down" });
  mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
  clearLocalNote();
});

afterEach(async () => {
  flushLocalNote();
  await bindNote(null, []);
  clearLocalNote();
  mock.restoreAll();
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

describe("local note writes on this device", () => {
  it("coalesces rapid long-memo keystrokes and flushes the latest text", async () => {
    await bindLocal();
    writes = 0;
    const id = noteStore.get().blocks[0].id;
    const first = `Example long line ${"x".repeat(6000)}-first`;
    const second = `Example long line ${"x".repeat(6000)}-second`;
    const third = `Example long line ${"x".repeat(6000)}-third`;
    noteMemo.updateText(id, first);
    noteMemo.updateText(id, second);
    noteMemo.updateText(id, third);
    assert.ok(writes < 3, `three rapid keystrokes wrote ${writes} times`);
    flushLocalNote();
    const stored = JSON.parse(store.get("ax-meetings-local-note") ?? "null");
    assert.ok(stored.blocks.some((b: { text: string }) => b.text === third), "the latest text lands after flush");
  });

  it("keeps short notes on this device synchronously", async () => {
    await bindLocal();
    writes = 0;
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example short line");
    const stored = JSON.parse(store.get("ax-meetings-local-note") ?? "null");
    assert.ok(stored.blocks.some((b: { text: string }) => b.text === "Example short line"));
    assert.ok(writes >= 1, "a short note writes through without waiting for a flush");
  });
});
