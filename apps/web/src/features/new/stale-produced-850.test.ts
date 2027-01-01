import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { deviceNotices } from "./device-notices.ts";
import { attachStore, recoverLast } from "./flow.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const sid = "demo-stale-produced-850";

let chunks: Map<number, OutChunk>;
let jobs: Map<string, OutJob>;
let stops: Record<string, unknown>[];
let transcribes: number;
let stopped: boolean;

const ok = () => Response.json({ ok: true });
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

function staleJob(): OutJob {
  return {
    key: sid, origin: "recording", sid, step: "stop",
    produced: 2, elapsedSec: 120,
    stopBody: { audience: "general" }, forceShort: false,
    extraPaths: [], attachments: [], updatedAt: Date.now() - 120000,
  };
}

describe("stale persisted produced count after a browser crash (#850)", () => {
  beforeEach(() => {
    deviceNotices.set({ items: {} });
    flowStore.set(structuredClone(initialFlow));
    noteStore.set(structuredClone(initialNote));
    attachStore.set({ items: [] });
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} } as typeof reg.past;
    const storage = new Map<string, string>();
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
    chunks = new Map(); jobs = new Map(); stops = [];
    transcribes = 0; stopped = false;
    for (let seq = 0; seq < 5; seq += 1) {
      chunks.set(seq, { sid, seq, blob: new Blob([`synthetic chunk ${seq}`]) });
    }
    jobs.set(sid, staleJob());
    mock.method(outbox, "chunks", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "chunkInventory", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); return undefined; });
    mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); return undefined; });
    mock.method(outbox, "jobs", async () => [...jobs.values()]);
    mock.method(outbox, "delChunks", async (key: string) => {
      for (const [seq, chunk] of chunks) if (chunk.sid === key) chunks.delete(seq);
      return undefined;
    });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/chunk")) return ok();
      if (u.pathname.endsWith("/stop")) {
        const body = JSON.parse(init?.body as string);
        stops.push(body);
        if (typeof body.chunk_total === "number" && body.chunk_total < 5) {
          return Response.json({ ok: false, block: "chunk-total-short", error: "Demo stale total" }, { status: 400 });
        }
        stopped = true;
        return ok();
      }
      if (u.pathname.endsWith("/transcribe")) { transcribes += 1; return Response.json({ ok: true, done: true }); }
      return ok();
    });
  });

  afterEach(() => {
    mock.restoreAll();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("reconciles j.produced from retained chunks so a stale count can finish", async () => {
    await recoverLast();
    for (let i = 0; i < 200 && !stopped && jobs.size > 0; i += 1) await tick();
    assert.equal(stops.length, 1);
    assert.equal(stops[0].chunk_total, 5);
    assert.equal(stops[0].chunk_produced, 5);
    assert.equal(transcribes, 0);
    assert.equal(jobs.size, 0);
  });
});
