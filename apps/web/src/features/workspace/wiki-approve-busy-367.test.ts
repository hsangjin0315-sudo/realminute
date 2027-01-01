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

function mockWikiFetch(approveHandler: (url: URL) => Promise<Response> | null) {
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/approve")) {
      const gated = approveHandler(u);
      if (gated) return gated;
    }
    if (u.pathname.endsWith("/wiki/status")) {
      return Response.json({ ok: true, request: null, overview: null, version: 6 });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
}

test("a deferred approval success still releases its busy flag after a same-meeting version change", async () => {
  wsStore().set({
    sid: "meeting-a",
    currentVersion: 7,
    wikiRequestId: "ra-367",
    wikiApproveQs: [{ id: "q1", question: "A question?" }],
    wikiDrafts: { q1: "a answer" },
    wikiLine: "A-line",
    wikiBusy: false,
  } as never);
  const approveGate = gateResponse();
  mockWikiFetch(() => {
    approveGate.started();
    return approveGate.gate;
  });
  const ops = wsOp();
  const pending = ops.onWikiApprove();
  await approveGate.startedP;
  assert.equal(wsStore().get().wikiBusy, true);
  // Same meeting, older version selected while the approval is in flight.
  wsStore().set({ currentVersion: 6 } as never);
  approveGate.release(Response.json({ ok: true, request: { request_id: "ra-367-next", status: "pending" } }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-a");
  assert.equal(cur.currentVersion, 6);
  assert.equal(cur.wikiBusy, false);
  // The stale success must not rewrite the newly selected version's state.
  assert.deepEqual(cur.wikiDrafts, { q1: "a answer" });
  assert.equal(timers.filter((t) => t.delay === 3000).length, 0);
});

test("a deferred approval failure still releases its busy flag after a same-meeting version change", async () => {
  wsStore().set({
    sid: "meeting-a",
    currentVersion: 7,
    wikiRequestId: "ra-367",
    wikiApproveQs: [{ id: "q1", question: "A question?" }],
    wikiDrafts: { q1: "a answer" },
    wikiLine: "A-line",
    wikiBusy: false,
  } as never);
  const approveGate = gateResponse();
  mockWikiFetch(() => {
    approveGate.started();
    return approveGate.gate;
  });
  const ops = wsOp();
  const pending = ops.onWikiApprove();
  await approveGate.startedP;
  assert.equal(wsStore().get().wikiBusy, true);
  wsStore().set({ currentVersion: 6 } as never);
  approveGate.release(new Response(JSON.stringify({ ok: false, error: "A approve boom-367" }), { status: 500 }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-a");
  assert.equal(cur.wikiBusy, false);
  assert.doesNotMatch(cur.wikiLine, /A approve boom-367/);
});

test("a stale approval response does not clear another meeting's active approval", async () => {
  wsStore().set({
    sid: "meeting-a",
    currentVersion: 7,
    wikiRequestId: "ra-367",
    wikiApproveQs: [{ id: "q1", question: "A question?" }],
    wikiDrafts: { q1: "a answer" },
    wikiLine: "A-line",
    wikiBusy: false,
  } as never);
  const gateA = gateResponse();
  const gateB = gateResponse();
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/approve")) {
      let sid = "";
      try {
        sid = (JSON.parse(String(init?.body ?? "{}")) as { session_id?: string }).session_id ?? "";
      } catch {
        sid = "";
      }
      if (sid === "meeting-b") {
        gateB.started();
        return gateB.gate;
      }
      gateA.started();
      return gateA.gate;
    }
    if (u.pathname.endsWith("/wiki/status")) {
      return Response.json({ ok: true, request: null, overview: null, version: 7 });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  const ops = wsOp();
  const pendingA = ops.onWikiApprove();
  await gateA.startedP;
  // Navigate to B and start B's own approval while A's is still deferred.
  wsStore().set({
    sid: "meeting-b",
    currentVersion: 7,
    wikiRequestId: "rb",
    wikiApproveQs: [{ id: "qb", question: "B question?" }],
    wikiDrafts: { qb: "b answer" },
    wikiLine: "B-line",
  } as never);
  const pendingB = ops.onWikiApprove();
  await gateB.startedP;
  gateA.release(Response.json({ ok: true, request: { request_id: "ra-367-next", status: "pending" } }));
  await pendingA;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-b");
  // A's stale success must not touch B's answers, and B's own busy ownership stays.
  assert.deepEqual(cur.wikiDrafts, { qb: "b answer" });
  assert.equal(cur.wikiBusy, true);
  // B's own approval still completes normally afterwards.
  gateB.release(Response.json({ ok: true, request: { request_id: "rb-next", status: "pending" } }));
  await pendingB;
  await flush();
  assert.deepEqual(wsStore().get().wikiDrafts, {});
  assert.equal(wsStore().get().wikiBusy, false);
});
