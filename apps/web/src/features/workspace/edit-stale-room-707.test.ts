// Stale shared room must settle after a bounded number of rejoins (#707); all text is synthetic.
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

describe("stale shared room settles with a retry (#707)", () => {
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

  it("stops rejoining a persistently mismatched room and keeps a retry", async () => {
    select();
    await editOp().start();
    // Persistently stale room: server keeps serving base v1 while current is v2.
    for (let i = 0; i < 10; i++) {
      __editTest.handle(state("room-stale", 1));
      await flush();
    }
    assert.ok(currentFetches <= 3, `bounded rejoins, got ${currentFetches} current reads`);
    const st = editStore().get();
    assert.equal(st.open, true);
    assert.equal(st.busy, false);
    assert.equal(st.resetPending, true);
    assert.match(st.msg, /v1.*v2|방.*달라/);
    assert.match(st.msg, /새 판본 다시 열기/);
    // A further stale state must not trigger another current read.
    const before = currentFetches;
    __editTest.handle(state("room-stale", 1));
    await flush();
    assert.equal(currentFetches, before);
    // The retry path admits the fresh room again.
    await editOp().retryReset(st.generation);
    await flush();
    assert.equal(currentFetches, before + 1);
    __editTest.handle(state("room-fresh", 2));
    await flush();
    const reopened = editStore().get();
    assert.equal(reopened.resetPending, false);
    assert.equal(reopened.base, 2);
  });

  it("covers zero, negative and huge room bases without looping", async () => {
    select();
    await editOp().start();
    for (const base of [0, -1, 999999999]) {
      __editTest.reset();
      wsStore().set(structuredClone(initialWorkspace));
      liveStore.set({ ...structuredClone(initialLive), link: "up" });
      currentFetches = 0;
      select();
      await editOp().start();
      for (let i = 0; i < 6; i++) {
        __editTest.handle(state("room-stale", base));
        await flush();
      }
      assert.ok(currentFetches <= 3, `base ${base}: bounded rejoins, got ${currentFetches}`);
      assert.equal(editStore().get().resetPending, true);
      assert.equal(editStore().get().busy, false);
    }
  });
});
