import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { reg } from "../../registry.ts";
import { confirmStore, type ConfirmAsk } from "../../lib/confirm.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";
import { attachStore, cancelRecording, CHUNK_LOSS_HEAD, CHUNK_UNASSEMBLED_HEAD, DAMAGED_PART_HEAD, device, noticeAction, recoverLast, startRecording, stopRecording } from "./flow.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const sid = "demo-retained-recording";
const haltNote = () => {
  const n = deviceNotices.get().items[sid];
  assert.equal(n?.state.kind, "halted");
  assert.doesNotMatch(flowStore.get().stateText, /마치지 않았습니다/);
  return noticeView(n).body;
};
const haltDetail = () => {
  const n = deviceNotices.get().items[sid];
  assert.equal(n?.state.kind, "halted");
  const detail = noticeView(n).detail;
  assert.ok(detail, "the halted notice keeps its diagnostic detail behind the fold");
  assert.doesNotMatch(noticeView(n).body, /[0-9]/, "the halted body names no sequence or count");
  return detail;
};
let recorder: SyntheticRecorder;
let chunks: Map<number, OutChunk>;
let jobs: Map<string, OutJob>;
let sent: { seq: number; blob: Blob }[];
let stops: Record<string, unknown>[];
let deleted: string[];
let transcribes: number;
let storageWorks: boolean;
let stopped: boolean;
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
const gap = (missing: unknown[]) => Response.json({ ok: false, block: "chunk-gap", missing, error: "Demo missing chunks" }, { status: 409 });
const unassembled = (seqs: number[]) => Response.json({
  ok: false, block: "chunk-unassembled",
  error: `받은 조각 ${seqs.slice(0, 10).join(", ")}번을 음성 파일에 붙이지 못했습니다. 저장 공간을 확인한 뒤 다시 시도하세요.`,
  session_id: sid, unassembled: seqs, expected_seq: seqs[0],
}, { status: 409 });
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

