import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, discardGoneRecording, recoverLast, startRecording, stopRecording, device } from "./flow.ts";
import { adoptJob, cancelCurrentJob, pollJob } from "./flow.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";
import { noticeAction } from "./flow.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import type { ConfirmAsk } from "../../lib/confirm.ts";
import { closeUnansweredConfirm } from "../../lib/notice-fakes.ts";

const initialFlow = structuredClone(flowStore.get());
const goneEntries = () => Object.values(deviceNotices.get().items).filter((n) => n.state.kind === "gone");
const noticeOf = (key: string) => deviceNotices.get().items[key];
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
let recorder: SyntheticRecorder;
let chunks: Map<string, OutChunk>;
let jobs: Map<string, OutJob>;
let stops: Record<string, unknown>[];
let confirmCalls: string[];
let confirmAnswer: boolean;
let onConfirm: (ask: ConfirmAsk) => boolean;
let stopAnswering: () => void;
let stopReplyFor: (sid: string) => Promise<Response>;
let startSeq = 0;

class SyntheticRecorder {
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  constructor() { recorder = this; }
  start() {}
  stop() { this.state = "inactive"; this.onstop?.(); }
  emit(seq: number) { this.ondataavailable?.({ data: new Blob([`synthetic chunk ${seq}`]) }); }
}

const ok = () => Response.json({ ok: true });
const gone = () => Response.json({ ok: false, error: "녹음 세션을 찾을 수 없습니다." }, { status: 404 });
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
async function waitFor(check: () => boolean) {
  for (let i = 0; i < 200 && !check(); i += 1) await tick();
  assert.ok(check(), "flow did not reach the expected checkpoint");
}

function chunkKey(sid: string, seq: number) { return `${sid}:${seq}`; }

function signal() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

function directJob(sid: string, step: OutJob["step"], produced: number, updatedAt = 0): OutJob {
  return {
    key: sid, origin: "recording", sid, step, produced, elapsedSec: 120,
    stopBody: { audience: "all" }, forceShort: false, extraPaths: [], attachments: [],
    updatedAt,
  };
}

