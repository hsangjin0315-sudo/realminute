import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { outbox, type JobUpdate, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { deviceNotices } from "./device-notices.ts";
import { liveStore } from "../../lib/live.ts";
import { attachStore, startRecording, stopRecording, requestMinutes, __resetPendingForTest } from "./flow.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const initialLive = structuredClone(liveStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const sid = "demo-damage-review";
const mainSid = "demo-damage-review-main";
const backupSid = "demo-damage-review-backup";
const recoverySid = "demo-damage-review-recovery";

let recorder: SyntheticRecorder;
let chunks: Map<number, OutChunk>;
let jobs: Map<string, OutJob>;
let sent: { seq: number; sid: string }[];
let stops: { sid: string | unknown; body: Record<string, unknown> }[];
let starts: Record<string, unknown>[];
let transcribes: number;
let stopped: boolean;
let failRecoveryStart = false;
let stopWarnings: string[] | null = null;
let transcribeFails = false;
let inventoryFailures = 0;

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

async function record(count: number, alongWith?: string) {
  await startRecording(alongWith);
  assert.equal(flowStore.get().isRecording, true);
  flowStore.set({ elapsedSec: 120 });
  for (let seq = 0; seq < count; seq += 1) recorder.emit(seq);
  await tick();
}

describe("damaged review concerns (#1345)", () => {
  beforeEach(() => {
    deviceNotices.set({ items: {} });
    flowStore.set(structuredClone(initialFlow));
    noteStore.set(structuredClone(initialNote));
    liveStore.set(structuredClone(initialLive));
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
    stopWarnings = null; transcribeFails = false; inventoryFailures = 0;
    __resetPendingForTest();
    mock.method(outbox, "putChunk", async (chunk: OutChunk) => {
      chunks.set(chunk.seq, chunk);
      return undefined;
    });
    mock.method(outbox, "chunks", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "chunkInventory", async (key: string) => {
      if (inventoryFailures > 0) {
        inventoryFailures -= 1;
        return undefined;
      }
      return [...chunks.values()].filter((c) => c.sid === key);
    });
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
    mock.method(outbox, "putJob", async (j: OutJob, guard?: (latest: OutJob | undefined, next: OutJob) => boolean) => {
      const latest = jobs.get(j.key);
      if (guard && !guard(latest, j)) return undefined;
      jobs.set(j.key, structuredClone(j));
      return j.key;
    });
    mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); return undefined; });
    mock.method(outbox, "jobs", async () => [...jobs.values()]);
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/chunk")) {
        const seq = Number(u.searchParams.get("seq"));
        const target = u.searchParams.get("session_id") ?? "";
        sent.push({ seq, sid: target });
        if (target === recoverySid) return ok();
        if (target === backupSid) return Response.json({ ok: false, block: "audio-damaged", error: "Demo audio damage" }, { status: 409 });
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
        const payload: Record<string, unknown> = { ok: true, audio_damaged: "Demo audio damage" };
        if (stopWarnings) {
          payload.warnings = stopWarnings;
          payload.warning_fields = ["participants_text"];
        }
        return Response.json(payload);
      }
      if (u.pathname.endsWith("/start")) {
        const body = JSON.parse(init?.body as string) as Record<string, unknown>;
        starts.push(body);
        if (typeof body.title === "string" && body.title.includes("복구")) {
          if (failRecoveryStart) return Response.json({ ok: false, error: "Demo refused start" }, { status: 500 });
          return Response.json({ ok: true, session_id: recoverySid });
        }
        if (body.backup_of === mainSid) return Response.json({ ok: true, session_id: backupSid, backup_of: mainSid });
        return Response.json({ ok: true, session_id: sid });
      }
      if (u.pathname.endsWith("/session")) return Response.json({ ok: true });
      if (u.pathname.endsWith("/transcribe")) {
        transcribes += 1;
        if (transcribeFails) return Response.json({ ok: false, error: "Demo transcribe refused" }, { status: 400 });
        return Response.json({ ok: true, done: true });
      }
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

  it("recovers a recording when the first job write fails but chunk storage works", async () => {
    const put = outbox.putJob;
    let failed = false;
    mock.method(outbox, "putJob", async (...args: Parameters<typeof put>) => {
      if (!failed) {
        failed = true;
        return undefined;
      }
      return put(...args);
    });
    await record(2);
    assert.equal(failed, true);
    assert.equal(chunks.size, 2);
    assert.equal(jobs.get(sid)?.produced, 2);
    await stopRecording();
    await waitFor(() => stopped && !jobs.size);
    assert.equal(chunks.size, 0);
    assert.equal(starts.length, 2);
  });

  it("does not recreate a deleted recording after an initial write retry succeeds", async () => {
    const put = outbox.putJob;
    let writes = 0;
    mock.method(outbox, "putJob", async (...args: Parameters<typeof put>) =>
      ++writes === 1 ? undefined : put(...args));
    await record(1);
    assert.equal(jobs.get(sid)?.produced, 1);
    jobs.delete(sid);
    recorder.emit(1);
    await tick();
    await stopRecording();
    await tick();
    assert.equal(jobs.has(sid), false);
    assert.equal(starts.length, 1);
  });

  it("retains damaged audio through the input-fixup path and recovers it", async () => {
    stopWarnings = ["참석자 형식이 올바르지 않아 저장하지 않았습니다."];
    await record(2);
    noteStore.set({ ...noteStore.get(), sid, loaded: true });
    await stopRecording();
    assert.equal(chunks.size, 2);
    assert.equal(jobs.size, 1);
    assert.equal(transcribes, 0);
    await waitFor(() => stopped && chunks.size === 0);
    assert.ok(stops.some((s) => s.sid === recoverySid));
    assert.equal(jobs.size, 0);
  });

  it("retains a damaged backup recording and recovers it separately", async () => {
    liveStore.set({ ...liveStore.get(), sessions: {
      ...liveStore.get().sessions,
      [mainSid]: { session_id: mainSid, status: "recording", recording_source: "portal_recording" } as never,
    } });
    await record(2, mainSid);
    await stopRecording();
    assert.equal(chunks.size, 2);
    assert.equal(jobs.size, 1);
    await waitFor(() => stopped && chunks.size === 0);
    assert.ok(sent.some((s) => s.sid === recoverySid));
    assert.equal(jobs.size, 0);
  });

  for (const locked of [true, false]) for (const late of [false, true]) {
    it(`protects backup recovery from a second window ${late ? "after" : "before"} cleanup (locks: ${locked})`, async () => {
      const second: typeof import("./flow.ts") = await import(`./flow.ts?backup-window=${locked}-${late}`);
      const web = fakeWebLocks();
      Object.defineProperty(navigator, "locks", { configurable: true, value: locked ? web.locks : undefined });
      liveStore.set({ sessions: {
        [mainSid]: { session_id: mainSid, status: "recording", recording_source: "portal_recording" } as never,
      } });
      mock.method(outbox, "jobs", async () => structuredClone([...jobs.values()]));
      const serve = globalThis.fetch;
      let originalStops = 0, targets = 0, confirming = false;
      let start!: () => void, respond!: () => void, confirm!: () => void;
      const startGate = new Promise<void>(r => { start = r; });
      const responseGate = new Promise<void>(r => { respond = r; });
      const confirmGate = new Promise<void>(r => { confirm = r; });
      const completed = new Set<string>();
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const u = new URL(url, "http://localhost");
        if (u.pathname.endsWith("/start") && String(init?.body).includes("복구")) {
          const target = `${recoverySid}-${++targets}`;
          await startGate;
          return Response.json({ ok: true, session_id: target });
        }
        if (u.searchParams.get("session_id")?.startsWith(recoverySid)) return ok();
        if (u.pathname.endsWith("/stop")) {
          const body = JSON.parse(String(init?.body));
          if (body.session_id === backupSid && ++originalStops === 2) await responseGate;
          if (body.session_id.startsWith(recoverySid)) {
            confirming = true;
            await confirmGate;
            completed.add(body.session_id);
            return Response.json({ ok: true, session: {
              session_id: body.session_id, status: "completed", duration_seconds: body.duration_seconds,
            } });
          }
        }
        return serve(url, init);
      });
      await record(2, mainSid);
      await stopRecording();
      await waitFor(() => targets === 1);
      const other = second.recoverLast(true);
      await tick();
      const held = web.held.has(`enp-outbox:${backupSid}`) && originalStops === 1;
      if (!locked || !held) await waitFor(() => originalStops === 2);
      start();
      await waitFor(() => confirming);
      assert.equal(chunks.size, 2);
      if (late) {
        confirm();
        await waitFor(() => !jobs.size);
      }
      respond();
      if (!held) await other;
      await tick();
      const checkpoint = jobs.get(backupSid)?.pendingRecoveryStop;
      confirm();
      await other;
      await tick();
      assert.equal(held, locked);
      assert.equal(targets, 1);
      assert.equal(completed.size, 1);
      if (!late) assert.equal(checkpoint?.recoverySid, `${recoverySid}-1`);
      assert.equal(jobs.size, 0);
      assert.equal(chunks.size, 0);
    });
  }

  it("keeps the damage marker when storage cannot be read, then recovers after reload", async () => {
    inventoryFailures = 1;
    await record(2);
    await stopRecording();
    await waitFor(() => Object.keys(deviceNotices.get().items).length > 0);
    assert.equal(chunks.size, 2);
    assert.equal(jobs.size, 1);
    assert.equal(jobs.get(sid)?.audioDamaged, "Demo audio damage");
    const saved = jobs.get(sid);
    assert.ok(saved);
    await requestMinutes({ reuse_transcript: true, force_short: false, origin: "recording" }, saved);
    await waitFor(() => stopped && chunks.size === 0);
    assert.equal(jobs.size, 0);
  });

  it("recovers damaged audio when foreground minutes fail nonretryably", async () => {
    transcribeFails = true;
    await record(2);
    await stopRecording(true);
    assert.equal(transcribes, 1);
    assert.equal(chunks.size, 2);
    assert.equal(jobs.size, 1);
    await waitFor(() => stopped && chunks.size === 0);
    assert.ok(stops.some((s) => s.sid === recoverySid));
    assert.equal(jobs.size, 0);
  });
});
