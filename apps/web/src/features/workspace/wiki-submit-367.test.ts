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

test("a delayed submission rejection keeps B's status and leaves B's dialog closed", async () => {
  wsStore().set({ sid: "meeting-a", currentVersion: 7, wikiLine: "", wikiBtnDisabled: false, wikiOpen: false } as never);
  const requestGate = gateResponse();
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/request")) {
      requestGate.started();
      return requestGate.gate;
    }
    if (u.pathname.endsWith("/wiki/status")) {
      const sid = u.searchParams.get("session_id");
      if (sid === "meeting-b") {
        return Response.json({
          ok: true,
          request: { request_id: "rb", status: "done", version: 7, wiki_url: "https://example.com/b" },
          overview: null,
          version: 7,
        });
      }
      return Response.json({ ok: true, request: null, overview: null, version: 7 });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  const ops = wsOp();
  const pending = ops.onWikiReflect();
  await requestGate.startedP;
  wsStore().set({ sid: "meeting-b", currentVersion: 7, wikiLine: "", wikiOpen: false } as never);
  await ops.refreshWikiStatus();
  assert.match(wsStore().get().wikiLine, /위키 반영 완료/);
  requestGate.release(new Response(JSON.stringify({ ok: false, error: "A failed boom-367" }), { status: 500 }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-b");
  assert.match(cur.wikiLine, /위키 반영 완료/);
  assert.doesNotMatch(cur.wikiLine, /A failed boom-367/);
  assert.equal(cur.wikiOpen, false);
  assert.deepEqual(cur.wikiNeeds, []);
});

test("a delayed needs_confirm response does not open A's dialog in B", async () => {
  wsStore().set({ sid: "meeting-a", currentVersion: 7, wikiLine: "", wikiBtnDisabled: false, wikiOpen: false } as never);
  const requestGate = gateResponse();
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/request")) {
      requestGate.started();
      return requestGate.gate;
    }
    if (u.pathname.endsWith("/wiki/status")) {
      const sid = u.searchParams.get("session_id");
      if (sid === "meeting-b") {
        return Response.json({
          ok: true,
          request: { request_id: "rb", status: "done", version: 7, wiki_url: "https://example.com/b" },
          overview: null,
          version: 7,
        });
      }
      return Response.json({ ok: true, request: null, overview: null, version: 7 });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  const ops = wsOp();
  const pending = ops.onWikiReflect();
  await requestGate.startedP;
  wsStore().set({ sid: "meeting-b", currentVersion: 7, wikiLine: "", wikiOpen: false } as never);
  await ops.refreshWikiStatus();
  requestGate.release(Response.json({
    ok: true,
    needs_confirm: [{ label: "A-need-367" }],
    preview: { title: "A preview" },
  }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-b");
  assert.equal(cur.wikiOpen, false);
  assert.deepEqual(cur.wikiNeeds, []);
  assert.match(cur.wikiLine, /위키 반영 완료/);
  assert.doesNotMatch(cur.wikiLine, /확인할 항목/);
});

test("a delayed approval failure keeps B's answers and status", async () => {
  wsStore().set({
    sid: "meeting-a",
    currentVersion: 7,
    wikiRequestId: "ra-367",
    wikiApproveQs: [{ id: "q1", question: "A question?" }],
    wikiDrafts: { q1: "a answer" },
    wikiLine: "A-line",
  } as never);
  const approveGate = gateResponse();
  let approvePayload: Record<string, unknown> | null = null;
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/approve")) {
      approveGate.started();
      try {
        approvePayload = JSON.parse(String(init?.body ?? "{}"));
      } catch {
        approvePayload = null;
      }
      return approveGate.gate;
    }
    if (u.pathname.endsWith("/wiki/status")) {
      const sid = u.searchParams.get("session_id");
      if (sid === "meeting-b") {
        return Response.json({
          ok: true,
          request: { request_id: "rb", status: "done", version: 7, wiki_url: "https://example.com/b" },
          overview: null,
          version: 7,
        });
      }
      return Response.json({ ok: true, request: null, overview: null, version: 7 });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  const ops = wsOp();
  const pending = ops.onWikiApprove();
  await approveGate.startedP;
  wsStore().set({
    sid: "meeting-b",
    currentVersion: 7,
    wikiLine: "",
    wikiDrafts: { qb: "b answer" },
    wikiRequestId: "rb",
    wikiApproveQs: [{ id: "qb", question: "B question?" }],
  } as never);
  await ops.refreshWikiStatus();
  assert.match(wsStore().get().wikiLine, /위키 반영 완료/);
  approveGate.release(new Response(JSON.stringify({ ok: false, error: "A approve boom-367" }), { status: 500 }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-b");
  assert.match(cur.wikiLine, /위키 반영 완료/);
  assert.doesNotMatch(cur.wikiLine, /A approve boom-367/);
  assert.deepEqual(cur.wikiDrafts, { qb: "b answer" });
  assert.equal(cur.wikiRequestId, "rb");
  assert.equal(approvePayload?.["session_id"], "meeting-a");
  assert.equal(approvePayload?.["request_id"], "ra-367");
});

test("a delayed approval success keeps B's answers and status", async () => {
  wsStore().set({
    sid: "meeting-a",
    currentVersion: 7,
    wikiRequestId: "ra-367",
    wikiApproveQs: [{ id: "q1", question: "A question?" }],
    wikiDrafts: { q1: "a answer" },
    wikiLine: "A-line",
  } as never);
  const approveGate = gateResponse();
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/approve")) {
      approveGate.started();
      return approveGate.gate;
    }
    if (u.pathname.endsWith("/wiki/status")) {
      const sid = u.searchParams.get("session_id");
      if (sid === "meeting-b") {
        return Response.json({
          ok: true,
          request: { request_id: "rb", status: "done", version: 7, wiki_url: "https://example.com/b" },
          overview: null,
          version: 7,
        });
      }
      return Response.json({ ok: true, request: null, overview: null, version: 7 });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  const ops = wsOp();
  const pending = ops.onWikiApprove();
  await approveGate.startedP;
  wsStore().set({
    sid: "meeting-b",
    currentVersion: 7,
    wikiLine: "",
    wikiDrafts: { qb: "b answer" },
    wikiRequestId: "rb",
    wikiApproveQs: [{ id: "qb", question: "B question?" }],
  } as never);
  await ops.refreshWikiStatus();
  approveGate.release(Response.json({ ok: true, request: { request_id: "ra-367-next", status: "pending" } }));
  await pending;
  await flush();
  const cur = wsStore().get();
  assert.equal(cur.sid, "meeting-b");
  assert.deepEqual(cur.wikiDrafts, { qb: "b answer" });
  assert.equal(cur.wikiRequestId, "rb");
  assert.match(cur.wikiLine, /위키 반영 완료/);
  assert.equal(timers.filter((t) => t.delay === 3000).length, 0);
});

test("same-meeting publication still requests with its own identity and polls", async () => {
  wsStore().set({ sid: "meeting-a", currentVersion: 7, wikiLine: "", wikiBtnDisabled: false } as never);
  let requestPayload: Record<string, unknown> | null = null;
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/request")) {
      try {
        requestPayload = JSON.parse(String(init?.body ?? "{}"));
      } catch {
        requestPayload = null;
      }
      return Response.json({ ok: true, request: { request_id: "r1", status: "pending" } });
    }
    if (u.pathname.endsWith("/wiki/status")) {
      return Response.json({
        ok: true,
        request: { request_id: "r1", status: "pending", version: 7 },
        overview: null,
        queue: null,
        version: 7,
      });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  await wsOp().onWikiReflect();
  await flush();
  assert.equal(requestPayload?.["session_id"], "meeting-a");
  assert.equal(requestPayload?.["version"], 7);
  assert.match(wsStore().get().wikiLine, /대기/);
  assert.ok(timers.some((t) => t.delay === 3000), "a same-meeting request must keep polling its own request");
});

test("same-meeting approval still clears its drafts and refreshes its status", async () => {
  wsStore().set({
    sid: "meeting-a",
    currentVersion: 7,
    wikiRequestId: "ra-367",
    wikiApproveQs: [{ id: "q1", question: "A question?" }],
    wikiDrafts: { q1: "a answer" },
    wikiLine: "A-line",
  } as never);
  let approvePayload: Record<string, unknown> | null = null;
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/approve")) {
      try {
        approvePayload = JSON.parse(String(init?.body ?? "{}"));
      } catch {
        approvePayload = null;
      }
      return Response.json({ ok: true, request: { request_id: "ra-367-next", status: "pending" } });
    }
    if (u.pathname.endsWith("/wiki/status")) {
      return Response.json({
        ok: true,
        request: { request_id: "ra-367-next", status: "pending", version: 7 },
        overview: null,
        queue: null,
        version: 7,
      });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  await wsOp().onWikiApprove();
  await flush();
  const cur = wsStore().get();
  assert.equal(approvePayload?.["session_id"], "meeting-a");
  assert.equal(approvePayload?.["request_id"], "ra-367");
  assert.deepEqual(approvePayload?.["answers"], [{ id: "q1", answer: "a answer" }]);
  assert.deepEqual(cur.wikiDrafts, {});
  assert.equal(cur.wikiBusy, false);
  assert.ok(timers.some((t) => t.delay === 3000), "a same-meeting approval must keep polling its own request");
});