describe("gone meeting per-job choice and dock binding (#535 rework)", () => {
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
    onConfirm = (ask) => { confirmCalls.push(ask.description); return confirmAnswer; };
    stopAnswering = answerConfirms((ask) => onConfirm(ask));
    startSeq = 0;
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
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) }, locks: fakeWebLocks().locks,
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: SyntheticRecorder });
    chunks = new Map(); jobs = new Map(); stops = [];
    stopReplyFor = async () => gone();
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
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/chunk")) return ok();
      if (u.pathname.endsWith("/stop")) {
        const body = JSON.parse(init?.body as string) as { session_id?: string };
        stops.push(body);
        return stopReplyFor(String(body.session_id ?? ""));
      }
      if (u.pathname.endsWith("/discard")) return gone();
      if (u.pathname.endsWith("/start")) {
        startSeq += 1;
        return Response.json({ ok: true, session_id: `demo-gone-rework-${startSeq}` });
      }
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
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

  it("requires a choice on the first stop-404 even when chunks were accepted", async () => {
    await startRecording();
    assert.equal(flowStore.get().isRecording, true);
    flowStore.set({ elapsedSec: 120 });
    recorder.emit(0);
    recorder.emit(1);
    await waitFor(() => jobs.size === 1);
    await stopRecording();
    assert.equal(stops.length, 1);
    assert.ok(confirmCalls.length > 0, "accepted chunks do not prove assembly");
    assert.equal(jobs.size, 1, "keeps the unfinished job until the user chooses");
    assert.ok(chunks.size > 0, "keeps retained originals until the user chooses");
    assert.equal(goneEntries().length, 1);
  });

  it("still requires a choice after reload with an empty lane", async () => {
    const sid = "demo-gone-reload-stop";
    await outbox.putJob(directJob(sid, "stop", 2, 1));
    await outbox.putChunk({ sid, seq: 0, blob: new Blob(["a"]) });
    await outbox.putChunk({ sid, seq: 1, blob: new Blob(["b"]) });
    confirmAnswer = false;
    await recoverLast();
    assert.equal(stops.length, 1);
    assert.equal(jobs.size, 1, "reload must not auto-delete unfinished originals");
    assert.ok(chunks.size > 0, "reload must not drop retained chunks");
    assert.equal(goneEntries().length, 1, "reload offers a per-job discard");
    assert.equal(goneEntries()[0]?.key, sid);
  });

  it("keeps per-job choices when two gone jobs settle, discarding A first", async () => {
    const a = "demo-gone-multi-A1";
    const b = "demo-gone-multi-B1";
    await outbox.putJob(directJob(a, "stop", 2, 1));
    await outbox.putJob(directJob(b, "stop", 2, 2));
    for (const sid of [a, b]) {
      await outbox.putChunk({ sid, seq: 0, blob: new Blob(["a"]) });
      await outbox.putChunk({ sid, seq: 1, blob: new Blob(["b"]) });
    }
    confirmAnswer = false;
    await recoverLast();
    assert.equal(stops.length, 2);
    assert.equal(jobs.size, 2, "both unfinished jobs stay until chosen");
    assert.equal(goneEntries().length, 2, "both choices stay visible");
    await discardGoneRecording(a);
    assert.equal(goneEntries().length, 1, "clear only the completed job");
    assert.equal(goneEntries()[0]?.key, b);
    assert.ok(jobs.has(b), "the other job stays");
    assert.ok([...chunks.values()].some((c) => c.sid === b), "the other audio stays");
    assert.ok(!jobs.has(a), "discarded job is gone");
    await discardGoneRecording(b);
    assert.equal(goneEntries().length, 0);
    assert.equal(jobs.size, 0);
    assert.equal(chunks.size, 0);
  });

  it("keeps per-job choices when two gone jobs settle, discarding B first", async () => {
    const a = "demo-gone-multi-A2";
    const b = "demo-gone-multi-B2";
    await outbox.putJob(directJob(a, "stop", 2, 1));
    await outbox.putJob(directJob(b, "stop", 2, 2));
    for (const sid of [a, b]) {
      await outbox.putChunk({ sid, seq: 0, blob: new Blob(["a"]) });
      await outbox.putChunk({ sid, seq: 1, blob: new Blob(["b"]) });
    }
    confirmAnswer = false;
    await recoverLast();
    assert.equal(goneEntries().length, 2);
    await discardGoneRecording(b);
    assert.equal(goneEntries().length, 1);
    assert.equal(goneEntries()[0]?.key, a);
    assert.ok(jobs.has(a), "the other job stays in the reverse order too");
    await discardGoneRecording(a);
    assert.equal(goneEntries().length, 0);
    assert.equal(jobs.size, 0);
  });

  it("auto-clean of one job does not clear another job's choice", async () => {
    const needChoice = "demo-gone-mixed-need";
    const autoClean = "demo-gone-mixed-auto";
    await outbox.putJob(directJob(needChoice, "stop", 2, 1));
    await outbox.putChunk({ sid: needChoice, seq: 0, blob: new Blob(["a"]) });
    await outbox.putChunk({ sid: needChoice, seq: 1, blob: new Blob(["b"]) });
    await outbox.putJob(directJob(autoClean, "stop", 0, 2));
    confirmAnswer = false;
    await recoverLast();
    assert.equal(goneEntries().length, 1);
    assert.equal(goneEntries()[0]?.key, needChoice);
    assert.ok(jobs.has(needChoice), "choice job stays after the other auto-cleans");
    assert.ok(!jobs.has(autoClean), "confirmed-empty job auto-cleans");
  });

  it("the gone entry's own delete removes the recording once the person confirms", async () => {
    const key = "demo-gone-entry-delete";
    await outbox.putJob(directJob(key, "stop", 2, 1));
    await outbox.putChunk({ sid: key, seq: 0, blob: new Blob(["a"]) });
    await outbox.putChunk({ sid: key, seq: 1, blob: new Blob(["b"]) });
    confirmAnswer = false;
    await recoverLast();
    assert.equal(noticeOf(key)?.state.kind, "gone");
    confirmAnswer = true;
    const asked = confirmCalls.length;
    await noticeAction(key, "discard");
    assert.equal(confirmCalls.length, asked + 1, "the person is asked first");
    assert.ok(!jobs.has(key), "the recording is deleted");
  });

  it("discarding a background gone job preserves the foreground session", async () => {
    const bg = "demo-gone-bg-keep";
    await outbox.putJob(directJob(bg, "stop", 2, 1));
    await outbox.putChunk({ sid: bg, seq: 0, blob: new Blob(["a"]) });
    await outbox.putChunk({ sid: bg, seq: 1, blob: new Blob(["b"]) });
    confirmAnswer = false;
    await recoverLast();
    assert.equal(goneEntries().length, 1);
    stopReplyFor = async () => ok();
    await startRecording();
    const fgSid = flowStore.get().recordingSid;
    assert.ok(fgSid, "foreground session exists");
    assert.equal(flowStore.get().isRecording, true);
    const fgMode = flowStore.get().mode;
    await discardGoneRecording(bg);
    assert.equal(flowStore.get().recordingSid, fgSid, "foreground sid survives");
    assert.equal(flowStore.get().isRecording, true, "foreground recording survives");
    assert.equal(flowStore.get().mode, fgMode, "foreground display survives");
    assert.ok(!jobs.has(bg), "background job is gone");
    assert.ok(![...chunks.values()].some((c) => c.sid === bg), "background audio is gone");
    assert.ok(jobs.has(fgSid!), "foreground job stays");
    assert.equal(goneEntries().length, 0);
  });

  for (const deletion of ["delJob", "delChunks"] as const) {
    it(`preserves a new recording when an accepted confirmation waits for ${deletion}`, async () => {
      await startRecording();
      const a = flowStore.get().recordingSid!;
      flowStore.set({ elapsedSec: 120 });
      recorder.emit(0);
      confirmAnswer = true;
      const deleting = signal();
      const finishDeletion = signal();
      const originalDelete = outbox[deletion];
      mock.method(outbox, deletion, async (key: string) => {
        if (key === a) { deleting.resolve(); await finishDeletion.promise; }
        return originalDelete(key);
      });
      const stoppingA = stopRecording();
      await deleting.promise;
      assert.equal(confirmCalls.length, 1, "A accepted its initial confirmation before deletion paused");
      try {
        await startRecording();
        const b = flowStore.get().recordingSid!;
        recorder.emit(0);
        await Promise.resolve(); // Let B's local-save status settle before taking the snapshot.
        const foreground = flowStore.get();
        assert.notEqual(b, a);
        assert.equal(foreground.mode, "recording");
        assert.equal(foreground.recStopDisabled, false);
        assert.deepEqual(device(), { at: "meeting", sid: b, phase: "recording", backupOf: null }, "the dock follows B while A is cleaned up");
        finishDeletion.resolve();
        await stoppingA;
        assert.deepEqual(device(), { at: "meeting", sid: b, phase: "recording", backupOf: null }, "A's cleanup leaves the dock on B");
        const settled = flowStore.get();
        assert.deepEqual(settled, foreground, "only per-job notices may change");
        assert.equal(localStorage.getItem("ax-meetings-last-session"), b, "reload still targets B");
        assert.ok(!jobs.has(a));
        assert.ok(![...chunks.values()].some((c) => c.sid === a));
        assert.ok(jobs.has(b));
        assert.equal(await chunks.get(chunkKey(b, 0))!.blob.text(), "synthetic chunk 0");
        assert.equal(goneEntries().length, 0);
        assert.ok(noticeOf(a)?.state.kind === "done" && noticeView(noticeOf(a)).body.includes("지웠습니다"));
      } finally {
        finishDeletion.resolve();
        await stoppingA;
        stopReplyFor = async () => ok();
        await stopRecording();
      }
    });
  }

  it("preserves B's working job and cancellation target after A's accepted cleanup", async () => {
    await startRecording();
    const a = flowStore.get().recordingSid!;
    flowStore.set({ elapsedSec: 120 });
    recorder.emit(0);
    confirmAnswer = true;
    const deleting = signal();
    const finishDeletion = signal();
    const originalDelete = outbox.delJob;
    mock.method(outbox, "delJob", async (key: string) => {
      if (key === a) { deleting.resolve(); await finishDeletion.promise; }
      return originalDelete(key);
    });
    const polling = signal();
    const finishPoll = signal();
    const cancelRequested = signal();
    let cancelledSid: string | undefined;
    const originalFetch = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/transcribe")) return Response.json({ ok: true, job_id: "demo-gone-working-B" });
      if (path.endsWith("/job")) {
        polling.resolve();
        await finishPoll.promise;
        return Response.json({ ok: true, job: { stage: "cancelled" } });
      }
      if (path.endsWith("/cancel")) {
        cancelledSid = (JSON.parse(init?.body as string) as { session_id: string }).session_id;
        cancelRequested.resolve();
        return ok();
      }
      return originalFetch(url, init);
    });
    const stoppingA = stopRecording();
    await deleting.promise;
    let stoppingB: Promise<void> | undefined;
    try {
      await startRecording();
      const b = flowStore.get().recordingSid!;
      flowStore.set({ elapsedSec: 120 });
      recorder.emit(0);
      stopReplyFor = async () => ok();
      stoppingB = stopRecording(true);
      await polling.promise;
      const foreground = flowStore.get();
      assert.equal(foreground.mode, "working");
      assert.equal(foreground.jobActive, true);
      finishDeletion.resolve();
      await stoppingA;
      const settled = flowStore.get();
      assert.deepEqual(settled, foreground);
      assert.equal(settled.recordingSid, b, "navigation keeps B's session target");
      assert.equal(localStorage.getItem("ax-meetings-last-session"), b);
      assert.ok(!jobs.has(a));
      assert.ok(![...chunks.values()].some((c) => c.sid === a));
      assert.ok(noticeOf(a)?.state.kind === "done" && noticeView(noticeOf(a)).body.includes("지웠습니다"));
      cancelCurrentJob();
      await cancelRequested.promise;
      assert.equal(cancelledSid, b, "the actual cancel request targets B");
    } finally {
      finishDeletion.resolve();
      finishPoll.resolve();
      await stoppingA;
      await stoppingB;
    }
  });

  it("routes a declined confirmation to A's entry when the dock changes during cleanup", async () => {
    const a = "demo-gone-declined-A";
    const b = "demo-gone-adopted-B";
    const jobId = "demo-gone-adopted-job-B";
    const saved = directJob(a, "stop", 1, 1);
    await outbox.putJob(saved);
    await outbox.putChunk({ sid: a, seq: 0, blob: new Blob(["synthetic retained original"]) });
    const finishPoll = signal();
    const originalFetch = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (new URL(url, "http://localhost").pathname.endsWith("/job")) {
        await finishPoll.promise;
        return Response.json({ ok: true, job: { stage: "cancelled" } });
      }
      return originalFetch(url, init);
    });
    let foreground: ReturnType<typeof flowStore.get> | undefined;
    onConfirm = (ask) => {
      confirmCalls.push(ask.description);
      // dropJob(j, true) releases synchronously, but awaiting it still yields here.
      queueMicrotask(() => {
        adoptJob(b, jobId, false);
        foreground = flowStore.get();
      });
      return false;
    };
    try {
      await recoverLast();
      assert.equal(confirmCalls.length, 1);
      assert.ok(foreground, "B took the dock at the cleanup await boundary");
      const settled = flowStore.get();
      assert.equal(foreground.mode, "working");
      assert.equal(foreground.jobActive, true);
      assert.deepEqual(settled, foreground);
      assert.equal(localStorage.getItem("ax-meetings-last-session"), b);
      assert.equal(goneEntries().length, 1);
      assert.equal(goneEntries()[0]?.key, a);
      assert.ok(noticeOf(a)?.state.kind === "gone" && noticeView(noticeOf(a)).tone === "warn" && noticeView(noticeOf(a)).actions.includes("discard"));
      assert.deepEqual(jobs.get(a), saved, "declining keeps A's original resume metadata");
      assert.equal(await chunks.get(chunkKey(a, 0))!.blob.text(), "synthetic retained original");
      await discardGoneRecording(a);
      assert.equal(jobs.has(a), false);
      assert.equal(chunks.size, 0);
      assert.equal(flowStore.get().recordingSid, b);
      assert.equal(flowStore.get().mode, "working");
    } finally {
      finishPoll.resolve();
      if (foreground) await pollJob(jobId);
    }
  });

  it("keeps multiple background discard prompts identified and separate in the dock", async () => {
    const a = "demo-gone-label-A";
    const b = "demo-gone-label-B";
    await outbox.putJob(directJob("demo-gone-label-empty", "stop", 0, 1));
    await outbox.putJob(directJob(a, "stop", 1, 2));
    await outbox.putJob(directJob(b, "stop", 1, 3));
    for (const sid of [a, b]) await outbox.putChunk({ sid, seq: 0, blob: new Blob(["synthetic audio"]) });
    await recoverLast();
    const pending = goneEntries();
    assert.deepEqual(pending.map((n) => n.key).sort(), [a, b].sort(), "distinct recording prompts must not collapse into one");
    for (const n of pending) assert.equal(n.meeting.sid, n.key, "each entry opens its own meeting");
  });
});
