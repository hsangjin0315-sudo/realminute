import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { reg, type FlowCtl } from "../../registry.ts";
import type { Session } from "../../types.ts";

const originalReg = { ...reg };
const originalFetch = globalThis.fetch;
const originalLocation = (globalThis as Record<string, unknown>).location;
const originalWindow = (globalThis as Record<string, unknown>).window;

function session(id: string): Session {
  return { session_id: id, title: `Example ${id}`, status: "completed", status_bucket: "active" };
}

function mockFetch(handler: (path: string, body: Record<string, unknown>) => { status: number; payload: unknown }) {
  globalThis.fetch = (async (url: unknown, init?: { method?: string; body?: string }) => {
    const parsed = new URL(String(url), "http://localhost");
    let body: Record<string, unknown> = {};
    try {
      body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {};
    } catch { body = {}; }
    const { status, payload } = handler(parsed.pathname, body);
    return Response.json(payload, { status });
  }) as typeof fetch;
}

describe("header retry repeats the failed transcribe options (#643)", () => {
  beforeEach(() => {
    Object.assign(reg, originalReg);
    (globalThis as Record<string, unknown>).location = { hash: "" };
    (globalThis as Record<string, unknown>).window = {
      setTimeout: (fn: () => void) => setTimeout(fn, 0),
      clearTimeout: (t: unknown) => clearTimeout(t as never),
      addEventListener: () => {},
      removeEventListener: () => {},
      confirm: () => false,
    };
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
    const flow: FlowCtl = {
      newMeeting: async () => {},
      openDevice: async () => {},
      device: () => ({ at: "none" }),
      clock: () => null,
      pollJob: async () => {},
      adoptJob: () => {},
      recoverLast: async () => {},
    };
    reg.flow = flow;
    reg.wsPast = {
      sid: () => null, bind: () => {}, reveal: () => {}, hide: () => {}, onStageChange: () => {},
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    } as never;
  });

  afterEach(() => {
    Object.assign(reg, originalReg);
    globalThis.fetch = originalFetch;
    (globalThis as Record<string, unknown>).location = originalLocation;
    (globalThis as Record<string, unknown>).window = originalWindow;
    Reflect.deleteProperty(globalThis, "sessionStorage");
    Reflect.deleteProperty(globalThis, "localStorage");
  });

  it("retranscribe with a language retries with retranscribe and the language", async () => {
    const store = await import("./past-store.ts");
    store.pastStore.set({
      selected: session("s1"),
      viewSid: "s1",
      trashedSid: null,
      detailError: "",
      detailRetry: null,
    } as never);
    const transcribeBodies: Record<string, unknown>[] = [];
    let attempts = 0;
    mockFetch((path, body) => {
      if (path === "/api/meetings/session") return { status: 200, payload: { ok: true, session: session("s1") } };
      if (path === "/api/meetings/transcribe") {
        attempts += 1;
        transcribeBodies.push({ ...body });
        if (attempts === 1) return { status: 500, payload: { ok: false, error: "Example transcribe denied" } };
        return { status: 200, payload: { ok: true, job_id: "j1" } };
      }
      return { status: 500, payload: { ok: false, error: "unexpected" } };
    });

    await store.retryDetail({ speechLanguage: "en", retranscribe: true });
    assert.match(store.pastStore.get().detailError, /Example transcribe denied/);
    assert.deepEqual(store.pastStore.get().detailRetry, {
      kind: "retry", sid: "s1", opts: { speechLanguage: "en", retranscribe: true },
    });
    assert.equal(transcribeBodies.length, 1);
    assert.equal(transcribeBodies[0].reuse_transcript, false);
    assert.equal(transcribeBodies[0].speech_language, "en");

    await store.retryDetailError();
    assert.equal(transcribeBodies.length, 2);
    assert.deepEqual(transcribeBodies[1], transcribeBodies[0]);
    assert.equal(store.pastStore.get().detailError, "");
    assert.equal(store.pastStore.get().detailRetry, null);
  });

  it("memo-only retry keeps memo_only instead of reusing the transcript", async () => {
    const store = await import("./past-store.ts");
    store.pastStore.set({
      selected: session("s1"),
      viewSid: "s1",
      trashedSid: null,
      detailError: "",
      detailRetry: null,
    } as never);
    const transcribeBodies: Record<string, unknown>[] = [];
    let attempts = 0;
    mockFetch((path, body) => {
      if (path === "/api/meetings/session") return { status: 200, payload: { ok: true, session: session("s1") } };
      if (path === "/api/meetings/transcribe") {
        attempts += 1;
        transcribeBodies.push({ ...body });
        if (attempts === 1) return { status: 500, payload: { ok: false, error: "Example transcribe denied" } };
        return { status: 200, payload: { ok: true, job_id: "j2" } };
      }
      return { status: 500, payload: { ok: false, error: "unexpected" } };
    });

    await store.retryDetail({ memoOnly: true });
    assert.match(store.pastStore.get().detailError, /Example transcribe denied/);
    assert.deepEqual(store.pastStore.get().detailRetry, {
      kind: "retry", sid: "s1", opts: { memoOnly: true },
    });
    assert.equal(transcribeBodies[0].memo_only, true);

    await store.retryDetailError();
    assert.equal(transcribeBodies.length, 2);
    assert.deepEqual(transcribeBodies[1], transcribeBodies[0]);
    assert.equal(transcribeBodies[1].memo_only, true);
  });
});
