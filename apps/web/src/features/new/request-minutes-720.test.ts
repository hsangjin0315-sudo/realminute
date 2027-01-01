import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, device, pollJob, startRecording, stopRecording } from "./flow.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
let recorder: SyntheticRecorder;
let chunks: Map<string, OutChunk>;
let jobs: Map<string, OutJob>;
let startSeq = 0;
let transcribeSeq = 0;

class SyntheticRecorder {
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  constructor() { recorder = this; }
  start() {}
  stop() { this.state = "inactive"; this.onstop?.(); }
  emit(seq: number) { this.ondataavailable?.({ data: new Blob([`synthetic chunk ${seq}`]) }); }
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
async function waitFor(check: () => boolean) {
  for (let i = 0; i < 200 && !check(); i += 1) await tick();
  assert.ok(check(), "flow did not reach the expected checkpoint");
}

function signal() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

function chunkKey(sid: string, seq: number) { return `${sid}:${seq}`; }

describe("requestMinutes foreground recheck (#720)", () => {
  beforeEach(() => {
    flowStore.set(structuredClone(initialFlow));
    deviceNotices.set({ items: {} });
    noteStore.set(structuredClone(initialNote));
    attachStore.set({ items: [] });
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} };
    const storage = new Map<string, string>();
    startSeq = 0;
    transcribeSeq = 0;
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0),
      clearTimeout, setInterval: () => 0, clearInterval,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) }, locks: fakeWebLocks().locks,
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: SyntheticRecorder });
    chunks = new Map(); jobs = new Map();
    mock.method(outbox, "putChunk", async (chunk: OutChunk) => {
      chunks.set(chunkKey(chunk.sid, chunk.seq), chunk);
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
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/chunk")) return Response.json({ ok: true });
      if (path.endsWith("/stop")) return Response.json({ ok: true });
      if (path.endsWith("/transcribe")) {
        transcribeSeq += 1;
        return Response.json({ ok: true, job_id: `demo-720-job-${transcribeSeq}` });
      }
      if (path.endsWith("/job")) {
        return Response.json({ ok: true, job: { stage: "review_pending", result: { minutes_version: 1 } } });
      }
      if (path.endsWith("/start")) {
        startSeq += 1;
        return Response.json({ ok: true, session_id: `demo-720-${startSeq}` });
      }
      return Response.json({ ok: true });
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

  it("routes a stale transcription acceptance to the backlog when a new recording takes the dock mid-cleanup", async () => {
    await startRecording();
    const a = flowStore.get().recordingSid!;
    flowStore.set({ elapsedSec: 120 });
    recorder.emit(0);
    await waitFor(() => jobs.size === 1);
    const deleting = signal();
    const finishDeletion = signal();
    const originalDelete = outbox.delJob;
    mock.method(outbox, "delJob", async (key: string) => {
      if (key === a) { deleting.resolve(); await finishDeletion.promise; }
      return originalDelete(key);
    });
    const stoppingA = stopRecording(true);
    await deleting.promise;
    let stoppingB: Promise<void> | undefined;
    try {
      assert.equal(flowStore.get().held, null, "accepted work releases the recording dock before local cleanup finishes");
      await startRecording();
      const b = flowStore.get().recordingSid!;
      assert.notEqual(b, a);
      recorder.emit(0);
      await Promise.resolve();
      const foreground = flowStore.get();
      assert.equal(foreground.mode, "recording");
      assert.equal(foreground.isRecording, true);
      assert.deepEqual(device(), { at: "meeting", sid: b, phase: "recording", backupOf: null });
      finishDeletion.resolve();
      await stoppingA;
      await pollJob("demo-720-job-1", -1).catch(() => {});
      assert.deepEqual(device(), { at: "meeting", sid: b, phase: "recording", backupOf: null }, "A's cleanup leaves the dock on B");
      assert.deepEqual(flowStore.get(), foreground, "only per-job notices may change");
      assert.equal(localStorage.getItem("ax-meetings-last-session"), b, "reload still targets B");
      assert.ok(!jobs.has(a), "A's outbox copy is cleaned up");
      assert.ok(jobs.has(b), "B's job stays");
      assert.ok(![...chunks.values()].some((c) => c.sid === a), "A's audio is cleaned up");
      assert.equal(await chunks.get(chunkKey(b, 0))!.blob.text(), "synthetic chunk 0", "B's audio stays");
      const notice = deviceNotices.get().items[a];
      assert.equal(notice?.state.kind, "done");
      assert.match(noticeView(notice).body, /회의록을 만들기 시작했습니다/);
      stoppingB = stopRecording();
      await stoppingB;
      stoppingB = undefined;
    } finally {
      finishDeletion.resolve();
      await stoppingA;
      if (stoppingB) await stoppingB;
    }
  });
});
