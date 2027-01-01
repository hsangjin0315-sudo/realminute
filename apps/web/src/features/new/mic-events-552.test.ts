import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import {
  recorderHidden, recorderVisible, startRecording, stopRecording, tickTimer,
} from "./flow.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

class FakeTrack {
  readyState = "live";
  listeners: Record<string, (() => void)[]> = {};
  addEventListener(ev: string, fn: () => void) { (this.listeners[ev] ??= []).push(fn); }
  removeEventListener() {}
  stop() { this.readyState = "ended"; }
}
class FakeStream {
  track = new FakeTrack();
  getTracks() { return [this.track]; }
  getAudioTracks() { return [this.track]; }
}
class FakeRecorder {
  static all: FakeRecorder[] = [];
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  stream: FakeStream;
  constructor(stream: FakeStream) { this.stream = stream; FakeRecorder.all.push(this); }
  start() {}
  pause() { this.state = "paused"; }
  resume() { this.state = "recording"; }
  stop() { this.state = "inactive"; this.onstop?.(); }
  emit(text: string) { this.ondataavailable?.({ data: new Blob([text]) }); }
}

const wait = (ms = 20) => new Promise((r) => setTimeout(r, ms));
type Seen = { url: string; method: string; body: string };
let seen: Seen[] = [];
let stops: Record<string, unknown>[] = [];
let micEventsStatus = 200;

const pauseReports = () => seen
  .filter((r) => r.url.endsWith("/api/meetings/pause") && r.body.includes("mic_events"))
  .map((r) => JSON.parse(r.body) as { session_id: string; paused?: boolean; mic_events: { sec: number; kind: string; gap_sec?: number }[] });

describe("periodic mic-event reports (#552)", () => {
  beforeEach(async () => {
    flowStore.set(initialFlow);
    noteStore.set(structuredClone(initialNote));
    Object.assign(reg, originalReg);
    const { attachStore } = await import("./flow.ts");
    attachStore.set({ items: [] });
    seen = [];
    stops = [];
    micEventsStatus = 200;
    FakeRecorder.all = [];
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0), clearTimeout, setInterval: () => 0, clearInterval,
      addEventListener: () => {}, removeEventListener: () => {},
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true,
      mediaDevices: { getUserMedia: async () => new FakeStream() },
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: FakeRecorder });
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: mock.fn(async () => {}) };
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      const body = typeof init?.body === "string" ? init.body : "";
      seen.push({ url: u.pathname, method: init?.method ?? "GET", body });
      if (u.pathname.endsWith("/pause") && body.includes("mic_events")) {
        return Response.json({ ok: micEventsStatus === 200, paused: false, mic_kept: true, mic_count: 1 },
          { status: micEventsStatus });
      }
      if (u.pathname.endsWith("/stop")) {
        stops.push(JSON.parse(init?.body as string));
        return Response.json({ ok: true });
      }
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
      if (u.pathname.endsWith("/start")) return Response.json({ ok: true, session_id: "recording-life" });
      return Response.json({ ok: true });
    });
  });
  afterEach(async () => {
    if (flowStore.get().isRecording) await stopRecording();
    mock.restoreAll();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("direct: the event list goes to the server while recording, whole each time, and the stop still carries it all", async () => {
    const realNow = Date.now;
    let now = 1700000000000;
    Date.now = () => now;
    try {
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      recorderHidden(now);
      now += 12000;
      recorderVisible(now);
      await wait();
      assert.equal(flowStore.get().isRecording, true);
      const first = pauseReports();
      assert.equal(first.length, 1, "the new event is reported at once");
      assert.equal(first[0].session_id, "recording-life");
      assert.equal(first[0].paused, undefined, "a mic-only report never touches the pause state");
      assert.deepEqual(first[0].mic_events.map((e) => [e.kind, e.gap_sec]), [["hidden", 12]]);
      // A periodic tick resends the whole list, so a lost stop still leaves the records behind.
      now += 31000;
      tickTimer(now);
      await wait();
      const periodic = pauseReports();
      assert.ok(periodic.length >= 2, `resent periodically: ${periodic.length}`);
      assert.ok(periodic.every((r) => r.mic_events.some((e) => e.kind === "hidden" && e.gap_sec === 12)),
        "every report carries the whole list");
      await stopRecording();
      assert.equal(stops.length, 1);
      const body = stops[0].mic_events as { kind: string }[];
      assert.ok(body.some((e) => e.kind === "hidden"), "the stop keeps the device gap record");
      assert.equal(body.at(-1)?.kind, "end");
    } finally {
      Date.now = realNow;
    }
  });

  it("direct: a failing report never affects the recording", async () => {
    micEventsStatus = 500;
    await startRecording();
    FakeRecorder.all[0].emit("c0");
    recorderHidden(Date.now());
    recorderVisible(Date.now() + 12000);
    await wait();
    assert.equal(flowStore.get().isRecording, true, "the recording goes on");
    assert.equal(flowStore.get().stateText, "녹음 중", "no failure reaches the status line");
    FakeRecorder.all[0].emit("c1");
    await wait();
    await stopRecording();
    assert.equal(stops.length, 1, "the stop still goes out with the full list");
    assert.ok((stops[0].mic_events as { kind: string }[]).some((e) => e.kind === "hidden"));
  });

  it("cloud: the event list goes to the Worker pause mark while recording, whole each time", async () => {
    const { forgetIntake } = await import("../../lib/intake.ts");
    localStorage.setItem("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "k1", expiresAt: 4102444800, record: true }));
    mock.restoreAll();
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      const body = typeof init?.body === "string" ? init.body : "";
      seen.push({ url: u.hostname === "intake.example" ? u.pathname : u.pathname + u.search, method: init?.method ?? "GET", body });
      if (u.hostname === "intake.example" && (!init?.method || init.method === "GET")) {
        return Response.json({ ok: true, parts: [], done: true, session_id: "cloud-session" });
      }
      return Response.json({ ok: true });
    });
    const workerReports = () => seen
      .filter((r) => r.url.startsWith("/intake/v1/items/") && r.url.endsWith("/pause") && r.body.includes("mic_events"))
      .map((r) => JSON.parse(r.body) as { paused?: boolean; mic_events: { kind: string; gap_sec?: number }[] });
    try {
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      recorderHidden(Date.now());
      recorderVisible(Date.now() + 12000);
      await wait();
      const first = workerReports();
      assert.equal(first.length, 1, "the new event reaches the Worker at once");
      assert.equal(first[0].paused, undefined, "a mic-only report never touches the pause mark");
      assert.ok(first[0].mic_events.some((e) => e.kind === "hidden" && e.gap_sec === 12));
      assert.ok(!seen.some((r) => r.url === "/api/meetings/pause"),
        "a cloud recording reports through the Worker, not the host");
      // A periodic tick resends the whole list, so a missing seal still leaves the records in the Worker.
      tickTimer(Date.now() + 60000);
      await wait();
      const periodic = workerReports();
      assert.ok(periodic.length >= 2, `resent periodically: ${periodic.length}`);
      assert.ok(periodic.every((r) => r.mic_events.some((e) => e.kind === "hidden")),
        "every report carries the whole list");
      assert.equal(flowStore.get().isRecording, true);
    } finally {
      forgetIntake();
    }
  });
});
