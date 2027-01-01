import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { outbox, type JobUpdate, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { deviceNotices } from "./device-notices.ts";
import { closeState, attachStore, startRecording, stopRecording, onShortMake, noticeAction, __resetPendingForTest } from "./flow.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const sid = "demo-damage-recovery";
const recoverySid = "demo-damage-recovery-2";

let recorder: SyntheticRecorder;
let chunks: Map<number, OutChunk>;
let jobs: Map<string, OutJob>;
let sent: { seq: number; sid: string }[];
let stops: { sid: string | unknown; body: Record<string, unknown> }[];
let starts: Record<string, unknown>[];
let transcribes: number;
let stopped: boolean;
let failRecoveryStart = false;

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
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
async function waitFor(check: () => boolean) {
  for (let i = 0; i < 400 && !check(); i += 1) await tick();
  assert.ok(check(), "flow did not reach the expected checkpoint");
}

async function record(count: number) {
  await startRecording();
  assert.equal(flowStore.get().isRecording, true);
  flowStore.set({ elapsedSec: 120 });
  for (let seq = 0; seq < count; seq += 1) recorder.emit(seq);
  await waitFor(() => sent.filter((s) => s.sid === sid).length === count);
  await tick();
}

describe("damaged-server completion keeps the device original until a recovery recording lands (#1345)", () => {
  beforeEach(() => {
    deviceNotices.set({ items: {} });
    flowStore.set(structuredClone(initialFlow));
    noteStore.set(structuredClone(initialNote));
    attachStore.set({ items: [] });
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} };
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
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) }, locks: fakeWebLocks().locks,
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: SyntheticRecorder });
    chunks = new Map(); jobs = new Map(); sent = []; stops = []; starts = [];
    transcribes = 0; stopped = false; failRecoveryStart = false;
    __resetPendingForTest();
    mock.method(outbox, "putChunk", async (chunk: OutChunk) => {
      chunks.set(chunk.seq, chunk);
      return undefined;
    });
    mock.method(outbox, "chunks", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "chunkInventory", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "delChunk", async () => { assert.fail("direct chunks must never be deleted individually"); });
    mock.method(outbox, "delChunks", async (key: string) => {
      for (const [seq, chunk] of chunks) if (chunk.sid === key) chunks.delete(seq);
      return undefined;
    });
    mock.method(outbox, "updateJob", async (key: string, change: (latest: OutJob) => void | false): Promise<JobUpdate> => {
      const latest = jobs.get(key);
      if (!latest) return { kind: "missing" };
      const updated = structuredClone(latest);
      if (change(updated) === false) return { kind: "inactive" };
      jobs.set(key, updated);
      return { kind: "updated", job: structuredClone(updated) };
    });
    mock.method(outbox, "clearRecording", async (key: string, _: string, guard: (j: OutJob) => boolean, chunkSid: string) => {
      const latest = jobs.get(key);
      if (!latest || !guard(latest)) return false;
      await outbox.delChunks(chunkSid);
      jobs.delete(key);
      return true;
    });
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); return undefined; });
    mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); return undefined; });
    mock.method(outbox, "jobs", async () => [...jobs.values()]);
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/chunk")) {
        const seq = Number(u.searchParams.get("seq"));
        const target = u.searchParams.get("session_id") ?? "";
        sent.push({ seq, sid: target });
        if (target === recoverySid) return ok();
        return Response.json({ ok: false, block: "audio-damaged", error: "Demo audio damage" }, { status: 409 });
      }
      if (u.pathname.endsWith("/stop")) {
        const body = JSON.parse(init?.body as string) as Record<string, unknown>;
        stops.push({ sid: body.session_id, body });
        if (body.session_id === recoverySid) {
          stopped = true;
          return Response.json({ ok: true, session: {
            session_id: recoverySid, status: "completed", duration_seconds: body.duration_seconds,
          } });
        }
        return Response.json({ ok: true, audio_damaged: "Demo audio damage" });
      }
      if (u.pathname.endsWith("/start")) {
        const body = JSON.parse(init?.body as string) as Record<string, unknown>;
        starts.push(body);
        if (typeof body.title === "string" && body.title.includes("복구")) {
          if (failRecoveryStart) return Response.json({ ok: false, error: "Demo refused start" }, { status: 500 });
          return Response.json({ ok: true, session_id: recoverySid });
        }
        return Response.json({ ok: true, session_id: sid });
      }
      if (u.pathname.endsWith("/transcribe")) { transcribes += 1; return Response.json({ ok: true, done: true }); }
      return ok();
    });
  });
  afterEach(() => {
    mock.restoreAll();
    Object.assign(reg, originalReg);
    __resetPendingForTest();
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("keeps the original through minutes and deletes it only after the recovery recording lands", async () => {
    await record(2);
    await stopRecording(true);
    assert.equal(transcribes, 1);
    assert.equal(chunks.size, 2);
    assert.equal(jobs.size, 1);
    await waitFor(() => stopped && chunks.size === 0);
    assert.equal(starts.length, 2);
    assert.deepEqual(sent.filter((s) => s.sid === recoverySid).map((s) => s.seq), [0, 1]);
    assert.ok(stops.some((s) => s.sid === recoverySid));
    assert.equal(jobs.size, 0);
  });

  it("keeps the original and tells the user when the recovery upload fails", async () => {
    failRecoveryStart = true;
    await record(2);
    await stopRecording(true);
    assert.equal(transcribes, 1);
    await waitFor(() => chunks.size === 2 && Object.keys(deviceNotices.get().items).length > 0);
    assert.equal(chunks.size, 2);
    assert.equal(jobs.size, 1);
  });

  it("blocks closing until the recovery target is stored, then retries a failed write before stop", async () => {
    let writing = false;
    let release!: () => void;
    const wait = new Promise<void>(resolve => { release = resolve; });
    const save = mock.method(outbox, "updateJob", async () => {
      writing = true;
      await wait;
      return { kind: "failed" };
    });
    await record(2);
    await stopRecording(true);
    await waitFor(() => writing || stopped);
    assert.equal(closeState(), "unstored");
    release();
    await waitFor(() => !!deviceNotices.get().items[sid]);
    assert.equal(stopped, false);
    assert.equal(chunks.size, 2);
    assert.equal(closeState(), "unstored");
    save.mock.restore();
    await noticeAction(sid, "retry");
    await waitFor(() => !jobs.size);
    assert.equal(starts.length, 2);
    assert.equal(stopped, true);
    assert.equal(closeState(), "free");
  });

  it("does not recover an original filtered out of the active account", async () => {
    await record(2);
    mock.method(outbox, "jobs", async () => []);
    await stopRecording(true);
    await tick();
    assert.equal(starts.length, 1);
    assert.equal(chunks.size, 2);
  });

  it("does not stop or clear a recording reassigned during the upload", async () => {
    const served = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (url.includes(recoverySid)) jobs.get(sid)!.pageAccount = "other";
      return served(url, init);
    });
    await record(2);
    await stopRecording(true);
    await waitFor(() => sent.some(s => s.sid === recoverySid));
    await tick();
    assert.equal(stopped, false);
    assert.equal(chunks.size, 2);
    assert.equal(jobs.get(sid)?.pendingRecoveryStop, undefined);
    assert.deepEqual(sent.filter(s => s.sid === recoverySid).map(s => s.seq), [0]);
  });

  it("replaces an explicitly damaged target only after preserving the original", async () => {
    const served = globalThis.fetch;
    let attempts = 0;
    const replacement = "demo-replacement";
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (attempts === 2 && url.endsWith("/start")) {
        starts.push(JSON.parse(init?.body as string));
        return Response.json({ ok: true, session_id: replacement });
      }
      if (url.includes(replacement)) return ok();
      if (url.endsWith("/stop") && String(init?.body).includes(replacement)) {
        return Response.json({ ok: true, session: { session_id: replacement, status: "completed", duration_seconds: 120 } });
      }
      const response = await served(url, init);
      if (url.endsWith("/stop") && String(init?.body).includes(recoverySid)) {
        attempts++;
        if (attempts === 1) return ok();
        if (attempts === 2) return Response.json({ ok: true, audio_damaged: "Synthetic damage" });
      }
      return response;
    });
    await record(2);
    await stopRecording(true);
    await waitFor(() => !!jobs.get(sid)?.pendingRecoveryStop);
    await noticeAction(sid, "retry");
    await waitFor(() => attempts === 2);
    await tick();
    assert.equal(chunks.size, 2);
    assert.equal(jobs.get(sid)?.pendingRecoveryStop, undefined);
    await noticeAction(sid, "retry");
    await waitFor(() => !jobs.size);
    assert.equal(starts.length, 3);
  });

  it("retrying a half-finished recovery does not create a second recovery meeting", async () => {
    const served = globalThis.fetch;
    let unconfirmed = true;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const response = await served(url, init);
      if (unconfirmed && url.endsWith("/stop") && String(init?.body).includes(recoverySid)) {
        unconfirmed = false;
        return Response.json({ ok: true });
      }
      return response;
    });
    await record(2);
    await stopRecording(true);
    await waitFor(() => Object.values(deviceNotices.get().items).length > 0 && !unconfirmed);
    assert.deepEqual(await Promise.all([...chunks.values()].map(c => c.blob.text())),
      ["synthetic chunk 0", "synthetic chunk 1"]);
    assert.equal(jobs.size, 1);
    const [key] = jobs.keys();
    assert.deepEqual(jobs.get(key)?.pendingRecoveryStop, { sourceSid: sid, recoverySid });
    await noticeAction(key, "retry");
    await waitFor(() => chunks.size === 0);
    assert.equal(jobs.size, 0);
    assert.equal(stops.filter(s => s.sid === recoverySid).length, 2);
    assert.deepEqual(sent.filter(s => s.sid === recoverySid).map(s => s.seq), [0, 1]);
    assert.equal(starts.filter((s) => String(s.title).includes("복구")).length, 1);
  });

  it("keeps pending stop targets separate across recordings", async () => {
    const other = "demo-other-source";
    const otherRecovery = "demo-other-recovery";
    const served = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (!url.endsWith("/stop")) return served(url, init);
      const body = JSON.parse(init?.body as string);
      if (body.session_id === otherRecovery) return Response.json({ ok: true, session: {
        session_id: otherRecovery, status: "completed", duration_seconds: body.duration_seconds,
      } });
      if (body.session_id === recoverySid) return Response.json({ ok: true });
      return served(url, init);
    });
    await record(2);
    await stopRecording(true);
    await waitFor(() => !!jobs.get(sid)?.pendingRecoveryStop);
    const first = structuredClone(jobs.get(sid)!);
    jobs.set(other, { ...first, key: other, sid: other, produced: 1,
      pendingRecoveryStop: { sourceSid: other, recoverySid: otherRecovery } });
    chunks.set(2, { sid: other, seq: 0, blob: new Blob(["other recording"]) });
    const items = deviceNotices.get().items;
    deviceNotices.set({ items: { ...items, [other]: {
      ...items[sid], key: other, meeting: { sid: other, label: "Other recording" },
    } } });
    await noticeAction(other, "retry");
    await waitFor(() => !jobs.has(other));
    assert.deepEqual(jobs.get(sid), first);
    assert.deepEqual([...chunks.values()].map(c => c.sid), [sid, sid]);
    assert.equal(starts.length, 2);
  });

  it("keeps the original on the short-recording path instead of deleting it with the gate", async () => {
    await record(2);
    flowStore.set({ elapsedSec: 5 });
    const finishing = stopRecording(true);
    await finishing;
    assert.equal(flowStore.get().mode, "short-gate");
    assert.equal(chunks.size, 2);
    assert.equal(jobs.size, 1);
    await waitFor(() => stopped);
    assert.equal(chunks.size, 0);
    await onShortMake();
    assert.equal(transcribes, 1);
  });
});
