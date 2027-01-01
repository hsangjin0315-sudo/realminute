import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { pastStore } from "../past/past-store.ts";
import { outbox, type OutJob } from "../../lib/outbox.ts";
import { resetNativeBridgeForTest } from "../../lib/native-bridge.ts";
import { flowStore } from "./flow-store.ts";
import { statusBarModel } from "./note-view.ts";
import { startRecording, stopRecording, attachStore } from "./flow.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";

const KEY = "0123456789abcdef0123456789abcdef";
const SID = "demo-android-meeting";
const principal = "a".repeat(64);
const initialFlow = structuredClone(flowStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "document"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

let jobs: Map<string, OutJob>;
let posts: { path: string; body: Record<string, any> }[];
let actions: Record<string, any>[];
let claim: Record<string, unknown>;
let opened: string[];
let storage: Map<string, string>;

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
async function until(check: () => boolean) {
  for (let i = 0; i < 400 && !check(); i += 1) await sleep(5);
  assert.ok(check(), `flow did not reach the expected checkpoint: ${JSON.stringify({ posts, opened, flow: flowStore.get() })}`);
}

beforeEach(() => {
  flowStore.set(structuredClone(initialFlow));
  attachStore.set({ items: [] });
  Object.assign(reg, originalReg);
  opened = [];
  reg.past = {
    ...reg.past,
    refreshSessions: async () => {},
    openDetail: async (sid: string) => { opened.push(sid); },
    openLocal: async () => {},
    showsLocal: () => false,
  };
  jobs = new Map(); posts = []; actions = [];
  claim = { ok: true, state: "recording" };

  const events = new EventTarget();
  const dispatch = (detail: unknown) => events.dispatchEvent(new CustomEvent("realminute-native-reply", { detail }));
  const answer = (body: Record<string, any>): Record<string, unknown> => {
    switch (body.action) {
      case "getCapabilities": return {
        ok: true, platform: "android", serverOrigin: "https://demo.example",
        features: ["recording", "backgroundRecording", "serverSegmentUpload", "webFinish",
          "recordingState", "recordingDiscard", "recordingUploadQueue"],
      };
      case "syncAccount": return { ok: true, scoped: true };
      case "startRecording": return { ok: true, recordingKey: KEY };
      case "claimRecording": return claim;
      case "stopRecording": return { ok: true, saved: true, recordingKey: KEY };
      default: return { ok: true };
    }
  };
  storage = new Map([["realminute:device-recording-principal", principal]]);
  const values: Record<(typeof globals)[number], unknown> = {
    window: {
      location: { origin: "https://demo.example" },
      setTimeout: (fn: () => void, ms: number) => setTimeout(fn, ms >= 5000 ? 100 : 0), clearTimeout,
      setInterval: () => 0, clearInterval: () => {},
      addEventListener: events.addEventListener.bind(events), removeEventListener: events.removeEventListener.bind(events),
      dispatchEvent: events.dispatchEvent.bind(events),
      webkit: { messageHandlers: { realminuteNative: { postMessage(body: Record<string, any>) {
        actions.push(body);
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

  mock.method(outbox, "ok", async () => true);
  mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); return j.key; });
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

describe("Android device recording upload on the web meeting screen", () => {
  it("relays upload status and opens the meeting minutes after the upload completes", async () => {
    await startRecording();
    assert.equal(flowStore.get().isRecording, true);
    const notice = statusBarModel(flowStore.get()).messages.find((m) => m.key === "notice");
    assert.ok(notice);
    assert.match(notice.text, /^이 기기에 녹음하고 있습니다\. .*마치기/);
    assert.doesNotMatch(notice.text, /iPhone/);
    assert.ok(actions.some((a) => a.action === "claimRecording" && a.key === KEY));

    const events = (globalThis as any).window;
    events.dispatchEvent(new CustomEvent("realminute-native-reply", {
      detail: { event: "segmentUploadState", payload: { state: "uploading", message: "서버에 올리는 중 · 0:10까지 서버에 있습니다.", recordingKey: KEY } },
    }));
    assert.match(flowStore.get().recNotice, /서버에 올리는 중/);
    events.dispatchEvent(new CustomEvent("realminute-native-reply", {
      detail: { event: "segmentUploadState", payload: { state: "completed", message: "서버에 저장했습니다. 회의 목록에서 확인하세요.", recordingKey: KEY } },
    }));
    assert.match(flowStore.get().recNotice, /서버에 저장했습니다/);

    claim = { ok: true, state: "uploaded", sessionId: SID, chunkTotal: 90, durationSeconds: 90 };
    pastStore.set({ viewSid: SID });
    await stopRecording(true);
    await until(() => opened.includes(SID));
    assert.equal(posts.some((p) => p.path.endsWith("/stop") && p.body.session_id === SID), true);
  });
});
