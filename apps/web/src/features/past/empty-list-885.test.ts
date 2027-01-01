import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { DEFAULT_FILTERS, isListLoadFailure, markTrashed, pastStore, refreshSessions } from "./past-store.ts";
import type { Session } from "../../types.ts";

const originalFetch = globalThis.fetch;
const originalLocation = (globalThis as Record<string, unknown>).location;
const originalSessionStorage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
const originalLocalStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");

function session(id: string): Session {
  return { session_id: id, title: `회의 ${id}`, status: "completed", status_bucket: "active" };
}

describe("wording bundle 885: one empty-list sentence, status once per row", () => {
  beforeEach(() => {
    (globalThis as Record<string, unknown>).location = { hash: "" };
    const storage = new Map<string, string>();
    const mem = {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => { storage.set(key, value); },
      removeItem: (key: string) => { storage.delete(key); },
    };
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: mem });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: mem });
    pastStore.set({
      sessions: [],
      total: 0,
      loading: false,
      listStatus: "목록을 불러오는 중입니다.",
      listStale: false,
      filters: { ...DEFAULT_FILTERS },
      viewSid: null,
      selected: null,
      trashedSid: null,
    });
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    (globalThis as Record<string, unknown>).location = originalLocation;
    if (originalSessionStorage) Object.defineProperty(globalThis, "sessionStorage", originalSessionStorage);
    else Reflect.deleteProperty(globalThis, "sessionStorage");
    if (originalLocalStorage) Object.defineProperty(globalThis, "localStorage", originalLocalStorage);
    else Reflect.deleteProperty(globalThis, "localStorage");
  });

  it("reports the same empty sentence after the live delete path", () => {
    pastStore.set({ sessions: [session("s1")], total: 1, listStatus: "총 1건 중 1건 표시" });
    markTrashed("s1");
    const st = pastStore.get();
    assert.equal(st.sessions.length, 0);
    assert.equal(st.listStatus, "회의가 없습니다.");
    assert.equal(isListLoadFailure(st.listStatus), false);
  });

  it("reports the same empty sentence after a full reread", async () => {
    globalThis.fetch = (async () => Response.json({ sessions: [], total: 0 })) as typeof fetch;
    await refreshSessions(true);
    assert.equal(pastStore.get().listStatus, "회의가 없습니다.");
  });

  it("reports the no-result sentence after a full reread with filters", async () => {
    globalThis.fetch = (async () => Response.json({ sessions: [], total: 0 })) as typeof fetch;
    pastStore.set({ filters: { ...DEFAULT_FILTERS, q: "없는 회의" } });
    await refreshSessions(true);
    assert.equal(pastStore.get().listStatus, "검색 결과가 없습니다. 조건을 바꿔 다시 시도하세요.");
  });

  it("reports the no-result sentence after the live delete path with filters", () => {
    pastStore.set({
      sessions: [session("s1")],
      total: 1,
      listStatus: "총 1건 중 1건 표시",
      filters: { ...DEFAULT_FILTERS, q: "없는 회의" },
    });
    markTrashed("s1");
    const st = pastStore.get();
    assert.equal(st.sessions.length, 0);
    assert.equal(st.listStatus, "검색 결과가 없습니다. 조건을 바꿔 다시 시도하세요.");
  });
});
