import assert from "node:assert/strict";
import { after, afterEach, beforeEach, describe, it, mock } from "node:test";
import * as Y from "yjs";
import { liveStore, startLive } from "../../lib/live.ts";
import { draftKey } from "./backfill.ts";
import { openShared, toB64 } from "./coedit-core.ts";
import { __editTest, editOp, editStore, isStaleRecoveryDraft } from "./edit-store.ts";
import { wsStore } from "./workspace-store.ts";

const globals = globalThis as unknown as Record<string, unknown>;
const saved = new Map<string, PropertyDescriptor | undefined>(["window", "document", "localStorage", "WebSocket", "location"].map(
  (key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)],
));
const workspaceInitial = structuredClone(wsStore().get());
const liveInitial = structuredClone(liveStore.get());
let drafts: Map<string, string>;

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  readyState = 1;
  send(_message: string): void {}
}

function select(version = 5): void {
  wsStore().set({ sid: "demo-533", currentMinutesRaw: "Demo current minutes", currentVersion: version });
}

function state(room: string, recoveries: Record<string, any>[]): Record<string, any> {
  return { t: "edit.state", sid: "demo-533", base: 5, seed: true, updates: [], seq: 0,
    join: __editTest.admission().join, room, recoveries };
}

function archive(id: string, base: number, body: string): Record<string, any> {
  const doc = openShared([], true, body).doc;
  const updates = [toB64(Y.encodeStateAsUpdate(doc))];
  doc.destroy();
  return { id, base, updates, saved_text: "Demo saved source" };
}

describe("stale recovery drafts stay folded and handled drafts stay gone (#533)", () => {
  beforeEach(() => {
    drafts = new Map();
    globals.window = {
      setTimeout: () => 1, clearTimeout: () => {}, addEventListener: () => {},
      requestAnimationFrame: () => 1, confirm: () => true,
    };
    globals.document = { getElementById: () => null, addEventListener: () => {} };
    globals.localStorage = {
      get length() { return drafts.size; }, key: (index: number) => [...drafts.keys()][index] ?? null,
      getItem: (key: string) => drafts.get(key) ?? null,
      setItem: (key: string, value: string) => { drafts.set(key, value); },
      removeItem: (key: string) => { drafts.delete(key); },
    };
    globals.WebSocket = Socket;
    globals.location = { protocol: "http:", host: "localhost" };
    startLive();
    __editTest.reset();
    wsStore().set(structuredClone(workspaceInitial));
    liveStore.set({ ...structuredClone(liveInitial), link: "up" });
    editOp();
    mock.method(globalThis, "fetch", async (url: string) => {
      if (String(url).includes("/minutes?")) return Response.json({ ok: true, minutes: "Demo current minutes", version: 5 });
      return Response.json({ ok: true, html: "<p>Demo preview</p>", errors: [], renders: [] });
    });
  });
  afterEach(() => {
    __editTest.reset();
    wsStore().set(structuredClone(workspaceInitial));
    liveStore.set(structuredClone(liveInitial));
    mock.restoreAll();
  });
  after(() => {
    for (const [key, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globals[key];
    }
  });

  it("folds drafts older than the current version out of the review prompt", async () => {
    select();
    await editOp().start();
    __editTest.handle(state("room-533", [archive("edit-2-abcdef", 2, "Demo stale archive body"),
      archive("edit-5-abcdef", 5, "Demo current archive body")]));
    const offered = editStore().get().sharedDrafts;
    assert.equal(offered.length, 2);
    const prompt = offered.filter((draft) => !isStaleRecoveryDraft(draft.base, editStore().get().base));
    const folded = offered.filter((draft) => isStaleRecoveryDraft(draft.base, editStore().get().base));
    assert.deepEqual(prompt.map((draft) => draft.base), [5]);
    assert.deepEqual(folded.map((draft) => draft.base), [2]);
    assert.equal(isStaleRecoveryDraft(2, 5), true);
    assert.equal(isStaleRecoveryDraft(5, 5), false);
  });

  it("never re-offers a recovered stale draft when the server resends its archive", async () => {
    select();
    await editOp().start();
    const recoveries = [archive("edit-2-abcdef", 2, "Demo stale archive body")];
    __editTest.handle(state("room-533", recoveries));
    const staleKey = `${draftKey("demo-533", 2)}:copy:shared-edit-2-abcdef`;
    assert.ok(editStore().get().sharedDrafts.some((draft) => draft.key === staleKey));
    await editOp().recoverDraft(staleKey);
    assert.equal(drafts.get(staleKey), "Demo stale archive body");
    assert.ok(!editStore().get().sharedDrafts.some((draft) => draft.key === staleKey));
    select();
    await editOp().start();
    __editTest.handle(state("room-533", recoveries));
    assert.ok(!editStore().get().sharedDrafts.some((draft) => draft.key === staleKey));
    assert.equal(editStore().get().base, 5);
  });

  it("never re-offers a discarded current draft when the server resends its archive", async () => {
    select();
    await editOp().start();
    const recoveries = [archive("edit-5-abcdef", 5, "Demo current archive body")];
    __editTest.handle(state("room-533", recoveries));
    const currentKey = `${draftKey("demo-533", 5)}:copy:shared-edit-5-abcdef`;
    assert.ok(editStore().get().sharedDrafts.some((draft) => draft.key === currentKey));
    editOp().discardDraft(currentKey);
    assert.ok(!editStore().get().sharedDrafts.some((draft) => draft.key === currentKey));
    __editTest.handle(state("room-533", recoveries));
    assert.ok(!editStore().get().sharedDrafts.some((draft) => draft.key === currentKey));
  });
});
