import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { sha256Hex } from "../../lib/intake.ts";
import { liveStore } from "../../lib/live.ts";
import { outbox, type JobUpdate, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";
import { flowStore } from "./flow-store.ts";
import * as initialModule from "./flow.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const initialLive = structuredClone(liveStore.get());
const initialAttachments = initialModule.attachStore.get();
const initialNotices = deviceNotices.get();
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "location"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const finishAt = "2026-12-01T03:02:00Z";
const damage = "Synthetic remote recording damage";

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

type Failure = "inventory" | "start" | "stop" | "session" | "incomplete" | "hash" | "negative-length" | "large-length" | "cleanup";
let flow: typeof initialModule;
let serial = 0;
let reload = 0;
let key: string;
let sid: string;
let jobs: Map<string, OutJob>;
let chunks: OutChunk[];
let starts: { sid: string; body: Record<string, unknown> }[];
let originalStops: Record<string, unknown>[];
let uploads: Map<string, Blob[]>;
let verificationTargets: string[];
let cleanupTargets: string[];
let failure: Failure | null;
let damaged: boolean;
let attemptStarted: boolean;
let allowStart: ReturnType<typeof deferred>;
let stopEntered: ReturnType<typeof deferred>;
let allowStop: ReturnType<typeof deferred>;
let proofEntered: ReturnType<typeof deferred>;
let allowProof: ReturnType<typeof deferred>;
let settled: ReturnType<typeof deferred>;
let unsubscribe: () => void;

function resetAttempt() {
  attemptStarted = false;
  allowStart = deferred(); stopEntered = deferred(); allowStop = deferred();
  proofEntered = deferred(); allowProof = deferred(); settled = deferred();
}

async function snapshot() {
  const saved = jobs.get(key);
  assert.ok(saved);
  return {
    ...structuredClone(saved),
    attachments: await Promise.all(saved.attachments.map(async ({ blob, ...attachment }) => ({
      ...attachment, bytes: await blob.text(),
    }))),
    chunks: await Promise.all(chunks.map(async ({ blob, ...chunk }) => ({ ...chunk, bytes: await blob.text() }))),
  };
}

async function finishAttempt() {
  await settled.promise;
  await new Promise<void>((resolve) => setImmediate(resolve));
}

async function reloadAndResume() {
  flowStore.set(structuredClone(initialFlow));
  noteStore.set(structuredClone(initialNote));
  flow.attachStore.set({ items: [] });
  deviceNotices.set({ items: {} });
  flow = await import(`./flow.ts?remote-damage-reload=${++reload}`);
  await flow.recoverLast(true);
}

describe("remote finish can recover damaged device recordings", { timeout: 10000 }, () => {
  beforeEach(() => {
    serial += 1;
    key = `demo-remote-device-${serial}`;
    sid = `demo-remote-recording-${serial}`;
    flow = initialModule;
    failure = null; damaged = true;
    starts = []; originalStops = []; uploads = new Map(); verificationTargets = []; cleanupTargets = [];
    resetAttempt();
    chunks = [0, 1].map((seq) => ({
      sid: key, seq, capturedBefore: finishAt,
      blob: new Blob([`synthetic original ${seq}`], { type: "audio/webm" }),
    }));
    jobs = new Map([[key, {
      key, sid, origin: "recording", step: "stop", produced: chunks.length, elapsedSec: 120,
      stopBody: { title: "합성 원격 종료 회의", memo_text: "Current synthetic memo" },
      extraPaths: [], forceShort: false, updatedAt: Date.parse(finishAt),
      devicePrincipal: "a".repeat(64), deviceStart: { mime_type: "audio/webm" },
      attachments: [{ id: "demo-agenda", name: "demo-agenda.md", blob: new Blob(["synthetic agenda"]), attachmentId: "demo-received" }],
    }]]);
    flowStore.set(structuredClone(initialFlow));
    noteStore.set(structuredClone(initialNote));
    liveStore.set(structuredClone(initialLive));
    flow.attachStore.set({ items: [] });
    deviceNotices.set({ items: {} });
    flow.__resetPendingForTest();
    reg.past = { ...originalReg.past, refreshSessions: async () => {}, openDetail: async () => {} };
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true, locks: fakeWebLocks().locks } });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: () => null, setItem: () => {}, removeItem: () => {},
    } });
    Object.defineProperty(globalThis, "location", { configurable: true, value: { hash: "" } });
    mock.method(Date, "now", () => Date.parse(finishAt));
    mock.method(outbox, "jobs", async () => structuredClone([...jobs.values()]));
    mock.method(outbox, "updateJob", async (key: string, change: (latest: OutJob) => void | false): Promise<JobUpdate> => {
      const latest = jobs.get(key);
      if (!latest) return { kind: "missing" };
      const updated = structuredClone(latest);
      if (change(updated) === false) return { kind: "inactive" };
      jobs.set(key, updated);
      return { kind: "updated", job: structuredClone(updated) };
    });
    mock.method(outbox, "putJob", async (j: OutJob, guard?: (latest: OutJob | undefined, next: OutJob) => boolean) => {
      const latest = jobs.get(j.key);
      if (guard && !guard(latest, j)) return undefined;
      jobs.set(j.key, structuredClone(j));
      return j.key;
    });
    mock.method(outbox, "readJob", async (jobKey: string): Promise<JobUpdate> => {
      const job = jobs.get(jobKey);
      return job ? { kind: "updated", job: structuredClone(job) } : { kind: "missing" };
    });
    mock.method(outbox, "chunks", async (jobKey: string) => chunks.filter((chunk) => chunk.sid === jobKey));
    mock.method(outbox, "chunkInventory", async (jobKey: string) => failure === "inventory"
      ? undefined : chunks.filter((chunk) => chunk.sid === jobKey));
    mock.method(outbox, "delChunk", async () => { assert.fail("original chunks must be cleared atomically"); });
    mock.method(outbox, "delChunks", async () => { assert.fail("device cleanup must use clearRecording"); });
    mock.method(outbox, "delJob", async () => { assert.fail("device cleanup must use clearRecording"); });
    mock.method(outbox, "clearRecording", async (jobKey: string) => {
      cleanupTargets.push(jobKey);
      if (failure === "cleanup") return false;
      jobs.delete(jobKey);
      chunks = chunks.filter((chunk) => chunk.sid !== jobKey);
      return true;
    });
    unsubscribe = deviceNotices.subscribe(() => {
      const notice = deviceNotices.get().items[key];
      if ((!notice && attemptStarted) || (notice?.state.kind === "halted" && notice.state.tone === "danger"
        && (attemptStarted || failure === "inventory"))) {
        settled.resolve();
      }
    });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const target = new URL(url, "http://localhost");
      if (target.pathname.endsWith("/session")) {
        const targetSid = target.searchParams.get("id") ?? "";
        if (!target.searchParams.has("device_receipts")) return Response.json({ ok: true, session: {
          session_id: sid, status: "completed", recording_finish_requested: { at: finishAt, by: "editor@example.com" },
        } });
        const verify = target.searchParams.get("verify") === "1";
        if (verify) verificationTargets.push(targetSid);
        if (targetSid === sid) {
          const receipts = Object.fromEntries(await Promise.all(chunks.map(async (chunk) =>
            [String(chunk.seq), { len: chunk.blob.size, sha: await sha256Hex(chunk.blob) }])));
          return Response.json({ receipts, complete: false, status: "completed" });
        }
        assert.ok(uploads.has(targetSid), "verification must name a separate recovery recording");
        proofEntered.resolve();
        await allowProof.promise;
        const receipts = Object.fromEntries(await Promise.all(uploads.get(targetSid)!.map(async (blob, seq) => [String(seq), {
          len: failure === "negative-length" ? -1 : failure === "large-length" ? Number.MAX_VALUE : blob.size,
          sha: failure === "hash" ? "0".repeat(64) : await sha256Hex(blob),
        }])));
        return Response.json({ receipts, complete: failure !== "incomplete", status: "completed" });
      }
      if (target.pathname.endsWith("/start")) {
        const body = JSON.parse(init?.body as string) as Record<string, unknown>;
        const recoverySid = `${sid}-recovery-${starts.length + 1}`;
        attemptStarted = true;
        starts.push({ sid: recoverySid, body });
        uploads.set(recoverySid, []);
        await allowStart.promise;
        if (failure === "start") return Response.json({ ok: false, error: "Synthetic recovery refused" }, { status: 400 });
        return Response.json({ ok: true, session_id: recoverySid });
      }
      if (target.pathname.endsWith("/chunk")) {
        const recoverySid = target.searchParams.get("session_id") ?? "";
        const received = uploads.get(recoverySid);
        assert.ok(received, "received original chunks must not be retransmitted");
        assert.equal(Number(target.searchParams.get("seq")), received.length);
        received.push(init?.body as Blob);
        return Response.json({ ok: true });
      }
      if (target.pathname.endsWith("/stop")) {
        const body = JSON.parse(init?.body as string) as Record<string, unknown>;
        if (body.session_id === sid) {
          originalStops.push(body);
          return Response.json({ ok: true, audio_damaged: damaged ? damage : undefined });
        }
        assert.ok(uploads.has(String(body.session_id)));
        attemptStarted = true;
        stopEntered.resolve();
        await allowStop.promise;
        return Response.json({ ok: true, audio_damaged: failure === "stop" ? damage : undefined,
          ...(failure === "session" ? {} : { session: {
            session_id: body.session_id, status: "completed", duration_seconds: body.duration_seconds,
          } }),
        });
      }
      assert.fail(`unexpected request: ${target.pathname}`);
    });
  });

  afterEach(async () => {
    try {
      allowStart.resolve(); allowStop.resolve(); allowProof.resolve();
      if (attemptStarted) await finishAttempt();
    } finally {
      unsubscribe();
      mock.restoreAll();
      Object.assign(reg, originalReg);
      flow.__resetPendingForTest();
      flowStore.set(structuredClone(initialFlow));
      noteStore.set(structuredClone(initialNote));
      liveStore.set(structuredClone(initialLive));
      flow.attachStore.set(initialAttachments);
      deviceNotices.set(initialNotices);
      globals.forEach((name, index) => {
        const descriptor = descriptors[index];
        if (descriptor) Object.defineProperty(globalThis, name, descriptor);
        else Reflect.deleteProperty(globalThis, name);
      });
    }
  });

  it("does not recreate a remote job removed while reading chunks", async () => {
    const serve = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const response = await serve(url, init);
      if (url.includes("device_receipts")) {
        jobs.delete(key);
        chunks = [];
      }
      return response;
    });
    await flow.recoverLast(true);
    assert.equal(jobs.has(key), false);
    assert.equal(starts.length, 0);
  });

  it("keeps the outbox lock through recovery when another window resumes a stale job", async () => {
    const second: typeof initialModule = await import(`./flow.ts?second-window=${++reload}`);
    const finalized = new Set<string>();
    const serve = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const response = await serve(url, init);
      if (url.endsWith("/stop")) {
        const target = JSON.parse(String(init?.body)).session_id;
        if (target !== sid) finalized.add(target);
      }
      return response;
    });
    await flow.recoverLast(true);
    assert.equal(starts.length, 1);
    const request = navigator.locks.request.bind(navigator.locks);
    const queued = deferred();
    const resume = deferred();
    let stale = false;
    mock.method(navigator.locks, "request", (name: string, grant: LockGrantedCallback<void>) => {
      queued.resolve();
      return request(name, grant);
    });
    const read = outbox.chunks;
    mock.method(outbox, "chunks", async (id: string) => {
      const snapshot = await read(id);
      stale = true;
      await resume.promise;
      return snapshot;
    });
    const other = second.recoverLast(true);
    await queued.promise;
    await new Promise<void>(resolve => setImmediate(resolve));
    allowStart.resolve();
    await stopEntered.promise;
    resume.resolve();
    if (stale) await other;
    await new Promise<void>(resolve => setImmediate(resolve));
    assert.equal(chunks.length, 2);
    allowStop.resolve();
    await proofEntered.promise;
    assert.equal(chunks.length, 2);
    allowProof.resolve();
    await Promise.all([finishAttempt(), other]);
    await new Promise<void>(resolve => setImmediate(resolve));
    assert.equal(finalized.size, 1);
    assert.equal(starts.length, 1);
    assert.equal(stale, false);
    assert.deepEqual(cleanupTargets, [key]);
    assert.equal(jobs.has(key), false);
    assert.equal(chunks.length, 0);
  });

  for (const entry of ["reload", "retry"] as const) {
    it(`starts recovery after a remote damaged stop from ${entry} and retains originals until verification`, async () => {
      const original = await snapshot();
      if (entry === "retry") {
        deviceNotices.set({ items: { [key]: {
          key, what: "녹음", meeting: { sid, label: "합성 원격 종료 회의" }, wholeAudio: "chunks",
          state: { kind: "halted", text: "다시 보낼 수 있습니다.", tone: "danger", kept: true },
        } } });
        await flow.noticeAction(key, "retry");
      } else {
        await flow.recoverLast(true);
      }
      assert.equal(starts.length, 1, "damaged receipts must not prevent recovery from starting");
      assert.equal(originalStops[0]?.recording_finish_at, finishAt);
      assert.equal(originalStops[0]?.recording_finish_unverified, false);
      assert.deepEqual(await snapshot(), { ...original, remoteFinishAt: finishAt, audioDamaged: damage });
      const retained = await snapshot();
      assert.equal(starts[0].body.device_recording_key, undefined);
      assert.equal(starts[0].body.device_principal, undefined);
      assert.equal(starts[0].body.title, "합성 원격 종료 회의 (복구)");
      allowStart.resolve();
      await stopEntered.promise;
      assert.deepEqual(await snapshot(), { ...retained, pendingRecoveryStop: { sourceSid: sid, recoverySid: starts.at(-1)!.sid } });
      assert.deepEqual(cleanupTargets, []);
      assert.deepEqual(verificationTargets, []);
      await flow.noticeAction(key, "retry");
      assert.equal(starts.length, 1, "overlapping retries must share the pending recovery");
      allowStop.resolve();
      await proofEntered.promise;
      assert.deepEqual(await snapshot(), { ...retained, pendingRecoveryStop: { sourceSid: sid, recoverySid: starts.at(-1)!.sid } });
      assert.deepEqual(cleanupTargets, []);
      allowProof.resolve();
      await finishAttempt();
      assert.deepEqual(verificationTargets, [starts[0].sid]);
      assert.deepEqual(await Promise.all(uploads.get(starts[0].sid)!.map((blob) => blob.text())),
        ["synthetic original 0", "synthetic original 1"]);
      assert.deepEqual(cleanupTargets, [key]);
      assert.equal(jobs.has(key), false);
      assert.deepEqual(chunks, []);
    });
  }

  for (const rejected of ["inventory", "start", "stop", "session", "incomplete", "hash", "negative-length", "large-length", "cleanup"] as const) {
    it(`keeps original bytes and metadata after ${rejected} failure and recovers on retry or reload`, async () => {
      failure = rejected;
      const original = await snapshot();
      allowStart.resolve(); allowStop.resolve(); allowProof.resolve();
      await flow.recoverLast(true);
      if (rejected === "inventory") {
        await new Promise<void>((resolve) => setImmediate(resolve));
        assert.equal(deviceNotices.get().items[key]?.state.kind, "halted");
      } else {
        assert.equal(starts.length, 1, "recovery must be reachable before its failure is handled");
      }
      await finishAttempt();
      const reuse = !["inventory", "start", "stop"].includes(rejected);
      const retained = { ...original, remoteFinishAt: finishAt, audioDamaged: damage,
        ...(reuse ? { pendingRecoveryStop: { sourceSid: sid, recoverySid: starts[0].sid } } : {}),
      };
      assert.deepEqual(await snapshot(), retained);
      const notice = deviceNotices.get().items[key];
      assert.ok(notice);
      assert.deepEqual(notice.state, {
        kind: "halted", tone: "danger", kept: true,
        text: rejected === "inventory"
          ? "기기 저장소를 읽지 못해 복구 녹음을 올리지 못했습니다. 이 기기에서 다시 시도하세요."
          : "손상된 녹음의 복구본을 올리지 못했습니다. 기기에 남은 원본을 보관했습니다. 이 기기에서 다시 시도하세요.",
      });
      assert.equal(noticeView(notice).needsPerson, true);
      assert.ok(noticeView(notice).actions.includes("retry"));
      failure = null;
      resetAttempt();
      const attempts = starts.length;
      if (["inventory", "start", "session", "incomplete", "negative-length", "cleanup"].includes(rejected)) await reloadAndResume();
      else await flow.noticeAction(key, "retry");
      assert.equal(starts.length, reuse ? attempts : attempts + 1);
      assert.deepEqual(await snapshot(), retained);
      allowStart.resolve();
      await stopEntered.promise;
      assert.deepEqual(await snapshot(), { ...retained, pendingRecoveryStop: { sourceSid: sid, recoverySid: starts.at(-1)!.sid } });
      allowStop.resolve();
      await proofEntered.promise;
      assert.deepEqual(await snapshot(), { ...retained, pendingRecoveryStop: { sourceSid: sid, recoverySid: starts.at(-1)!.sid } });
      allowProof.resolve();
      await finishAttempt();
      assert.equal(jobs.has(key), false);
      assert.deepEqual(chunks, []);
      assert.deepEqual(await Promise.all(uploads.get(starts.at(-1)!.sid)!.map((blob) => blob.text())),
        ["synthetic original 0", "synthetic original 1"]);
    });
  }

  it("still retains undamaged audio when its server copy is unverified", async () => {
    damaged = false;
    const original = await snapshot();
    await flow.recoverLast(true);
    assert.deepEqual(await snapshot(), { ...original, remoteFinishAt: finishAt });
    assert.equal(starts.length, 0);
    assert.deepEqual(verificationTargets, [sid]);
    assert.deepEqual(cleanupTargets, []);
    assert.equal(deviceNotices.get().items[key]?.state.kind, "retained");
  });

  it("keeps remote-finish-held originals without automatically recovering unproven audio", async () => {
    const saved = jobs.get(key)!;
    Object.assign(saved, { remoteFinishAt: finishAt, remoteFinishHeld: true, audioDamaged: damage });
    const original = await snapshot();
    await flow.recoverLast(true);
    assert.deepEqual(await snapshot(), original);
    assert.equal(starts.length, 0);
    assert.deepEqual(originalStops, []);
    assert.deepEqual(verificationTargets, []);
    assert.deepEqual(cleanupTargets, []);
    const notice = deviceNotices.get().items[key];
    assert.ok(notice);
    assert.equal(noticeView(notice).needsPerson, true);
    assert.ok(noticeView(notice).actions.includes("save"));
  });
});
