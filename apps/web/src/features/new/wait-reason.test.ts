import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { outbox, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, pollJob, recoverLast } from "./flow.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "document"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const FRONT = "20261028_090000_front";
const BG = "20261028_100000_bg";
const job = (sid: string, updatedAt: number, step: OutJob["step"] = "transcribe"): OutJob => ({
  key: sid, origin: "recording", sid, step, produced: 2, elapsedSec: 120,
  stopBody: { audience: "all", title: "Synthetic sync" }, forceShort: false, extraPaths: [], attachments: [], updatedAt,
});
const tick = () => new Promise((r) => setTimeout(r, 0));
async function until(check: () => boolean, n = 400) { for (let i = 0; i < n && !check(); i++) await tick(); }

let jobs: Map<string, OutJob>;
let transcribePosts: number;
let recoveryLookups: string[];
let completed: boolean;
let refuse: (() => Response) | null;
let bgSeen: { kind: string; body: string }[];
let frontTexts: string[];
let offs: (() => void)[];
let sending: Promise<void> | undefined;
let statusPolls: Set<Promise<void>>;

function startSending() {
  sending = recoverLast();
  void sending.catch(() => {});
}

describe("a recording waiting to send says why, and blames the connection only when it is down", () => {
  beforeEach(() => {
    flowStore.set(structuredClone(initialFlow));
    noteStore.set(structuredClone(initialNote));
    attachStore.set({ items: [] });
    deviceNotices.set({ items: {} });
    sending = undefined;
    statusPolls = new Set();
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => storage.set(k, v),
      removeItem: (k: string) => storage.delete(k) } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0), clearTimeout,
      setInterval: () => 0, clearInterval, addEventListener: () => {}, removeEventListener: () => {}, confirm: () => false } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true } });
    Object.defineProperty(globalThis, "document", { configurable: true,
      value: { hidden: false, addEventListener: () => {}, removeEventListener: () => {} } });
    jobs = new Map([[FRONT, job(FRONT, 1)], [BG, job(BG, 2)]]);
    transcribePosts = 0; recoveryLookups = []; completed = false; refuse = null; bgSeen = []; frontTexts = [];
    offs = [
      deviceNotices.subscribe(() => {
        const n = deviceNotices.get().items[BG];
        if (n) bgSeen.push({ kind: n.state.kind, body: noticeView(n).body });
      }),
      flowStore.subscribe(() => { frontTexts.push(flowStore.get().stateText); }),
    ];
    mock.method(outbox, "jobs", async () => [...jobs.values()].map((j) => structuredClone(j)));
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); });
    mock.method(outbox, "delJob", async (k: string) => { jobs.delete(k); });
    mock.method(outbox, "chunks", async () => []);
    mock.method(outbox, "chunkInventory", async () => []);
    mock.method(outbox, "delChunks", async () => {});
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname === "/api/meetings/recovery/status") recoveryLookups.push(u.searchParams.get("session_id")!);
      if (u.pathname === "/api/meetings/session") {
        const id = u.searchParams.get("id");
        return Response.json({ ok: true, session: { session_id: id, status: id === BG && !completed ? "recording" : "completed" } });
      }
      if (u.pathname === "/api/meetings/stop" && refuse) return refuse();
      if (u.pathname === "/api/meetings/transcribe") {
        const body = JSON.parse(String(init?.body ?? "{}"));
        if (body.session_id === BG) {
          transcribePosts += 1;
          if (!completed) return Response.json({ ok: false, block: "recording-open", error: "open" }, { status: 409 });
        }
        return Response.json({ ok: true, job_id: `job-${body.session_id}` });
      }
      if (u.pathname === "/api/meetings/job") {
        const id = u.searchParams.get("job_id");
        if (id) {
          const poll = pollJob(id, -1);
          statusPolls.add(poll);
          void poll.catch(() => {});
        }
        return Response.json({ ok: true, job: { stage: "review_pending" } });
      }
      if (u.pathname === "/api/meetings/jobs") return Response.json({ ok: true, jobs: [] });
      return Response.json({ ok: true });
    });
  });
  afterEach(async () => {
    refuse = null;
    completed = true;
    try {
      const [resume] = await Promise.allSettled([sending]);
      await tick();
      const polls = await Promise.allSettled(statusPolls);
      for (const result of [resume, ...polls]) {
        if (result.status === "rejected") throw result.reason;
      }
    } finally {
      offs.forEach((off) => off());
      deviceNotices.set({ items: {} });
      mock.restoreAll();
      Object.assign(reg, originalReg);
      globals.forEach((key, i) => { const d = descriptors[i]; if (d) Object.defineProperty(globalThis, key, d); else Reflect.deleteProperty(globalThis, key); });
    }
  });

  it("checks a previous submission after reopening without sending a new request", async () => {
    jobs.set(BG, { ...job(BG, 2), transcribeTried: true });
    completed = true;
    startSending();
    await sending;
    assert.deepEqual(bgSeen.filter((s) => /연결/.test(s.body)), [], "the server answered every time");
    assert.deepEqual(recoveryLookups, [BG]);
    assert.equal(transcribePosts, 0);
    assert.equal(deviceNotices.get().items[BG]?.state.kind, "done");
    assert.ok(!jobs.has(BG));
  });

  for (const c of [
    { name: "an expired login asks to log in again", reply: () => Response.json({ ok: false, error: "login" }, { status: 401 }), body: /다시 로그인/, front: /다시 로그인/ },
    { name: "a server error says the server is not taking it", reply: () => Response.json({ ok: false, error: "Example busy" }, { status: 503 }), body: /서버가 받지 못해/, front: /서버가 받지 못해/ },
  ]) {
    it(`${c.name}, not that the connection is down`, async () => {
      jobs = new Map([[FRONT, job(FRONT, 1, "stop")], [BG, job(BG, 2, "stop")]]);
      refuse = c.reply;
      startSending();
      await until(() => bgSeen.some((s) => c.body.test(s.body)) && frontTexts.some((t) => c.front.test(t)));
      assert.ok(bgSeen.some((s) => c.body.test(s.body)), JSON.stringify(bgSeen.slice(-3)));
      assert.deepEqual(bgSeen.filter((s) => /연결/.test(s.body)), []);
      assert.ok(frontTexts.some((t) => c.front.test(t)), JSON.stringify(frontTexts.slice(-3)));
      assert.deepEqual(frontTexts.filter((t) => /연결되면/.test(t)), []);
      refuse = null;
      completed = true;
      await until(() => !jobs.has(BG) && !jobs.has(FRONT));
    });
  }

  it("a network failure is the one case that says it waits for the connection", async () => {
    jobs = new Map([[FRONT, job(FRONT, 1, "stop")], [BG, job(BG, 2, "stop")]]);
    let down = true;
    refuse = () => { if (down) throw new TypeError("Failed to fetch"); return Response.json({ ok: true }); };
    startSending();
    await until(() => bgSeen.some((s) => s.kind === "offline"));
    assert.match(noticeView(deviceNotices.get().items[BG]!).body, /연결되면 이어서 보냅니다/);
    down = false;
    completed = true;
    await until(() => !jobs.has(BG) && !jobs.has(FRONT));
  });
});
