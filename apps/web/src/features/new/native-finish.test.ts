import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { outbox, type OutJob } from "../../lib/outbox.ts";
import { resetNativeBridgeForTest } from "../../lib/native-bridge.ts";
import { signOutInApp } from "../../lib/logout.ts";
import { clearLocalNote, EMPTY_LOCAL_INFO } from "../note/local-note.ts";
import { noteAccount } from "../../lib/offline-shell.ts";
import { bindLocal, flushLocalNote, noteStore, setNoteInfo } from "../note/note-store.ts";
import { pullGesture } from "../past/pull-refresh.ts";
import { flowStore } from "./flow-store.ts";
import { deviceNotices } from "./device-notices.ts";
import { attachStore, cancelRecording, recoverLast, resumeNativeRecording, startRecording, stopRecording } from "./flow.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";

const KEY = "0123456789abcdef0123456789abcdef";
const KEY2 = "fedcba9876543210fedcba9876543210";
const SID = "demo-app-meeting";
const MAIN = "demo-main-meeting";
const principal = "a".repeat(64);
const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "document"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

let jobs: Map<string, OutJob>;
let log: string[];
let posts: { path: string; body: Record<string, any> }[];
let actions: Record<string, any>[];
let claim: Record<string, unknown>;
let saveFails: boolean;
let finishedEvent: () => void;
let storage: Map<string, string>;
let startKey: string;
let liveState: Record<string, unknown> | null;
let answerFor: ((body: Record<string, any>) => Record<string, unknown> | null) | null;

const uploaded = { ok: true, state: "uploaded", sessionId: SID, chunkTotal: 90, durationSeconds: 90 };
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(check: () => boolean) {
  for (let i = 0; i < 400 && !check(); i += 1) await sleep(5);
  assert.ok(check(), "flow did not reach the expected checkpoint");
}
const sentTo = (path: string) => posts.filter((p) => p.path.endsWith(path));

beforeEach(() => {
  flowStore.set(structuredClone(initialFlow));
  noteStore.set(structuredClone(initialNote));
  deviceNotices.set({ items: {} });
  attachStore.set({ items: [] });
  Object.assign(reg, originalReg);
  reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {}, openLocal: async () => {}, showsLocal: () => false };
  jobs = new Map(); log = []; posts = []; actions = []; claim = { ...uploaded }; saveFails = false;
  startKey = KEY; liveState = null; answerFor = null;

  const events = new EventTarget();
  const dispatch = (detail: unknown) => events.dispatchEvent(new CustomEvent("realminute-native-reply", { detail }));
  finishedEvent = () => { dispatch({ event: "recordingFinished", payload: { ok: true, saved: true, reachedLimit: true } }); };
  const answer = (body: Record<string, any>): Record<string, unknown> => {
    const custom = answerFor?.(body);
    if (custom) return custom;
    if (body.action === "getRecordingState" && liveState) return liveState;
    switch (body.action) {
      case "getCapabilities": return { ok: true, serverOrigin: "https://demo.example", features: ["recording", "serverSegmentUpload", "recordingState", "recordingDiscard", "webFinish", "logout"] };
      case "syncAccount": return { ok: true, scoped: true };
      case "startRecording": return { ok: true, recordingKey: startKey };
      case "claimRecording": return claim;
      default: return { ok: true, saved: true, active: false };
    }
  };
  storage = new Map([["realminute:device-recording-principal", principal]]);
  const values: Record<(typeof globals)[number], unknown> = {
    window: {
      location: { origin: "https://demo.example" },
      setTimeout: (fn: () => void, ms: number) => setTimeout(fn, ms >= 5000 ? 100 : 0), clearTimeout,
      setInterval: () => 0, clearInterval: () => {},
      addEventListener: events.addEventListener.bind(events), removeEventListener: events.removeEventListener.bind(events),
      webkit: { messageHandlers: { realminuteNative: { postMessage(body: Record<string, any>) {
        actions.push(body);
        log.push(body.action);
        queueMicrotask(() => dispatch({ id: body.id, payload: answer(body) }));
      } } } },
    },
    navigator: { onLine: true, locks: fakeWebLocks().locks, mediaDevices: {} },
    localStorage: {
      getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); }, get length() { return storage.size; }, key: (i: number) => [...storage.keys()][i] ?? null,
    },
    document: { activeElement: null, addEventListener: () => {}, removeEventListener: () => {}, querySelector: () => null },
  };
  for (const key of globals) Object.defineProperty(globalThis, key, { configurable: true, value: values[key] });
  clearLocalNote();

  mock.method(outbox, "ok", async () => true);
  mock.method(outbox, "putJob", async (j: OutJob) => {
    if (saveFails) return undefined;
    jobs.set(j.key, structuredClone(j));
    return j.key;
  });
  mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); return undefined; });
  mock.method(outbox, "delChunks", async () => undefined);
  mock.method(outbox, "jobs", async () => structuredClone([...jobs.values()]));
  mock.method(outbox, "others", async () => []);
  mock.method(outbox, "empty", async () => jobs.size === 0);
  mock.method(outbox, "chunks", async () => []);
  mock.method(outbox, "chunkInventory", async () => []);
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url, "http://localhost").pathname;
    if (path.endsWith("/device-profile")) return Response.json({ principal });
    if (init?.method === "POST") {
      posts.push({ path, body: typeof init.body === "string" ? JSON.parse(init.body) : {} });
      log.push(path.split("/").at(-1)!);
    }
    if (path.endsWith("/stop")) return Response.json({ ok: true, session: { session_id: SID, status: "completed" } });
    if (path.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
    return Response.json({ ok: true, sessions: [] });
  });
});

