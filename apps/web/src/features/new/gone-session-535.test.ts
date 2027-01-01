import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { deviceNotices } from "./device-notices.ts";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { closeUnansweredConfirm } from "../../lib/notice-fakes.ts";
import { attachStore, cancelRecording, discardGoneRecording, recoverLast, startRecording, stopRecording, GONE_CONFIRM_TEXT } from "./flow.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const sid = "demo-gone-session";
let recorder: SyntheticRecorder;
let chunks: Map<number, OutChunk>;
let jobs: Map<string, OutJob>;
let sent: { seq: number; blob: Blob }[];
let stops: Record<string, unknown>[];
let discards: number;
let transcribes: number;
let confirmCalls: string[];
let confirmAnswer: boolean;
let stopAnswering: () => void;
let chunkReply: (seq: number) => Promise<Response>;
let stopReply: () => Promise<Response>;
let discardReply: () => Promise<Response>;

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

async function record(count: number) {
  await startRecording();
  assert.equal(flowStore.get().isRecording, true);
  flowStore.set({ elapsedSec: 120 });
  for (let seq = 0; seq < count; seq += 1) recorder.emit(seq);
  await waitFor(() => sent.length === count);
  await tick();
}

describe("gone meeting drops dead outbox job instead of retrying forever (#535)", () => {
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
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) },
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: SyntheticRecorder });
    chunks = new Map(); jobs = new Map(); sent = []; stops = []; discards = 0;
    transcribes = 0;
    chunkReply = async () => ok();
    stopReply = async () => ok();
    discardReply = async () => ok();
    mock.method(outbox, "putChunk", async (chunk: OutChunk) => {
      chunks.set(chunk.seq, chunk);
      return undefined;
    });
    mock.method(outbox, "chunks", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "chunkInventory", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "delChunks", async (key: string) => {
      for (const [seq, chunk] of chunks) if (chunk.sid === key) chunks.delete(seq);
      return undefined;
    });
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); return undefined; });
    mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); return undefined; });
    mock.method(outbox, "jobs", async () => [...jobs.values()]);
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/chunk")) {
        const seq = Number(u.searchParams.get("seq"));
        sent.push({ seq, blob: init?.body as Blob });
        return chunkReply(seq);
      }
      if (u.pathname.endsWith("/stop")) {
        stops.push(JSON.parse(init?.body as string));
        return stopReply();
      }
      if (u.pathname.endsWith("/discard")) { discards += 1; return discardReply(); }
      if (u.pathname.endsWith("/start")) return Response.json({ ok: true, session_id: sid });
      if (u.pathname.endsWith("/transcribe")) { transcribes += 1; return Response.json({ ok: true, done: true }); }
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

  it("asks before deleting when stop answers 404 after accepted chunks (unfinished direct)", async () => {
    await record(2);
    stopReply = async () => gone();
    confirmAnswer = false;
    await stopRecording();
    assert.equal(stops.length, 1);
    assert.ok(confirmCalls.some((m) => m.includes("이 기기에만 있는 녹음이 있습니다. 지울까요?")), "unfinished direct requires a choice");
    assert.equal(jobs.size, 1, "keeps the job until the user chooses");
    assert.ok(chunks.size > 0, "keeps retained originals until the user chooses");
    assert.equal(flowStore.get().mode, "idle", "the dock is free; the recording's entry holds the choice");
    assert.ok(Object.values(deviceNotices.get().items).filter((n) => n.state.kind === "gone").length === 1, "its entry offers an explicit discard");
    confirmAnswer = true;
    await discardGoneRecording();
    assert.equal(jobs.size, 0);
    assert.equal(chunks.size, 0);
    assert.equal(flowStore.get().mode, "idle");
    const stopCount = stops.length;
    await recoverLast();
    assert.equal(stops.length, stopCount, "reopen does not resend the dead stop");
    assert.equal(jobs.size, 0);
  });

  it("asks before deleting when discard answers 404 after accepted chunks", async () => {
    await record(2);
    discardReply = async () => gone();
    confirmAnswer = false;
    await cancelRecording();
    assert.equal(discards, 1);
    assert.equal(jobs.size, 1, "keeps the job until the user chooses");
    assert.ok(chunks.size > 0, "keeps retained originals until the user chooses");
    assert.ok(Object.values(deviceNotices.get().items).filter((n) => n.state.kind === "gone").length === 1, "its entry offers an explicit discard");
    await discardGoneRecording();
    assert.equal(jobs.size, 0);
    assert.equal(chunks.size, 0);
  });

  it("asks before deleting when a chunk was never confirmed, then discards on choice", async () => {
    chunkReply = async (seq) => seq === 1 ? gone() : ok();
    await record(2);
    stopReply = async () => gone();
    confirmAnswer = false;
    await stopRecording();
    assert.ok(confirmCalls.some((m) => m.includes("이 기기에만 있는 녹음이 있습니다. 지울까요?")));
    assert.equal(GONE_CONFIRM_TEXT, "이 기기에만 있는 녹음이 있습니다. 지울까요?");
    assert.equal(jobs.size, 1, "keeps the job until the user chooses");
    assert.ok(chunks.size > 0, "keeps unconfirmed audio until the user chooses");
    assert.equal(flowStore.get().mode, "idle", "the dock is free; the recording's entry holds the choice");
    assert.ok(Object.values(deviceNotices.get().items).filter((n) => n.state.kind === "gone").length === 1, "its entry offers an explicit discard");
    confirmAnswer = true;
    await discardGoneRecording();
    assert.equal(jobs.size, 0);
    assert.equal(chunks.size, 0);
    assert.equal(flowStore.get().mode, "idle");
    await recoverLast();
    assert.equal(jobs.size, 0);
  });
});
