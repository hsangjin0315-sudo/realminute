import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { bindNote, noteStore } from "../note/note-store.ts";
import { clearLocalNote } from "../note/local-note.ts";
import { pastStore } from "../past/past-store.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, newMeeting, onFileChosen, onShortMake, showUploadShortGate, uploadAndMake } from "./flow.ts";
import { isShortConfirmUiAvailable, setShortConfirmUiAvailable, shortRecordingChoice } from "../../lib/attachment-submission.ts";
import { onShortGateMake, onShortKeep } from "./flow.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const initialPast = structuredClone(pastStore.get());
const originalReg = { ...reg };
const originalFetch = globalThis.fetch;
const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
const originalNavigator = Object.getOwnPropertyDescriptor(globalThis, "navigator");
const originalDocument = Object.getOwnPropertyDescriptor(globalThis, "document");
const originalLocalStorage = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
const originalSessionStorage = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");

async function waitShortChoice() {
  for (let i = 0; i < 60 && !shortRecordingChoice.get().pending; i++) await new Promise((r) => setImmediate(r));
  const pending = shortRecordingChoice.get().pending;
  assert.ok(pending);
  return pending;
}

async function settleTicks(n = 30) {
  for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r));
}

beforeEach(() => {
  flowStore.set(initialFlow);
  noteStore.set(structuredClone(initialNote));
  pastStore.set(structuredClone(initialPast));
  clearLocalNote();
  attachStore.set({ items: [] });
  Object.assign(reg, originalReg);
  const storage = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (k: string) => storage.get(k) ?? null,
    setItem: (k: string, v: string) => { storage.set(k, v); },
    removeItem: (k: string) => { storage.delete(k); },
  } });
  Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
    getItem: (k: string) => storage.get(k) ?? null,
    setItem: (k: string, v: string) => { storage.set(k, v); },
    removeItem: (k: string) => { storage.delete(k); },
  } });
  (globalThis as Record<string, unknown>).window = {
    setTimeout: (fn: () => void) => setTimeout(fn, 0),
    clearTimeout: (t: unknown) => clearTimeout(t as never),
    setInterval: () => 0,
    clearInterval: () => {},
  };
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
    onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) },
  } });
  Object.defineProperty(globalThis, "document", { configurable: true, value: {
    body: {},
    activeElement: {},
    getElementById: () => null,
    querySelector: () => null,
    addEventListener: () => {},
    removeEventListener: () => {},
  } });
  reg.past = {
    ...reg.past, refreshSessions: async () => {}, openDetail: mock.fn(async () => {}),
    openLocal: async () => { pastStore.set({ viewSid: null, localView: true }); },
  };
  reg.wsPast = {
    sid: () => null, bind: () => {},
    reveal: mock.fn(), hide: () => {}, onStageChange: () => {},
    refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
  } as never;
  reg.flow = { adoptJob: () => {} } as never;
  setShortConfirmUiAvailable(false);
});

afterEach(async () => {
  shortRecordingChoice.get().pending?.choose(false);
  setShortConfirmUiAvailable(false);
  onFileChosen(null);
  mock.restoreAll();
  Object.assign(reg, originalReg);
  globalThis.fetch = originalFetch;
  if (originalWindow) Object.defineProperty(globalThis, "window", originalWindow);
  else Reflect.deleteProperty(globalThis, "window");
  if (originalNavigator) Object.defineProperty(globalThis, "navigator", originalNavigator);
  else Reflect.deleteProperty(globalThis, "navigator");
  if (originalDocument === undefined) Reflect.deleteProperty(globalThis, "document");
  else (globalThis as Record<string, unknown>).document = originalDocument;
  if (originalLocalStorage) Object.defineProperty(globalThis, "localStorage", originalLocalStorage);
  else Reflect.deleteProperty(globalThis, "localStorage");
  if (originalSessionStorage) Object.defineProperty(globalThis, "sessionStorage", originalSessionStorage);
  else Reflect.deleteProperty(globalThis, "sessionStorage");
  await bindNote(null, []);
  clearLocalNote();
});

