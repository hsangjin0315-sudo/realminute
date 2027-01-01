import { afterEach, beforeEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
const windowDescriptor = Object.getOwnPropertyDescriptor(globalThis, "window");

type Timer = { callback: () => void; delay: number };
let timers: Timer[] = [];

function installFakeWindow() {
  timers = [];
  Object.defineProperty(globalThis, "window", {
    configurable: true,
    value: {
      setTimeout: (callback: () => void, delay: number) => {
        timers.push({ callback, delay });
        return timers.length;
      },
      clearTimeout: () => {},
      setInterval: () => 0,
      clearInterval: () => {},
    },
  });
}

function restoreWindow() {
  if (windowDescriptor) Object.defineProperty(globalThis, "window", windowDescriptor);
  else Reflect.deleteProperty(globalThis, "window");
}

const flush = async (rounds = 20) => {
  for (let i = 0; i < rounds; i++) await new Promise<void>((resolve) => setImmediate(resolve));
};

beforeEach(() => {
  wsStore().set(structuredClone(initial));
  installFakeWindow();
});

afterEach(() => {
  mock.restoreAll();
  wsStore().set(structuredClone(initial));
  timers = [];
  restoreWindow();
});

function gateResponse() {
  let release!: (value: Response) => void;
  let started!: () => void;
  const gate = new Promise<Response>((resolve) => { release = resolve; });
  const startedP = new Promise<void>((resolve) => { started = resolve; });
  return { gate, release, startedP, started: () => started() };
}

test("a delayed minutes-confirm success keeps B's dialog and confirmation", async () => {
  const ops = wsOp();
  wsStore().set({ sid: "meeting-a", currentVersion: 7 } as never);
  ops.openWikiDialog({ version: 7, title: "A preview" }, [], "confirm", "sha-a");
  const confirmGate = gateResponse();
  let confirmPayload: Record<string, unknown> | null = null;
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/minutes/confirm")) {
      try {
        confirmPayload = JSON.parse(String(init?.body ?? "{}"));
      } catch {
        confirmPayload = null;
      }
      const body = JSON.parse(String(init?.body ?? "{}")) as { session_id?: string };
      if (body.session_id === "meeting-a") {
        confirmGate.started();
        return confirmGate.gate;
      }
    }
    if (u.pathname.endsWith("/wiki/status")) return Response.json({ ok: true, request: null, overview: null, version: 7 });
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  const pending = ops.onWikiConfirm();
  await confirmGate.startedP;
  // Navigate to B and open B's own confirmation dialog while A's POST is deferred.
  wsStore().set({ sid: "meeting-b", currentVersion: 7, confirmed: null, confirmLine: "B-confirm-696", wikiLine: "B-line-696", wikiDlgStatus: "", wikiConfirmBusy: false } as never);
  ops.openWikiDialog({ version: 7, title: "B preview" }, [{ label: "B-need-696" }], "confirm", "sha-b");
  assert.equal(wsStore().get().wikiOpen, true);
  confirmGate.release(Response.json({
    ok: true,
    confirmed: { version: 7, confirmed_at: "2026-10-23" },
    publish: { ok: true, request: { request_id: "ra-696" } },
  }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-b");
  assert.equal(confirmPayload?.["session_id"], "meeting-a");
  // A's late success must not close or replace B's dialog, nor overwrite B's confirmation.
  assert.equal(cur.wikiOpen, true);
  assert.deepEqual(cur.wikiNeeds, [{ label: "B-need-696" }]);
  assert.equal((cur.wikiPreview as { title?: string }).title, "B preview");
  assert.equal(cur.confirmed, null);
  assert.equal(cur.confirmLine, "B-confirm-696");
  assert.equal(cur.wikiDlgStatus, "");
  // A's request must not start polling under B's meeting.
  assert.equal(timers.filter((t) => t.delay === 3000).length, 0);
});

test("a delayed wiki-request confirm success keeps B's dialog and status", async () => {
  const ops = wsOp();
  wsStore().set({ sid: "meeting-a", currentVersion: 7 } as never);
  ops.openWikiDialog({ version: 7, title: "A preview" }, [], "wiki");
  const requestGate = gateResponse();
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/request")) {
      const body = JSON.parse(String(init?.body ?? "{}")) as { session_id?: string };
      if (body.session_id === "meeting-a") {
        requestGate.started();
        return requestGate.gate;
      }
    }
    if (u.pathname.endsWith("/wiki/status")) return Response.json({ ok: true, request: null, overview: null, version: 7 });
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  const pending = ops.onWikiConfirm();
  await requestGate.startedP;
  wsStore().set({ sid: "meeting-b", currentVersion: 7, wikiLine: "B-line-696", wikiDlgStatus: "", wikiConfirmBusy: false } as never);
  ops.openWikiDialog({ version: 7, title: "B preview" }, [{ label: "B-need-696" }], "wiki");
  requestGate.release(Response.json({ ok: true, request: { request_id: "ra-696" } }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-b");
  assert.equal(cur.wikiOpen, true);
  assert.deepEqual(cur.wikiNeeds, [{ label: "B-need-696" }]);
  assert.equal((cur.wikiPreview as { title?: string }).title, "B preview");
  assert.equal(cur.wikiLine, "B-line-696");
  assert.equal(cur.wikiDlgStatus, "");
  assert.equal(timers.filter((t) => t.delay === 3000).length, 0);
});

test("a delayed minutes-confirm failure keeps B's dialog status", async () => {
  const ops = wsOp();
  wsStore().set({ sid: "meeting-a", currentVersion: 7 } as never);
  ops.openWikiDialog({ version: 7, title: "A preview" }, [], "confirm", "sha-a");
  const confirmGate = gateResponse();
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/minutes/confirm")) {
      confirmGate.started();
      return confirmGate.gate;
    }
    if (u.pathname.endsWith("/wiki/status")) return Response.json({ ok: true, request: null, overview: null, version: 7 });
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  const pending = ops.onWikiConfirm();
  await confirmGate.startedP;
  wsStore().set({ sid: "meeting-b", currentVersion: 7, wikiDlgStatus: "", wikiConfirmBusy: false } as never);
  ops.openWikiDialog({ version: 7, title: "B preview" }, [{ label: "B-need-696" }], "confirm", "sha-b");
  confirmGate.release(new Response(JSON.stringify({ ok: false, error: "A confirm boom-696" }), { status: 500 }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-b");
  assert.equal(cur.wikiOpen, true);
  assert.deepEqual(cur.wikiNeeds, [{ label: "B-need-696" }]);
  assert.doesNotMatch(cur.wikiDlgStatus, /A confirm boom-696/);
});

test("a same-meeting confirm still closes its own dialog and polls", async () => {
  wsStore().set({ sid: "meeting-a", currentVersion: 7 } as never);
  const ops = wsOp();
  ops.openWikiDialog({ version: 7, title: "A preview" }, [], "confirm", "sha-a");
  let confirmPayload: Record<string, unknown> | null = null;
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/minutes/confirm")) {
      try {
        confirmPayload = JSON.parse(String(init?.body ?? "{}"));
      } catch {
        confirmPayload = null;
      }
      return Response.json({
        ok: true,
        confirmed: { version: 7, confirmed_at: "2026-10-23" },
        publish: { ok: true, request: { request_id: "ra-696" } },
      });
    }
    if (u.pathname.endsWith("/wiki/status")) {
      return Response.json({ ok: true, request: { request_id: "ra-696", status: "pending", version: 7 }, overview: null, queue: null, version: 7 });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  await ops.onWikiConfirm();
  await flush();
  const cur = wsStore().get();
  assert.equal(confirmPayload?.["session_id"], "meeting-a");
  assert.equal(cur.wikiOpen, false);
  assert.deepEqual(cur.confirmed, { version: 7, confirmed_at: "2026-10-23" });
  assert.equal(cur.wikiConfirmBusy, false);
  assert.ok(timers.some((t) => t.delay === 3000), "a same-meeting confirm must keep polling its own request");
});
