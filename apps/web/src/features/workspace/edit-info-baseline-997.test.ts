import assert from "node:assert/strict";
import { after, afterEach, beforeEach, describe, it, mock } from "node:test";
import { liveStore, startLive } from "../../lib/live.ts";
import { __editTest, editOp, editStore } from "./edit-store.ts";
import { infoDirty } from "./info-adapter.ts";
import { wsOp, wsStore } from "./workspace-store.ts";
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
const peerText = "Demo peer saved minutes";

function editInfo(): void {
  const info = savedInfoDraft(canonicalInfo)!;
  editStore().set({ info: { ...info }, infoBase: { ...info } });
}

function select(sid = "demo-997", text = "Demo original minutes", version = 1): void {
  wsStore().set({ sid, currentMinutesRaw: text, currentVersion: version });
}
function state(room: string, updates: string[] = [], base = 1, seed = true): Record<string, any> {
  return { t: "edit.state", sid: wsStore().get().sid, base, seed, updates, seq: 0,
    join: __editTest.admission().join, room };
}
const settled = () => new Promise<void>((resolve) => setImmediate(resolve));

describe("meeting-info baseline split on save", () => {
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
        return Response.json({ ok: true, version: 2, base_version: 1, hwpx: [] });
      }
      if (String(url).includes("/minutes?")) return Response.json({ ok: true, minutes: peerText, version: 1, info: canonicalInfo });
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

  it("names the info baseline cause instead of a phantom new version", async () => {
    select();
    await editOp().start();
    __editTest.handle(state("room-old"));
    editInfo();
    editOp().setInfo({ participantsText: "Demo my attendee" });
    editStore().set({ base: 1, canonicalBase: 1 });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (String(url).endsWith("/minutes/edit")) {
        posted.push(JSON.parse(String(init?.body)));
        return Response.json({ ok: false, block: "info-changed", field: "participants_text",
          current: canonicalInfo.participants_text, current_version: 1, current_minutes: peerText,
          current_info: canonicalInfo,
          error: "회의 정보 기준이 현재 저장본과 달라 저장하지 않았습니다. 참석자 칸의 현재 값을 확인한 뒤 다시 저장하세요." }, { status: 409 });
      }
      return Response.json({ ok: true, html: "<p>Demo preview</p>", errors: [], renders: [] });
    });
    await editOp().backfill();
    await settled();
    assert.equal(posted.length, 1);
    const st = editStore().get();
    assert.doesNotMatch(st.msg, /새 판본/);
    assert.match(st.msg, /참석자/);
    assert.equal(st.recoveredInfo?.participantsText, "Demo my attendee");
    editOp().restoreInfo();
    assert.ok(infoDirty(editStore().get().info, editStore().get().infoBase));
  });

  it("opens with the saved attendee list when the note's own field is empty", async () => {
    select();
    await wsOp().afterDocLoaded("main");
    await editOp().start();
    __editTest.handle(state("room-old"));
    assert.equal(editStore().get().info?.participantsText, canonicalInfo.participants_text);
    editOp().setInfo({ participantsText: "Demo my attendee" });
    await editOp().backfill();
    assert.equal((posted[0]?.info_base as Record<string, string>)?.participants_text, canonicalInfo.participants_text);
  });
});