afterEach(async () => {
  await sleep(20);
  mock.restoreAll();
  resetNativeBridgeForTest();
  Object.assign(reg, originalReg);
  globals.forEach((key, i) => {
    if (descriptors[i]) Object.defineProperty(globalThis, key, descriptors[i]!);
    else delete (globalThis as Record<string, unknown>)[key];
  });
});

async function typeNote() {
  await bindLocal();
  setNoteInfo({ title: "합성 회의", participantsText: "가상 참석자" });
  flushLocalNote();
}

describe("a recording made in the iPhone app", () => {
  it("claims the finish before stopping and sends the note with the press", async () => {
    await typeNote();
    await startRecording();
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(jobs.get(KEY)?.native?.prepared, null);

    await stopRecording(true);
    await until(() => sentTo("/transcribe").length === 1);

    const order = log.filter((a) => ["claimRecording", "stopRecording", "stop", "transcribe"].includes(a));
    assert.ok(order.indexOf("claimRecording") < order.indexOf("stopRecording"), order.join());
    assert.ok(order.indexOf("stop") < order.indexOf("transcribe"), order.join());
    const [{ body }] = sentTo("/stop");
    assert.equal(body.session_id, SID);
    assert.equal(body.chunk_total, 90);
    assert.equal(body.duration_seconds, 90);
    assert.equal(body.participants_text, "가상 참석자");
    assert.equal(body.title, "합성 회의");
    assert.equal(body.interrupted, undefined);
    assert.equal(body.mic_events.at(-1).kind, "end");
    assert.equal(sentTo("/transcribe")[0].body.session_id, SID);
  });

  it("saves without asking for minutes when the app ends the recording", async () => {
    await typeNote();
    await startRecording();
    finishedEvent();
    await until(() => sentTo("/stop").length === 1 && jobs.size === 0);
    assert.equal(sentTo("/stop")[0].body.interrupted, true);
    assert.equal(sentTo("/transcribe").length, 0);
  });

  it("finishes a recording found after the page reloads without asking for minutes", async () => {
    jobs.set(KEY, {
      key: KEY, origin: "recording", sid: null, step: "recording", produced: 0, elapsedSec: 0, stopBody: {},
      forceShort: false, extraPaths: [], attachments: [], updatedAt: 0, noteKey: "meeting", native: { prepared: null }, account: principal,
    });
    await recoverLast();
    await until(() => sentTo("/stop").length === 1);
    assert.equal(sentTo("/stop")[0].body.interrupted, true);
    assert.equal(sentTo("/transcribe").length, 0);
  });

  it("keeps the job and sends nothing while the app cannot upload", async () => {
    claim = { ok: true, state: "blocked", message: "서버로 올리지 못했습니다. 녹음은 이 iPhone에 남아 있습니다." };
    await startRecording();
    await stopRecording(true);
    assert.equal(sentTo("/stop").length, 0);
    assert.equal(sentTo("/transcribe").length, 0);
    assert.equal(jobs.has(KEY), true);
  });

  it("claims nothing when the job cannot be stored, so the app finishes it", async () => {
    saveFails = true;
    await startRecording();
    await stopRecording(true);
    assert.equal(log.includes("claimRecording"), false);
    assert.equal(sentTo("/stop").length, 0);
  });

  it("drops the job when the recording is cancelled", async () => {
    await startRecording();
    await cancelRecording();
    assert.equal(jobs.size, 0);
    assert.equal(sentTo("/stop").length, 0);
  });

  it("records alongside a meeting and finishes without a note or minutes", async () => {
    const { liveStore } = await import("../../lib/live.ts");
    const target = { session_id: MAIN, status: "recording", recording_source: "portal_recording", title: "합성 회의" };
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/device-profile")) return Response.json({ principal });
      if (init?.method === "POST") posts.push({ path: u.pathname, body: JSON.parse(String(init.body)) });
      if (u.pathname.endsWith("/session")) return Response.json({ ok: true, session: target });
      return Response.json({ ok: true, session: { session_id: SID, status: "completed" }, sessions: [target] });
    });
    liveStore.set({ sessions: { [MAIN]: target } as never });
    await typeNote();
    await startRecording(MAIN);
    assert.equal(actions.find((a) => a.action === "startRecording")?.startFields.backup_of, MAIN);
    await stopRecording(true);
    await until(() => sentTo("/stop").length === 1);
    const [{ body }] = sentTo("/stop");
    assert.equal(body.participants_text, undefined);
    assert.equal(body.memo_blocks, undefined);
    assert.equal(sentTo("/transcribe").length, 0);
    liveStore.set({ sessions: {} });
  });

  function seedReloadedRecording(key = KEY) {
    const noteSlot = `ax-meetings-local-note:recording:${encodeURIComponent(noteAccount())}:${key}`;
    storage.set(noteSlot, JSON.stringify({
      v: 1,
      by: noteAccount(),
      draft: "d1",
      info: { ...EMPTY_LOCAL_INFO, title: "합성 회의", venue: "가상 회의실", participantsText: "가상 참석자, 녹음 중 추가" },
      blocks: [{ id: "m1", text: "녹음 중 합성 메모", clockTs: null, audioSec: 3, source: "manual", updatedTs: null }],
      sent: null,
      owner: key,
    }));
    jobs.set(key, {
      key, origin: "recording", sid: null, step: "recording", produced: 0, elapsedSec: 0, stopBody: {},
      forceShort: false, extraPaths: [], attachments: [], updatedAt: 0, noteKey: "local", native: { prepared: null }, account: principal,
    });
    liveState = { ok: true, active: true, state: "recording", startedAt: Date.now() - 90000, recordingKey: key, micSilent: false };
  }

  it("carries pre-reload notes into stop when the screen reopens during recording", async () => {
    seedReloadedRecording();
    let recording = true;
    answerFor = (body) => body.action === "claimRecording" ? (recording ? { ok: true, state: "recording" } : uploaded) : null;

    await Promise.all([resumeNativeRecording(), recoverLast()]);
    recording = false;
    await stopRecording(true);
    await until(() => sentTo("/transcribe").length === 1 && jobs.size === 0);

    const [{ body }] = sentTo("/stop");
    assert.equal(body.title, "합성 회의");
    assert.equal(body.venue, "가상 회의실");
    assert.equal(body.participants_text, "가상 참석자, 녹음 중 추가");
    assert.deepEqual(body.memo_blocks.map((b: { text: string }) => b.text), ["녹음 중 합성 메모"]);
    assert.deepEqual([...storage.keys()].filter((k) => k.startsWith("ax-meetings-local-note")), []);
  });

  it("merges post-reload edits with pre-reload notes whether local note binds before or after resume", async () => {
    seedReloadedRecording();
    let recording = true;
    answerFor = (body) => body.action === "claimRecording" ? (recording ? { ok: true, state: "recording" } : uploaded) : null;

    await bindLocal();
    await Promise.all([resumeNativeRecording(), recoverLast()]);
    assert.equal(noteStore.get().info.participantsText, "가상 참석자, 녹음 중 추가");
    setNoteInfo({ title: "다시 연 뒤 제목" });
    flushLocalNote();

    recording = false;
    await stopRecording(true);
    await until(() => sentTo("/transcribe").length === 1 && jobs.size === 0);

    const [{ body }] = sentTo("/stop");
    assert.equal(body.title, "다시 연 뒤 제목");
    assert.equal(body.venue, "가상 회의실");
    assert.equal(body.participants_text, "가상 참석자, 녹음 중 추가");
    assert.deepEqual(body.memo_blocks.map((b: { text: string }) => b.text), ["녹음 중 합성 메모"]);
    assert.deepEqual([...storage.keys()].filter((k) => k.startsWith("ax-meetings-local-note")), []);
  });

  it("keeps the first recording's note and counts intact when a second recording fails to store and stops", async () => {
    let firstClaim: Record<string, unknown> = { ok: true, state: "uploading", waiting: false };
    answerFor = (body) => body.action === "claimRecording"
      ? (body.key === KEY ? firstClaim : { ok: true, state: "uploading" })
      : null;

    await typeNote();
    await startRecording();
    void stopRecording(true);
    await until(() => jobs.get(KEY)?.step === "chunks");

    startKey = KEY2;
    await bindLocal();
    setNoteInfo({ title: "둘째 회의", participantsText: "둘째 참석자" });
    flushLocalNote();
    saveFails = true;
    await startRecording(null);
    void stopRecording(true);
    await sleep(50);

    firstClaim = uploaded;
    await until(() => sentTo("/stop").length === 1 && jobs.size === 0);
    assert.equal(sentTo("/transcribe").length, 0);
    await sleep(50);

    assert.equal(sentTo("/stop").length, 1);
    assert.equal(sentTo("/stop")[0].body.title, "합성 회의");
    assert.equal(sentTo("/stop")[0].body.participants_text, "가상 참석자");
    assert.equal(actions.some((a) => a.action === "claimRecording" && a.key === KEY2), false);
  });

  it("keeps the first recording job when a second recording fails to store and is cancelled", async () => {
    let firstClaim: Record<string, unknown> = { ok: true, state: "uploading" };
    answerFor = (body) => body.action === "claimRecording" ? firstClaim : null;

    await typeNote();
    await startRecording();
    void stopRecording(true);
    await until(() => jobs.get(KEY)?.step === "chunks");

    startKey = KEY2;
    saveFails = true;
    await startRecording(null);
    saveFails = false;
    await cancelRecording();

    assert.equal(jobs.has(KEY), true);
    assert.equal(jobs.get(KEY)?.stopBody.title, "합성 회의");
    assert.equal(jobs.get(KEY)?.stopBody.participants_text, "가상 참석자");

    firstClaim = uploaded;
    await until(() => sentTo("/stop").length === 1 && jobs.size === 0);
    assert.equal(sentTo("/transcribe").length, 0);
  });

  it("keeps the first recording job untouched when a second recording fails to store and ends on the app", async () => {
    let firstClaim: Record<string, unknown> = { ok: true, state: "uploading", waiting: false };
    answerFor = (body) => body.action === "claimRecording"
      ? (body.key === KEY ? firstClaim : { ok: true, state: "uploading" })
      : null;

    await typeNote();
    await startRecording();
    void stopRecording(true);
    await until(() => jobs.get(KEY)?.step === "chunks");

    startKey = KEY2;
    await bindLocal();
    setNoteInfo({ title: "둘째 회의", participantsText: "둘째 참석자" });
    flushLocalNote();
    saveFails = true;
    await startRecording(null);
    finishedEvent();

    firstClaim = uploaded;
    await until(() => sentTo("/stop").length === 1 && jobs.size === 0);
    assert.equal(sentTo("/transcribe").length, 0);
    await sleep(50);

    assert.equal(sentTo("/stop").length, 1);
    assert.equal(sentTo("/stop")[0].body.title, "합성 회의");
    assert.equal(sentTo("/stop")[0].body.participants_text, "가상 참석자");
    assert.equal(sentTo("/stop")[0].body.interrupted, undefined);
  });
});

