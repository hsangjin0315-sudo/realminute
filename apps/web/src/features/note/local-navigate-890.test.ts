import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import type { Session } from "../../types.ts";
import { liveStore } from "../../lib/live.ts";
import { clearLocalNote } from "./local-note.ts";
import { bindLocal, bindNote, flushLocalNote, noteMemo, noteStore } from "./note-store.ts";

const keys = ["window", "localStorage", "document", "HTMLTextAreaElement", "HTMLInputElement"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

let store: Map<string, string>;

beforeEach(() => {
  store = new Map();
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    setTimeout: (fn: () => void, ms = 0) => (ms >= 5000 ? 0 : setTimeout(fn, 0)),
    clearTimeout: (id: unknown) => clearTimeout(id as never), addEventListener() {},
  } });
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => { store.set(k, String(v)); },
    removeItem: (k: string) => { store.delete(k); },
    get length() { return store.size; },
    key: (i: number) => [...store.keys()][i] ?? null,
  } });
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    activeElement: null, addEventListener() {}, visibilityState: "visible",
  } });
  Object.defineProperty(globalThis, "HTMLTextAreaElement", { configurable: true, value: class {} });
  Object.defineProperty(globalThis, "HTMLInputElement", { configurable: true, value: class {} });
  Object.defineProperty(globalThis, "Element", { configurable: true, value: class {} });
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
  Reflect.deleteProperty(globalThis, "Element");
});

const sleep = (ms: number) => new Promise<void>((resolve) => { setTimeout(resolve, ms); });
const session = (sid: string) => ({ session_id: sid }) as Session;
const storedBlocks = () => (JSON.parse(store.get("ax-meetings-local-note") ?? "null") as { blocks: Array<{ text: string }> }).blocks;

describe("a pending local write across navigation", () => {
  it("keeps the local draft when a meeting opens before the debounce fires", async () => {
    await bindLocal();
    const id = noteStore.get().blocks[0].id;
    noteMemo.updateText(id, `Example long line ${"x".repeat(6000)}-first`);
    noteMemo.updateText(id, `Example long line ${"x".repeat(6000)}-second`);
    await bindNote(session("demo-navigate-890"), []);
    await sleep(450);
    assert.ok(storedBlocks().some((b) => b.text.endsWith("-second")), "the pending local text survives navigation");
  });

  it("keeps the local draft when landing replaces the binding before the debounce fires", async () => {
    await bindLocal();
    const id = noteStore.get().blocks[0].id;
    noteMemo.updateText(id, `Example long line ${"y".repeat(6000)}-first`);
    noteMemo.updateText(id, `Example long line ${"y".repeat(6000)}-second`);
    await bindNote(null, []);
    await sleep(450);
    assert.ok(storedBlocks().some((b) => b.text.endsWith("-second")), "the pending local text survives landing");
  });

  it("flushes the pending write before the draft is stashed for undo", async () => {
    await bindLocal();
    const id = noteStore.get().blocks[0].id;
    noteMemo.updateText(id, `Example long line ${"z".repeat(6000)}-first`);
    noteMemo.updateText(id, `Example long line ${"z".repeat(6000)}-second`);
    flushLocalNote();
    await sleep(450);
    assert.ok(storedBlocks().some((b) => b.text.endsWith("-second")), "the stashed draft holds the latest text");
  });
});
