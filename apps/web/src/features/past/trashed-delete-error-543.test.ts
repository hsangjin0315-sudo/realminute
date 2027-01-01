// #543: 방금 휴지통으로 옮긴 열린 회의를 다시 열 때 404를 실패로 보이지 않는다.
import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { reg } from "../../registry.ts";
import { bucketOf } from "../../lib/policy.ts";
import type { Session } from "../../types.ts";

const originalReg = { ...reg };
const originalFetch = globalThis.fetch;
const originalLocation = (globalThis as Record<string, unknown>).location;
const originalWindow = (globalThis as Record<string, unknown>).window;

function session(id: string, status = "completed"): Session {
  return { session_id: id, title: `Example ${id}`, status, status_bucket: "active" };
}

/** URL 경로별로 답하는 가짜 회의 서버. */
function mockMeetings(routes: Record<string, (body: Record<string, unknown>) => { status: number; payload: unknown }>) {
  globalThis.fetch = (async (url: unknown, init?: { method?: string; body?: string }) => {
    const parsed = new URL(String(url), "http://localhost");
    const key = `${init?.method ?? "GET"} ${parsed.pathname}${parsed.search}`;
    for (const [prefix, handler] of Object.entries(routes)) {
      if (key.startsWith(prefix)) {
        const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : {};
        const { status, payload } = handler(body);
        return Response.json(payload, { status });
      }
    }
    return Response.json({ ok: false, error: "모르는 요청" }, { status: 500 });
  }) as typeof fetch;
}

describe("just-deleted open meeting shows no load error (#543)", () => {
  beforeEach(() => {
    Object.assign(reg, originalReg);
    (globalThis as Record<string, unknown>).location = { hash: "" };
    (globalThis as Record<string, unknown>).window = {
      setTimeout: () => 0,
      clearTimeout: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => { storage.set(key, value); },
      removeItem: (key: string) => { storage.delete(key); },
    } });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => { storage.set(key, value); },
      removeItem: (key: string) => { storage.delete(key); },
    } });
    reg.flow = {} as typeof reg.flow;
    reg.wsPast = {
      sid: () => null, bind: () => {}, reveal: () => {}, hide: () => {}, onStageChange: () => {},
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
  });

  afterEach(() => {
    Object.assign(reg, originalReg);
    globalThis.fetch = originalFetch;
    (globalThis as Record<string, unknown>).location = originalLocation;
    (globalThis as Record<string, unknown>).window = originalWindow;
    Reflect.deleteProperty(globalThis, "sessionStorage");
    Reflect.deleteProperty(globalThis, "localStorage");
  });

  it("reopening the just-deleted open meeting keeps the trash banner without a load error", async () => {
    const store = await import("./past-store.ts");
    const { detailCache } = await import("./prefetch.ts");
    detailCache.delete("gone-543");
    // 휴지통으로 옮긴 회의의 상세 조회는 404가 정상이다.
    mockMeetings({
      "GET /api/meetings/session": () => ({ status: 404, payload: { ok: false, error: "녹음 세션을 찾을 수 없습니다." } }),
    });
    store.pastStore.set({
      sessions: [session("gone-543")],
      total: 1,
      listStatus: "총 1건 중 1건 표시",
      selected: session("gone-543"),
      viewSid: "gone-543",
      trashedSid: null,
      detailError: "",
      restoreOffer: null,
    });
    // 삭제 대화상자의 확인 뒤 화면: 목록에서 빠지고 휴지통 띠가 걸린다.
    store.markTrashed("gone-543");
    assert.equal(store.pastStore.get().trashedSid, "gone-543");
    // 삭제 대화상자의 onDeleted가 같은 회의를 다시 연다(404).
    await store.openDetail("gone-543");
    const st = store.pastStore.get();
    assert.equal(st.viewSid, "gone-543");
    assert.equal(st.trashedSid, "gone-543");
    assert.equal(st.detailError, "", "a trashed meeting's expected 404 is not a load failure");
    assert.ok(st.selected, "the open trash note stays selected");
    assert.equal(st.selected?.session_id, "gone-543");
    assert.equal(bucketOf(st.selected), "deleted");
  });

  it("an unrelated missing meeting still reports its load error", async () => {
    const store = await import("./past-store.ts");
    const { detailCache } = await import("./prefetch.ts");
    detailCache.delete("missing-543");
    mockMeetings({
      "GET /api/meetings/session": () => ({ status: 404, payload: { ok: false, error: "녹음 세션을 찾을 수 없습니다." } }),
    });
    store.pastStore.set({
      sessions: [session("other-543")],
      total: 1,
      listStatus: "총 1건 중 1건 표시",
      selected: session("other-543"),
      viewSid: "other-543",
      trashedSid: null,
      detailError: "",
      restoreOffer: null,
    });
    await store.openDetail("missing-543");
    const st = store.pastStore.get();
    assert.equal(st.viewSid, "missing-543");
    assert.ok(st.detailError, "a genuine load failure still surfaces its cause");
    assert.equal(st.trashedSid, null);
  });

  it("a failed restore from the just-deleted state keeps its error beside the trash banner", async () => {
    const store = await import("./past-store.ts");
    const { detailCache } = await import("./prefetch.ts");
    detailCache.delete("gone-543");
    mockMeetings({
      "POST /api/meetings/restore": () => ({ status: 403, payload: { ok: false, error: "Example restore denied" } }),
    });
    store.pastStore.set({
      sessions: [],
      total: 0,
      listStatus: "총 0건 중 0건 표시",
      selected: session("gone-543"),
      viewSid: "gone-543",
      trashedSid: "gone-543",
      detailError: "",
      restoreOffer: null,
    });
    // 휴지통 띠가 걸린 열린 회의에서 복원이 거절되면 그 사유가 보여야 한다.
    await store.restoreSession("gone-543");
    const st = store.pastStore.get();
    assert.equal(st.viewSid, "gone-543");
    assert.equal(st.trashedSid, "gone-543");
    assert.ok(st.selected, "the trash note stays selected so the header error has a place to show");
    assert.match(st.detailError, /복원하지 못했습니다/, "a failed restore still surfaces its cause");
  });

  it("the trash banner does not hide the header error line", () => {
    const src = readFileSync(join(import.meta.dirname, "MeetingNotices.tsx"), "utf8");
    const line = src.split("\n").find((l) => l.includes("detailError") && l.includes('"detail_error"'));
    assert.ok(line, "the error notice is listed in the meeting's notice stack");
    assert.ok(!/movedToTrash|deleted/.test(line), "restore failures stay in the stack while the trash notice shows");
    const order = src.slice(src.indexOf("const PRIORITY"), src.indexOf("];", src.indexOf("const PRIORITY")));
    assert.ok(order.indexOf('"detail_error"') > 0 && order.indexOf('"detail_error"') < order.indexOf('"deleted"'),
      "a failed restore is the notice in front, ahead of the trash notice");
    const errorCard = src.slice(src.indexOf("function DetailErrorNotice"), src.indexOf("\nfunction ", src.indexOf("function DetailErrorNotice") + 1));
    assert.match(errorCard, /role="alert"/, "the error notice is announced as an alert");
  });
});
