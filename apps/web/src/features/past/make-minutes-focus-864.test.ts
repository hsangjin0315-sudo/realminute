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
const originalDocument = (globalThis as Record<string, unknown>).document;

function session(id: string, status = "completed"): Session {
  return { session_id: id, title: `Example ${id}`, status, status_bucket: "active" };
}

function mockFetch(handler: (path: string) => { status: number; payload: unknown }) {
  globalThis.fetch = (async (url: unknown) => {
    const parsed = new URL(String(url), "http://localhost");
    const { status, payload } = handler(parsed.pathname);
    return Response.json(payload, { status });
  }) as typeof fetch;
}

describe("minutes creation keeps keyboard focus on the job (#864)", () => {
  let focused = 0;
  beforeEach(() => {
    Object.assign(reg, originalReg);
    (globalThis as Record<string, unknown>).location = { hash: "" };
    (globalThis as Record<string, unknown>).window = {
      setTimeout: (fn: () => void) => setTimeout(fn, 0),
      clearTimeout: (t: unknown) => clearTimeout(t as never),
      setInterval: () => 0,
      clearInterval: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); },
    } });
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); },
    } });
    focused = 0;
    const body = {};
    const minutesBtn = { disabled: false, focus() { focused += 1; } };
    Object.defineProperty(globalThis, "document", { configurable: true, value: {
      body,
      activeElement: body,
      getElementById: () => null,
      querySelector: (sel: string) => (sel === "[data-make-minutes]" ? minutesBtn : null),
      addEventListener: () => {},
      removeEventListener: () => {},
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
    if (originalDocument === undefined) Reflect.deleteProperty(globalThis, "document");
    else (globalThis as Record<string, unknown>).document = originalDocument;
    Reflect.deleteProperty(globalThis, "sessionStorage");
    Reflect.deleteProperty(globalThis, "localStorage");
  });

  it("owes focus to the job progress of the same meeting once accepted", async () => {
    const store = await import("./past-store.ts");
    store.__resetMinutesFocusForTest();
    mockFetch((path) => {
      if (path === "/api/meetings/session") return { status: 200, payload: { ok: true, session: session("s1") } };
      return { status: 200, payload: { ok: true, job_id: "job-1" } };
    });
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", detailError: "", detailRetry: null } as never);
    await store.retryDetail();
    assert.equal(store.pastStore.get().detailError, "");
    assert.equal(store.takeMinutesProgressFocus("other-meeting"), false, "another meeting's progress takes no focus");
    assert.equal(store.takeMinutesProgressFocus("s1"), true, "the accepted meeting's progress takes focus once");
    assert.equal(store.takeMinutesProgressFocus("s1"), false, "the handoff fires only once");
  });

  it("returns focus to the minutes button when the request fails", async () => {
    const store = await import("./past-store.ts");
    store.__resetMinutesFocusForTest();
    mockFetch((path) => {
      if (path === "/api/meetings/session") return { status: 200, payload: { ok: true, session: session("s1") } };
      return { status: 500, payload: { ok: false, error: "Example transcribe denied" } };
    });
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", detailError: "", detailRetry: null } as never);
    await store.retryDetail();
    assert.match(store.pastStore.get().detailError, /Example transcribe denied/);
    assert.ok(focused > 0, "the still-present minutes button takes focus back");
    assert.equal(store.takeMinutesProgressFocus("s1"), false, "no progress handoff is owed after a failure");
  });

  it("the progress card can take focus and announces its status", () => {
    const work = readFileSync(join(import.meta.dirname, "..", "workspace", "WorkProgress.tsx"), "utf8");
    assert.ok(work.includes("takeMinutesProgressFocus"), "the progress card consumes the handoff");
    assert.ok(work.includes("focusRef={cardRef}"), "the progress card is focusable without joining the tab order");
    assert.ok(work.includes('role="status"'), "the progress card announces the accepted job");
    const button = readFileSync(join(import.meta.dirname, "MakeMinutesButton.tsx"), "utf8");
    assert.ok(button.includes("data-make-minutes"), "the minutes button has a stable focus hook");
  });

  function controlFocus() {
    const timers: Array<() => void> = [];
    let target = { disabled: true, focus() { focused += 1; } };
    Object.assign(window, { setTimeout: (fn: () => void) => { timers.push(fn); return timers.length; } });
    Object.assign(document, { querySelector: (selector: string) => selector === "[data-make-minutes]" ? target : null });
    return {
      timers,
      enable() { target.disabled = false; },
      replace() { target = { disabled: false, focus() { focused += 1; } }; },
      drain() { for (const run of timers.splice(0)) run(); },
    };
  }

  async function failedRequest() {
    const store = await import("./past-store.ts");
    store.__resetMinutesFocusForTest();
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false, sessions: [], trashedSid: null });
    globalThis.fetch = (async (url: unknown) => {
      const parsed = new URL(String(url), "http://localhost");
      if (parsed.pathname === "/api/meetings/session") {
        return Response.json({ ok: true, session: session(parsed.searchParams.get("id") ?? "s1") });
      }
      return Response.json({ ok: false, error: "Example transcribe denied" }, { status: 500 });
    }) as typeof fetch;
    await store.retryDetail();
    assert.match(store.pastStore.get().detailError, /Example transcribe denied/);
    assert.equal(store.pastStore.get().retrying, false);
    return store;
  }

  for (const view of ["other meeting", "same meeting", "landing", "local", "round trip"] as const) {
    it(`cancels a pending minutes repair after opening ${view} while focus stays on BODY`, async () => {
      const focus = controlFocus();
      const store = await failedRequest();
      assert.equal(focus.timers.length, 1);
      if (view === "landing") store.openLanding();
      else if (view === "local") await store.openLocal();
      else if (view === "same meeting") await store.openDetail("s1");
      else {
        await store.openDetail("s2");
        if (view === "round trip") await store.openDetail("s1");
      }
      focus.replace();
      assert.equal(document.activeElement, document.body);
      focus.drain();
      assert.equal(focused, 0);
      assert.equal(focus.timers.length, 0);
      assert.equal(store.pastStore.get().retrying, false);
    });
  }

  it("repairs the minutes button after re-enabling it in the originating view", async () => {
    const focus = controlFocus();
    await failedRequest();
    assert.equal(focus.timers.length, 1);
    focus.enable();
    focus.drain();
    assert.equal(focused, 1);
    assert.equal(focus.timers.length, 0);
  });

  it("a newer minutes request cancels the old repair and keeps its own progress handoff", async () => {
    const focus = controlFocus();
    const store = await failedRequest();
    let respond!: (response: Response) => void;
    let requested!: () => void;
    const pending = new Promise<void>((resolve) => { requested = resolve; });
    globalThis.fetch = (async (url: unknown) => {
      if (String(url).includes("/api/meetings/session")) return Response.json({ ok: true, session: session("s1") });
      requested();
      return new Promise<Response>((resolve) => { respond = resolve; });
    }) as typeof fetch;
    const retry = store.retryDetail();
    await pending;
    try {
      assert.equal(store.pastStore.get().retrying, true);
      focus.replace();
      assert.equal(document.activeElement, document.body);
      focus.drain();
      assert.equal(focused, 0);
      assert.equal(focus.timers.length, 0);
    } finally {
      respond(Response.json({ ok: true, job_id: "job-2" }, { status: 202 }));
      await retry;
    }
    assert.equal(store.pastStore.get().retrying, false);
    assert.equal(store.takeMinutesProgressFocus("s1"), true);
    assert.equal(store.takeMinutesProgressFocus("s1"), false);
  });

  it("a late failure cannot change a reopened detail or schedule a repair", async () => {
    const focus = controlFocus();
    const store = await import("./past-store.ts");
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false, sessions: [], trashedSid: null });
    let respond!: (response: Response) => void;
    let requested!: () => void;
    const pending = new Promise<void>((resolve) => { requested = resolve; });
    globalThis.fetch = (async (url: unknown) => {
      if (String(url).includes("/api/meetings/session")) return Response.json({ ok: true, session: session("s1") });
      requested();
      return new Promise<Response>((resolve) => { respond = resolve; });
    }) as typeof fetch;
    const retry = store.retryDetail();
    await pending;
    try {
      await store.openDetail("s1");
      store.pastStore.set({ detailError: "Example replacement detail" });
      focus.replace();
    } finally {
      respond(Response.json({ ok: false, error: "Example stale denial" }, { status: 500 }));
      await retry;
    }
    assert.equal(store.pastStore.get().detailError, "Example replacement detail");
    assert.equal(store.pastStore.get().retrying, false);
    assert.equal(focused, 0);
    assert.equal(focus.timers.length, 0);
  });

  it("discards an accepted progress handoff after leaving and returning to its meeting", async () => {
    const store = await import("./past-store.ts");
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    store.oweMinutesProgressFocus("s1");
    store.openLanding();
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    assert.equal(document.activeElement, document.body);
    assert.equal(store.takeMinutesProgressFocus("s1"), false);
  });

  it("a late acceptance cannot leave a progress handoff in a reopened detail", async () => {
    const store = await import("./past-store.ts");
    store.__resetMinutesFocusForTest();
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    let respond!: (response: Response) => void;
    let requested!: () => void;
    const pending = new Promise<void>((resolve) => { requested = resolve; });
    globalThis.fetch = (async (url: unknown) => {
      if (String(url).includes("/api/meetings/session")) return Response.json({ ok: true, session: session("s1") });
      requested();
      return new Promise<Response>((resolve) => { respond = resolve; });
    }) as typeof fetch;
    const retry = store.retryDetail();
    await pending;
    store.openLanding();
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    respond(Response.json({ ok: true, job_id: "job-3" }, { status: 202 }));
    await retry;
    assert.equal(document.activeElement, document.body);
    assert.equal(store.takeMinutesProgressFocus("s1"), false);
    assert.equal(store.pastStore.get().retrying, false);
  });

  it("publishes a stable handoff snapshot and notifies subscribers on acceptance and consumption", async () => {
    const store = await import("./past-store.ts");
    store.__resetMinutesFocusForTest();
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    let notifications = 0;
    const unsubscribe = store.minutesProgressFocus.subscribe(() => { notifications += 1; });
    try {
      const empty = store.minutesProgressFocus.get();
      assert.equal(store.minutesProgressFocus.get(), empty);
      store.oweMinutesProgressFocus("s1");
      const snapshot = store.minutesProgressFocus.get();
      assert.equal(notifications, 1);
      assert.notEqual(snapshot, empty);
      assert.equal(store.minutesProgressFocus.get(), snapshot);
      assert.equal(snapshot.pending?.sid, "s1");
      assert.equal(snapshot.pending?.current(), true);
      assert.equal(store.takeMinutesProgressFocus("other-meeting", snapshot.pending?.id), false);
      assert.equal(store.takeMinutesProgressFocus(null), false);
      assert.equal(store.takeMinutesProgressFocus(undefined), false);
      assert.equal(store.minutesProgressFocus.get(), snapshot);
      assert.equal(notifications, 1);
      assert.equal(store.takeMinutesProgressFocus("s1", snapshot.pending?.id), true);
      assert.equal(store.minutesProgressFocus.get().pending, null);
      assert.equal(notifications, 2);
      assert.equal(snapshot.pending?.current(), true);
      assert.equal(store.takeMinutesProgressFocus("s1", snapshot.pending?.id), false);
      assert.equal(notifications, 2);
    } finally {
      unsubscribe();
    }
  });

  it("keeps a newer same-meeting handoff when an older snapshot tries to consume it", async () => {
    const store = await import("./past-store.ts");
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    store.oweMinutesProgressFocus("s1");
    const first = store.minutesProgressFocus.get().pending;
    assert.ok(first);
    store.oweMinutesProgressFocus("s1");
    const second = store.minutesProgressFocus.get().pending;
    assert.ok(second);
    assert.notEqual(first.id, second.id);
    assert.equal(first.current(), false);
    assert.equal(store.takeMinutesProgressFocus("s1", first.id), false);
    assert.equal(store.minutesProgressFocus.get().pending, second);
    assert.equal(store.takeMinutesProgressFocus("s1", second.id), true);
    assert.equal(second.current(), true);
    store.__resetMinutesFocusForTest();
    assert.equal(second.current(), false);
  });

  it("retains the originating request predicate after a handoff is consumed", async () => {
    const store = await import("./past-store.ts");
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    let current = true;
    store.oweMinutesProgressFocus("s1", () => current);
    const pending = store.minutesProgressFocus.get().pending;
    assert.ok(pending);
    assert.equal(store.takeMinutesProgressFocus("s1", pending.id), true);
    assert.equal(pending.current(), true);
    current = false;
    assert.equal(pending.current(), false);
  });

  it("a direct minutes request invalidates an already consumed handoff before accepting", async () => {
    const store = await import("./past-store.ts");
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    mockFetch((path) => path === "/api/meetings/session"
      ? { status: 200, payload: { ok: true, session: session("s1") } }
      : { status: 202, payload: { ok: true, job_id: "job-direct" } });
    await store.retryDetail();
    const first = store.minutesProgressFocus.get().pending;
    assert.ok(first);
    assert.equal(store.takeMinutesProgressFocus("s1", first.id), true);
    const request = store.requestTranscribe("s1");
    assert.equal(first.current(), false);
    await request;
    const second = store.minutesProgressFocus.get().pending;
    assert.ok(second);
    assert.notEqual(first.id, second.id);
    assert.equal(second.current(), true);
  });

  it("an older acceptance cannot replace a newer request's progress handoff", async () => {
    const store = await import("./past-store.ts");
    store.__resetMinutesFocusForTest();
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    const responses: Array<(response: Response) => void> = [];
    let requested!: () => void;
    globalThis.fetch = (async (url: unknown) => {
      if (String(url).includes("/api/meetings/session")) return Response.json({ ok: true, session: session("s1") });
      return new Promise<Response>((resolve) => { responses.push(resolve); requested(); });
    }) as typeof fetch;
    const firstSent = new Promise<void>((resolve) => { requested = resolve; });
    const first = store.retryDetail();
    await firstSent;
    const secondSent = new Promise<void>((resolve) => { requested = resolve; });
    const second = store.retryDetail();
    await secondSent;
    responses[1](Response.json({ ok: true, job_id: "job-new" }, { status: 202 }));
    await second;
    const pending = store.minutesProgressFocus.get().pending;
    assert.ok(pending);
    responses[0](Response.json({ ok: true, job_id: "job-old" }, { status: 202 }));
    await first;
    assert.equal(store.minutesProgressFocus.get().pending, pending);
    assert.equal(pending.current(), true);
    assert.equal(store.takeMinutesProgressFocus("s1", pending.id), true);
  });

  it("keeps finalization's original view when it starts minutes after a delayed response", async () => {
    const store = await import("./past-store.ts");
    store.__resetMinutesFocusForTest();
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    let respond!: (response: Response) => void;
    let requested!: () => void;
    const pending = new Promise<void>((resolve) => { requested = resolve; });
    globalThis.fetch = (async (url: unknown) => {
      if (String(url).includes("/api/meetings/finalize-received")) {
        return new Promise<Response>((resolve) => { respond = resolve; requested(); });
      }
      if (String(url).includes("/api/meetings/session")) return Response.json({ ok: true, session: session("s1") });
      return Response.json({ ok: true, job_id: "job-finalized" }, { status: 202 });
    }) as typeof fetch;
    const finalize = store.finalizeReceived("s1");
    await pending;
    store.openLanding();
    store.pastStore.set({ selected: session("s1"), viewSid: "s1", localView: false });
    respond(Response.json({ ok: true, session: session("s1") }));
    await finalize;
    assert.equal(store.minutesProgressFocus.get().pending, null);
    assert.equal(store.takeMinutesProgressFocus("s1"), false);
    assert.equal(focused, 0);
  });
});
