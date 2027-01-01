import assert from "node:assert/strict";
import { after, afterEach, beforeEach, describe, it, mock } from "node:test";
import * as Y from "yjs";
import { liveStore, startLive } from "../../lib/live.ts";
import { draftKey } from "./backfill.ts";
import { openShared, toB64 } from "./coedit-core.ts";
import { __editTest, editOp, editStore } from "./edit-store.ts";
import { savedInfoDraft } from "./info-adapter.ts";
import { wsStore } from "./workspace-store.ts";

const globals = globalThis as unknown as Record<string, unknown>;
const saved = new Map<string, PropertyDescriptor | undefined>(["window", "document", "localStorage", "WebSocket", "location"].map(
  (key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)],
));
const workspaceInitial = structuredClone(wsStore().get());
const liveInitial = structuredClone(liveStore.get());
let drafts: Map<string, string>;
let failWrites = false;
const SID = "demo-dismissed";
const canonicalInfo = { title: "Demo current title", meeting_date: "2026-10-18", meeting_time: "14:00~15:00",
  venue: "Demo current venue", participants_text: "Demo group: Current editor", agenda: "Demo current agenda", project: "Demo current project" };

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  readyState = 1;
  send(_message: string): void {}
}

function select(version = 5, text = "Demo current minutes"): void {
  wsStore().set({ sid: SID, currentMinutesRaw: text, currentVersion: version });
}

function state(room: string, recoveries: Record<string, any>[], base = 5): Record<string, any> {
  return { t: "edit.state", sid: SID, base, seed: true, updates: [], seq: 0,
    join: __editTest.admission().join, room, recoveries };
}

function frame(t: string, extra: Record<string, unknown> = {}): Record<string, any> {
  return { t, sid: SID, ...__editTest.admission(), ...extra };
}

function archive(id: string, base: number, body: string): Record<string, any> {
  const doc = openShared([], true, body).doc;
  const updates = [toB64(Y.encodeStateAsUpdate(doc))];
  doc.destroy();
  return { id, base, updates, saved_text: "Demo saved source" };
}

const settled = () => new Promise<void>((resolve) => setImmediate(resolve));

function archiveKey(base: number, id: string): string {
  return `${draftKey(SID, base)}:copy:shared-${id}`;
}

function listed(): string[] {
  return editStore().get().sharedDrafts.map((draft) => draft.key);
}

describe("handled recovery drafts keep their identity (#533 review)", () => {
  beforeEach(() => {
    drafts = new Map();
    failWrites = false;
    globals.window = {
      setTimeout: () => 1, clearTimeout: () => {}, addEventListener: () => {},
      requestAnimationFrame: () => 1, confirm: () => true,
    };
    globals.document = { getElementById: () => null, addEventListener: () => {} };
    globals.localStorage = {
      get length() { return drafts.size; }, key: (index: number) => [...drafts.keys()][index] ?? null,
      getItem: (key: string) => drafts.get(key) ?? null,
      setItem: (key: string, value: string) => {
        if (failWrites) throw new Error("Demo quota");
        drafts.set(key, value);
      },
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
      if (String(url).includes("/minutes?")) return Response.json({ ok: true, minutes: "Demo current minutes", version: 5, info: canonicalInfo });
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

  it("keeps an independent draft listed after handling a same-prefix archive copy", async () => {
    select();
    await editOp().start();
    const key = archiveKey(1, "edit-1-abcdef");
    drafts.set(key, "Demo independent private body");
    drafts.set(`${key}:raw`, "Demo independent raw source");
    const recoveries = [archive("edit-1-abcdef", 1, "Demo archived body")];
    __editTest.handle(state("room-a", recoveries));
    const imported = listed();
    assert.ok(imported.some((entry) => entry === key));
    const copy = editStore().get().sharedDrafts.find((entry) => entry.key.startsWith(`${key}-`));
    assert.ok(copy);
    await editOp().recoverDraft(copy.key);
    assert.ok(!listed().some((entry) => entry === copy.key));
    assert.ok(listed().some((entry) => entry === key));
    assert.equal(drafts.get(key), "Demo independent private body");
    select();
    await editOp().start();
    __editTest.handle(state("room-a", recoveries));
    assert.ok(listed().some((entry) => entry === key));
    assert.ok(!listed().some((entry) => entry === copy.key));
  });

  it("still imports a distinct same-base archive after handling another", async () => {
    select();
    await editOp().start();
    const first = archiveKey(1, "edit-1");
    const second = archiveKey(1, "edit-1-abcdef");
    const recoveries = [archive("edit-1", 1, "Demo first archive body"),
      archive("edit-1-abcdef", 1, "Demo second archive body")];
    __editTest.handle(state("room-b", recoveries));
    assert.ok(listed().some((entry) => entry === first));
    assert.ok(listed().some((entry) => entry === second));
    await editOp().recoverDraft(first);
    assert.ok(!listed().some((entry) => entry === first));
    assert.ok(listed().some((entry) => entry === second));
    select();
    await editOp().start();
    __editTest.handle(state("room-b", recoveries));
    assert.ok(!listed().some((entry) => entry === first));
    assert.ok(listed().some((entry) => entry === second));
    assert.equal(drafts.get(second), "Demo second archive body");
  });

  it("discards a metadata-bearing draft and refreshes the offer list", async () => {
    select(1, "Demo original minutes");
    await editOp().start();
    __editTest.handle({ ...state("room-c", [], 1), updates: [] });
    const info = savedInfoDraft(canonicalInfo)!;
    editStore().set({ info: { ...info }, infoBase: { ...info } });
    editOp().setInfo({ title: "Demo unsaved title", venue: "Demo unsaved venue" });
    __editTest.handle(frame("edit.reset", { version: 2 }));
    await settled();
    __editTest.handle({ ...state("room-fresh", [], 2), updates: [] });
    const key = editStore().get().sharedDrafts.find((draft) => drafts.has(`${draft.key}:info`))?.key;
    assert.ok(key);
    assert.ok(drafts.get(key) != null);
    editOp().discardDraft(key);
    assert.equal(drafts.has(key), false);
    assert.equal(drafts.has(`${key}:info`), false);
    assert.ok(!listed().some((entry) => entry === key));
    editOp().discardDraft(key);
    assert.ok(!listed().some((entry) => entry === key));
  });

  it("keeps both dismissals after storage fails then recovers", async () => {
    select();
    await editOp().start();
    const first = archive("edit-2-aaaaaa", 2, "Demo archive A body");
    const second = archive("edit-3-bbbbbb", 3, "Demo archive B body");
    __editTest.handle(state("room-d", [first]));
    const keyA = archiveKey(2, "edit-2-aaaaaa");
    const keyB = archiveKey(3, "edit-3-bbbbbb");
    assert.ok(listed().some((entry) => entry === keyA));
    failWrites = true;
    await editOp().recoverDraft(keyA);
    failWrites = false;
    select();
    await editOp().start();
    __editTest.handle(state("room-d", [second]));
    assert.ok(listed().some((entry) => entry === keyB));
    await editOp().recoverDraft(keyB);
    select();
    await editOp().start();
    __editTest.handle(state("room-d", [first, second]));
    assert.ok(!listed().some((entry) => entry === keyA));
    assert.ok(!listed().some((entry) => entry === keyB));
  });
});
