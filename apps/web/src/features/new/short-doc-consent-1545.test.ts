import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import { confirmShortRecording, setShortConfirmUiAvailable, shortRecordingChoice } from "../../lib/attachment-submission.ts";
import { isInlineShortGate } from "./short-inline.ts";
import { noteAnnounce, __resetNoteFocusForTest } from "../past/note-announce.ts";

async function waitShortChoice() {
  for (let i = 0; i < 60 && !shortRecordingChoice.get().pending; i++) await new Promise((r) => setImmediate(r));
  const pending = shortRecordingChoice.get().pending;
  assert.ok(pending);
  return pending;
}

describe("short doc consent after a doc-initiated make (#1545)", () => {
  beforeEach(() => {
    __resetNoteFocusForTest();
    setShortConfirmUiAvailable(true);
  });

  afterEach(() => {
    shortRecordingChoice.get().pending?.choose(false);
    setShortConfirmUiAvailable(false);
    __resetNoteFocusForTest();
    mock.restoreAll();
  });

  it("a doc-awaited consent is not inline even when the gate shows the same recording", () => {
    assert.equal(isInlineShortGate(true, "short-gate", "recording", "synthetic-same", "synthetic-same", true), false);
    assert.equal(isInlineShortGate(true, "short-gate", "recording", "synthetic-same", "synthetic-same", false), true);
    assert.equal(isInlineShortGate(true, "short-gate", "recording", "synthetic-other", "synthetic-same", false), false);
    assert.equal(isInlineShortGate(false, "short-gate", "recording", "synthetic-same", "synthetic-same", false), false);
  });

  it("arming a short consent announces the question where the user is", async () => {
    const task = confirmShortRecording(() => true, "synthetic-announce");
    const pending = await waitShortChoice();
    assert.match(noteAnnounce.get().text, /그래도 회의록을 만들까요/);
    pending.choose(false);
    assert.equal(await task, false);
    assert.equal(shortRecordingChoice.get().pending, null);
  });

  it("declining the doc consent returns focus to the doc button even when focus was stolen", async () => {
    const store = await import("../past/past-store.ts");
    const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
    const originalDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
    const originalFetch = globalThis.fetch;
    const originalLocalStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
    const originalSessionStorage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
    let focused = 0;
    const gateBtn = {};
    const docBtn = { disabled: false, focus() { focused += 1; } };
    try {
      const storage = new Map<string, string>();
      Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
        getItem: (k: string) => storage.get(k) ?? null,
        setItem: (k: string, v: string) => { storage.set(k, v); },
        removeItem: (k: string) => { storage.delete(k); },
      } });
      Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
        getItem: (k: string) => storage.get(k) ?? null,
        setItem: (k: string, v: string) => { storage.set(k, v); },
        removeItem: (k: string) => { storage.delete(k); },
      } });
      (globalThis as Record<string, unknown>).window = {
        setTimeout: (fn: () => void) => setTimeout(fn, 0),
        clearTimeout: (t: unknown) => clearTimeout(t as never),
        setInterval: () => 0,
        clearInterval: () => {},
      };
      Object.defineProperty(globalThis, "document", { configurable: true, value: {
        body: {},
        activeElement: gateBtn,
        querySelector: (sel: string) => (sel === "[data-make-minutes]" ? docBtn : null),
        addEventListener: () => {},
        removeEventListener: () => {},
      } });
      mock.method(globalThis, "fetch", async (url: unknown) => {
        const path = new URL(String(url), "http://localhost").pathname;
        if (path === "/api/meetings/session") {
          return Response.json({ ok: true, session: { session_id: "synthetic-focus", title: "Example synthetic-focus", status: "completed", status_bucket: "active" } });
        }
        if (String(url).includes("/api/meetings/transcribe")) {
          return Response.json({ ok: false, block: "recording-too-short", error: "Synthetic short recording" }, { status: 422 });
        }
        return Response.json({ ok: true });
      });
      store.pastStore.set({ selected: { session_id: "synthetic-focus", title: "Example synthetic-focus", status: "completed", status_bucket: "active" },
        viewSid: "synthetic-focus", localView: false, sessions: [], detailError: "", detailRetry: null } as never);
      const task = store.retryDetail();
      const pending = await waitShortChoice();
      for (let i = 0; i < 20 && store.pastStore.get().retrying !== true; i++) await new Promise((r) => setImmediate(r));
      assert.equal(store.pastStore.get().retrying, true);
      pending.choose(false);
      await task;
      for (let i = 0; i < 30 && focused === 0; i++) await new Promise((r) => setTimeout(r, 5));
      assert.match(store.pastStore.get().detailError, /보관/);
      assert.equal(store.pastStore.get().retrying, false);
      assert.ok(focused > 0);
    } finally {
      if (originalWindow) Object.defineProperty(globalThis, "window", originalWindow);
      else Reflect.deleteProperty(globalThis, "window");
      if (originalDocument === undefined) Reflect.deleteProperty(globalThis, "document");
      else Object.defineProperty(globalThis, "document", originalDocument);
      globalThis.fetch = originalFetch;
      if (originalLocalStorage) Object.defineProperty(globalThis, "localStorage", originalLocalStorage);
      else Reflect.deleteProperty(globalThis, "localStorage");
      if (originalSessionStorage) Object.defineProperty(globalThis, "sessionStorage", originalSessionStorage);
      else Reflect.deleteProperty(globalThis, "sessionStorage");
    }
  });
});
