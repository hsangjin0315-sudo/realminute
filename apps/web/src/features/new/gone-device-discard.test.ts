import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, discardGoneRecording, noticeAction, recoverLast } from "./flow.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { closeUnansweredConfirm, recordToasts, type ShownToast } from "../../lib/notice-fakes.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
let chunks: Map<string, OutChunk>;
let jobs: Map<string, OutJob>;
let stops: Record<string, unknown>[];
let confirmCalls: string[];
let confirmAnswer: boolean;
let alerts: ShownToast[];
let stopWatching: () => void;
let cleanupCalls: string[];
let cleanupResult: boolean;

const ok = () => Response.json({ ok: true });
const gone = () => Response.json({ ok: false, error: "녹음 세션을 찾을 수 없습니다." }, { status: 404 });

function directJob(sid: string, step: OutJob["step"], produced: number, updatedAt = 0): OutJob {
  return {
    key: sid, origin: "recording", sid, step, produced, elapsedSec: 120,
    stopBody: { audience: "all" }, forceShort: false, extraPaths: [], attachments: [],
    updatedAt,
  };
}

function deviceJob(key: string, sid: string, step: OutJob["step"] = "stop", principal = "a".repeat(64)): OutJob {
  return { ...directJob(sid, step, 1), key, deviceStart: {}, devicePrincipal: principal };
}

async function seedDeviceJob(j: OutJob, payload: string) {
  await outbox.putJob(j);
  await outbox.putChunk({ sid: j.key, seq: 0, blob: new Blob([payload]) });
}

function chunkKey(sid: string, seq: number) { return `${sid}:${seq}`; }
const noticeOf = (key: string) => deviceNotices.get().items[key];
async function savedBytes(id: string) {
  return Promise.all((await outbox.chunks(id)).map((c) => c.blob.text()));
}

