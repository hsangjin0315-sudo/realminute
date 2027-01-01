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

function answerTranscribe(status: number, payload: unknown, meeting: Session = session("s1")) {
  const posted: string[] = [];
  globalThis.fetch = (async (url: unknown) => {
    const path = new URL(String(url), "http://localhost").pathname;
    if (path === "/api/meetings/session") return Response.json({ ok: true, session: meeting });
    posted.push(path);
    return Response.json(payload, { status });
  }) as typeof fetch;
  return posted;
}

describe("make-minutes refusal for a recording whose last audio is unconfirmed", () => {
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
    const store = {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); },
    };
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: store });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: store });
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

  async function pressMakeMinutes(opts: { memoOnly?: boolean } = {}) {
    const store = await import("./past-store.ts");
    store.pastStore.set({
      selected: session("s1"), viewSid: "s1", trashedSid: null, retrying: false, detailError: "", detailRetry: null,
    } as never);
    await store.retryDetail(opts);
    return store.pastStore.get().detailError;
  }

  it("shows the server's instruction instead of telling the person to press again later", async () => {
    answerTranscribe(409, {
      ok: false, block: "auto-stop-unconfirmed", session_id: "s1", missing: [],
      error: "녹음한 기기에서 이 회의를 다시 열어 남은 음성을 보내 주세요.",
    });
    const line = await pressMakeMinutes();
    assert.match(line, /녹음한 기기에서 이 회의를 다시 열어/);
    assert.doesNotMatch(line, /잠시 뒤 다시 눌러/);
  });

  it("still suggests pressing again later when the server failed for a passing reason", async () => {
    answerTranscribe(500, { ok: false, error: "Example server hiccup" });
    const line = await pressMakeMinutes();
    assert.match(line, /Example server hiccup/);
    assert.match(line, /잠시 뒤 다시 눌러/);
  });

  it("tells the person to press again once the per-device audio check finishes", async () => {
    const posted = answerTranscribe(200, { ok: true, job_id: "j1" }, {
      ...session("s1"),
      recording_finish_requested: { at: "2026-12-07T09:00:00Z", by: "device-a.example" },
      recording_upload_complete: false,
      recording_finish_pending: true,
    });
    const line = await pressMakeMinutes({ memoOnly: true });
    assert.deepEqual(posted, []);
    assert.match(line, /기기별 음성 보관을 확인하고 있습니다/);
    assert.match(line, /확인이 끝나면 다시 눌러/);
  });
});
