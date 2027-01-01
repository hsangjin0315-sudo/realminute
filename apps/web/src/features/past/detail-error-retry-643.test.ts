import { afterEach, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { reg, type FlowCtl } from "../../registry.ts";
import type { Session } from "../../types.ts";

const originalReg = { ...reg };
const originalFetch = globalThis.fetch;
const originalLocation = (globalThis as Record<string, unknown>).location;
const originalWindow = (globalThis as Record<string, unknown>).window;

function session(id: string, status = "completed"): Session {
  return { session_id: id, title: `Example ${id}`, status, status_bucket: "active" };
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

describe("meeting-header failure line offers an inline retry (#643)", () => {
  beforeEach(() => {
    Object.assign(reg, originalReg);
    (globalThis as Record<string, unknown>).location = { hash: "" };
    (globalThis as Record<string, unknown>).window = {
      setTimeout: (fn: () => void) => setTimeout(fn, 0),
      clearTimeout: (t: unknown) => clearTimeout(t as never),
      addEventListener: () => {},
      removeEventListener: () => {},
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

  it("stop / finalize / restore / retry failures keep the cause and remember what to retry", async () => {
    const store = await import("./past-store.ts");
    mockFetch((path) => {
      if (path === "/api/meetings/stop-stalled") return { status: 500, payload: { ok: false, error: "Example stop denied" } };
      if (path === "/api/meetings/finalize-received") return { status: 500, payload: { ok: false, error: "Example finalize denied" } };
      if (path === "/api/meetings/restore") return { status: 403, payload: { ok: false, error: "Example restore denied" } };
      if (path === "/api/meetings/session") return { status: 200, payload: { ok: true, session: session("s1") } };
      return { status: 500, payload: { ok: false, error: "Example transcribe denied" } };
    });
    store.pastStore.set({
      selected: session("s1"),
      viewSid: "s1",
      trashedSid: null,
      detailError: "",
      detailRetry: null,
    } as never);

    await store.stopStalled("s1");
    assert.match(store.pastStore.get().detailError, /Example stop denied/);
    assert.deepEqual(store.pastStore.get().detailRetry, { kind: "stop", sid: "s1" });

    await store.finalizeReceived("s1");
    assert.match(store.pastStore.get().detailError, /Example finalize denied/);
    assert.deepEqual(store.pastStore.get().detailRetry, { kind: "finalize", sid: "s1" });

    store.pastStore.set({ trashedSid: "s1", detailError: "", detailRetry: null });
    await store.restoreSession("s1");
    assert.match(store.pastStore.get().detailError, /Example restore denied/);
    assert.deepEqual(store.pastStore.get().detailRetry, { kind: "restore", sid: "s1" });

    store.pastStore.set({ trashedSid: null, detailError: "", detailRetry: null });
    await store.retryDetail();
    assert.match(store.pastStore.get().detailError, /Example transcribe denied/);
    assert.deepEqual(store.pastStore.get().detailRetry, { kind: "retry", sid: "s1" });
  });

  it("finishing from the received audio leaves out damaged parts only after a person agrees", async () => {
    const store = await import("./past-store.ts");
    const { confirmStore } = await import("../../lib/confirm.ts");
    const asked: string[] = [];
    let agree = false;
    const off = confirmStore.subscribe(() => {
      const { ask } = confirmStore.get();
      if (!ask) return;
      asked.push(String(ask.description));
      confirmStore.set({ ask: null });
      ask.resolve(agree);
    });
    const bodies: any[] = [];
    let transcribes = 0;
    globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
      const path = String(url);
      if (path.includes("/finalize-received")) {
        const body = JSON.parse(String(init?.body));
        bodies.push(body);
        return body.confirmed_damaged_ranges ? Response.json({ ok: true, session: session("s1") })
          : Response.json({ ok: false, block: "damaged-parts", error: "damaged", damaged_ranges: [[2, 3]],
            gap_times: [["00:00:02", "00:00:03"]] }, { status: 409 });
      }
      if (path.includes("/api/meetings/session")) return Response.json({ ok: true, session: session("s1") });
      transcribes += 1;
      return Response.json({ ok: true, job_id: "job-1" }, { status: 202 });
    }) as typeof fetch;
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", trashedSid: null, detailError: "", detailRetry: null } as never);

    await store.finalizeReceived("s1");
    assert.equal(asked.length, 1);
    assert.match(asked[0], /00:00:02–00:00:03 \(조각 2번\)/);
    assert.deepEqual([bodies.length, transcribes, store.pastStore.get().detailError], [1, 0, ""]);

    agree = true;
    await store.finalizeReceived("s1");
    off();
    assert.deepEqual(bodies.at(-1), { session_id: "s1", confirmed_damaged_ranges: [[2, 3]] });
    assert.equal(transcribes, 1);
  });

  it("the header retry re-fires the failed stop and clears the line on success", async () => {
    const store = await import("./past-store.ts");
    store.pastStore.set({
      selected: session("s1"),
      viewSid: "s1",
      trashedSid: null,
      detailError: "",
      detailRetry: null,
    } as never);
    let stops = 0;
    mockFetch((path) => {
      if (path === "/api/meetings/stop-stalled") {
        stops += 1;
        if (stops === 1) return { status: 500, payload: { ok: false, error: "Example stop denied" } };
        return { status: 200, payload: { ok: true, session: session("s1") } };
      }
      return { status: 200, payload: { ok: true, session: session("s1") } };
    });
    await store.stopStalled("s1");
    assert.match(store.pastStore.get().detailError, /Example stop denied/);
    assert.equal(stops, 1);
    await store.retryDetailError();
    assert.equal(stops, 2);
    assert.equal(store.pastStore.get().detailError, "");
    assert.equal(store.pastStore.get().detailRetry, null);
  });

  it("the header error line renders the cause with an adjacent retry action", () => {
    const notices = readFileSync(join(import.meta.dirname, "MeetingNotices.tsx"), "utf8");
    const start = notices.indexOf("function DetailErrorNotice");
    assert.ok(start >= 0, "the failure has its own notice card");
    const card = notices.slice(start, notices.indexOf("\nfunction ", start + 1));
    assert.ok(card.includes("retryDetailError"), "the notice wires the retry action");
    assert.ok(card.includes("detailRetry"), "the notice shows the retry only for a retryable failure");
    assert.ok(card.includes("title={detailError}"), "the notice shows the cause");
    assert.ok(card.includes('role="alert"'), "the cause is announced");
    assert.ok(notices.includes('role="status"'), "the notice stack keeps a status line");
    assert.ok(card.includes("다시 시도"), "retry action is labelled in Korean");
    const storeSrc = readFileSync(join(import.meta.dirname, "past-store.ts"), "utf8");
    for (const kind of ['"stop"', '"finalize"', '"restore"', '"retry"', '"load"']) {
      assert.ok(storeSrc.includes(kind), `failure records its retry kind ${kind}`);
    }
  });
});