describe("confirmed discard of unverified device recordings whose meeting is gone", () => {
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
    const toasts = recordToasts();
    alerts = toasts.shown;
    const stopAnswering = answerConfirms((ask) => { confirmCalls.push(ask.description); return confirmAnswer; });
    stopWatching = () => { toasts.stop(); stopAnswering(); };
    cleanupCalls = [];
    cleanupResult = true;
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
    mock.method(outbox, "clearRecording", async (key: string) => {
      cleanupCalls.push(key);
      if (!cleanupResult) return false;
      jobs.delete(key);
      for (const [part, chunk] of chunks) if (chunk.sid === key) chunks.delete(part);
      return true;
    });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/chunk")) return ok();
      if (u.pathname.endsWith("/stop")) {
        const body = JSON.parse(init?.body as string) as { session_id?: string };
        stops.push(body);
        return gone();
      }
      if (u.pathname.endsWith("/start")) return Response.json({ ok: true, session_id: "demo-device-discard-start" });
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
      return ok();
    });
  });
  afterEach(() => {
    stopWatching();
    closeUnansweredConfirm();
    mock.restoreAll();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("confirmed stop-404 deletes before any replay", async () => {
    const key = "demo-device-stop-404";
    const sid = "demo-gone-device-404";
    await seedDeviceJob(deviceJob(key, sid), "synthetic target original");
    confirmAnswer = true;
    await recoverLast();
    assert.equal(stops.length, 1);
    assert.equal(confirmCalls.length, 1);
    const immediate = {
      retained: jobs.has(key),
      stored: (await outbox.chunks(key)).length,
      reportedDeleted: /지웠습니다/.test(flowStore.get().stateText),
      cleanup: [...cleanupCalls],
    };
    assert.deepEqual(immediate, { retained: false, stored: 0, reportedDeleted: true, cleanup: [key] });
    confirmAnswer = false;
    await recoverLast();
    assert.equal(stops.length - 1, 0);
  });

  it("finishes instead of offering deletion when cancelling is refused for a meeting that is still there", async () => {
    const key = "demo-device-refused-cancel";
    await seedDeviceJob(deviceJob(key, "demo-kept-meeting", "discard"), "synthetic kept original");
    const sent: string[] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      sent.push(path);
      if (path.endsWith("/discard")) return Response.json({ ok: false, block: "discard-forbidden", error: "refused" }, { status: 404 });
      if (path.endsWith("/stop")) return Response.json({ ok: false, error: "synthetic stop refusal" }, { status: 403 });
      return ok();
    });
    confirmAnswer = true;
    await recoverLast();
    assert.equal(confirmCalls.length, 0);
    assert.equal((await outbox.chunks(key)).length, 1);
    assert.equal(sent.some((path) => path.endsWith("/stop")), true);
  });

  function refuseCancelling(stop: () => Response) {
    const sent: string[] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      sent.push(path.slice(path.lastIndexOf("/") + 1));
      if (path.endsWith("/discard")) return Response.json({ ok: false, block: "discard-forbidden", error: "refused" }, { status: 404 });
      return path.endsWith("/stop") ? stop() : Response.json({ ok: true, done: true });
    });
    return sent;
  }

  for (const elapsedSec of [120, 3]) {
    it(`asks for no minutes when cancelling a ${elapsedSec}-second recording is refused`, async () => {
      const sid = "demo-refused-kept";
      await outbox.putJob({ ...directJob(sid, "discard", 1), elapsedSec });
      await outbox.putChunk({ sid, seq: 0, blob: new Blob(["synthetic kept original"]) });
      const sent = refuseCancelling(ok);
      await recoverLast();
      assert.deepEqual(sent.filter((step) => ["discard", "stop", "transcribe"].includes(step)), ["discard", "stop"]);
      assert.equal(confirmCalls.length, 0);
      assert.equal(alerts.length, 1);
      assert.match(alerts[0].text, /취소할 권한이 없어.*회의록은 만들지 않습니다/);
      assert.match(flowStore.get().stateText, /취소할 권한이 없어.*저장했습니다.*회의록은 만들지 않았습니다/);
      assert.equal(flowStore.get().mode, "idle");
    });
  }

  it("asks for no minutes when a refused cancel is finished after the window reopens", async () => {
    const sid = "demo-refused-reopened";
    await outbox.putJob(directJob(sid, "discard", 1));
    await outbox.putChunk({ sid, seq: 0, blob: new Blob(["synthetic kept original"]) });
    let stop = () => Response.json({ ok: false, error: "synthetic stop refusal" }, { status: 403 });
    const sent = refuseCancelling(() => stop());
    await recoverLast();
    assert.equal(jobs.has(sid), true);
    assert.equal((await outbox.chunks(sid)).length, 1);
    stop = ok;
    await recoverLast();
    assert.deepEqual(sent.filter((step) => ["discard", "stop", "transcribe"].includes(step)), ["discard", "stop", "stop"]);
    assert.equal(jobs.has(sid), false);
  });

  it("saves a normally ended recording on reload without requesting minutes", async () => {
    const sid = "demo-ended-normally";
    await outbox.putJob(directJob(sid, "chunks", 1));
    await outbox.putChunk({ sid, seq: 0, blob: new Blob(["synthetic original"]) });
    const sent = refuseCancelling(ok);
    await recoverLast();
    assert.deepEqual(sent.filter((step) => ["discard", "stop", "transcribe"].includes(step)), ["stop"]);
  });

  it("only a confirmed notice action deletes the selected key", async () => {
    const key = "demo-device-notice-404";
    const sid = "demo-gone-device-notice";
    const otherMeeting = "demo-other-meeting-device";
    const otherDevice = "demo-other-device-copy";
    await seedDeviceJob(deviceJob(key, sid), "synthetic selected original");
    const locks = fakeWebLocks();
    Object.defineProperty(navigator, "locks", { value: locks.locks, configurable: true });
    confirmAnswer = false;
    await recoverLast();
    assert.equal(noticeOf(key)?.state.kind, "gone");
    await seedDeviceJob(deviceJob(otherMeeting, "demo-other-meeting"), "synthetic other meeting");
    await seedDeviceJob(deviceJob(otherDevice, sid, "stop", "b".repeat(64)), "synthetic other device");
    await noticeAction(key, "discard");
    assert.equal(jobs.has(key), true);
    assert.equal((await outbox.chunks(key)).length, 1);
    assert.equal(noticeOf(key)?.state.kind, "gone");
    const confirmsBeforeLock = confirmCalls.length;
    locks.elsewhere.add(`enp-outbox:${key}`);
    confirmAnswer = true;
    await noticeAction(key, "discard");
    locks.elsewhere.delete(`enp-outbox:${key}`);
    assert.equal(alerts.length, 1);
    assert.equal(alerts[0]?.tone, "warn");
    assert.equal(confirmCalls.length, confirmsBeforeLock);
    assert.equal(jobs.has(key), true);
    assert.deepEqual(cleanupCalls, []);
    await noticeAction(key, "discard");
    assert.deepEqual(await savedBytes(otherMeeting), ["synthetic other meeting"]);
    assert.deepEqual(await savedBytes(otherDevice), ["synthetic other device"]);
    assert.ok(jobs.has(otherMeeting));
    assert.ok(jobs.has(otherDevice));
    assert.equal(jobs.has(key), false);
    assert.deepEqual(await savedBytes(key), []);
  });

  it("aborted atomic deletion keeps a visible retry and succeeds on retry", async () => {
    const key = "demo-device-aborted-404";
    const sid = "demo-gone-device-aborted";
    await seedDeviceJob(deviceJob(key, sid), "synthetic original after abort");
    cleanupResult = false;
    deviceNotices.set({ items: { [key]: {
      key, what: "녹음", meeting: { sid, label: "Example meeting" }, wholeAudio: null, state: { kind: "gone" },
    } } });
    confirmAnswer = true;
    await noticeAction(key, "discard");
    assert.deepEqual(cleanupCalls, [key]);
    assert.equal(jobs.has(key), true);
    assert.equal((await outbox.chunks(key)).length, 1);
    const kept = noticeOf(key);
    assert.equal(kept?.state.kind, "gone");
    assert.ok(kept && !noticeView(kept).actions.includes("retry"));
    assert.ok(kept && !noticeView(kept).actions.includes("open"));
    assert.ok(kept && noticeView(kept).actions.includes("discard"));
    assert.ok(!/지웠습니다/.test(flowStore.get().stateText));
    cleanupCalls.length = 0;
    cleanupResult = true;
    await noticeAction(key, "discard");
    assert.deepEqual(cleanupCalls, [key]);
    assert.equal(jobs.has(key), false);
    assert.equal((await outbox.chunks(key)).length, 0);
    assert.equal(noticeOf(key)?.state.kind, "done");
  });

  it("aborted stop-404 confirmation keeps the recording and a retry", async () => {
    const key = "demo-device-stop-aborted";
    const sid = "demo-gone-device-stop-aborted";
    await seedDeviceJob(deviceJob(key, sid), "synthetic stop original");
    cleanupResult = false;
    confirmAnswer = true;
    await recoverLast();
    assert.equal(stops.length, 1);
    assert.deepEqual(cleanupCalls, [key]);
    assert.equal(jobs.has(key), true);
    assert.equal((await outbox.chunks(key)).length, 1);
    const kept = noticeOf(key);
    assert.equal(kept?.state.kind, "gone");
    assert.ok(kept && !noticeView(kept).actions.includes("retry"));
    assert.ok(kept && !noticeView(kept).actions.includes("open"));
    assert.ok(kept && noticeView(kept).actions.includes("discard"));
    assert.ok(!/지웠습니다/.test(flowStore.get().stateText));
    cleanupCalls.length = 0;
    cleanupResult = true;
    await noticeAction(key, "discard");
    assert.equal(jobs.has(key), false);
    assert.equal((await outbox.chunks(key)).length, 0);
    assert.equal(noticeOf(key)?.state.kind, "done");
    confirmAnswer = false;
    await recoverLast();
    assert.equal(stops.length - 1, 0);
  });

  it("aborted non-gone discard keeps the recording and a retry", async () => {
    const key = "demo-device-retained-404";
    const sid = "demo-gone-device-retained";
    await seedDeviceJob(deviceJob(key, sid), "synthetic retained original");
    cleanupResult = false;
    deviceNotices.set({ items: { [key]: {
      key, what: "녹음", meeting: { sid, label: "Example meeting" }, wholeAudio: "chunks", state: { kind: "retained" },
    } } });
    confirmAnswer = true;
    await noticeAction(key, "discard");
    assert.deepEqual(cleanupCalls, [key]);
    assert.equal(jobs.has(key), true);
    assert.equal((await outbox.chunks(key)).length, 1);
    const kept = noticeOf(key);
    assert.notEqual(kept?.state.kind, "done");
    assert.ok(kept && !noticeView(kept).actions.includes("retry"));
    assert.ok(kept && noticeView(kept).actions.includes("discard"));
    cleanupCalls.length = 0;
    cleanupResult = true;
    await noticeAction(key, "discard");
    assert.equal(jobs.has(key), false);
    assert.equal((await outbox.chunks(key)).length, 0);
  });

  it("missing-job fallback clears stray chunks and notices", async () => {
    const key = "demo-device-missing-404";
    const sid = "demo-gone-device-missing";
    const other = "demo-device-unrelated-404";
    await seedDeviceJob(deviceJob(other, "demo-gone-device-other"), "synthetic unrelated original");
    chunks.set(chunkKey(key, 0), { sid: key, seq: 0, blob: new Blob(["synthetic stray key"]) });
    chunks.set(chunkKey(sid, 0), { sid, seq: 0, blob: new Blob(["synthetic stray session"]) });
    deviceNotices.set({ items: { [key]: {
      key, what: "녹음", meeting: { sid, label: "Example meeting" }, wholeAudio: "chunks", state: { kind: "gone" },
    } } });
    await discardGoneRecording(key);
    assert.equal((await outbox.chunks(key)).length, 0);
    assert.equal((await outbox.chunks(sid)).length, 0);
    assert.equal(noticeOf(key)?.state.kind, "done");
    assert.ok(jobs.has(other));
    assert.deepEqual(await savedBytes(other), ["synthetic unrelated original"]);
  });
});