describe("direct recording retention and missing-chunk recovery", () => {
  for (const count of [203, 205]) {
    it(`hands off the complete loss inventory beyond the response cap (${count} chunks)`, async () => {
      await record(count);
      const recovered = count === 205 ? [203] : [];
      const lost = Array.from({ length: count - 2 }, (_, i) => i + 1).filter((n) => !recovered.includes(n));
      for (const seq of lost) chunks.delete(seq);
      const wire: Array<{ status: number; payload: Record<string, any> }> = [];
      stopReply = async () => {
        const received = [...new Set([0, count - 1, ...sent.slice(count).map((c) => c.seq)])];
        const reply = JSON.parse(execFileSync("python3", [fileURLToPath(new URL(
          "../../../../../server/tests/gap_stop_wire.py", import.meta.url,
        ))], { input: JSON.stringify({ received, body: stops[stops.length - 1] }), encoding: "utf8" }));
        wire.push(reply);
        if (reply.status === 200) stopped = true;
        return Response.json(reply.payload, { status: reply.status });
      };
      await stopRecording();
      assert.deepEqual(wire[0].payload.missing, Array.from({ length: 200 }, (_, i) => i + 1));
      assert.deepEqual(wire[0].payload.missing_ranges, [[1, count - 1]]);
      assert.deepEqual(sent.slice(count).map((c) => c.seq), recovered);
      assert.ok(stops.slice(0, -1).every((body) => !("unrecoverable_chunks" in body) && !("unrecoverable_bitmap" in body)));
      const bits = Buffer.from(stops.at(-1)?.unrecoverable_bitmap as string, "base64");
      assert.deepEqual(Array.from({ length: count }, (_, seq) => seq).filter((seq) => bits[seq >> 3] & (1 << (seq & 7))), lost);
      assert.ok(JSON.stringify(stops.at(-1)).length < 64 * 1024);
      assert.equal(wire.at(-1)?.status, 200);
      assert.deepEqual(wire.at(-1)?.payload.session.audio_gap_ack.missing, lost);
      assert.ok(wire.at(-1)?.payload.session.audio_gap_ack.media_sha256);
      assert.equal(transcribes, 0);
      assert.equal(chunks.size, 0);
    });
  }

  it("does not authorize loss from malformed complete ranges", async () => {
    await record(4);
    chunks.delete(3);
    stopReply = async () => Response.json({ ok: false, block: "chunk-gap", missing: [3],
      missing_ranges: [[3, 100001]], gap_handoff: true }, { status: 409 });
    await stopRecording();
    assert.equal(stops.length, 1);
    assert.equal("unrecoverable_chunks" in stops[0], false);
    assert.equal(jobs.get(sid)?.step, "stop");
    assert.equal(transcribes, 0);
  });

  it("passes actual handler wire through retained recovery and the unrecoverable handoff", async () => {
    await record(8);
    chunks.delete(7);
    const wire: Array<{ status: number; payload: Record<string, any> }> = [];
    stopReply = async () => {
      const received = [...new Set([0, 1, 2, 4, 5, 6, ...sent.slice(8).map((c) => c.seq)])];
      const reply = JSON.parse(execFileSync("python3", [fileURLToPath(new URL(
        "../../../../../server/tests/gap_stop_wire.py", import.meta.url,
      ))], { input: JSON.stringify({ received, body: stops[stops.length - 1] }), encoding: "utf8" }));
      wire.push(reply);
      if (reply.status === 200) stopped = true;
      return Response.json(reply.payload, { status: reply.status });
    };
    await stopRecording();
    assert.deepEqual(wire.slice(0, 2).map((r) => r.payload.missing), [[3, 7], [7]]);
    assert.equal(wire[1].payload.gap_handoff, true);
    assert.deepEqual(sent.slice(8).map((c) => c.seq), [3]);
    assert.equal(stops.length, 3);
    assert.equal("unrecoverable_chunks" in stops[0], false);
    assert.equal("unrecoverable_chunks" in stops[1], false);
    assert.deepEqual(stops[2], { ...stops[1], unrecoverable_chunks: [7] });
    assert.equal(wire[2].status, 200);
    assert.deepEqual(wire[2].payload.session.audio_gap_ack.missing, [7]);
    assert.equal(wire[2].payload.session.recording_issues[0].kind, "audio_gap");
    assert.equal(transcribes, 0);
    assert.equal(chunks.size, 0);
  });

  it("never reports retained chunks unrecoverable after ineffective recovery", async () => {
    await record(4);
    stopReply = async () => Response.json({ ok: false, block: "chunk-gap", missing: [3], gap_handoff: true }, { status: 409 });
    await stopRecording();
    assert.equal(stops.length, 2);
    assert.ok(stops.every((body) => !("unrecoverable_chunks" in body)));
    assert.equal(chunks.size, 4);
    assert.equal(transcribes, 0);
  });

  it("never reports an unassembled receipt as unrecoverable", async () => {
    await record(4);
    chunks.delete(3);
    stopReply = async () => Response.json({ ok: false, block: "chunk-unassembled", unassembled: [3], gap_handoff: true }, { status: 409 });
    await stopRecording();
    assert.equal(stops.length, 1);
    assert.ok(stops.every((body) => !("unrecoverable_chunks" in body)));
    assert.equal(jobs.get(sid)?.step, "stop");
    assert.equal(transcribes, 0);
  });

  it("keeps unreadable storage distinct from an inventory proving missing copies", async () => {
    await record(4);
    chunks.delete(3);
    mock.method(outbox, "chunkInventory", async () => undefined);
    stopReply = async () => Response.json({ ok: false, block: "chunk-gap", missing: [3], gap_handoff: true }, { status: 409 });
    await stopRecording();
    assert.equal(stops.length, 1);
    assert.equal("unrecoverable_chunks" in stops[0], false);
    assert.equal(jobs.get(sid)?.step, "stop");
    assert.equal(transcribes, 0);
  });

  it("rechecks retained inventory after reload instead of replaying a loss report", async () => {
    await record(4);
    chunks.delete(3);
    stopReply = async () => {
      if (stops[stops.length - 1]?.unrecoverable_chunks) return Response.json({ ok: false, error: "Demo refused handoff" }, { status: 400 });
      return Response.json({ ok: false, block: "chunk-gap", missing: [3], gap_handoff: true }, { status: 409 });
    };
    await stopRecording();
    assert.equal(stops.length, 2);
    assert.equal(jobs.get(sid)?.step, "stop");
    chunks.set(3, { sid, seq: 3, blob: new Blob(["synthetic restored chunk 3"]) });
    stopReply = async () => {
      if (stops.length === 3) return gap([3]);
      stopped = true;
      return ok();
    };
    await recoverLast();
    assert.ok(stops.slice(2).every((body) => !("unrecoverable_chunks" in body)));
    assert.deepEqual(sent.slice(4).map((c) => c.seq), [3]);
    assert.equal(transcribes, 0);
  });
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
      // Long timeout guards are irrelevant to the mocked HTTP transport.
      setTimeout: (fn: () => void, ms: number) => ms >= 5000 ? 0 : setTimeout(fn, 0),
      clearTimeout, setInterval: () => 0, clearInterval,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) }, locks: fakeWebLocks().locks,
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: SyntheticRecorder });
    chunks = new Map(); jobs = new Map(); sent = []; stops = []; deleted = [];
    transcribes = 0; storageWorks = true; stopped = false;
    chunkReply = async () => ok();
    stopReply = async () => { stopped = true; return ok(); };
    discardReply = async () => { stopped = true; return ok(); };
    mock.method(outbox, "putChunk", async (chunk: OutChunk) => {
      if (storageWorks) chunks.set(chunk.seq, chunk);
      return undefined;
    });
    mock.method(outbox, "chunks", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "chunkInventory", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "delChunk", async () => { assert.fail("direct chunks must never be deleted individually"); });
    mock.method(outbox, "delChunks", async (key: string) => {
      assert.equal(stopped, true, "retained chunks were deleted before a successful stop or explicit discard");
      deleted.push(key);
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
      if (u.pathname.endsWith("/discard")) return discardReply();
      if (u.pathname.endsWith("/start")) return Response.json({ ok: true, session_id: sid });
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

  it("recovers the portal chunk-unassembled response with the retained original blob", async () => {
    await record(2);
    const retained = chunks.get(1)!.blob;
    chunkReply = async () => Response.json({ ok: true, dedup: true });
    stopReply = async () => {
      assert.equal(chunks.size, 2);
      assert.deepEqual(deleted, []);
      if (stops.length === 1) return unassembled([1]);
      assert.match(flowStore.get().stateText, /빠진 조각 1개를 다시 보내는 중/);
      stopped = true;
      return ok();
    };
    await stopRecording();
    assert.deepEqual(sent.slice(2).map((c) => c.seq), [1]);
    assert.equal(sent[2].blob, retained);
    assert.equal(stops.length, 2);
    assert.deepEqual(stops[0], stops[1]);
    assert.equal(stops[1].chunk_total, 2);
    assert.equal(stops[1].chunk_produced, 2);
    assert.equal("allow_gaps" in stops[1], false);
    assert.deepEqual(deleted, [sid]);
    assert.equal(chunks.size, 0);
    assert.equal(jobs.size, 0);
    assert.equal(transcribes, 0);
  });

  it("hands off unchanged unassembled receipts after one resend and resumes the saved stop", async () => {
    await record(2);
    const retained = chunks.get(1)!.blob;
    chunkReply = async () => Response.json({ ok: true, dedup: true });
    stopReply = async () => unassembled([1]);
    await stopRecording();
    assert.deepEqual(sent.slice(2).map((c) => c.seq), [1]);
    assert.equal(stops.length, 2);
    assert.deepEqual(stops[0], stops[1]);
    assert.equal(haltNote(), CHUNK_UNASSEMBLED_HEAD);
    assert.match(haltDetail(), /세션 demo-retained-recording/);
    assert.match(haltDetail(), /빠진 조각 1번/);
    assert.match(haltDetail(), /붙이지 못했습니다/);
    assert.equal(flowStore.get().recStopDisabled, true);
    assert.deepEqual(device(), { at: "meeting", sid, phase: "finishing", backupOf: null, sending: false },
      "the halted stop keeps its dock for the error but is no longer sending");
    assert.equal(jobs.get(sid)?.step, "stop");
    assert.equal(chunks.size, 2);
    assert.deepEqual(deleted, []);
    assert.equal(transcribes, 0);

    stopReply = async () => {
      if (stops.length === 3) return unassembled([1]);
      stopped = true;
      return ok();
    };
    await recoverLast();
    assert.deepEqual(sent.slice(2).map((c) => c.seq), [1, 1]);
    assert.equal(sent[3].blob, retained);
    assert.equal(stops.length, 4);
    assert.deepEqual(stops[0], stops[2]);
    assert.deepEqual(stops[2], stops[3]);
    assert.deepEqual(deleted, [sid]);
    assert.equal(chunks.size, 0);
    assert.equal(jobs.size, 0);
    assert.equal(transcribes, 0);
  });

  it("treats receipt recovery as progress when the same seq then needs assembly recovery", async () => {
    await record(2);
    const retained = chunks.get(1)!.blob;
    stopReply = async () => {
      if (stops.length === 1) return gap([1]);
      if (stops.length === 2) return unassembled([1]);
      stopped = true;
      return ok();
    };
    await stopRecording();
    assert.deepEqual(sent.slice(2).map((c) => c.seq), [1, 1]);
    assert.ok(sent.slice(2).every((c) => c.blob === retained));
    assert.equal(stops.length, 3);
    assert.deepEqual(stops[0], stops[1]);
    assert.deepEqual(stops[1], stops[2]);
    assert.equal("allow_gaps" in stops[2], false);
    assert.deepEqual(deleted, [sid]);
    assert.equal(chunks.size, 0);
    assert.equal(jobs.size, 0);
    assert.equal(transcribes, 0);
  });

  it("hands off an unassembled receipt immediately when its blob is unavailable", async () => {
    await record(2);
    chunks.delete(1);
    stopReply = async () => unassembled([1]);
    await stopRecording();
    assert.equal(sent.length, 2);
    assert.equal(stops.length, 1);
    assert.equal(haltNote(), CHUNK_UNASSEMBLED_HEAD);
    assert.match(haltDetail(), /세션 demo-retained-recording/);
    assert.match(haltDetail(), /빠진 조각 1번/);
    assert.match(haltDetail(), /붙이지 못했습니다/);
    assert.equal(jobs.get(sid)?.step, "stop");
    assert.equal(chunks.size, 1);
    assert.deepEqual(deleted, []);
    assert.equal(transcribes, 0);
  });

  const answers = (reply: boolean) => {
    const asked: ConfirmAsk[] = [];
    const off = confirmStore.subscribe(() => {
      const { ask } = confirmStore.get();
      if (!ask) return;
      asked.push(ask);
      queueMicrotask(() => ask.resolve(reply));
    });
    return { asked, off };
  };

  function realStopsWithLateChunk(count: number, damaged: number[], missing: number[] = []) {
    const wire: Array<{ status: number; payload: Record<string, any> }> = [];
    const late = Math.min(...damaged, ...missing) - 1;
    stopReply = async () => {
      const resent = new Set(sent.slice(count).map((c) => c.seq));
      const seqs = Array.from({ length: count }, (_, seq) => seq);
      const received = seqs.filter((seq) => seq !== late && (!missing.includes(seq) || resent.has(seq)));
      if (late >= 0) received.push(late);
      const reply = JSON.parse(execFileSync("python3", [fileURLToPath(new URL(
        "../../../../../server/tests/gap_stop_wire.py", import.meta.url,
      ))], { input: JSON.stringify({ received, damaged: damaged.filter((seq) => !resent.has(seq)),
        body: stops[stops.length - 1] }), encoding: "utf8" }));
      wire.push(reply);
      if (reply.status === 200) stopped = true;
      return Response.json(reply.payload, { status: reply.status });
    };
    return wire;
  }

  it("sends a damaged part again when this device still has it, without asking", async () => {
    await record(6);
    const wire = realStopsWithLateChunk(6, [2, 4]);
    const { asked, off } = answers(true);
    await stopRecording();
    off();
    assert.deepEqual(wire.map((r) => r.status), [409, 200]);
    assert.deepEqual(sent.slice(6).map((c) => c.seq), [2, 4]);
    assert.equal(asked.length, 0);
    assert.ok(stops.every((body) => !("confirmed_damaged_ranges" in body)));
    assert.equal(transcribes, 0);
  });

  it("does nothing more to a damaged recording another window finished while this one waited", async () => {
    await record(4);
    chunks.delete(2);
    realStopsWithLateChunk(4, [2]);
    const refused = answers(false);
    await stopRecording();
    refused.off();
    const posted = stops.length;
    let free!: () => void;
    const held = navigator.locks.request(`enp-outbox:${sid}`, () => new Promise<void>((done) => { free = done; }));
    const waiting = noticeAction(sid, "retry");
    await new Promise((done) => setTimeout(done, 20));
    jobs.set(sid, { ...jobs.get(sid)!, step: "kept", keepDeviceParts: true });
    free();
    await Promise.all([held, waiting]);
    assert.equal(stops.length, posted);
    assert.equal(transcribes, 0);
    assert.equal(chunks.size, 3);
    assert.equal(deviceNotices.get().items[sid]?.state.kind, "kept-parts");
  });

  function finishedByAnother(serverTakes: boolean, extra: Record<string, unknown> = {}) {
    const server = { failure: null as null | [number, string], restored: false, damaged: [[2, 3]], closed: [] as number[] };
    stopReply = async () => {
      stopped = true;
      return Response.json({ ok: true, session: { session_id: sid, status: "completed", bytes_written: 0 },
        ...(server.restored ? {} : { damaged_ranges: server.damaged }), ...extra });
    };
    const refuse = (status: number, block: string) => Response.json({ ok: false, block, error: "Demo refused" }, { status });
    chunkReply = async (seq) => {
      if (!stopped) return ok();
      if (!serverTakes || server.closed.includes(seq)) return refuse(409, "session-completed");
      if (server.failure) return refuse(...server.failure);
      server.restored = true;
      return ok();
    };
    return server;
  }

  for (const [name, extra] of [["", {}], [" for a guest", { minutes: "skipped" }]] as const) {
    it(`sends this device's original again when another person already finished without it${name}`, async () => {
      await record(4);
      const original = chunks.get(2)!.blob;
      finishedByAnother(true, extra);
      await stopRecording();
      assert.deepEqual(sent.slice(4).map((c) => c.seq), [2]);
      assert.equal(sent[4].blob, original);
      assert.equal(stops.length, 2);
      assert.deepEqual(stops[1], { ...stops[0], damaged_resent: true });
      assert.equal(chunks.size, 4);
      assert.deepEqual(deleted, []);
      assert.equal(jobs.get(sid)?.step, "kept");
    });
  }

  it("keeps this device's original when the server no longer takes the part another person left out", async () => {
    await record(4);
    finishedByAnother(false);
    await stopRecording();
    assert.deepEqual(sent.slice(4).map((c) => c.seq), [2]);
    assert.equal(chunks.size, 4);
    assert.deepEqual(deleted, []);
    assert.equal(jobs.get(sid)?.step, "kept");
    const posted = stops.length;
    await recoverLast();
    assert.equal(stops.length, posted, "a later visit does not send the old stop again");
    assert.equal(chunks.size, 4);
  });

  it("asks the server again for a guest whose device no longer has the part", async () => {
    await record(4);
    chunks.delete(2);
    finishedByAnother(true, { minutes: "skipped" });
    await stopRecording();
    assert.equal(sent.length, 4);
    assert.equal(stops.length, 2);
    assert.equal(stops[1].damaged_resent, true);
    assert.equal(chunks.size, 3);
    assert.deepEqual(deleted, []);
  });

  it("sends the other originals after the server refuses one of them", async () => {
    await record(4);
    const server = finishedByAnother(true);
    server.damaged = [[1, 2], [2, 3]];
    server.closed = [1];
    await stopRecording();
    assert.deepEqual(sent.slice(4).map((c) => c.seq), [1, 2]);
    assert.equal(chunks.size, 4);
    assert.deepEqual(deleted, []);
    assert.equal(jobs.get(sid)?.step, "kept");
  });

  for (const failure of [[400, "chunk-seq-out-of-range"], [409, "gap-unverified"]] as [number, string][]) {
    it(`tries the original again on a later visit after ${failure[1]}`, async () => {
      await record(4);
      const server = finishedByAnother(true);
      server.failure = failure;
      await stopRecording();
      assert.equal(jobs.get(sid)?.step, "stop");
      assert.equal(chunks.size, 4);
      server.failure = null;
      sent.length = 4;
      await recoverLast();
      assert.deepEqual(sent.slice(4).map((c) => c.seq), [2]);
      assert.equal(jobs.get(sid)?.step, "kept");
      assert.equal(chunks.size, 4);
      assert.deepEqual(deleted, []);
    });
  }

  it("does not ask to leave out a damaged part this device still has when sending it again did not help", async () => {
    await record(4);
    stopReply = async () => Response.json({ ok: false, block: "chunk-unassembled", error: "damaged",
      unassembled: [2], damaged_ranges: [[2, 3]], gap_times: [["00:00:02", "00:00:03"]] }, { status: 409 });
    const { asked, off } = answers(true);
    await stopRecording();
    off();
    assert.ok(sent.slice(4).some((c) => c.seq === 2));
    assert.equal(asked.length, 0);
    assert.ok(stops.every((body) => !("confirmed_damaged_ranges" in body)));
    assert.equal(haltNote(), CHUNK_UNASSEMBLED_HEAD);
    assert.equal(chunks.size, 4);
  });

  for (const missing of [[], [4]]) {
    it(`finishes without a damaged part only after a person agrees (missing: ${missing.length})`, async () => {
      await record(6);
      for (const seq of [2, ...missing]) chunks.delete(seq);
      const wire = realStopsWithLateChunk(6, [2], missing);
      const refused = answers(false);
      await stopRecording();
      refused.off();
      assert.equal(refused.asked.length, 1);
      assert.match(refused.asked[0].description, /00:00:02–00:00:03/);
      assert.match(refused.asked[0].description, missing.length ? /조각 2, 4번/ : /조각 2번/);
      assert.ok(wire.every((r) => r.status === 409));
      assert.ok(stops.every((body) => !("confirmed_damaged_ranges" in body) && !("unrecoverable_chunks" in body)));
      assert.equal(haltNote(), DAMAGED_PART_HEAD);
      assert.match(haltDetail(), /00:00:02–00:00:03/);
      const left = chunks.size;

      const reopened = answers(true);
      await recoverLast();
      assert.equal(reopened.asked.length, 0, "reopening the page asks nothing by itself");
      assert.ok(stops.every((body) => !("confirmed_damaged_ranges" in body)));
      assert.equal(haltNote(), DAMAGED_PART_HEAD);

      await noticeAction(sid, "retry");
      reopened.off();
      assert.equal(reopened.asked.length, 1);
      assert.deepEqual(stops.at(-1)?.confirmed_damaged_ranges, [[2, 3]]);
      assert.deepEqual(stops.at(-1)?.unrecoverable_chunks, missing.length ? missing : undefined);
      assert.equal(wire.at(-1)?.status, 200);
      assert.deepEqual(wire.at(-1)?.payload.session.audio_gap_ack.damaged, [2]);
      assert.equal(chunks.size, left);

      assert.equal(transcribes, 0, "confirming the saved audio did not request minutes");

      const posted = stops.length;
      deviceNotices.set({ items: {} });
      await recoverLast();
      assert.equal(stops.length, posted, "a later visit does not send the old stop again");
      assert.equal(deviceNotices.get().items[sid]?.state.kind, "kept-parts");
      assert.equal(transcribes, 0);
      assert.equal(chunks.size, left);
      assert.deepEqual(deleted, []);

      const discard = answers(true);
      await noticeAction(sid, "discard");
      discard.off();
      assert.equal(chunks.size, 0, "only the person's own choice removes them");
      assert.equal(jobs.size, 0);
    });
  }

  it("asks nothing when this device's storage cannot be read", async () => {
    await record(4);
    chunks.delete(2);
    mock.method(outbox, "chunkInventory", async () => undefined);
    realStopsWithLateChunk(4, [2]);
    const { asked, off } = answers(true);
    await stopRecording();
    off();
    assert.equal(asked.length, 0);
    assert.ok(stops.every((body) => !("confirmed_damaged_ranges" in body)));
    assert.equal(jobs.get(sid)?.step, "stop");
  });

  it("retains every accepted chunk, resends only 3 and 7, and cleans up after stop succeeds", async () => {
    await record(8);
    assert.equal(chunks.size, 8);
    const retained = [chunks.get(3)!.blob, chunks.get(7)!.blob];
    stopReply = async () => {
      assert.equal(chunks.size, 8);
      assert.deepEqual(deleted, []);
      if (stops.length === 1) return gap([3, 7]);
      assert.match(flowStore.get().stateText, /빠진 조각 2개를 다시 보내는 중/);
      stopped = true;
      return ok();
    };
    await stopRecording();
    assert.deepEqual(sent.slice(8).map((c) => c.seq), [3, 7]);
    assert.deepEqual(sent.slice(8).map((c) => c.blob), retained);
    assert.equal(stops.length, 2);
    assert.deepEqual(stops[0], stops[1], "retry must preserve the actual stop body");
    assert.equal(stops[1].chunk_total, 8);
    assert.equal(stops[1].chunk_produced, 8);
    assert.equal("allow_gaps" in stops[1], false);
    assert.deepEqual(deleted, [sid]);
    assert.equal(chunks.size, 0);
    assert.equal(jobs.size, 0);
    assert.equal(transcribes, 0);
  });

  it("resends 3 then hands off unrecoverable 7, retaining the resume job and chunks", async () => {
    await record(8);
    chunks.delete(7);
    stopReply = async () => gap(stops.length === 1 ? [3, 7] : [7]);
    await stopRecording();
    assert.deepEqual(sent.slice(8).map((c) => c.seq), [3]);
    assert.equal(stops.length, 2);
    assert.equal(haltNote(), CHUNK_LOSS_HEAD);
    assert.match(haltDetail(), /세션 demo-retained-recording/);
    assert.match(haltDetail(), /빠진 조각 7번/);
    assert.match(haltDetail(), /Demo missing chunks/);
    assert.equal(flowStore.get().recStopDisabled, true);
    assert.equal(transcribes, 0);
    assert.deepEqual(deleted, []);
    assert.equal(chunks.size, 7);
    assert.equal(jobs.get(sid)?.step, "stop");

    // Reload of a saved stop retries the server, then selectively resends its missing chunk.
    chunks.set(7, { sid, seq: 7, blob: new Blob(["synthetic recovered chunk 7"]) });
    stopReply = async () => {
      if (stops.length === 3) return gap([7]);
      stopped = true;
      return ok();
    };
    await recoverLast();
    assert.deepEqual(sent.slice(8).map((c) => c.seq), [3, 7]);
    assert.equal(jobs.size, 0);
    assert.equal(chunks.size, 0);
    assert.equal(transcribes, 0);
  });

  it("stops after one ineffective recovery even when duplicate resends are accepted", async () => {
    await record(4);
    stopReply = async () => gap([3]);
    await stopRecording();
    assert.deepEqual(sent.slice(4).map((c) => c.seq), [3]);
    assert.equal(stops.length, 2);
    assert.equal(chunks.size, 4);
    assert.equal(jobs.get(sid)?.step, "stop");
    assert.equal(transcribes, 0);
  });

  it("bounds improving recovery to three rounds", async () => {
    await record(4);
    stopReply = async () => gap(Array.from({ length: 5 - stops.length }, (_, n) => n + stops.length - 1));
    await stopRecording();
    assert.equal(stops.length, 4);
    assert.deepEqual(sent.slice(4).map((c) => c.seq), [0, 1, 2, 3, 1, 2, 3, 2, 3]);
    assert.equal(haltNote(), CHUNK_LOSS_HEAD);
    assert.match(haltDetail(), /세션 demo-retained-recording/);
    assert.match(haltDetail(), /빠진 조각 3번/);
    assert.match(haltDetail(), /Demo missing chunks/);
    assert.equal(chunks.size, 4);
    assert.equal(transcribes, 0);
  });

  it("ignores invalid and duplicate missing entries and preserves unrelated session chunks", async () => {
    await record(4);
    chunks.set(9, { sid: "demo-other-recording", seq: 9, blob: new Blob(["synthetic other recording"]) });
    stopReply = async () => {
      if (stops.length === 1) return gap([3, 3, "2", -1, 1.5, null, 9]);
      stopped = true;
      return ok();
    };
    await stopRecording();
    assert.deepEqual(sent.slice(4).map((c) => c.seq), [3]);
    assert.equal(chunks.get(9)?.sid, "demo-other-recording");
  });

  it("retains rejected sends and their job without deleting accepted siblings", async () => {
    chunkReply = async (seq) => seq === 1
      ? Response.json({ ok: false, block: "chunk-conflict", error: "Demo conflicting chunk" }, { status: 409 }) : ok();
    await record(3);
    await stopRecording();
    assert.equal(stops.length, 0);
    assert.equal(chunks.size, 3);
    assert.equal(jobs.get(sid)?.step, "chunks");
    assert.deepEqual(deleted, []);
    assert.equal(transcribes, 0);
  });

  it("resumes a saved chunk-draining job through the same retained lane", async () => {
    chunkReply = async (seq) => seq === 1
      ? Response.json({ ok: false, block: "demo-refused", error: "Demo refused chunk" }, { status: 400 }) : ok();
    await record(3);
    await stopRecording();
    assert.equal(jobs.get(sid)?.step, "chunks");
    chunkReply = async () => ok();
    await recoverLast();
    assert.deepEqual(sent.slice(3).map((c) => c.seq), [0, 1, 2]);
    assert.equal(stops.length, 1);
    assert.equal(jobs.size, 0);
    assert.equal(chunks.size, 0);
  });

  it("retains all chunks when a recovery send is rejected", async () => {
    await record(4);
    chunkReply = async () => Response.json({ ok: false, block: "chunk-conflict", error: "Demo conflict" }, { status: 409 });
    stopReply = async () => gap([3]);
    await stopRecording();
    assert.equal(stops.length, 2);
    assert.equal(chunks.size, 4);
    assert.deepEqual(deleted, []);
    assert.equal(transcribes, 0);
  });

  it("retains the resume job and audio on other terminal stop errors", async () => {
    await record(2);
    stopReply = async () => Response.json({ ok: false, block: "demo-refused", error: "Demo refused stop" }, { status: 400 });
    await stopRecording();
    assert.equal(chunks.size, 2);
    assert.equal(jobs.get(sid)?.step, "stop");
    assert.deepEqual(deleted, []);
  });

  it("keeps recording and sending when device storage cannot retain chunks", async () => {
    storageWorks = false; // outbox returns undefined on unavailable/full IndexedDB transactions.
    await record(8);
    assert.equal(chunks.size, 0);
    assert.equal(sent.length, 8);
    await stopRecording();
    assert.equal(stops.length, 1);
    assert.equal(transcribes, 0);
  });

  it("hands off immediately when storage has none of the missing audio", async () => {
    storageWorks = false;
    await record(8);
    stopReply = async () => gap([3, 7]);
    await stopRecording();
    assert.equal(stops.length, 1);
    assert.equal(sent.length, 8);
    assert.equal(transcribes, 0);
    assert.equal(haltNote(), CHUNK_LOSS_HEAD);
    assert.match(haltDetail(), /세션 demo-retained-recording/);
    assert.match(haltDetail(), /빠진 조각 3, 7번/);
    assert.match(haltDetail(), /Demo missing chunks/);
  });

  it("a halted recording that succeeds on 「다시 보내기」 frees the dock", async () => {
    storageWorks = false;
    await record(8);
    stopReply = async () => gap([3, 7]);
    await stopRecording();
    assert.equal(flowStore.get().held?.key, sid);
    assert.ok(noticeView(deviceNotices.get().items[sid]).actions.includes("retry"));
    stopReply = async () => { stopped = true; return Response.json({ ok: true }); };
    await noticeAction(sid, "retry");
    for (let i = 0; i < 200 && jobs.has(sid); i++) await new Promise((r) => setTimeout(r, 0));
    assert.equal(transcribes, 0);
    assert.equal(flowStore.get().held, null, "nothing keeps 「+ 새 회의」 waiting for a recording that is done");
  });

  it("continues with surviving audio after a damaged chunk without running gap recovery", async () => {
    chunkReply = async () => Response.json({ ok: false, block: "audio-damaged", error: "Demo audio damage" }, { status: 409 });
    await record(2);
    stopReply = async () => {
      stopped = true;
      return Response.json({ ok: true, audio_damaged: "Demo audio damage" });
    };
    await stopRecording();
    assert.equal(stops.length, 1);
    assert.equal(sent.length, 2);
    assert.equal(transcribes, 0);
    assert.equal(chunks.size, 2);
  });

  it("cleans up an explicitly discarded recording only after the discard succeeds", async () => {
    await record(2);
    await cancelRecording();
    assert.equal(stops.length, 0);
    assert.equal(chunks.size, 0);
    assert.equal(jobs.size, 0);
    assert.equal(transcribes, 0);
  });

  it("retains a refused discard for resume", async () => {
    await record(2);
    discardReply = async () => Response.json({ ok: false, error: "Demo refused discard" }, { status: 400 });
    await cancelRecording();
    assert.equal(chunks.size, 2);
    assert.equal(jobs.get(sid)?.step, "discard");
    assert.deepEqual(deleted, []);
  });

  it("drains overlapping sends and delayed storage before stop and successful cleanup", async () => {
    let releaseSend!: (response: Response) => void;
    let releaseSave!: () => void;
    const saving = new Promise<void>((resolve) => { releaseSave = resolve; });
    const putting = mock.method(outbox, "putChunk", async (chunk: OutChunk) => {
      if (chunk.seq === 7) await saving;
      chunks.set(chunk.seq, chunk);
      return undefined;
    });
    chunkReply = async (seq) => seq === 0 ? new Promise<Response>((resolve) => { releaseSend = resolve; }) : ok();
    await record(8);
    const finishing = stopRecording();
    await tick();
    assert.equal(stops.length, 0);
    assert.deepEqual(deleted, []);
    releaseSend(ok());
    await tick();
    assert.equal(stops.length, 0, "pending IndexedDB write must settle before cleanup");
    releaseSave();
    await finishing;
    assert.equal(putting.mock.callCount(), 8);
    assert.equal(stops.length, 1);
    assert.equal(chunks.size, 0);
  });
});
