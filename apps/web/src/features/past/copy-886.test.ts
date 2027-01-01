import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import {
  EMPTY_LIST_STATUS,
  NO_RESULT_STATUS,
  pastStore,
  refreshSessions,
  resetFilters,
} from "./past-store.ts";

const savedFetch = globalThis.fetch;
const savedLocation = (globalThis as Record<string, unknown>).location;

function stubStorage() {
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
}

describe("wording bundle 886: empty and no-result meeting lists", () => {
  beforeEach(() => {
    (globalThis as Record<string, unknown>).location = { hash: "" };
    stubStorage();
    pastStore.set({ sessions: [], total: 0, loading: false, listStatus: "" });
  });

  afterEach(() => {
    mock.restoreAll();
    globalThis.fetch = savedFetch;
    (globalThis as Record<string, unknown>).location = savedLocation;
    Reflect.deleteProperty(globalThis, "sessionStorage");
    Reflect.deleteProperty(globalThis, "localStorage");
    pastStore.set({ sessions: [], total: 0, loading: false, listStatus: "" });
  });

  it("reports the unified empty sentence, without the old recording-only word", async () => {
    mock.method(globalThis, "fetch", async () => Response.json({ ok: true, sessions: [], total: 0 }));
    await refreshSessions(true);
    assert.equal(pastStore.get().listStatus, EMPTY_LIST_STATUS);
    assert.equal(pastStore.get().listStatus, "회의가 없습니다.");
    assert.doesNotMatch(pastStore.get().listStatus, /녹음한 회의/);
  });

  it("keeps a distinct no-result sentence that the inline reset action can match", async () => {
    mock.method(globalThis, "fetch", async () => Response.json({ ok: true, sessions: [], total: 0 }));
    pastStore.set({ filters: { ...pastStore.get().filters, q: "example" } });
    await refreshSessions(true);
    assert.equal(pastStore.get().listStatus, NO_RESULT_STATUS);
    assert.equal(pastStore.get().listStatus, "검색 결과가 없습니다. 조건을 바꿔 다시 시도하세요.");
  });

  it("restores the default filters for the inline reset action", async () => {
    pastStore.set({ filters: { ...pastStore.get().filters, q: "example", status: "failed" } });
    mock.method(globalThis, "fetch", async () => Response.json({ ok: true, sessions: [], total: 0 }));
    resetFilters();
    assert.equal(pastStore.get().filters.q, "");
    assert.equal(pastStore.get().filters.status, "all");
  });
});