describe("a second app recording whose job cannot be stored", () => {
  let firstClaim: Record<string, unknown>;

  async function firstStillUploading() {
    firstClaim = { ok: true, state: "uploading", waiting: false };
    answerFor = (body) => body.action === "claimRecording"
      ? (body.key === KEY ? firstClaim : { ok: true, state: "uploading" })
      : null;
    await typeNote();
    await startRecording();
    void stopRecording(true);
    await until(() => jobs.get(KEY)?.step === "chunks");
    startKey = KEY2;
    await bindLocal();
  }

  async function startUnstored() {
    saveFails = true;
    await startRecording(null);
    saveFails = false;
  }

  function writeSecond() {
    noteStore.set({ blocks: [{ id: "m2", text: "SECOND-memo", clockTs: null, audioSec: 3, source: "recording" as const, updatedTs: null }] });
    setNoteInfo({ title: "SECOND-title" });
    flushLocalNote();
  }

  async function finishFirst() {
    firstClaim = uploaded;
    await until(() => sentTo("/stop").length === 1 && jobs.size === 0);
    assert.equal(sentTo("/transcribe").length, 0);
    await sleep(50);
  }

  function assertSecondStaysOnDevice() {
    assert.doesNotMatch(JSON.stringify(posts), /SECOND/);
    const holding = [...storage].filter(([, text]) => text.includes("SECOND")).map(([at]) => at);
    assert.equal(holding.length, 1, holding.join());
    assert.ok(holding[0].endsWith(`:${KEY2}`), holding[0]);
    assert.match(storage.get(holding[0])!, /SECOND-title/);
  }

  const ends = { "a press": () => stopRecording(true), "a cancel": () => cancelRecording(), "the app": async () => { finishedEvent(); } };

  for (const [end, finish] of Object.entries(ends)) {
    it(`keeps its note on the device and out of the first meeting when ended by ${end}`, async () => {
      await firstStillUploading();
      await startUnstored();
      writeSecond();
      await finish();
      await finishFirst();

      assertSecondStaysOnDevice();
    });
  }

  it("keeps words typed just before it started out of the first meeting", async () => {
    await firstStillUploading();
    writeSecond();
    await startUnstored();
    await stopRecording(true);
    await finishFirst();

    assertSecondStaysOnDevice();
  });

  it("keeps the screen when the first upload finishes while it is still recording", async () => {
    await firstStillUploading();
    await startUnstored();
    await finishFirst();
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(flowStore.get().recStartDisabled, true);
    assert.equal(flowStore.get().recordingSid, null);
    assert.equal(flowStore.get().recordingSourceSid, null);
    assert.equal(noteStore.get().mode, "local");
    writeSecond();
    await stopRecording(true);
    await sleep(50);

    assertSecondStaysOnDevice();
  });

  it("keeps recording when the meeting the first recording ran alongside ends", async () => {
    const { liveStore, startLive } = await import("../../lib/live.ts");
    const target = { session_id: MAIN, status: "recording", recording_source: "portal_recording", title: "합성 회의" };
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/device-profile")) return Response.json({ principal });
      return Response.json({ ok: true, session: target, sessions: [target] });
    });
    const socket: { onmessage?: (ev: { data: string }) => void } = {};
    Object.defineProperty(globalThis, "WebSocket", { configurable: true, value: function fakeSocket() { return socket; } });
    Object.defineProperty(globalThis, "location", { configurable: true, value: new URL("https://demo.example") });
    startLive();
    liveStore.set({ sessions: { [MAIN]: target } as never });
    answerFor = (body) => body.action === "claimRecording" ? { ok: true, state: "uploading" } : null;
    await startRecording(MAIN);
    void stopRecording(true);
    await until(() => jobs.get(KEY)?.step === "chunks");
    startKey = KEY2;
    saveFails = true;
    await startRecording(null);
    const stops = actions.filter((a) => a.action === "stopRecording").length;

    socket.onmessage?.({ data: JSON.stringify({ t: "session", session: { ...target, status: "completed", stop_reason: "manual" } }) });
    await sleep(50);

    assert.equal(actions.filter((a) => a.action === "stopRecording").length, stops);
    assert.equal(flowStore.get().isRecording, true);
    answerFor = null;
    await stopRecording(true);
    await until(() => jobs.size === 0);
    liveStore.set({ sessions: {} });
  });

  it("has already taken the note from the first recording while its job is being stored", async () => {
    await firstStillUploading();
    writeSecond();
    let holdingThen: string[] = [];
    mock.method(outbox, "putJob", async (j: OutJob) => {
      if (j.key === KEY2) {
        holdingThen = [...storage].filter(([, text]) => text.includes("SECOND")).map(([at]) => at);
        return undefined;
      }
      jobs.set(j.key, structuredClone(j));
      return j.key;
    });
    await startRecording(null);
    await stopRecording(true);
    await finishFirst();

    assert.equal(holdingThen.length, 1, holdingThen.join());
    assert.ok(holdingThen[0].endsWith(`:${KEY2}`), holdingThen[0]);
  });

  it("leaves its note alone when a third recording follows", async () => {
    await firstStillUploading();
    await startUnstored();
    writeSecond();
    await stopRecording(true);
    startKey = "1".repeat(32);
    await startRecording(null);
    setNoteInfo({ title: "셋째 회의" });
    flushLocalNote();
    firstClaim = uploaded;
    answerFor = (body) => body.action === "claimRecording" ? { ...uploaded, sessionId: body.key === KEY ? SID : "demo-third" } : null;
    await stopRecording(true);
    await until(() => sentTo("/stop").length === 2 && jobs.size === 0);
    assert.deepEqual(sentTo("/transcribe").map((post) => post.body.session_id), ["demo-third"]);

    assertSecondStaysOnDevice();
  });

  it("shows its note again when the screen reopens, and keeps it out of the first meeting", async () => {
    const noteSlot = `ax-meetings-local-note:recording:${encodeURIComponent(noteAccount())}:${KEY2}`;
    storage.set(noteSlot, JSON.stringify({
      v: 1, by: noteAccount(), draft: "d2", info: { ...EMPTY_LOCAL_INFO, title: "SECOND-title" }, blocks: [], sent: null, owner: KEY2,
    }));
    jobs.set(KEY, {
      key: KEY, origin: "recording", sid: null, step: "chunks", produced: 0, elapsedSec: 9, stopBody: { title: "합성 회의" },
      forceShort: false, extraPaths: [], attachments: [], updatedAt: 0, noteKey: "local", native: { prepared: null }, account: principal,
    });
    liveState = { ok: true, active: true, state: "recording", startedAt: Date.now() - 90000, recordingKey: KEY2, micSilent: false };
    firstClaim = { ok: true, state: "uploading", waiting: false };
    answerFor = (body) => body.action === "claimRecording" ? firstClaim : null;

    await bindLocal();
    void recoverLast();
    await resumeNativeRecording();
    assert.equal(noteStore.get().info.title, "SECOND-title");
    await finishFirst();
    assert.equal(flowStore.get().recordingSourceSid, null);
    await stopRecording(true);

    assertSecondStaysOnDevice();
  });
});

describe("signing out in the app", () => {
  it("removes this phone's sign-in even when the server cannot be reached", async () => {
    mock.method(globalThis, "fetch", async () => { throw new TypeError("offline"); });
    let signedOut = 0;
    await signOutInApp({ logout: async () => { signedOut += 1; return true; } }, "demo-csrf");
    assert.equal(signedOut, 1);
  });
});

describe("pulling the meeting list", () => {
  it("refreshes only for a long enough pull that starts at the top", () => {
    const shown: boolean[] = [];
    const pull = pullGesture((armed) => shown.push(armed));
    const drag = (from: number, to: number, scrollTop = 0) => {
      pull.start(from, { scrollTop });
      pull.move(to, { scrollTop });
      return pull.end();
    };
    assert.equal(drag(10, 120), true);
    assert.equal(drag(10, 60), false);
    assert.equal(drag(10, 120, 200), false);
    assert.equal(drag(120, 10), false);
    assert.deepEqual(shown, [true, false]);
    pull.start(10, { scrollTop: 0 });
    pull.move(200, { scrollTop: 0 });
    pull.cancel();
    assert.equal(pull.end(), false);
  });
});
