import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());

let timers: Array<() => void>;

function stubWindowTimer(): void {
  timers = [];
  (globalThis as any).window = {
    setTimeout: (fn: () => void) => { timers.push(fn); return timers.length; },
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
  };
}

function stubClipboard(write: (text: string) => Promise<void>): void {
  Object.defineProperty(globalThis, "navigator", {
    value: { clipboard: { writeText: write } },
    configurable: true,
    writable: true,
  });
}

describe("clipboard completion stays with the initiating meeting (1246)", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
    stubWindowTimer();
    mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
  });

  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
  });

  it("a resolving copy does not mark the meeting navigated to mid-copy", async () => {
    wsOp().bind("synthetic-a");
    wsStore().set({ currentMinutesRaw: "synthetic minutes A" } as never);
    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    stubClipboard(() => gate);
    const pending = wsOp().onCopy();
    wsOp().bind("synthetic-b");
    release();
    await pending;
    const st = wsStore().get();
    assert.equal(st.sid, "synthetic-b");
    assert.equal(st.copied, false);
    assert.equal(st.copyFailed, false);
    assert.equal(st.copyMsg, "");
  });

  it("a rejecting copy does not mark the meeting navigated to mid-copy", async () => {
    wsOp().bind("synthetic-a");
    wsStore().set({ currentMinutesRaw: "synthetic minutes A" } as never);
    let rejectCopy!: (err: unknown) => void;
    const gate = new Promise<void>((_, reject) => { rejectCopy = reject; });
    stubClipboard(() => gate);
    const pending = wsOp().onCopy();
    wsOp().bind("synthetic-b");
    rejectCopy(new Error("denied"));
    await pending;
    const st = wsStore().get();
    assert.equal(st.sid, "synthetic-b");
    assert.equal(st.copied, false);
    assert.equal(st.copyFailed, false);
    assert.equal(st.copyMsg, "");
  });

  it("a stale cleanup timer does not clear the new meeting's copy state", async () => {
    wsOp().bind("synthetic-a");
    wsStore().set({ currentMinutesRaw: "synthetic minutes A" } as never);
    stubClipboard(async () => {});
    await wsOp().onCopy();
    assert.equal(wsStore().get().copied, true);
    assert.equal(timers.length, 1);
    const staleCleanup = timers[0];
    wsOp().bind("synthetic-b");
    wsStore().set({ copied: true, copyFailed: false, copyMsg: "" } as never);
    staleCleanup();
    const st = wsStore().get();
    assert.equal(st.copied, true);
  });
});
