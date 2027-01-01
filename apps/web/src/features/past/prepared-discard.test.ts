// #315: 다른 회의를 열면 손대지 않은 「준비 중」 회의는 휴지통으로, 적은 것은 둔다.
import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { liveStore } from "../../lib/live.ts";
import { ensurePrepared, preparedSettled } from "../new/prepared.ts";
import { flowStore } from "../new/flow-store.ts";
import { noteInfoServers, unitsOf } from "../note/info-sync-fake.ts";
import { memoRead } from "../note/memo-sync-fake.ts";

const originalReg = { ...reg };
const originalFetch = globalThis.fetch;
const initialLive = structuredClone(liveStore.get());
const initialFlow = structuredClone(flowStore.get());

type Call = { method: string; path: string; body: Record<string, unknown> };

function mockMeetings(discardStatus: number) {
  const calls: Call[] = [];
  const infos = noteInfoServers(() => unitsOf({}));
  globalThis.fetch = (async (url: unknown, init?: { method?: string; body?: string }) => {
    const parsed = new URL(String(url), "http://localhost");
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
    calls.push({ method, path: parsed.pathname, body });
    if (parsed.pathname.endsWith("/discard")) {
      return discardStatus === 200
        ? Response.json({ ok: true, session_id: body.session_id })
        : Response.json({ ok: false, block: "not-empty" }, { status: discardStatus });
    }
    if (parsed.pathname.endsWith("/session")) {
      const sid = parsed.searchParams.get("id") ?? "other-b";
      return Response.json({ ok: true, session: { session_id: sid, title: `회의 ${sid}`, status: "completed", status_bucket: "active" } });
    }
    if (parsed.pathname.endsWith("/inputs")) {
      const sid = parsed.searchParams.get("session_id") ?? "";
      return Response.json({ ok: true, memo_blocks: [], ...memoRead([]), participants_text: "", ...infos.inputs(sid) });
    }
    if (parsed.pathname.endsWith("/memo")) {
      const saved = infos.memo(body);
      if (saved) return Response.json(saved);
    }
    if (parsed.pathname.endsWith("/sessions")) {
      return Response.json({ ok: true, sessions: [], total: 0 });
    }
    return Response.json({ ok: true });
  }) as typeof fetch;
  return calls;
}

