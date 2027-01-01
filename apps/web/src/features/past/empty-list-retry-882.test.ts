import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { isListLoadFailure, pastStore, refreshSessions } from "./past-store.ts";

const savedFetch = globalThis.fetch;
const savedLocation = (globalThis as Record<string, unknown>).location;

function mockFetch(handler: (url: string) => Response | Promise<Response>): void {
  globalThis.fetch = (async (url: unknown) => handler(String(url))) as typeof fetch;
}

describe("empty meeting list shows a retry for a load failure", () => {
  beforeEach(() => {
    (globalThis as Record<string, unknown>).location = { hash: "" };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); },
    } });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); },
    } });
  });

  afterEach(() => {
    globalThis.fetch = savedFetch;
    (globalThis as Record<string, unknown>).location = savedLocation;
    Reflect.deleteProperty(globalThis, "sessionStorage");
    Reflect.deleteProperty(globalThis, "localStorage");
    pastStore.set({ sessions: [], total: 0, loading: false, listStatus: "목록을 불러오는 중입니다.", listStale: false });
  });

  it("a failed load names the cause and counts as a retryable list failure", async () => {
    mockFetch(() => Response.json({ ok: false, error: "synthetic list outage" }, { status: 500 }));
    pastStore.set({ sessions: [], total: 0, loading: false, listStatus: "" });
    await refreshSessions(true);
    const st = pastStore.get();
    assert.equal(st.sessions.length, 0);
    assert.match(st.listStatus, /synthetic list outage/);
    assert.equal(isListLoadFailure(st.listStatus), true);
  });

  it("ordinary empty states are not list failures", () => {
    for (const status of [
      "",
      "목록을 불러오는 중입니다.",
      "아직 녹음한 회의가 없습니다.",
      "검색 결과가 없습니다. 조건을 바꿔 다시 시도하세요.",
      "총 3건 중 3건 표시",
      "저장해 둔 목록을 먼저 보여 주고 있습니다…",
    ]) {
      assert.equal(isListLoadFailure(status), false, JSON.stringify(status));
    }
    assert.equal(isListLoadFailure("최신 목록을 불러오지 못해 저장해 둔 목록을 보여 주고 있습니다: synthetic"), true);
  });

  it("a retry after the failure recovers the list", async () => {
    let failing = true;
    mockFetch(() => failing
      ? Response.json({ ok: false, error: "synthetic list outage" }, { status: 500 })
      : Response.json({ ok: true, sessions: [{ session_id: "s1", title: "Example" }], total: 1 }));
    pastStore.set({ sessions: [], total: 0, loading: false, listStatus: "" });
    await refreshSessions(true);
    assert.equal(isListLoadFailure(pastStore.get().listStatus), true);
    failing = false;
    await refreshSessions(true);
    const st = pastStore.get();
    assert.equal(st.sessions.length, 1);
    assert.equal(isListLoadFailure(st.listStatus), false);
  });
});
