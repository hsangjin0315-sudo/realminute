import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { missingAttachmentChoice } from "../../lib/attachment-submission.ts";
import { sha256Hex } from "../../lib/intake.ts";
import { liveStore } from "../../lib/live.ts";
import { outbox, type JobUpdate, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";
import {
  attachStore, cancelRecording, onAttachmentsChosen, requestMinutes,
  startRecording, stopRecording, uploadAttachments, noticeAction, resumeDeviceJobs, __resetPendingForTest,
} from "./flow.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const initialLive = structuredClone(liveStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "location", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

let recorder: SyntheticRecorder;
let sid: string;
let recoverySid: string;
let serial = 0;
let reload = 0;
let clockMs: number;
let jobs: Map<string, OutJob>;
let chunks: Map<string, OutChunk>;
let starts: Record<string, unknown>[];
let transcribes: Record<string, unknown>[];
let attachmentBodies: Blob[];
let attachmentTargets: string[];
let recoveryBodies: Blob[];
let recoveryAttempted: boolean;
let failAttachment: boolean;
let failRecoveryStart: boolean;
let requireAttachmentChoice: boolean;
let failCleanupSnapshot: boolean;
let receiptMatches: boolean;
let recoverySession: Record<string, unknown> | null | undefined;
let recoveryDamage: string | undefined;
let recoveryStartEntered: ReturnType<typeof deferred<void>>;
let allowRecoveryStart: ReturnType<typeof deferred<void>>;
let recoveryStopEntered: ReturnType<typeof deferred<void>>;
let allowRecoveryStop: ReturnType<typeof deferred<void>>;
let recoverySettled: ReturnType<typeof deferred<void>>;
let originalSent: ReturnType<typeof deferred<void>>;
let unsubscribers: (() => void)[];

class SyntheticRecorder {
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  constructor() { recorder = this; }
  start() {}
  stop() { this.state = "inactive"; this.onstop?.(); }
  emit(seq: number) { this.ondataavailable?.({ data: new Blob([`synthetic original ${seq}`]) }); }
}

async function originalBytes() {
  return Promise.all([...chunks.values()].filter((c) => c.sid === sid)
    .sort((a, b) => a.seq - b.seq).map((c) => c.blob.text()));
}

async function heldSnapshot() {
  const saved = jobs.get(sid);
  assert.ok(saved, "the pending submission must remain durable");
  return {
    key: saved.key, sid: saved.sid, step: saved.step, elapsedSec: saved.elapsedSec,
    produced: saved.produced, stopBody: saved.stopBody, extraPaths: saved.extraPaths,
    attachments: await Promise.all(saved.attachments.map(async (a) => ({
      id: a.id, name: a.name, attachmentId: a.attachmentId, bytes: await a.blob.text(),
    }))),
  };
}

async function record(withAttachment = true, duration = 120, extraAttachments: File[] = []) {
  await startRecording();
  assert.equal(flowStore.get().isRecording, true);
  if (withAttachment) onAttachmentsChosen([new File(["synthetic attachment bytes"], "demo-agenda.md"), ...extraAttachments]);
  recorder.emit(0);
  recorder.emit(1);
  await originalSent.promise;
  clockMs += duration * 1000;
  flowStore.set({ elapsedSec: duration });
  await stopRecording(true);
  await recoveryStartEntered.promise;
}

async function confirmRecovery() {
  allowRecoveryStart.resolve();
  await recoveryStopEntered.promise;
  allowRecoveryStop.resolve();
  await recoverySettled.promise;
}

async function reloadAndResume() {
  attachStore.set({ items: [] });
  flowStore.set(structuredClone(initialFlow));
  noteStore.set(structuredClone(initialNote));
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
    onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) },
    locks: fakeWebLocks().locks,
  } });
  const flow: typeof import("./flow.ts") = await import(`./flow.ts?reload=${++reload}`);
  await flow.recoverLast(true);
}

function pendingSubmission(): OutJob {
  const pending: OutJob = {
    key: sid, sid, origin: "recording", step: "transcribe", produced: 1, elapsedSec: 120,
    stopBody: { memo_text: "Current synthetic memo" }, extraPaths: [], forceShort: false,
    devicePrincipal: "a".repeat(64), deviceVerified: true, submissionHeld: true, updatedAt: clockMs,
    attachments: ["first.md", "second.md"].map((name) => ({ id: name, name, blob: new Blob([name]), attachmentId: "" })),
  };
  jobs.set(sid, structuredClone(pending));
  return pending;
}