describe("short recordings share one in-app confirmation", () => {
  it("one click on the visible gate reaches the server error and permits another recording", async () => {
    const transcribe: Record<string, unknown>[] = [];
    let arrived!: () => void;
    const requested = new Promise<void>((resolve) => { arrived = resolve; });
    let release!: () => void;
    const response = new Promise<void>((resolve) => { release = resolve; });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (String(url).includes("/transcribe")) {
        transcribe.push(JSON.parse(String(init?.body)));
        arrived();
        await response;
        return Response.json({ ok: false, block: "test-blocked", error: "Synthetic host blocks transcription" }, { status: 400 });
      }
      return Response.json({ ok: true });
    });
    setShortConfirmUiAvailable(true);
    flowStore.set({ mode: "short-gate", shortOrigin: "recording", shortDurationSec: 5, recordingSid: "synthetic-first" });
    const task = onShortGateMake();
    await requested;
    await onShortGateMake();
    assert.equal(shortRecordingChoice.get().pending, null);
    assert.equal(transcribe.length, 1);
    assert.equal(transcribe[0].force_short, true);
    release();
    await task;
    assert.equal(flowStore.get().mode, "error");
    assert.match(flowStore.get().stateText, /작업을 시작하지 못했습니다.*Synthetic host blocks transcription/);
    assert.equal(flowStore.get().recordingSid, "synthetic-first");
    flowStore.set({ mode: "short-gate", shortOrigin: "recording", recordingSid: "synthetic-second" });
    await onShortGateMake();
    assert.equal(transcribe.length, 2);
    assert.equal(transcribe[1].session_id, "synthetic-second");
    assert.equal(transcribe[1].force_short, true);
    assert.equal(shortRecordingChoice.get().pending, null);
  });

  it("one upload-gate click creates once without opening a second confirmation", async () => {
    const transcribe: Record<string, unknown>[] = [];
    let uploads = 0;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/upload")) { uploads++; return Response.json({ ok: true, session_id: "synthetic-upload" }); }
      if (path.endsWith("/transcribe")) {
        transcribe.push(JSON.parse(String(init?.body)));
        return Response.json({ ok: true, job_id: "synthetic-upload-job" });
      }
      if (path.endsWith("/job")) return Response.json({ ok: true, job: { session_id: "synthetic-upload", stage: "awaiting_answer", result: {} } });
      return Response.json({ ok: true });
    });
    await newMeeting();
    const file = new File(["synthetic audio"], "short.wav", { type: "audio/wav" });
    onFileChosen(file);
    showUploadShortGate(5);
    setShortConfirmUiAvailable(true);
    await Promise.all([onShortGateMake(), onShortGateMake()]);
    assert.equal(uploads, 1);
    assert.equal(transcribe.length, 1);
    assert.equal(transcribe[0].force_short, true);
    assert.equal(shortRecordingChoice.get().pending, null);
  });

  it("the visible gate accepts the document request without a duplicate submission", async () => {
    const store = await import("../past/past-store.ts");
    const transcribe: Record<string, unknown>[] = [];
    let arrived!: () => void;
    const requested = new Promise<void>((resolve) => { arrived = resolve; });
    let release!: () => void;
    const response = new Promise<void>((resolve) => { release = resolve; });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/session")) return Response.json({ ok: true, session: { session_id: "synthetic-shared", status: "completed" } });
      if (path.endsWith("/transcribe")) {
        transcribe.push(JSON.parse(String(init?.body)));
        if (!transcribe.at(-1)?.force_short) return Response.json({ ok: false, block: "recording-too-short" }, { status: 422 });
        arrived();
        await response;
        return Response.json({ ok: true, job_id: "synthetic-shared-job" });
      }
      return Response.json({ ok: true });
    });
    store.pastStore.set({ viewSid: "synthetic-shared", localView: false });
    flowStore.set({ mode: "short-gate", shortOrigin: "recording", recordingSid: "synthetic-shared" });
    setShortConfirmUiAvailable(true);
    const task = store.retryDetail();
    const pending = await waitShortChoice();
    assert.equal(pending.sessionId, "synthetic-shared");
    await onShortGateMake();
    await requested;
    await onShortGateMake();
    pending.choose(true);
    assert.equal(transcribe.length, 2);
    assert.equal(shortRecordingChoice.get().pending, null);
    release();
    await task;
    assert.equal(transcribe.length, 2);
    assert.deepEqual(transcribe[1], { ...transcribe[0], force_short: true });
    assert.equal(store.pastStore.get().detailError, "");
  });

  it("keeping the gate cancels the document request and ignores its saved callback", async () => {
    const store = await import("../past/past-store.ts");
    const paths: string[] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      paths.push(path);
      if (path.endsWith("/session")) return Response.json({ ok: true, session: { session_id: "synthetic-kept", status: "completed" } });
      if (path.endsWith("/transcribe")) return Response.json({ ok: false, block: "recording-too-short" }, { status: 422 });
      return Response.json({ ok: true });
    });
    store.pastStore.set({ viewSid: "synthetic-kept", localView: false });
    flowStore.set({ mode: "short-gate", shortOrigin: "recording", recordingSid: "synthetic-kept" });
    const note = structuredClone(noteStore.get());
    setShortConfirmUiAvailable(true);
    const task = store.retryDetail();
    const pending = await waitShortChoice();
    onShortKeep();
    pending.choose(true);
    await task;
    assert.equal(paths.filter((path) => path.endsWith("/transcribe")).length, 1);
    assert.equal(paths.some((path) => path.endsWith("/delete") || path.endsWith("/discard")), false);
    assert.equal(flowStore.get().recordingSid, "synthetic-kept");
    assert.equal(flowStore.get().mode, "idle");
    assert.deepEqual(noteStore.get(), note);
    assert.match(store.pastStore.get().detailError, /보관/);
    assert.equal(shortRecordingChoice.get().pending, null);
  });

  it("a recording change while confirming never applies consent to the next gate", async () => {
    const requests: string[] = [];
    mock.method(globalThis, "fetch", async (url: string) => { requests.push(String(url)); return Response.json({ ok: true }); });
    flowStore.set({ mode: "short-gate", shortOrigin: "recording", recordingSid: "synthetic-old" });
    setShortConfirmUiAvailable(true);
    const task = onShortMake();
    const pending = await waitShortChoice();
    flowStore.set({ recordingSid: "synthetic-next", stateText: "Next recording" });
    pending.choose(true);
    await task;
    assert.deepEqual(requests, []);
    assert.equal(flowStore.get().recordingSid, "synthetic-next");
    assert.equal(flowStore.get().stateText, "Next recording");
  });

  it("replacing an upload while confirming cannot upload the previous file", async () => {
    const uploads: string[] = [];
    mock.method(globalThis, "fetch", async (url: string) => { uploads.push(String(url)); return Response.json({ ok: true }); });
    onFileChosen(new File(["first synthetic audio"], "first.wav", { type: "audio/wav" }));
    showUploadShortGate(5);
    setShortConfirmUiAvailable(true);
    const task = uploadAndMake({ force_short: true });
    const pending = await waitShortChoice();
    const nextFile = new File(["next synthetic audio"], "next.wav", { type: "audio/wav" });
    onFileChosen(nextFile);
    showUploadShortGate(5);
    pending.choose(true);
    await task;
    assert.deepEqual(uploads, []);
    assert.equal(flowStore.get().selectedFile, nextFile);
    assert.equal(flowStore.get().mode, "short-gate");
  });

  it("the dock recording gate asks the shared dialog before creating", async () => {
    const transcribe: Record<string, unknown>[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/transcribe")) {
        transcribe.push(JSON.parse(String(init?.body)));
        return Response.json({ ok: true, job_id: "job-short-gate" });
      }
      if (path.endsWith("/job")) {
        return Response.json({ ok: true, job: { session_id: "synthetic-gate", stage: "awaiting_answer", result: {} } });
      }
      return Response.json({ ok: true });
    });
    flowStore.set({ mode: "short-gate", shortOrigin: "recording", shortDurationSec: 4, recordingSid: "synthetic-gate" });
    setShortConfirmUiAvailable(true);
    const task = onShortMake();
    const pending = await waitShortChoice();
    await settleTicks();
    assert.equal(transcribe.length, 0);
    assert.equal(isShortConfirmUiAvailable(), true);
    pending.choose(true);
    await task;
    assert.equal(transcribe.length, 1);
    assert.equal(transcribe[0].force_short, true);
    assert.equal(transcribe[0].session_id, "synthetic-gate");
    assert.equal(shortRecordingChoice.get().pending, null);
  });

  it("leaving the shared dialog keeps the short gate without creating", async () => {
    let transcribes = 0;
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(String(url), "http://localhost").pathname;
      if (path.endsWith("/transcribe")) transcribes++;
      if (path.endsWith("/job")) {
        return Response.json({ ok: true, job: { session_id: "synthetic-gate", stage: "awaiting_answer", result: {} } });
      }
      return Response.json({ ok: true });
    });
    flowStore.set({ mode: "short-gate", shortOrigin: "recording", shortDurationSec: 4, recordingSid: "synthetic-gate" });
    setShortConfirmUiAvailable(true);
    const task = onShortMake();
    (await waitShortChoice()).choose(false);
    await task;
    assert.equal(transcribes, 0);
    assert.equal(flowStore.get().mode, "short-gate");
    assert.equal(shortRecordingChoice.get().pending, null);
  });

  it("the dock upload gate asks the shared dialog before creating", async () => {
    const transcribe: Record<string, unknown>[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(String(url), "http://localhost");
      if (u.pathname.endsWith("/transcribe")) {
        transcribe.push(JSON.parse(String(init?.body)));
        return Response.json({ ok: true, job_id: "job-short-upload" });
      }
      if (u.pathname.endsWith("/job")) {
        return Response.json({ ok: true, job: { session_id: "meeting-up", stage: "awaiting_answer", result: {} } });
      }
      if (u.pathname.endsWith("/upload")) return Response.json({ ok: true, session_id: "meeting-up" });
      return Response.json({ ok: true });
    });
    await newMeeting();
    onFileChosen(new File(["synthetic audio"], "short.wav", { type: "audio/wav" }));
    showUploadShortGate(4);
    setShortConfirmUiAvailable(true);
    const task = uploadAndMake({ force_short: true });
    const pending = await waitShortChoice();
    await settleTicks();
    assert.equal(transcribe.length, 0);
    pending.choose(true);
    await task;
    assert.equal(transcribe.length, 1);
    assert.equal(transcribe[0].force_short, true);
    assert.equal(shortRecordingChoice.get().pending, null);
  });

  it("the document minutes button asks the same shared dialog without native prompts", async () => {
    const store = await import("../past/past-store.ts");
    let confirms = 0;
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      ...(globalThis as Record<string, unknown>).window as Record<string, unknown>,
      confirm: () => { confirms++; return false; },
    } });
    const transcribe: Record<string, unknown>[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(String(url), "http://localhost");
      if (u.pathname === "/api/meetings/session") {
        return Response.json({ ok: true, session: { session_id: "s1", title: "Example s1", status: "completed", status_bucket: "active" } });
      }
      if (u.pathname.endsWith("/transcribe")) {
        transcribe.push(JSON.parse(String(init?.body)));
        return transcribe.length === 1
          ? Response.json({ ok: false, block: "recording-too-short", error: "Synthetic short recording" }, { status: 422 })
          : Response.json({ ok: true, job_id: "job-doc-short" });
      }
      return Response.json({ ok: true });
    });
    store.pastStore.set({
      selected: { session_id: "s1", title: "Example s1", status: "completed", status_bucket: "active" },
      viewSid: "s1", detailError: "", detailRetry: null,
    } as never);
    setShortConfirmUiAvailable(true);
    const task = store.retryDetail();
    const pending = await waitShortChoice();
    await settleTicks();
    assert.equal(transcribe.length, 1);
    pending.choose(true);
    await task;
    assert.equal(confirms, 0);
    assert.equal(transcribe.length, 2);
    assert.equal(transcribe[1].force_short, true);
    assert.equal(store.pastStore.get().detailError, "");
    assert.equal(shortRecordingChoice.get().pending, null);
  });
});
