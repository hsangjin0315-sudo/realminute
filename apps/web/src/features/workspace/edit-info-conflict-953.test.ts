import assert from "node:assert/strict";
import { after, afterEach, beforeEach, describe, it, mock } from "node:test";
import { liveStore, startLive } from "../../lib/live.ts";
import { versionLabel, versionShortLabel } from "../../lib/format.ts";
import { __editTest, editOp, editStore } from "./edit-store.ts";
import { backfillSummary } from "./backfill.ts";
import { wsStore } from "./workspace-store.ts";
import { savedInfoDraft } from "./info-adapter.ts";

const globals = globalThis as unknown as Record<string, unknown>;
const descriptors = new Map<string, PropertyDescriptor | undefined>(["window", "document", "localStorage", "WebSocket", "location"].map(
  (key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)],
));
const initialWorkspace = structuredClone(wsStore().get());
const initialLive = structuredClone(liveStore.get());
let drafts: Map<string, string>;
let callbacks: (() => void)[];
let posted: Record<string, unknown>[];
const canonicalInfo = { title: "Demo current title", meeting_date: "2026-10-18", meeting_time: "14:00~15:00",
  venue: "Demo current venue", participants_text: "Demo group: Current editor", agenda: "Demo current agenda", project: "Demo current project" };
const peerInfo = { ...canonicalInfo, venue: "Demo peer saved venue" };
const peerText = "Demo peer saved minutes";

function editInfo(): void {
  const info = savedInfoDraft(canonicalInfo)!;
  editStore().set({ info: { ...info }, infoBase: { ...info } });
}

function select(sid = "demo-953", text = "Demo original minutes", version = 1): void {
  wsStore().set({ sid, currentMinutesRaw: text, currentVersion: version });
}
function state(room: string, updates: string[] = [], base = 1, seed = true): Record<string, any> {
  return { t: "edit.state", sid: wsStore().get().sid, base, seed, updates, seq: 0,
    join: __editTest.admission().join, room };
}
const settled = () => new Promise<void>((resolve) => setImmediate(resolve));

describe("meeting-info concurrent save warning", () => {
  beforeEach(() => {
    callbacks = [];
    drafts = new Map();
    posted = [];
    globals.window = {
      setTimeout: (callback: () => void) => { callbacks.push(callback); return callbacks.length; },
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
    globals.WebSocket = class { static OPEN = 1; static CONNECTING = 0; readyState = 1; send() {} };
    globals.location = { protocol: "http:", host: "localhost" };
    startLive();
    __editTest.reset();
    wsStore().set(structuredClone(initialWorkspace));
    liveStore.set({ ...structuredClone(initialLive), link: "up" });
    editOp();
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (String(url).endsWith("/minutes/edit")) {
        posted.push(JSON.parse(String(init?.body)));
        return Response.json({ ok: true, version: 3, base_version: 2, hwpx: [] });
      }
      if (String(url).includes("/minutes?")) return Response.json({ ok: true, minutes: peerText, version: 2, info: peerInfo });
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

  it("keeps my field's original base across a peer rebase so the server can spot a same-field clash", async () => {
    select();
    await editOp().start();
    __editTest.handle(state("room-old"));
    editInfo();
    editOp().setInfo({ venue: "Demo my venue" });
    editStore().set({ base: 2 });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (String(url).endsWith("/minutes/edit")) {
        posted.push(JSON.parse(String(init?.body)));
        return Response.json({ ok: true, version: 3, base_version: 2, hwpx: [],
          info_changed: true, info_fields: ["venue"] });
      }
      if (String(url).includes("/minutes?")) return Response.json({ ok: true, minutes: peerText, version: 2,
        info: { ...peerInfo, agenda: "Demo peer saved agenda" } });
      return Response.json({ ok: true, html: "<p>Demo preview</p>", errors: [], renders: [] });
    });
    await editOp().backfill();
    await settled();
    assert.equal(posted.length, 1);
    assert.deepEqual(posted[0].info, { venue: "Demo my venue" });
    const base = posted[0].info_base as Record<string, string>;
    assert.equal(base.venue, "Demo current venue", "my field keeps the original base");
    assert.equal(base.agenda, "Demo peer saved agenda", "untouched fields adopt the peer value");
    assert.ok(editStore().get().note.some((line) => line.includes("장소")), editStore().get().note.join("\n"));
  });

  it("warns like the text-conflict path when the server rejects a stale same-field overwrite", async () => {
    select();
    await editOp().start();
    __editTest.handle(state("room-old"));
    editInfo();
    editOp().setInfo({ venue: "Demo my venue" });
    editStore().set({ base: 2, canonicalBase: 2 });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (String(url).endsWith("/minutes/edit")) {
        posted.push(JSON.parse(String(init?.body)));
        return Response.json({ ok: false, current_version: 2, current_minutes: peerText,
          current_info: peerInfo }, { status: 409 });
      }
      return Response.json({ ok: true, html: "<p>Demo preview</p>", errors: [], renders: [] });
    });
    await editOp().backfill();
    await settled();
    assert.equal(posted.length, 1);
    assert.deepEqual(posted[0].info, { venue: "Demo my venue" });
    assert.ok(posted[0].info_base, "info_base travels with the combined save");
    assert.match(editStore().get().msg, /그 사이 새 판본 v2/);
    assert.equal(editStore().get().info?.venue, "Demo peer saved venue");
    assert.equal(editStore().get().recoveredInfo?.venue, "Demo my venue");
  });

  it("shows what an info-only save changed in the result summary", () => {
    const lines = backfillSummary({ version: 3, base_version: 2, info_changed: true, info_fields: ["venue"] }, true, (id) => id);
    assert.ok(lines.some((line) => line.includes("장소")), lines.join("\n"));
  });

  it("shows what an info-only version changed in the version list", () => {
    const record = { version: 3, origin: "user_edit", base_version: 2,
      trace: { user_edit: { base_version: 2, info_fields: ["venue"] } } };
    assert.ok(versionLabel(record, 3).includes("장소"), versionLabel(record, 3));
    assert.ok(versionShortLabel(record, 3).includes("장소"), versionShortLabel(record, 3));
    const plain = { version: 3, origin: "user_edit", base_version: 2 };
    assert.ok(!versionLabel(plain, 3).includes("장소"), versionLabel(plain, 3));
  });
});