describe("damaged audio handoff preserves independent submissions", { timeout: 10000 }, () => {
  beforeEach(() => {
    serial += 1;
    sid = `demo-damage-handoff-${serial}`;
    recoverySid = `${sid}-recovery`;
    clockMs = Date.parse("2026-11-21T03:00:00Z");
    jobs = new Map(); chunks = new Map(); starts = []; transcribes = []; attachmentBodies = []; attachmentTargets = []; recoveryBodies = [];
    recoveryAttempted = false;
    failAttachment = true; failRecoveryStart = false; requireAttachmentChoice = false;
    failCleanupSnapshot = false;
    receiptMatches = true;
    recoverySession = undefined; recoveryDamage = undefined;
    recoveryStartEntered = deferred(); allowRecoveryStart = deferred();
    recoveryStopEntered = deferred(); allowRecoveryStop = deferred();
    recoverySettled = deferred(); originalSent = deferred();
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} };
    flowStore.set(structuredClone(initialFlow));
    noteStore.set(structuredClone(initialNote));
    liveStore.set(structuredClone(initialLive));
    attachStore.set({ items: [] });
    missingAttachmentChoice.set({ pending: null });
    deviceNotices.set({ items: { [sid]: {
      key: sid, what: "녹음", meeting: { sid, label: "합성 복구 회의" },
      wholeAudio: null, state: { kind: "sending" },
    } } });
    unsubscribers = [deviceNotices.subscribe(() => {
      const notice = deviceNotices.get().items[sid];
      if (!notice || (notice.state.kind === "halted" && notice.state.text.includes("복구"))) {
        recoverySettled.resolve();
      }
    }), missingAttachmentChoice.subscribe(() => {
      missingAttachmentChoice.get().pending?.choose(false);
    })];
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "location", { configurable: true, value: { hash: "" } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void, ms: number) => ms >= 5000 ? 0 : setTimeout(fn, 0),
      clearTimeout, setInterval: () => 0, clearInterval,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) },
      locks: fakeWebLocks().locks,
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: SyntheticRecorder });
    __resetPendingForTest();
    mock.method(Date, "now", () => clockMs);
    mock.method(outbox, "putChunk", async (chunk: OutChunk) => {
      chunks.set(`${chunk.sid}:${chunk.seq}`, chunk);
      return undefined;
    });
    mock.method(outbox, "putRecordingChunk", async (chunk: OutChunk, job: OutJob) => {
      chunks.set(`${chunk.sid}:${chunk.seq}`, chunk);
      jobs.set(job.key, structuredClone(job));
      return true;
    });
    mock.method(outbox, "chunks", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "chunkInventory", async (key: string) => [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "delChunk", async () => { assert.fail("direct originals must remain until stop confirmation"); });
    mock.method(outbox, "delChunks", async (key: string) => {
      for (const [id, chunk] of chunks) if (chunk.sid === key) chunks.delete(id);
      return undefined;
    });
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); return undefined; });
    mock.method(outbox, "readJob", async (key: string): Promise<JobUpdate> => {
      const latest = jobs.get(key);
      return latest ? { kind: "updated", job: structuredClone(latest) } : { kind: "missing" };
    });
    mock.method(outbox, "updateJob", async (key: string, change: (latest: OutJob) => void | false): Promise<JobUpdate> => {
      const latest = jobs.get(key);
      if (!latest) return { kind: "missing" };
      const updated = structuredClone(latest);
      if (change(updated) === false) return { kind: "inactive" };
      jobs.set(key, updated);
      return { kind: "updated", job: structuredClone(updated) };
    });
    mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); return undefined; });
    mock.method(outbox, "clearRecording", async (key: string, disposition = "remove-job") => {
      const latest = jobs.get(key);
      if (disposition === "keep-submission" && latest?.submissionHeld) {
        delete latest.audioDamaged;
        latest.deviceVerified = true;
      } else {
        jobs.delete(key);
      }
      await outbox.delChunks(key);
      return true;
    });
    mock.method(outbox, "jobs", async () => {
      if (failCleanupSnapshot && ![...chunks.values()].some((c) => c.sid === sid)) {
        failCleanupSnapshot = false;
        return [];
      }
      return structuredClone([...jobs.values()]);
    });
    let recordingStarts = 0;
    let originalChunksSent = 0;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/session") && u.searchParams.has("verify")) {
        assert.equal(u.searchParams.get("id"), recoverySid);
        const receipts = Object.fromEntries(await Promise.all(recoveryBodies.map(async (blob, seq) =>
          [String(seq), { len: blob.size, sha: receiptMatches ? await sha256Hex(blob) : "0".repeat(64) }])));
        return Response.json({ complete: true, receipts });
      }
      if (u.pathname.endsWith("/start")) {
        const body = JSON.parse(init?.body as string) as Record<string, unknown>;
        starts.push(body);
        if (String(body.title).includes("복구")) {
          recoveryAttempted = true;
          recoveryStartEntered.resolve();
          await allowRecoveryStart.promise;
          if (failRecoveryStart) return Response.json({ ok: false, error: "Synthetic recovery refused" }, { status: 400 });
          return Response.json({ ok: true, session_id: recoverySid });
        }
        recordingStarts += 1;
        return Response.json({ ok: true, session_id: recordingStarts === 1 ? sid : `${sid}-next` });
      }
      if (u.pathname.endsWith("/chunk")) {
        if (u.searchParams.get("session_id") === recoverySid) {
          recoveryBodies.push(init?.body as Blob);
          return Response.json({ ok: true });
        }
        originalChunksSent += 1;
        if (originalChunksSent === 2) originalSent.resolve();
        return Response.json({ ok: false, block: "audio-damaged", error: "Synthetic audio damage" }, { status: 409 });
      }
      if (u.pathname.endsWith("/stop")) {
        const body = JSON.parse(init?.body as string) as Record<string, unknown>;
        if (body.session_id !== recoverySid) return Response.json({ ok: true, audio_damaged: "Synthetic audio damage" });
        recoveryStopEntered.resolve();
        await allowRecoveryStop.promise;
        const start = starts.find((b) => String(b.title).includes("복구"));
        assert.ok(start);
        const duration = Math.min(Number(body.duration_seconds), Math.max(0,
          (clockMs - Date.parse(String(start.recording_started_at))) / 1000));
        return Response.json({ ok: true, audio_damaged: recoveryDamage,
          ...(recoverySession === null ? {} : { session: recoverySession ?? {
            session_id: recoverySid, status: "completed", duration_seconds: duration,
          } }),
        });
      }
      if (u.pathname.endsWith("/attachment")) {
        attachmentBodies.push(init?.body as Blob);
        attachmentTargets.push(u.searchParams.get("session_id") ?? "");
        if (failAttachment) return Response.json({ ok: false, error: "Synthetic attachment refused" }, { status: 400 });
        return Response.json({ ok: true, attachment_id: "demo-attachment" });
      }
      if (u.pathname.endsWith("/transcribe")) {
        const body = JSON.parse(init?.body as string) as Record<string, unknown>;
        transcribes.push(body);
        if (requireAttachmentChoice) return Response.json({ ok: false, block: "missing-attachments",
          missing_attachments: [{ id: "demo-attachment", name: "demo-agenda.md" }],
        }, { status: 409 });
        return Response.json({ ok: true, done: true });
      }
      return Response.json({ ok: true });
    });
  });

  afterEach(async () => {
    allowRecoveryStart.resolve();
    allowRecoveryStop.resolve();
    if (recoveryAttempted) await recoverySettled.promise;
    if (flowStore.get().isRecording) await cancelRecording();
    for (const unsubscribe of unsubscribers) unsubscribe();
    mock.restoreAll();
    Object.assign(reg, originalReg);
    __resetPendingForTest();
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("keeps a damaged attachment hold when recovery start fails and another recording starts", async () => {
    failRecoveryStart = true;
    await record();
    const before = await heldSnapshot();
    allowRecoveryStart.resolve();
    await recoverySettled.promise;
    await startRecording();
    assert.equal(flowStore.get().isRecording, true);
    assert.deepEqual(await originalBytes(), ["synthetic original 0", "synthetic original 1"]);
    assert.deepEqual(await heldSnapshot(), before);
    assert.equal(jobs.get(sid)?.audioDamaged, "Synthetic audio damage");
    assert.equal(jobs.get(sid)?.submissionHeld, true);
    await cancelRecording();
    failRecoveryStart = false;
    recoveryStartEntered = deferred(); allowRecoveryStart = deferred();
    recoveryStopEntered = deferred(); allowRecoveryStop = deferred(); recoverySettled = deferred();
    await reloadAndResume();
    await recoveryStartEntered.promise;
    await confirmRecovery();
    assert.deepEqual(await originalBytes(), []);
    assert.deepEqual(await heldSnapshot(), before);
    assert.deepEqual(await Promise.all(recoveryBodies.map((blob) => blob.text())),
      ["synthetic original 0", "synthetic original 1"]);
    failAttachment = false;
    await reloadAndResume();
    assert.equal(await attachmentBodies.at(-1)?.text(), "synthetic attachment bytes");
    assert.equal(jobs.has(sid), false);
  });

  it("keeps an attachment hold during a new recording until recovery stop confirms", async () => {
    await record();
    const before = await heldSnapshot();
    allowRecoveryStart.resolve();
    await recoveryStopEntered.promise;
    await startRecording();
    assert.deepEqual(await originalBytes(), ["synthetic original 0", "synthetic original 1"]);
    assert.deepEqual(await heldSnapshot(), before);
    allowRecoveryStop.resolve();
    await recoverySettled.promise;
    assert.deepEqual(await originalBytes(), []);
    assert.deepEqual(await heldSnapshot(), before);
    assert.equal(jobs.get(sid)?.audioDamaged, undefined);
    assert.equal(flowStore.get().isRecording, true);
  });

  for (const outcome of ["verified", "refused", "deleted", "completed", "completed-refused"] as const) {
    it(`retains only the original pending submission across a new recording and ${outcome} recovery`, async () => {
      localStorage.setItem("realminute:device-recording-principal", "a".repeat(64));
      await record();
      allowRecoveryStart.resolve();
      await recoveryStopEntered.promise;
      onAttachmentsChosen([new File(["second file"], "second.md")]);
      await outbox.updateJob(sid, latest => { latest.stopBody.memo_text = "Current synthetic memo"; });
      let aborts = 0;
      const update = outbox.updateJob;
      mock.method(outbox, "updateJob", async (key: string, change: (latest: OutJob) => void | false) => {
        const latest = jobs.get(key);
        if (key === sid && latest && aborts < 2) {
          const candidate = structuredClone(latest);
          change(candidate);
          if (candidate.attachments[0]?.attachmentId) {
            aborts++;
            return { kind: "failed" };
          }
        }
        return update(key, change);
      });
      const received = deferred<void>();
      const respond = deferred<void>();
      const sent: string[] = [];
      const fetch = globalThis.fetch;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const u = new URL(url, "http://localhost");
        if (!u.pathname.endsWith("/attachment")) return fetch(url, init);
        const name = String(u.searchParams.get("filename"));
        assert.equal(u.searchParams.get("session_id"), sid);
        sent.push(name);
        if (outcome === "refused" && sent.length === 1) {
          received.resolve();
          await respond.promise;
        }
        return Response.json({ ok: true, attachment_id: name });
      });
      const retry = stopRecording(true);
      if (outcome === "refused") {
        await received.promise;
        try { await startRecording(); } finally { respond.resolve(); }
      }
      await retry;
      assert.equal(aborts, 2);
      assert.deepEqual(sent, ["demo-agenda.md"]);
      assert.equal(transcribes.length, 0);
      if (outcome !== "refused") await startRecording();
      assert.equal(flowStore.get().recordingSid, sid + "-next");
      if (outcome === "deleted") await outbox.clearRecording(sid);
      const completed = outcome === "completed" || outcome === "completed-refused";
      if (completed) {
        const latest = jobs.get(sid)!;
        await requestMinutes({ origin: "recording" }, structuredClone(latest), -1);
        assert.equal(transcribes.length, 0);
        assert.equal(jobs.get(sid)?.submissionHeld, undefined);
      }
      if (outcome === "refused" || outcome === "completed-refused") recoveryDamage = "Synthetic recovery refusal";
      allowRecoveryStop.resolve();
      await recoverySettled.promise;
      const notice = deviceNotices.get().items[sid];
      if (outcome === "verified" || outcome === "refused") {
        assert.equal(jobs.get(sid)?.sid, sid);
        assert.equal(jobs.get(sid)?.stopBody.memo_text, "Current synthetic memo");
        assert.deepEqual(await originalBytes(), outcome === "verified" ? [] : ["synthetic original 0", "synthetic original 1"]);
        if (outcome === "verified") {
          assert.ok(notice && noticeView(notice).actions.includes("retry"), "verified audio still has a pending attachment receipt");
          await noticeAction(sid, "retry");
        } else {
          resumeDeviceJobs();
          await new Promise<void>(resolve => setImmediate(resolve));
        }
        assert.equal(transcribes.length, 0);
      } else {
        resumeDeviceJobs();
        await new Promise<void>(resolve => setImmediate(resolve));
        assert.equal(transcribes.length, 0);
        if (outcome === "completed-refused") {
          assert.equal(jobs.get(sid)?.submissionHeld, undefined);
          assert.deepEqual(await originalBytes(), ["synthetic original 0", "synthetic original 1"]);
          assert.ok(notice?.state.kind === "halted" && !notice.state.retry);
        } else {
          assert.equal(jobs.has(sid), false);
          assert.ok(!notice || !noticeView(notice).actions.includes("retry"));
        }
      }
      assert.deepEqual(sent, outcome === "deleted" ? ["demo-agenda.md"] : ["demo-agenda.md", "second.md"]);
      assert.equal(flowStore.get().isRecording, true);
      assert.equal(flowStore.get().recordingSid, sid + "-next");
      assert.equal(jobs.get(sid + "-next")?.step, "recording");
    });
  }

  it("resumes the unsent attachment without requesting minutes after audio recovery and reload", async () => {
    await record();
    const before = await heldSnapshot();
    await confirmRecovery();
    assert.deepEqual(await originalBytes(), []);
    assert.deepEqual(await heldSnapshot(), before);
    assert.equal(jobs.get(sid)?.audioDamaged, undefined);
    assert.equal(transcribes.length, 0);
    failAttachment = false;
    await reloadAndResume();
    assert.equal(await attachmentBodies.at(-1)?.text(), "synthetic attachment bytes");
    assert.equal(transcribes.length, 0);
    assert.deepEqual(await Promise.all(recoveryBodies.map((blob) => blob.text())),
      ["synthetic original 0", "synthetic original 1"]);
    assert.equal(attachmentTargets.at(-1), sid);
    assert.equal(jobs.has(sid), false);
  });

  it("keeps the latest submission on the original meeting after verifying the recovery copy", async () => {
    localStorage.setItem("realminute:device-recording-principal", "a".repeat(64));
    await record();
    allowRecoveryStart.resolve();
    await recoveryStopEntered.promise;
    const pending = jobs.get(sid);
    assert.ok(pending);
    await outbox.putJob({ ...pending, stopBody: { ...pending.stopBody, memo_text: "Updated synthetic memo" } });
    const latest = await heldSnapshot();
    const attemptsBefore = attachmentBodies.length;
    assert.deepEqual(await originalBytes(), ["synthetic original 0", "synthetic original 1"]);

    allowRecoveryStop.resolve();
    await recoverySettled.promise;
    assert.deepEqual(await heldSnapshot(), latest);
    assert.equal(jobs.get(sid)?.deviceVerified, true);
    assert.deepEqual(await originalBytes(), []);
    assert.equal(attachmentBodies.length, attemptsBefore);

    failAttachment = false;
    await reloadAndResume();
    await reloadAndResume();
    assert.deepEqual(attachmentTargets.slice(attemptsBefore), [sid]);
    assert.equal(await attachmentBodies.at(-1)?.text(), "synthetic attachment bytes");
    assert.equal(transcribes.length, 0);
    assert.equal(attachmentTargets.at(-1), sid);
    assert.equal(jobs.has(sid), false);
  });

  it("retains the original audio and submission when the recovery receipt hash differs", async () => {
    localStorage.setItem("realminute:device-recording-principal", "a".repeat(64));
    receiptMatches = false;
    await record();
    const before = await heldSnapshot();
    await confirmRecovery();
    assert.deepEqual(await heldSnapshot(), before);
    assert.equal(jobs.get(sid)?.deviceVerified, undefined);
    assert.deepEqual(await originalBytes(), ["synthetic original 0", "synthetic original 1"]);
    assert.equal(transcribes.length, 0);
  });

  it("keeps recovery confirmed when the second attachment fails during retry", async () => {
    localStorage.setItem("realminute:device-recording-principal", "a".repeat(64));
    await record(true, 120, [new File(["synthetic second attachment"], "demo-notes.md")]);
    allowRecoveryStart.resolve();
    await recoveryStopEntered.promise;
    const secondUpload = deferred<void>();
    const failSecondUpload = deferred<void>();
    const finishFirstSave = deferred<void>();
    let firstSave: Promise<void> | undefined;
    const putJob = outbox.putJob;
    const save = mock.method(outbox, "putJob", (pending: OutJob) => {
      if (!firstSave && pending.audioDamaged && pending.attachments[0]?.attachmentId === "demo-first") {
        const snapshot = structuredClone(pending);
        firstSave = finishFirstSave.promise.then(() => putJob(snapshot)).then(() => {});
        return firstSave.then(() => undefined);
      }
      return putJob(pending);
    });
    const fetch = globalThis.fetch;
    const send = mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (!u.pathname.endsWith("/attachment")) return fetch(url, init);
      if (u.searchParams.get("filename") === "demo-agenda.md") {
        assert.equal(u.searchParams.get("session_id"), sid);
        return Response.json({ ok: true, attachment_id: "demo-first" });
      }
      secondUpload.resolve();
      await failSecondUpload.promise;
      return fetch(url, init);
    });
    const retry = stopRecording(true);
    try {
      await secondUpload.promise;
      assert.deepEqual(await originalBytes(), ["synthetic original 0", "synthetic original 1"]);
      const latest = jobs.get(sid);
      assert.ok(latest);
      await putJob({ ...latest, stopBody: { ...latest.stopBody, memo_text: "Updated synthetic memo" } });
      allowRecoveryStop.resolve();
      await recoverySettled.promise;
      assert.equal(jobs.get(sid)?.deviceVerified, true);
      assert.deepEqual(await originalBytes(), []);
    } finally {
      finishFirstSave.resolve();
      await firstSave;
      failSecondUpload.resolve();
      await retry;
      send.mock.restore();
      save.mock.restore();
    }
    const pending = jobs.get(sid);
    assert.equal(pending?.deviceVerified, true);
    assert.equal(pending?.audioDamaged, undefined);
    assert.equal(pending?.sid, sid);
    assert.equal(pending?.stopBody.memo_text, "Updated synthetic memo");
    assert.deepEqual(pending?.attachments.map((a) => a.attachmentId), ["demo-first", ""]);
    assert.equal(transcribes.length, 0);

    const attemptsBefore = attachmentBodies.length;
    failAttachment = false;
    await reloadAndResume();
    assert.deepEqual(attachmentTargets.slice(attemptsBefore), [sid]);
    assert.equal(await attachmentBodies.at(-1)?.text(), "synthetic second attachment");
    assert.equal(transcribes.length, 0);
    assert.equal(jobs.has(sid), false);
  });

  it("retries saving an accepted attachment receipt before sending the next file", async () => {
    localStorage.setItem("realminute:device-recording-principal", "a".repeat(64));
    await record(true, 120, [new File(["synthetic second attachment"], "demo-notes.md")]);
    let firstPosts = 0;
    let receiptAborted = false;
    const updateJob = outbox.updateJob;
    const update = mock.method(outbox, "updateJob", async (key: string, change: (latest: OutJob) => void) => {
      const current = jobs.get(key);
      if (current && !receiptAborted && !current.attachments[0]?.attachmentId) {
        const pending = structuredClone(current);
        change(pending);
        if (pending.attachments[0]?.attachmentId === "demo-first") {
          receiptAborted = true;
          return { kind: "failed" };
        }
      }
      return updateJob(key, change);
    });
    const fetch = globalThis.fetch;
    const send = mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (!u.pathname.endsWith("/attachment") || u.searchParams.get("filename") !== "demo-agenda.md") {
        return fetch(url, init);
      }
      assert.equal(u.searchParams.get("session_id"), sid);
      firstPosts++;
      return Response.json({ ok: true, attachment_id: "demo-first" });
    });
    try {
      await stopRecording(true);
      assert.equal(receiptAborted, true);
      assert.deepEqual(await originalBytes(), ["synthetic original 0", "synthetic original 1"]);
      assert.equal(transcribes.length, 0);
      await confirmRecovery();
      assert.equal(jobs.get(sid)?.deviceVerified, true);
      failAttachment = false;
      await reloadAndResume();
      assert.equal(firstPosts, 1);
      assert.equal(transcribes.length, 0);
      assert.ok(attachmentTargets.every((target) => target === sid));
      assert.equal(await attachmentBodies.at(-1)?.text(), "synthetic second attachment");
      assert.equal(jobs.has(sid), false);
    } finally {
      send.mock.restore();
      update.mock.restore();
    }
  });

  for (const deleted of [false, true]) {
    it(`keeps an uncommitted receipt across retries with a ${deleted ? "deleted" : "retained"} job`, async () => {
      localStorage.setItem("realminute:device-recording-principal", "a".repeat(64));
      await record(true, 120, [new File(["second"], "demo-notes.md")]);
      await confirmRecovery();
      failAttachment = false;
      const posts = attachmentBodies.length;
      const update = outbox.updateJob;
      let aborts = 0;
      let unavailable = true;
      mock.method(outbox, "updateJob", async (key: string, change: (j: OutJob) => void) => {
        const latest = jobs.get(key);
        if (latest && unavailable) {
          const pending = structuredClone(latest);
          change(pending);
          if (pending.attachments[0]?.attachmentId) {
            aborts++;
            return { kind: "failed" };
          }
        }
        return update(key, change);
      });
      await stopRecording(true);
      await stopRecording(true);
      assert.ok(aborts >= 2);
      assert.deepEqual(attachmentTargets.slice(posts), [sid]);
      assert.equal(transcribes.length, 0);
      assert.equal(jobs.get(sid)?.attachments[0].attachmentId, "");
      if (deleted) jobs.delete(sid);
      unavailable = false;
      await stopRecording(true);
      await reloadAndResume();
      assert.deepEqual(attachmentTargets.slice(posts), deleted ? [sid] : [sid, sid]);
      assert.deepEqual(await Promise.all(attachmentBodies.slice(posts).map((blob) => blob.text())),
        deleted ? ["synthetic attachment bytes"] : ["synthetic attachment bytes", "second"]);
      assert.equal(transcribes.length, deleted ? 0 : 1);
      assert.equal(jobs.has(sid), false);
    });
  }

  for (const failure of ["missing", "failed"] as const) {
    it(`stops when the transcription checkpoint is ${failure} after the receipt commits`, async () => {
      localStorage.setItem("realminute:device-recording-principal", "a".repeat(64));
      await record();
      await confirmRecovery();
      failAttachment = false;
      const update = outbox.updateJob;
      let interrupted = false;
      mock.method(outbox, "updateJob", async (key: string, change: (job: OutJob) => void) => {
        const latest = jobs.get(key);
        if (latest) {
          const next = structuredClone(latest);
          change(next);
          if (next.transcribeTried) {
            interrupted = true;
            if (failure === "missing") jobs.delete(key);
            return { kind: failure };
          }
        }
        return update(key, change);
      });
      const posts = attachmentBodies.length;
      await stopRecording(true);
      assert.equal(interrupted, true);
      assert.equal(transcribes.length, 0);
      assert.deepEqual(attachmentTargets.slice(posts), [sid]);
      assert.equal(jobs.has(sid), failure === "failed");
      if (failure === "failed") {
        assert.equal(jobs.get(sid)?.attachments[0].attachmentId, "demo-attachment");
        assert.equal(flowStore.get().recStopFixup, true);
      } else {
        await reloadAndResume();
        assert.equal(jobs.has(sid), false);
        assert.deepEqual(attachmentTargets.slice(posts), [sid]);
      }
    });
  }

  it("resumes with the latest attachments and receipts committed during upload", async () => {
    localStorage.setItem("realminute:device-recording-principal", "a".repeat(64));
    await record(true, 120, [new File(["second"], "demo-notes.md")]);
    await confirmRecovery();
    const fetch = globalThis.fetch;
    const sent: string[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (!u.pathname.endsWith("/attachment")) return fetch(url, init);
      assert.equal(u.searchParams.get("session_id"), sid);
      const name = u.searchParams.get("filename")!;
      sent.push(name);
      if (name === "demo-agenda.md") {
        await outbox.updateJob(sid, (latest) => {
          latest.attachments[1].attachmentId = "server-second";
          latest.attachments.push({ id: "third", name: "third.md", blob: new Blob(["third"]), attachmentId: "" });
        });
      }
      return Response.json({ ok: true, attachment_id: name });
    });
    await stopRecording(true);
    assert.deepEqual(sent, ["demo-agenda.md", "third.md"]);
    assert.equal(transcribes.length, 1);
    assert.equal(transcribes[0].session_id, sid);
    assert.deepEqual(transcribes[0].attachment_ids, ["demo-agenda.md", "server-second", "third.md"]);
    assert.equal(jobs.has(sid), false);
  });

  it("keeps a concurrently added file through a second retry of the visible selection", async () => {
    localStorage.setItem("realminute:device-recording-principal", "a".repeat(64));
    await record();
    await confirmRecovery();
    await outbox.updateJob(sid, (latest) => {
      latest.attachments.push({ id: "late", name: "late.md", blob: new Blob(["late"]), attachmentId: "" });
    });
    const fetch = globalThis.fetch;
    const sent: string[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (!u.pathname.endsWith("/attachment")) return fetch(url, init);
      assert.equal(u.searchParams.get("session_id"), sid);
      const name = u.searchParams.get("filename")!;
      sent.push(name);
      if (name === "late.md" && failAttachment) return fetch(url, init);
      return Response.json({ ok: true, attachment_id: name });
    });
    await stopRecording(true);
    assert.equal(transcribes.length, 0);
    failAttachment = false;
    await stopRecording(true);
    assert.deepEqual(sent, ["demo-agenda.md", "late.md", "late.md"]);
    assert.deepEqual(transcribes[0].attachment_ids, ["demo-agenda.md", "late.md"]);
  });

  it("keeps a new pending file when the list changes just before transcription", async () => {
    localStorage.setItem("realminute:device-recording-principal", "a".repeat(64));
    await record();
    await confirmRecovery();
    failAttachment = false;
    const update = outbox.updateJob;
    let added = false;
    mock.method(outbox, "updateJob", async (key: string, change: (pending: OutJob) => void) => {
      const latest = jobs.get(key);
      if (latest && !added) {
        const candidate = structuredClone(latest);
        change(candidate);
        if (candidate.transcribeTried) {
          added = true;
          latest.attachments.push({ id: "late", name: "late.md", blob: new Blob(["late"]), attachmentId: "" });
        }
      }
      return update(key, change);
    });
    const posts = attachmentBodies.length;
    await stopRecording(true);
    assert.ok(added);
    assert.equal(transcribes.length, 0);
    assert.equal(jobs.get(sid)?.transcribeTried, undefined);
    assert.equal(flowStore.get().recStopFixup, true);
    await stopRecording(true);
    assert.deepEqual(attachmentTargets.slice(posts), [sid, sid]);
    assert.deepEqual(await Promise.all(attachmentBodies.slice(posts).map((blob) => blob.text())), ["synthetic attachment bytes", "late"]);
    assert.equal(transcribes.length, 1);
    assert.equal(jobs.has(sid), false);
  });

  it("resumes an unrecovered receipt through the retry action offered on its notice", async () => {
    const pending = pendingSubmission();
    pending.audioDamaged = "Synthetic damage";
    delete pending.deviceVerified;
    jobs.set(sid, structuredClone(pending));
    chunks.set(sid + ":0", { sid, seq: 0, blob: new Blob(["original"]) });
    failAttachment = false;
    failRecoveryStart = true;
    const update = mock.method(outbox, "updateJob", async () => ({ kind: "failed" }));
    await requestMinutes({ origin: "recording" }, pending, -1);
    assert.deepEqual(attachmentTargets, [sid]);
    assert.equal(transcribes.length, 0);
    assert.deepEqual(await originalBytes(), ["original"]);
    const notice = deviceNotices.get().items[sid];
    assert.ok(noticeView(notice).actions.includes("retry"));
    update.mock.restore();
    allowRecoveryStart.resolve();
    await noticeAction(sid, "retry");
    assert.deepEqual(attachmentTargets, [sid, sid]);
    assert.deepEqual(await Promise.all(attachmentBodies.map(b => b.text())), ["first.md", "second.md"]);
    assert.equal(transcribes.length, 0);
    assert.deepEqual(await originalBytes(), ["original"]);
    assert.equal(jobs.get(sid)?.stopBody.memo_text, "Current synthetic memo");
  });

  for (const duringWait of ["unchanged", "removed", "received", "discarded", "deleted"] as const) {
    it(`checks a ${duringWait} attachment submission after transport backoff`, async () => {
      const pending = pendingSubmission();
      const posts: string[] = [];
      const doc = Object.getOwnPropertyDescriptor(globalThis, "document");
      Object.defineProperty(globalThis, "document", { configurable: true, value: new EventTarget() });
      Object.assign(window, { addEventListener() {}, removeEventListener() {} });
      mock.method(globalThis, "fetch", async (url: string) => {
        const u = new URL(url, "http://localhost");
        assert.equal(u.searchParams.get("session_id"), sid);
        const name = String(u.searchParams.get("filename"));
        posts.push(name);
        return posts.length === 1 ? Response.json({ ok: false }, { status: 503 })
          : Response.json({ ok: true, attachment_id: "received-" + name });
      });
      try {
        const result = await uploadAttachments(sid, pending, err => {
          if (!err) return;
          const latest = jobs.get(sid)!;
          if (duringWait === "removed") latest.attachments.shift();
          if (duringWait === "received") latest.attachments[0].attachmentId = "saved-first";
          if (duringWait === "discarded") latest.step = "discard";
          if (duringWait === "deleted") jobs.delete(sid);
        });
        const stopped = duringWait === "discarded" || duringWait === "deleted";
        assert.deepEqual(posts, stopped ? ["first.md"] : duringWait === "unchanged"
          ? ["first.md", "first.md", "second.md"] : ["first.md", "second.md"]);
        if (duringWait === "received") assert.deepEqual(result.ids, ["saved-first", "received-second.md"]);
        if (duringWait === "deleted") assert.equal(jobs.has(sid), false);
        if (duringWait === "discarded") assert.equal(jobs.get(sid)?.step, "discard");
      } finally {
        if (doc) Object.defineProperty(globalThis, "document", doc);
        else Reflect.deleteProperty(globalThis, "document");
      }
    });
  }

  it("looks up a submission attempt recorded by another sender before starting transcription", async () => {
    const pending = pendingSubmission();
    const update = outbox.updateJob;
    let acceptedElsewhere = false;
    mock.method(outbox, "updateJob", async (key: string, change: (latest: OutJob) => void | false) => {
      const latest = jobs.get(key);
      if (latest && !acceptedElsewhere) {
        const candidate = structuredClone(latest);
        change(candidate);
        if (candidate.transcribeTried) {
          latest.transcribeTried = true;
          acceptedElsewhere = true;
        }
      }
      return update(key, change);
    });
    const fetch = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (url.includes("/session?") && acceptedElsewhere) return Response.json({ session: { minutes_current_version: 1 } });
      return fetch(url, init);
    });
    failAttachment = false;
    await requestMinutes({ origin: "recording", livePress: true }, pending);
    assert.ok(acceptedElsewhere);
    assert.equal(transcribes.length, 0);
    assert.equal(jobs.has(sid), false);
  });

  for (const decision of ["proceed", "cancel", "deleted", "cancel-deleted", "changed", "completed"] as const) {
    it(`rechecks a ${decision} submission when the omission dialog closes`, async () => {
      const pending = pendingSubmission();
      unsubscribers[1]();
      const dialog = deferred<void>();
      unsubscribers.push(missingAttachmentChoice.subscribe(() => {
        if (missingAttachmentChoice.get().pending) dialog.resolve();
      }));
      const fetch = globalThis.fetch;
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        if (url.includes("/recovery/status")) return Response.json({ ok: true });
        if (url.includes("/session?") && decision === "completed") {
          return Response.json({ session: { minutes_current_version: 1 } });
        }
        return fetch(url, init);
      });
      failAttachment = false;
      requireAttachmentChoice = true;
      const run = requestMinutes({ origin: "recording", livePress: true }, pending);
      await dialog.promise;
      if (decision === "deleted" || decision === "cancel-deleted") jobs.delete(sid);
      if (decision === "cancel-deleted") delete pending.submissionHeld;
      if (decision === "changed") jobs.get(sid)!.attachments[0].attachmentId = "new-server-id";
      requireAttachmentChoice = false;
      missingAttachmentChoice.get().pending!.choose(decision !== "cancel" && decision !== "cancel-deleted");
      await run;
      assert.equal(transcribes.length, decision === "proceed" ? 2 : 1);
      if (decision === "proceed") assert.deepEqual(transcribes[1].acknowledged_missing_attachment_ids, ["demo-attachment"]);
      if (decision === "deleted" || decision === "cancel-deleted" || decision === "completed") assert.equal(jobs.has(sid), false);
      if (decision === "changed" || decision === "cancel") assert.equal(jobs.get(sid)?.submissionHeld, true);
    });
  }

  it("preserves a cancelled attachment confirmation and its accepted attachment across recovery and reload", async () => {
    failAttachment = false;
    requireAttachmentChoice = true;
    await record();
    const before = await heldSnapshot();
    assert.equal(jobs.get(sid)?.transcribeTried, false);
    await confirmRecovery();
    assert.deepEqual(await heldSnapshot(), before);
    requireAttachmentChoice = false;
    await reloadAndResume();
    assert.equal(attachmentBodies.length, 1);
    assert.equal(transcribes.length, 1);
    assert.deepEqual(transcribes[0].attachment_ids, ["demo-attachment"]);
    assert.equal(jobs.has(sid), false);
  });

  it("finishes both handoffs when an attachment retry succeeds before recovery stop responds", async () => {
    await record();
    allowRecoveryStart.resolve();
    await recoveryStopEntered.promise;
    failAttachment = false;
    await stopRecording(true);
    assert.equal(transcribes.length, 1);
    assert.equal(jobs.get(sid)?.submissionHeld, undefined);
    assert.deepEqual(await originalBytes(), ["synthetic original 0", "synthetic original 1"]);
    allowRecoveryStop.resolve();
    await recoverySettled.promise;
    assert.deepEqual(await originalBytes(), []);
    assert.equal(jobs.has(sid), false);
  });

  it("finishes an attachment retry in the same window after audio recovery confirms", async () => {
    await record();
    await confirmRecovery();
    assert.equal(jobs.get(sid)?.submissionHeld, true);
    failAttachment = false;
    await stopRecording(true);
    assert.equal(transcribes.length, 1);
    assert.equal(jobs.has(sid), false);
    assert.deepEqual(await originalBytes(), []);
    assert.equal(starts.length, 2);
  });

  it("keeps pending attachment bytes when the cleanup job snapshot is unreadable", async () => {
    await record();
    const before = await heldSnapshot();
    failCleanupSnapshot = true;
    await confirmRecovery();
    assert.equal(failCleanupSnapshot, false);
    assert.deepEqual(await heldSnapshot(), before);
    failAttachment = false;
    await reloadAndResume();
    assert.equal(await attachmentBodies.at(-1)?.text(), "synthetic attachment bytes");
    assert.equal(jobs.has(sid), false);
  });

  it("recovers a two-minute audio timeline even when all uploads arrive at one instant", async () => {
    await record(false);
    await confirmRecovery();
    const start = starts.find((body) => String(body.title).includes("복구"));
    assert.ok(start);
    assert.equal((clockMs - Date.parse(String(start.recording_started_at))) / 1000, 120);
    assert.equal(transcribes.length, 1);
    assert.deepEqual(await originalBytes(), []);
    assert.equal(jobs.has(sid), false);
  });

  for (const duration of [0, 5]) {
    it(`confirms the real duration for a ${duration}-second short recording`, async () => {
      await record(false, duration);
      assert.equal(flowStore.get().mode, "short-gate");
      await confirmRecovery();
      assert.deepEqual(await originalBytes(), []);
      assert.equal(jobs.has(sid), false);
      assert.equal(transcribes.length, 0);
    });
  }

  for (const response of ["missing", "wrong-session", "open", "damaged", "truncated", "negative", "huge"]) {
    it(`retains source bytes and pending metadata for a ${response} recovery confirmation`, async () => {
      await record();
      const before = await heldSnapshot();
      const session: Record<string, unknown> = { session_id: recoverySid, status: "completed", duration_seconds: 120 };
      recoverySession = response === "missing" ? null : session;
      if (response === "wrong-session") session.session_id = "demo-other-recovery";
      if (response === "open") session.status = "recording";
      if (response === "damaged") recoveryDamage = "Synthetic recovery damage";
      if (response === "truncated") session.duration_seconds = 1;
      if (response === "negative") session.duration_seconds = -1;
      if (response === "huge") session.duration_seconds = Number.MAX_VALUE;
      await confirmRecovery();
      assert.deepEqual(await originalBytes(), ["synthetic original 0", "synthetic original 1"]);
      assert.deepEqual(await heldSnapshot(), before);
      assert.equal(jobs.get(sid)?.audioDamaged, "Synthetic audio damage");
      const notice = deviceNotices.get().items[sid];
      assert.equal(notice?.state.kind, "halted");
      if (notice?.state.kind === "halted") assert.equal(notice.state.kept, true);
    });
  }

  for (const duration of [-1, Number.MAX_VALUE, Number.POSITIVE_INFINITY, Number.NaN]) {
    it(`retains an invalid stored duration of ${duration} without starting a recovery upload`, async () => {
      const saved: OutJob = {
        key: sid, sid, origin: "recording", step: "transcribe", produced: 2, elapsedSec: duration,
        stopBody: {}, forceShort: false, extraPaths: [], attachments: [],
        audioDamaged: "Synthetic audio damage", updatedAt: clockMs,
      };
      jobs.set(sid, structuredClone(saved));
      for (const seq of [0, 1]) chunks.set(`${sid}:${seq}`, { sid, seq, blob: new Blob([`synthetic original ${seq}`]) });
      allowRecoveryStart.resolve();
      allowRecoveryStop.resolve();
      await requestMinutes({ reuse_transcript: true, origin: "recording" }, saved);
      await recoverySettled.promise;
      assert.equal(starts.length, 0);
      assert.deepEqual(await originalBytes(), ["synthetic original 0", "synthetic original 1"]);
      assert.equal(jobs.get(sid)?.elapsedSec, duration);
      assert.equal(jobs.get(sid)?.audioDamaged, "Synthetic audio damage");
    });
  }
});
