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

test("a deferred approve retry ignores a second activation so only one POST occurs", async () => {
  wsStore().set({
    sid: "meeting-guard",
    currentVersion: 7,
    wikiRequestId: "rg-approve",
    wikiApproveQs: [{ id: "q1", question: "Approve?" }],
    wikiDrafts: { q1: "yes" },
    wikiLine: "승인하지 못했습니다: synthetic outage",
    wikiErrorRetry: "approve",
    wikiBusy: false,
  } as never);
  const approveGate = gateResponse();
  let approveCalls = 0;
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/approve")) {
      approveCalls += 1;
      approveGate.started();
      return approveGate.gate;
    }
    if (u.pathname.endsWith("/wiki/status")) {
      return Response.json({
        ok: true,
        request: { request_id: "rg-approve", status: "pending", version: 7 },
        overview: null,
        queue: null,
        version: 7,
      });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  const ops = wsOp();
  const first = ops.onWikiApprove();
  await approveGate.startedP;
  assert.equal(wsStore().get().wikiBusy, true);
  assert.equal(wsStore().get().wikiErrorRetry, null);
  await ops.onWikiApprove();
  assert.equal(approveCalls, 1);
  approveGate.release(Response.json({ ok: true, request: { request_id: "rg-approve", status: "pending" } }));
  await first;
  await flush();
  const cur = wsStore().get();
  assert.equal(approveCalls, 1);
  assert.equal(cur.wikiBusy, false);
  assert.equal(cur.wikiErrorRetry, null);
  assert.doesNotMatch(cur.wikiLine, /synthetic outage/);
});

test("a deferred resume retry ignores a second activation so only one POST occurs", async () => {
  wsStore().set({
    sid: "meeting-guard",
    currentVersion: 7,
    wikiLine: "등재 이어하기 실패: synthetic outage",
    wikiErrorRetry: "reflect",
    wikiBtnDisabled: false,
    recovery: { phase: "ingest_stalled", action: "wiki_resume", request_id: "req-resume" },
  } as never);
  const resumeGate = gateResponse();
  let resumeCalls = 0;
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/wiki/resume")) {
      resumeCalls += 1;
      resumeGate.started();
      return resumeGate.gate;
    }
    if (u.pathname.endsWith("/wiki/status")) {
      return Response.json({
        ok: true,
        request: { request_id: "req-resume", status: "pending", version: 7 },
        overview: null,
        queue: null,
        version: 7,
      });
    }
    if (u.pathname.endsWith("/recovery/status")) return Response.json({ ok: true });
    return Response.json({ ok: true });
  });
  const ops = wsOp();
  const first = ops.onWikiReflect();
  await resumeGate.startedP;
  assert.equal(wsStore().get().wikiBtnDisabled, true);
  assert.equal(wsStore().get().wikiErrorRetry, null);
  await ops.onWikiReflect();
  assert.equal(resumeCalls, 1);
  resumeGate.release(Response.json({ ok: true, request: { request_id: "req-resume", status: "pending" } }));
  await first;
  await flush();
  const cur = wsStore().get();
  assert.equal(resumeCalls, 1);
  assert.equal(cur.wikiBtnDisabled, false);
  assert.equal(cur.wikiErrorRetry, null);
  assert.doesNotMatch(cur.wikiLine, /synthetic outage/);
});