describe("다른 회의를 열 때 준비 중 회의 정리 (#315)", () => {
  beforeEach(() => {
    Object.assign(reg, originalReg);
    flowStore.set(structuredClone(initialFlow));
    liveStore.set(structuredClone(initialLive));
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => { storage.set(key, value); },
      removeItem: (key: string) => { storage.delete(key); },
    } });
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
      getItem: () => null, setItem: () => {}, removeItem: () => {},
    } });
    Object.defineProperty(globalThis, "requestAnimationFrame", { configurable: true, value: () => 0 });
    reg.flow = {} as typeof reg.flow;
    reg.wsPast = {
      sid: () => null, bind: () => {}, reveal: () => {}, hide: () => {}, onStageChange: () => {},
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
  });

  afterEach(() => {
    Object.assign(reg, originalReg);
    globalThis.fetch = originalFetch;
    flowStore.set(structuredClone(initialFlow));
    liveStore.set(structuredClone(initialLive));
    Reflect.deleteProperty(globalThis, "localStorage");
    Reflect.deleteProperty(globalThis, "sessionStorage");
    Reflect.deleteProperty(globalThis, "requestAnimationFrame");
  });

  it("손대지 않은 준비 중 회의는 휴지통으로 보내고 목록을 다시 읽는다", async () => {
    const calls = mockMeetings(200);
    const { openDetail, pastStore } = await import("./past-store.ts");
    flowStore.set({ preparedSid: "prepared-a", isRecording: false });
    pastStore.set({ viewSid: null });
    await openDetail("other-b");
    for (let i = 0; i < 50 && flowStore.get().preparedSid !== null; i++) {
      await new Promise((r) => setTimeout(r, 10));
    }
    const discards = calls.filter((c) => c.path.endsWith("/discard"));
    assert.equal(discards.length, 1);
    assert.equal(discards[0].body.session_id, "prepared-a");
    assert.equal(flowStore.get().preparedSid, null);
    assert.equal(pastStore.get().viewSid, "other-b");
  });

  it("적은 것이 있는 준비 중 회의는 두고 이 기기 노트에 둔다", async () => {
    const calls = mockMeetings(409);
    const { openDetail, pastStore } = await import("./past-store.ts");
    flowStore.set({ preparedSid: "prepared-a", isRecording: false });
    await openDetail("other-c");
    await new Promise((r) => setTimeout(r, 50));
    const discards = calls.filter((c) => c.path.endsWith("/discard"));
    assert.equal(discards.length, 1);
    assert.equal(flowStore.get().preparedSid, "prepared-a");
    assert.equal(pastStore.get().viewSid, "other-c");
  });

  it("준비 중 회의 자체를 열면 버리지 않는다", async () => {
    const calls = mockMeetings(200);
    const { openDetail } = await import("./past-store.ts");
    flowStore.set({ preparedSid: "prepared-a", isRecording: false });
    await openDetail("prepared-a");
    await new Promise((r) => setTimeout(r, 30));
    const { pastStore } = await import("./past-store.ts");
    assert.equal(pastStore.get().viewSid, "prepared-a");
    assert.equal(pastStore.get().localView, false);
    assert.equal(calls.filter((c) => c.path.endsWith("/discard")).length, 0);
    assert.equal(flowStore.get().preparedSid, "prepared-a");
  });
  it("keeps a prepared meeting whose typed info is still being saved when another meeting opens", async () => {
    mockMeetings(200);
    const order: string[] = [];
    const base = globalThis.fetch;
    globalThis.fetch = (async (url: unknown, init?: { method?: string; body?: string }) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/discard")) order.push("discard");
      if (init?.method === "POST" && !path.endsWith("/discard") && !path.endsWith("/start")) {
        order.push("save-start");
        await new Promise((r) => setTimeout(r, 60));
        order.push("save-end");
      }
      return base(url as string, init as RequestInit);
    }) as typeof fetch;
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 100000), clearTimeout, addEventListener() {},
    } });
    const { noteStore, bindNote, setNoteInfo } = await import("../note/note-store.ts");
    const { openDetail, pastStore } = await import("./past-store.ts");
    let off = () => {};
    try {
      let shown: unknown = null;
      off = pastStore.subscribe(() => {
        const selected = pastStore.get().selected;
        if (selected === shown) return;
        shown = selected;
        void bindNote(selected, []);
      });
      flowStore.set({ preparedSid: "prepared-local", isRecording: false });
      await bindNote({ session_id: "prepared-local", title: "", status: "preparing", note_revision: "" } as never, []);
      for (let i = 0; i < 50 && !noteStore.get().loaded; i++) await new Promise((r) => setTimeout(r, 5));
      setNoteInfo({ title: "Unsent synthetic title" });
      await openDetail("other-local");
      for (let i = 0; i < 100 && !order.includes("discard"); i++) await new Promise((r) => setTimeout(r, 10));
      await new Promise((r) => setTimeout(r, 150));
      assert.ok(order.includes("save-start"), "the edit is sent on departure");
      assert.equal(order.includes("discard"), false, `a touched prepared meeting is never discarded (${order.join(",")})`);
      assert.equal(flowStore.get().preparedSid, "prepared-local");
    } finally {
      off();
      await bindNote(null, []);
      Reflect.deleteProperty(globalThis, "window");
    }
  });

  for (const adopt of [false, true]) it(`pending preparation is handled after navigation (adopt=${adopt})`, async () => {
    const calls = mockMeetings(200);
    const previousFetch = globalThis.fetch;
    let resolveStart!: (r: Response) => void;
    globalThis.fetch = ((url: string, init?: RequestInit) => String(url).endsWith("/start")
      ? new Promise<Response>((resolve) => { resolveStart = resolve; }) : previousFetch(url, init)) as typeof fetch;
    liveStore.set({ link: "up" });
    flowStore.set({ preparedSid: null, isRecording: false });
    const preparation = ensurePrepared();
    const { openDetail } = await import("./past-store.ts");
    await openDetail("other-pending");
    const claimed = adopt ? preparedSettled() : null;
    resolveStart(Response.json({ ok: true, session_id: "prepared-late" }));
    await preparation;
    if (claimed) await claimed;
    for (let i = 0; i < 10; i++) await Promise.resolve();
    assert.equal(calls.filter((c) => c.path.endsWith("/discard")).length, adopt ? 0 : 1);
    if (adopt) assert.equal(flowStore.get().preparedSid, "prepared-late");
  });

});
