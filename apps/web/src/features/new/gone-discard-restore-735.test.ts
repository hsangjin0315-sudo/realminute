import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, noticeAction, recoverLast } from "./flow.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { closeUnansweredConfirm } from "../../lib/notice-fakes.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
let chunks: Map<string, OutChunk>;
let jobs: Map<string, OutJob>;
let confirmCalls: string[];
let confirmAnswer: boolean;
let stopAnswering: () => void;

const ok = () => Response.json({ ok: true });
const gone = () => Response.json({ ok: false, error: "녹음 세션을 찾을 수 없습니다." }, { status: 404 });
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

function directJob(sid: string, step: OutJob["step"], produced: number, updatedAt = 0): OutJob {
  return {
    key: sid, origin: "recording", sid, step, produced, elapsedSec: 120,
    stopBody: { audience: "all" }, forceShort: false, extraPaths: [], attachments: [],
    updatedAt,
  };
}

describe("gone discard keeps its delete control on storage failure (#735)", () => {
  beforeEach(() => {
    flowStore.set(structuredClone(initialFlow));
    deviceNotices.set({ items: {} });
    noteStore.set(structuredClone(initialNote));
    attachStore.set({ items: [] });
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} };
    const storage = new Map<string, string>();
    confirmCalls = [];
    confirmAnswer = false;
    stopAnswering = answerConfirms((ask) => { confirmCalls.push(ask.description); return confirmAnswer; });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void, ms: number) => ms >= 5000 ? 0 : setTimeout(fn, 0),
      clearTimeout, setInterval: () => 0, clearInterval,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true, locks: fakeWebLocks().locks,
    } });
    chunks = new Map(); jobs = new Map();
    mock.method(outbox, "putChunk", async (chunk: OutChunk) => {
      chunks.set(`${chunk.sid}:${chunk.seq}`, chunk);
      return undefined;
    });
    mock.method(outbox, "chunks", async (key: string) =>
      [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "chunkInventory", async (key: string) =>
      [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "delChunks", async (key: string) => {
      for (const [k, chunk] of chunks) if (chunk.sid === key) chunks.delete(k);
      return undefined;
    });
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); return undefined; });
    mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); return undefined; });
    mock.method(outbox, "jobs", async () => [...jobs.values()]);
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/stop")) return gone();
      if (u.pathname.endsWith("/discard")) return gone();
      return ok();
    });
  });
  afterEach(() => {
    stopAnswering();
    closeUnansweredConfirm();
    mock.restoreAll();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  for (const deletion of ["delJob", "delChunks"] as const) {
    it(`keeps the visible delete when ${deletion} fails, then deletes via the control on retry`, async () => {
      const key = `demo-gone-restore-735-${deletion}`;
      await outbox.putJob(directJob(key, "stop", 2, 1));
      await outbox.putChunk({ sid: key, seq: 0, blob: new Blob(["synthetic chunk 0"]) });
      await outbox.putChunk({ sid: key, seq: 1, blob: new Blob(["synthetic chunk 1"]) });
      confirmAnswer = false;
      await recoverLast();
      const entry = deviceNotices.get().items[key];
      assert.equal(entry?.state.kind, "gone", "declining leaves a gone entry");
      assert.ok(noticeView(entry).actions.includes("discard"), "the entry offers a visible delete");
      const metadata = structuredClone(jobs.get(key));
      const originalDelete = outbox[deletion];
      let fail = true;
      mock.method(outbox, deletion, async (k: string) => {
        if (fail) { fail = false; throw new Error("Synthetic deletion failure"); }
        return originalDelete(k);
      });
      confirmAnswer = true;
      await assert.rejects(noticeAction(key, "discard"), /Synthetic deletion failure/);
      await tick();
      const kept = deviceNotices.get().items[key];
      assert.equal(kept?.state.kind, "gone", "the delete control survives the storage failure");
      assert.ok(noticeView(kept).actions.includes("discard"), "retry stays possible through the visible control");
      assert.equal(await chunks.get(`${key}:0`)?.blob.text(), "synthetic chunk 0");
      assert.equal(await chunks.get(`${key}:1`)?.blob.text(), "synthetic chunk 1");
      if (deletion === "delJob") assert.deepEqual(jobs.get(key), metadata);
      else assert.equal(jobs.has(key), false, "job deletion completed before chunk deletion failed");
      await noticeAction(key, "discard");
      assert.equal(jobs.has(key), false);
      assert.equal([...chunks.values()].some((c) => c.sid === key), false);
      assert.equal(Object.values(deviceNotices.get().items).filter((n) => n.state.kind === "gone").length, 0);
      assert.ok(!Object.values(deviceNotices.get().items).some((n) => n.key === key && n.state.kind === "gone"));
      await recoverLast();
      assert.equal(jobs.size, 0);
      assert.equal(chunks.size, 0);
    });
  }
});
