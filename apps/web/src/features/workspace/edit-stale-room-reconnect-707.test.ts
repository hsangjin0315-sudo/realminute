// Exhausted stale-room fence must survive reconnect until explicit retry (#707).
import assert from "node:assert/strict";
import { after, afterEach, beforeEach, describe, it, mock } from "node:test";
import { liveStore, startLive } from "../../lib/live.ts";
import { __editTest, editOp, editStore } from "./edit-store.ts";
import { wsStore } from "./workspace-store.ts";

const globals = globalThis as unknown as Record<string, unknown>;
const descriptors = new Map<string, PropertyDescriptor | undefined>(["window", "document", "localStorage", "WebSocket", "location"].map(
  (key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)],
));
const initialWorkspace = structuredClone(wsStore().get());
const initialLive = structuredClone(liveStore.get());
let drafts: Map<string, string>;
let currentFetches = 0;
const savedText = "Demo current minutes v2";
const savedVersion = 2;
const canonicalInfo = { title: "Demo current title", meeting_date: "2026-10-18", meeting_time: "14:00~15:00",
  venue: "Demo current venue", participants_text: "Demo group: Current editor", agenda: "Demo current agenda", project: "Demo current project" };

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  readyState = 1;
  send(_message: string): void {}
}
function select(): void {
  wsStore().set({ sid: "demo-707", currentMinutesRaw: savedText, currentVersion: savedVersion });
}
function state(room: string, base: number, seed = true): Record<string, any> {
  return { t: "edit.state", sid: wsStore().get().sid, base, seed, updates: [], seq: 0,
    join: __editTest.admission().join, room };
}
const settled = () => new Promise<void>((resolve) => setImmediate(resolve));
const flush = async (rounds = 5): Promise<void> => {
  for (let i = 0; i < rounds; i++) await settled();
};

describe("exhausted stale-room fence survives reconnect (#707)", () => {
  beforeEach(() => {
    drafts = new Map();
    currentFetches = 0;
    globals.window = {
      setTimeout: () => 0,
      clearTimeout: () => {},
      addEventListener: () => {},
      confirm: () => true,
      requestAnimationFrame: () => 1,
    };
    globals.document = { getElementById: () => null, addEventListener: () => {} };
    globals.localStorage = {
      get length() { return drafts.size; }, key: (index: number) => [...drafts.keys()][index] ?? null,
      getItem: (key: string) => drafts.get(key) ?? null,
      setItem: (key: string, text: string) => { drafts.set(key, text); },
      removeItem: (key: string) => { drafts.delete(key); },
    };
    globals.WebSocket = Socket;
    globals.location = { protocol: "http:", host: "localhost" };
    startLive();
    __editTest.reset();
    wsStore().set(structuredClone(initialWorkspace));
    liveStore.set({ ...structuredClone(initialLive), link: "up" });
    editOp();
    mock.method(globalThis, "fetch", async (url: string) => {
      if (String(url).includes("/minutes?")) {
        if (String(url).includes("version=current")) currentFetches += 1;
        return Response.json({ ok: true, minutes: savedText, version: savedVersion, info: canonicalInfo });
      }
      return Response.json({ ok: true, html: "<p>Demo preview</p>", errors: [], renders: [] });
    });
  });
  afterEach(() => {
    __editTest.reset();
    wsStore().set(structuredClone(initialWorkspace));
    liveStore.set(structuredClone(initialLive));
    mock.restoreAll();
  });
  after(() => {
    for (const [key, descriptor] of descriptors) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globals[key];
    }
  });

  it("closed/hello after exhaustion sends no read or join and keeps the cause", async () => {
    select();
    await editOp().start();
    for (let i = 0; i < 10; i++) {
      __editTest.handle(state("room-stale", 1));
      await flush();
    }
    const fenced = editStore().get();
    assert.equal(fenced.resetPending, true);
    assert.match(fenced.msg, /새 판본 다시 열기/);
    const cause = fenced.msg;
    const readsAtFence = currentFetches;
    assert.equal(__editTest.admission().join, null);

    __editTest.handle({ t: "closed" });
    await flush();
    const afterClosed = editStore().get();
    assert.equal(currentFetches, readsAtFence);
    assert.equal(__editTest.admission().join, null);
    assert.equal(afterClosed.resetPending, true);
    assert.equal(afterClosed.busy, false);
    assert.equal(afterClosed.msg, cause);

    __editTest.handle({ t: "hello" });
    await flush();
    const afterHello = editStore().get();
    assert.equal(currentFetches, readsAtFence);
    assert.equal(__editTest.admission().join, null);
    assert.equal(afterHello.resetPending, true);
    assert.equal(afterHello.msg, cause);

    await editOp().retryReset(afterHello.generation);
    await flush();
    assert.equal(currentFetches, readsAtFence + 1);
    __editTest.handle(state("room-fresh", 2));
    await flush();
    const reopened = editStore().get();
    assert.equal(reopened.resetPending, false);
    assert.equal(reopened.base, 2);
  });

  it("ordinary disconnect still recovers automatically", async () => {
    select();
    await editOp().start();
    __editTest.handle(state("room-fresh", 2));
    await flush();
    assert.equal(editStore().get().resetPending, false);
    __editTest.handle({ t: "closed" });
    await flush();
    assert.match(editStore().get().msg, /연결이 끊겨/);
    __editTest.handle({ t: "hello" });
    await flush();
    assert.notEqual(__editTest.admission().join, null);
  });
});
