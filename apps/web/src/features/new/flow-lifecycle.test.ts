import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { noteStore } from "../note/note-store.ts";
import { noteInfoServers } from "../note/info-sync-fake.ts";
import { flowStore } from "./flow-store.ts";
import {
  CHUNK_STALL_TEXT, LOST_DENIED_TEXT, RECOVER_TEXT, RESTORED_TEXT, WAKE_UNSUPPORTED_TEXT, onBeforeUnload, pauseRecording, persistRecordingJob, recorderHidden, recorderVisible, resumeRecording, startRecording, stopRecording,
  tickTimer, unloadBlocked, cancelRecording, closeState,
} from "./flow.ts";
import { memoLinesOn, memoRead } from "../note/memo-sync-fake.ts";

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
  /** The device went away on its own: the track ends and listeners fire. */
  drop() { this.readyState = "ended"; (this.listeners.ended ?? []).forEach((f) => f()); }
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
  requested = 0;
  stream: FakeStream;
  constructor(stream: FakeStream) { this.stream = stream; FakeRecorder.all.push(this); }
  start() {}
  pause() { this.state = "paused"; }
  resume() { this.state = "recording"; }
  requestData() { this.requested += 1; }
  /** When set, the final partial chunk arrives a moment after stop(), like a real recorder. */
  lateFinal = false;
  stop() {
    this.state = "inactive";
    if (!this.lateFinal) { this.onstop?.(); return; }
    setTimeout(() => { this.emit("late-final"); this.onstop?.(); }, 40);
  }
  emit(text: string) { this.ondataavailable?.({ data: new Blob([text]) }); }
}

let streams: FakeStream[] = [];
let micError: Error | null = null;
let chunkSeqs: number[] = [];
let stops: Record<string, unknown>[] = [];
const wait = (ms = 20) => new Promise((r) => setTimeout(r, ms));
const events = () => (stops[0]?.mic_events ?? []) as { sec: number; kind: string; gap_sec?: number }[];

describe("recorder lifecycle safeguards", () => {
  beforeEach(async () => {
    flowStore.set(initialFlow);
    noteStore.set(structuredClone(initialNote));
    Object.assign(reg, originalReg);
    const { attachStore } = await import("./flow.ts");
    attachStore.set({ items: [] });
    streams = [];
    micError = null;
    chunkSeqs = [];
    stops = [];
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
      mediaDevices: { getUserMedia: async () => {
        if (micError) throw micError;
        const s = new FakeStream();
        streams.push(s);
        return s;
      } },
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: FakeRecorder });
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: mock.fn(async () => {}) };
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/chunk")) chunkSeqs.push(Number(u.searchParams.get("seq")));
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

  it("restarts the recorder when the mic track ends and keeps counting chunks from where it was", async () => {
    await startRecording();
    FakeRecorder.all[0].emit("c0");
    FakeRecorder.all[0].emit("c1");
    streams[0].track.drop();
    await wait();
    assert.equal(FakeRecorder.all.length, 2, "a new recorder takes over");
    assert.equal(streams.length, 2, "the mic was acquired again");
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(flowStore.get().stateText, "녹음 중", "the recovery warning clears");
    assert.equal(flowStore.get().recNotice, RESTORED_TEXT);
    FakeRecorder.all[1].emit("c2");
    await wait();
    assert.deepEqual(chunkSeqs.sort(), [0, 1, 2]);
    await stopRecording();
    assert.equal(stops.length, 1, "the same recording is finished once");
    assert.deepEqual(events().filter((e) => e.kind === "restarted"), [{ sec: 2, kind: "restarted" }]);
  });

  it("takes the old recorder's late final chunk before the new recorder's first chunk", async () => {
    await startRecording();
    FakeRecorder.all[0].emit("c0");
    FakeRecorder.all[0].lateFinal = true;
    streams[0].track.drop();
    await wait(5);
    assert.equal(FakeRecorder.all.length, 1, "the new recorder waits for the old one to finish");
    await wait(150);
    assert.equal(FakeRecorder.all.length, 2);
    FakeRecorder.all[1].emit("n0");
    FakeRecorder.all[0].emit("too-late");  // detached: must not be taken
    await wait();
    assert.deepEqual(chunkSeqs.sort(), [0, 1, 2], "old final chunk is seq 1, new recorder starts at seq 2");
  });

  it("counts normal recording time in full even though real chunks run a little over a second", async () => {
    const realNow = Date.now;
    let now = 1700000000000;
    Date.now = () => now;
    try {
      await startRecording();
      for (let i = 0; i < 20; i++) {
        now += 1050;
        FakeRecorder.all[0].emit(`c${i}`);
        tickTimer(now);
      }
      assert.ok(Math.abs(flowStore.get().elapsedSec - 21) < 0.01, `got ${flowStore.get().elapsedSec}`);
    } finally {
      Date.now = realNow;
    }
  });

  it("restarts when the recorder stops by itself, and shows the warning while the mic is unavailable", async () => {
    await startRecording();
    FakeRecorder.all[0].emit("c0");
    micError = Object.assign(new Error("gone"), { name: "NotFoundError" });
    FakeRecorder.all[0].stop();  // stopped without the user pressing stop
    await wait();
    assert.equal(flowStore.get().stateText, RECOVER_TEXT);
    assert.equal(flowStore.get().isRecording, true);
    micError = null;
    await wait(1200);  // the retry backoff is 1s
    assert.equal(FakeRecorder.all.length, 2);
    assert.equal(flowStore.get().stateText, "녹음 중");
  });

  it("finishes the recording through the normal stop when the mic permission is gone", async () => {
    await startRecording();
    FakeRecorder.all[0].emit("c0");
    micError = Object.assign(new Error("denied"), { name: "NotAllowedError" });
    streams[0].track.drop();
    for (let i = 0; i < 100 && stops.length === 0; i++) await wait();
    assert.equal(stops.length, 1, "stop is sent so the server never waits for a seal");
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(flowStore.get().recNotice, LOST_DENIED_TEXT);
    assert.deepEqual(events().filter((e) => e.kind === "lost"), [{ sec: 1, kind: "lost" }]);
    assert.equal(stops[0].chunk_produced, 1);
  });

  it("records a suspended event after a long timer gap and restarts a dead recorder", async () => {
    const realNow = Date.now;
    let now = 1700000000000;
    Date.now = () => now;
    try {
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      now += 400;
      tickTimer(now);
      now += 30000;       // the device slept
      FakeRecorder.all[0].state = "inactive";
      streams[0].track.readyState = "ended";
      tickTimer(now);
      await wait();
      assert.equal(FakeRecorder.all.length, 2, "the health check found the recorder dead and restarted it");
      await stopRecording();
      const suspended = events().find((e) => e.kind === "suspended");
      assert.equal(suspended?.gap_sec, 30);
      assert.ok(events().some((e) => e.kind === "restarted"));
    } finally {
      Date.now = realNow;
    }
  });

  it("does not restart a healthy recorder after a gap, and notes no sleep while chunks kept flowing", async () => {
    const realNow = Date.now;
    let now = 1700000000000;
    Date.now = () => now;
    try {
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      now += 6000;  // a throttled timer; audio kept arriving
      FakeRecorder.all[0].emit("c1");
      tickTimer(now);
      await wait();
      assert.equal(FakeRecorder.all.length, 1);
      await stopRecording();
      assert.ok(!events().some((e) => e.kind === "suspended" || e.kind === "restarted"));
    } finally {
      Date.now = realNow;
    }
  });

  it("notes a sleep but keeps a live recorder when it wakes (no false restart)", async () => {
    const realNow = Date.now;
    let now = 1700000000000;
    Date.now = () => now;
    try {
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      now += 20000;  // asleep: no chunks, no timer
      tickTimer(now);
      await wait();
      assert.equal(FakeRecorder.all.length, 1, "a live recorder is not restarted just for waking");
      assert.notEqual(flowStore.get().stateText, RECOVER_TEXT);
      await stopRecording();
      assert.equal(events().find((e) => e.kind === "suspended")?.gap_sec, 20);
      assert.ok(!events().some((e) => e.kind === "restarted"));
    } finally {
      Date.now = realNow;
    }
  });

  it("pauses without a stall warning or recovery, freezes the clock, and resumes on the same recorder", async () => {
    const realNow = Date.now;
    let now = 1700000000000;
    Date.now = () => now;
    try {
      await startRecording();
      now += 1000;
      FakeRecorder.all[0].emit("c0");
      tickTimer(now);
      const before = flowStore.get().elapsedSec;
      pauseRecording();
      assert.equal(FakeRecorder.all[0].state, "paused");
      assert.equal(flowStore.get().paused, true);
      now += 40 * 60 * 1000;  // far past the stall (3 s) and recovery (8 s) limits
      tickTimer(now);
      assert.notEqual(flowStore.get().stateText, CHUNK_STALL_TEXT, "no stall warning while paused");
      assert.equal(FakeRecorder.all.length, 1, "no recovery restart while paused");
      assert.equal(flowStore.get().elapsedSec, before, "the clock is frozen");
      resumeRecording();
      assert.equal(FakeRecorder.all[0].state, "recording");
      assert.equal(flowStore.get().paused, false);
      assert.equal(flowStore.get().stateText, "녹음 중");
      now += 2000;
      FakeRecorder.all[0].emit("c1");
      tickTimer(now);
      const after = flowStore.get().elapsedSec;
      assert.ok(Math.abs(after - (before + 2)) < 0.01, `paused time is not counted (before ${before}, after ${after})`);
      await stopRecording();
      assert.ok(!events().some((e) => e.kind === "suspended" || e.kind === "restarted"));
    } finally {
      Date.now = realNow;
    }
  });

  it("stopping while paused ends the pause", async () => {
    await startRecording();
    FakeRecorder.all[0].emit("c0");
    pauseRecording();
    await stopRecording();
    assert.equal(flowStore.get().paused, false);
    assert.equal(flowStore.get().isRecording, false);
  });

  it("gives up after restarts that never produce a chunk", async () => {
    await startRecording();
    FakeRecorder.all[0].emit("c0");
    for (let i = 0; i < 6 && flowStore.get().isRecording; i++) {
      streams[streams.length - 1].track.drop();
      await wait();
    }
    for (let i = 0; i < 100 && stops.length === 0; i++) await wait();
    assert.equal(stops.length, 1);
    assert.ok(events().some((e) => e.kind === "lost"));
  });

  it("restarts a recorder that stays silent past the stall warning", async () => {
    const realNow = Date.now;
    let now = 1700000000000;
    Date.now = () => now;
    try {
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      now += 4000;
      tickTimer(now);
      assert.equal(FakeRecorder.all.length, 1, "only warned so far");
      now += 5000;
      tickTimer(now);
      await wait();
      assert.equal(FakeRecorder.all.length, 2);
      assert.equal(flowStore.get().stateText, "녹음 중");
    } finally {
      Date.now = realNow;
    }
  });

  it("holds a sign-out while a cancelled recording is not yet kept as cancelled", async () => {
    await startRecording();
    FakeRecorder.all[0].emit("c0");
    const cancelled = cancelRecording();
    assert.equal(closeState(), "recording");
    await cancelled;
    assert.equal(closeState(), "free");
  });

  it("holds a sign-out when a cancelled recording could not be stored as cancelled", async () => {
    const { outbox } = await import("../../lib/outbox.ts");
    mock.method(outbox, "putJob", async () => undefined);
    let answer!: () => void;
    const answered = new Promise<void>((resolve) => { answer = resolve; });
    const fetched = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (url.includes("/discard")) await answered;
      return fetched(url, init);
    });
    await startRecording();
    const cancelled = cancelRecording();
    await wait();
    assert.equal(closeState(), "unstored");
    answer();
    await cancelled;
  });

  it("asks before the window closes only while recording or while chunks are unsent", async () => {
    const e = { prevented: 0, returnValue: undefined as unknown, preventDefault() { this.prevented += 1; } };
    onBeforeUnload(e);
    assert.equal(e.prevented, 0);
    assert.equal(unloadBlocked(), false);
    await startRecording();
    assert.equal(unloadBlocked(), true);
    onBeforeUnload(e);
    assert.equal(e.prevented, 1);
    assert.equal(e.returnValue, "");
    persistRecordingJob();
    assert.equal(FakeRecorder.all[0].requested, 1, "pagehide flushes the last audio into the saved job");
    FakeRecorder.all[0].emit("c0");
    await stopRecording();
    for (let i = 0; i < 100 && unloadBlocked(); i++) await wait();
    assert.equal(unloadBlocked(), false);
    const after = { prevented: 0, returnValue: undefined as unknown, preventDefault() { this.prevented += 1; } };
    onBeforeUnload(after);
    assert.equal(after.prevented, 0);
  });

  for (const sidInStart of [true, false]) {
    it(`identifies the cloud meeting promptly ${sidInStart ? "from start" : "from status"}`, async () => {
      const { forgetIntake } = await import("../../lib/intake.ts");
      localStorage.setItem("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "k1", expiresAt: 4102444800, record: true }));
      const sid = "synthetic-cloud-start";
      let sealed = false;
      let lookups = 0;
      let accepted = false;
      let acceptStart!: (response: Response) => void;
      const startReply = new Promise<Response>((resolve) => { acceptStart = resolve; });
      mock.restoreAll();
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const u = new URL(url, "http://localhost");
        if (u.hostname !== "intake.example") return Response.json({ ok: true });
        if (init?.method === "PUT" && u.pathname.endsWith("/start")) {
          accepted = true;
          return startReply;
        }
        if (init?.method === "POST" && u.pathname.endsWith("/seal")) sealed = true;
        if (init?.method === "GET") {
          lookups++;
          return Response.json({ ok: true, session_id: sid, done: sealed });
        }
        return Response.json({ ok: true });
      });
      try {
        await startRecording();
        for (let i = 0; i < 10 && !accepted; i++) await wait();
        assert.ok(accepted, "the browser sent the cloud start request");
        assert.equal(lookups, 0, "the browser waits for start to be accepted before looking up its session");
        acceptStart(Response.json({ ok: true, ...(sidInStart ? { session_id: sid } : {}) }));
        for (let i = 0; i < 20 && flowStore.get().recordingSourceSid !== sid; i++) await wait();
        assert.equal(flowStore.get().recordingSourceSid, sid, "the browser binds the session while recording");
        assert.equal(lookups, sidInStart ? 0 : 1);
      } finally {
        acceptStart(Response.json({ ok: true }));
        await stopRecording();
        forgetIntake();
      }
    });
  }

  it("cloud relay: a dropout continues the same item and a lost permission still seals it", async () => {
    const { forgetIntake } = await import("../../lib/intake.ts");
    localStorage.setItem("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "k1", expiresAt: 4102444800, record: true }));
    const parts: number[] = [];
    type Seal = { parts: number; meta: { produced: number; after: string } };
    let seal = null as Seal | null;
    mock.restoreAll();
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.hostname === "intake.example") {
        const path = u.pathname.replace("/intake/v1/items/", "");
        const m = path.match(/\/parts\/(\d+)$/);
        if (init?.method === "PUT" && m) parts.push(Number(m[1]));
        if (init?.method === "PUT" && path.endsWith("/parts")) {
          const bytes = new Uint8Array(await new Blob([init.body as Blob]).arrayBuffer());
          for (let o = 0; o < bytes.length;) {
            const view = new DataView(bytes.buffer, o);
            parts.push(view.getUint32(0));
            o += 8 + view.getUint32(4);
          }
        }
        if (init?.method === "POST" && path.endsWith("/seal")) seal = JSON.parse(init.body as string);
        return Response.json({ ok: true, parts: [], ...(seal && (!init?.method || init.method === "GET") ? { done: true, session_id: "cloud-life" } : {}) });
      }
      return Response.json({ ok: true });
    });
    try {
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      FakeRecorder.all[0].emit("c1");
      streams[0].track.drop();
      await wait();
      FakeRecorder.all[1].emit("c2");
      micError = Object.assign(new Error("denied"), { name: "NotAllowedError" });
      streams[1].track.drop();
      for (let i = 0; i < 100 && !seal; i++) await wait(50);
      assert.ok(seal, "the item is sealed so the server does not wait forever");
      assert.equal(flowStore.get().isRecording, false);
      assert.equal(seal.parts, 3);
      assert.equal(seal.meta.produced, 3);
      assert.deepEqual(parts.sort(), [0, 1, 2], "the sequence continued across the restart");
      assert.equal(flowStore.get().recNotice, LOST_DENIED_TEXT);
    } finally {
      forgetIntake();
    }
  });

  async function cloudFinish(editAfterFinish: (ids: { first: string; tail: string }) => void) {
    const { forgetIntake } = await import("../../lib/intake.ts");
    const { deviceNotices } = await import("./device-notices.ts");
    const { bindLocal, noteMemo, setNoteInfo } = await import("../note/note-store.ts");
    const { clearLocalNote, readLocalNote } = await import("../note/local-note.ts");
    localStorage.setItem("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "k1", expiresAt: 4102444800, record: true }));
    let sealed = false;
    let taken = false;
    let firstId = "";
    const infos = noteInfoServers();
    mock.restoreAll();
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.hostname === "intake.example") {
        if (init?.method === "POST" && u.pathname.endsWith("/seal")) sealed = true;
        const done = sealed && taken && (!init?.method || init.method === "GET");
        return Response.json({ ok: true, parts: [], ...(done ? { done: true, session_id: "cloud-finished" } : {}) });
      }
      if (u.pathname === "/api/meetings/inputs") {
        const sid = u.searchParams.get("session_id") ?? "";
        if (u.searchParams.get("part") === "info") return Response.json({ ok: true, ...infos.inputs(sid) });
        serverMemo ??= [{ id: firstId, text: "synthetic memo line" }, { id: "peer", text: "peer line" }];
        return Response.json({ ok: true, memo_blocks: serverMemo, ...memoRead(serverMemo), ...infos.inputs(sid) });
      }
      if (u.pathname === "/api/meetings/memo") {
        const body = JSON.parse(init?.body as string);
        const saved = infos.memo(body);
        if (saved) return Response.json(saved);
        memoPosts.push(body);
        if (body.memo_lines) {
          const out = memoLinesOn(serverMemo ?? [{ id: firstId, text: "synthetic memo line" }, { id: "peer", text: "peer line" }], body);
          serverMemo = out.blocks;
          return Response.json(out.data, { status: out.status });
        }
      }
      return Response.json({ ok: true, session: { note_revision: "" } });
    });
    const memoPosts: { session_id: string }[] = [];
    let serverMemo = null as { id: string; text: string }[] | null;
    const open = mock.fn(async (..._args: unknown[]) => {});
    reg.past = { ...reg.past, openDetail: open };
    // 회의 서버가 가져가기를 기다리는 재시도(untilSent)는 화면 복귀 신호를 듣는다.
    Object.defineProperty(globalThis, "document", { configurable: true,
      value: { hidden: false, addEventListener: () => {}, removeEventListener: () => {} } });
    try {
      clearLocalNote();
      await bindLocal();
      setNoteInfo({ title: "Synthetic finished meeting" });
      firstId = noteStore.get().blocks[0].id;
      noteMemo.updateText(firstId, "synthetic memo line");
      const tail = noteMemo.split(firstId)!;
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      void stopRecording();
      for (let i = 0; i < 100 && !sealed; i++) await wait(50);
      for (let i = 0; i < 100 && Object.keys(deviceNotices.get().items).length === 0; i++) await wait(20);
      assert.equal(noteStore.get().info.title, "Synthetic finished meeting", "the note stays on screen after finishing");
      editAfterFinish({ first: firstId, tail });
      assert.equal(Object.values(deviceNotices.get().items)[0].state.kind, "cloud-wait");
      assert.equal(flowStore.get().ring, null, "the finished upload no longer spins in the status line");
      assert.ok(!flowStore.get().stateText.includes("켜 두세요"), "the status line no longer asks to keep the screen on");
      assert.equal(memoPosts.length, 0, "nothing is written to a meeting the server has not taken yet");
      taken = true;
      for (let i = 0; i < 100 && memoPosts.length === 0; i++) await wait(50);
      for (let i = 0; i < 100 && open.mock.calls.length === 0; i++) await wait(20);
      assert.ok(open.mock.calls.every((c) => c.arguments[0] === "cloud-finished"), "only that meeting is opened");
      return { memoPosts, serverMemo: (serverMemo ?? []).map((b) => b.text), opened: open.mock.calls.length, localLeft: readLocalNote() };
    } finally {
      forgetIntake();
      clearLocalNote();
      delete (globalThis as { document?: unknown }).document;
    }
  }

  it("cloud finish keeps the note editable until the server takes it, merges a line added after finishing, then opens that meeting", async () => {
    const { noteMemo } = await import("../note/note-store.ts");
    const result = await cloudFinish(({ tail }) => {
      const added = noteMemo.split(tail)!;
      noteMemo.updateText(added, "added after finishing");
    });
    assert.ok(result.opened > 0, "the meeting opens");
    assert.ok(result.memoPosts.length > 0 && result.memoPosts.every((p) => p.session_id === "cloud-finished"));
    assert.deepEqual(result.serverMemo.sort(), ["added after finishing", "peer line", "synthetic memo line"],
      "the later line is merged and the peer's line is kept");
    assert.equal(result.localLeft, null, "the local note is gone once the meeting has it");
  });

  it("cloud finish merges a first line typed into the empty last line that was open when recording started", async () => {
    const { noteMemo } = await import("../note/note-store.ts");
    const result = await cloudFinish(({ tail }) => noteMemo.updateText(tail, "typed into the open last line"));
    assert.deepEqual(result.serverMemo.sort(), ["peer line", "synthetic memo line", "typed into the open last line"]);
  });

  for (const requirePress of [false, true]) {
    it(`cloud finish without a press promises no minutes (require_press=${requirePress})`, async () => {
      const { deviceNotices, noticeView } = await import("./device-notices.ts");
      const { optionsStore } = await import("../note/options.ts");
      optionsStore.set({ authorListing: { voice: ["gemini"], choices: [], require_press: requirePress } });
      flowStore.set({ shortConfirmSec: 0 });
      try {
        let body = "";
        await cloudFinish(() => { body = noticeView(Object.values(deviceNotices.get().items)[0]).body; });
        assert.equal(body.includes("회의록을 만듭니다"), false, body);
        for (let i = 0; i < 50 && !flowStore.get().stateText.includes("목록에서 이 회의를 열어 회의록을 만들어 주세요"); i++) await wait(20);
        assert.ok(flowStore.get().stateText.includes("목록에서 이 회의를 열어 회의록을 만들어 주세요"), flowStore.get().stateText);
      } finally {
        optionsStore.set({ authorListing: null });
      }
    });
  }

  it("reload: a sealed cloud recording checks handoff without resending retained chunks", async () => {
    const { outbox } = await import("../../lib/outbox.ts");
    const { forgetIntake } = await import("../../lib/intake.ts");
    const { recoverLast } = await import("./flow.ts");
    const saved = { key: "sealed-resume-185", origin: "recording" as const, step: "chunks" as const,
      sid: null, produced: 2, elapsedSec: 120, stopBody: {}, forceShort: false, extraPaths: [], attachments: [],
      cloudStart: { title: "Synthetic sealed recording" }, cloudSealed: true, cloudAfter: "stop" as const, updatedAt: 1 };
    const reads = mock.method(outbox, "chunks", async () => [{ sid: saved.key, seq: 0, blob: new Blob(["synthetic retained original"]) }]);
    const dropped = mock.method(outbox, "delJob", async () => {});
    mock.method(outbox, "jobs", async () => [saved]);
    mock.method(outbox, "putJob", async () => {});
    mock.method(outbox, "delChunks", async () => {});
    const writes: string[] = [];
    mock.method(globalThis, "fetch", async (_url: string, init?: RequestInit) => {
      if (init?.method && init.method !== "GET") {
        writes.push(init.method);
        return Response.json({ ok: false, block: "sealed" }, { status: 409 });
      }
      return Response.json({ ok: true, sealed: true, done: true, session_id: "sealed-server-session" });
    });
    localStorage.setItem("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "test-key", expiresAt: 4102444800, record: true }));
    try {
      await recoverLast();
      assert.equal(reads.mock.callCount(), 0, "sealed originals are kept for recovery, never requeued");
      assert.deepEqual(writes, []);
      assert.equal(dropped.mock.callCount(), 1, "release the copy only after confirmed handoff");
    } finally { forgetIntake(); }
  });

  async function checkAcceptedMinutesHandoff(devicePrincipal?: string) {
    const { outbox } = await import("../../lib/outbox.ts");
    const { forgetIntake, sha256Hex } = await import("../../lib/intake.ts");
    const { recoverLast } = await import("./flow.ts");
    const { pastStore } = await import("../past/past-store.ts");
    const sid = devicePrincipal ? "handoff-device-session" : "handoff-server-session";
    const jobId = devicePrincipal ? "handoff-device-job" : "handoff-job";
    const previousView = pastStore.get().viewSid;
    pastStore.set({ viewSid: sid });
    const saved = { key: devicePrincipal ? "handoff-device-recording" : "handoff-recording",
      origin: "recording" as const, step: "chunks" as const, ...(devicePrincipal ? { devicePrincipal } : {}),
      sid, produced: 1, elapsedSec: 120, stopBody: {}, forceShort: false, extraPaths: [], attachments: [],
      cloudStart: {}, cloudSealed: true, cloudAfter: "transcribe" as const, updatedAt: 1 };
    mock.method(outbox, "jobs", async () => [saved]);
    const { deviceNotices, minutesHandoff } = await import("./device-notices.ts");
    let receivedDuringCleanup = false;
    let released = false;
    const release = () => {
      receivedDuringCleanup = minutesHandoff(deviceNotices.get().items, sid)?.state.kind === "minutes-requested";
      released = true;
    };
    mock.method(outbox, "delJob", async () => { release(); });
    mock.method(outbox, "delChunks", async () => {});
    mock.method(outbox, "putJob", async () => {});
    const blob = new Blob(["synthetic retained original"]);
    if (devicePrincipal) {
      mock.method(outbox, "chunkInventory", async () => [{ sid: saved.key, seq: 0, blob }]);
      mock.method(outbox, "clearRecording", async (key: string) => {
        assert.equal(key, saved.key);
        release();
        return true;
      });
    }
    let deviceVerified = false;
    let observed = "";
    let recoveryReads = 0;
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url, "http://localhost");
      if (u.hostname === "intake.example") {
        if (released) throw new TypeError("intake offline");
        return Response.json({ ok: true, sealed: true, done: true, session_id: sid });
      }
      if (u.pathname.endsWith("/recovery/status") && u.searchParams.get("session_id") === sid) {
        recoveryReads++;
        return Response.json(recoveryReads < 3 ? { ok: true } : { ok: true, reason_code: "active_job", job_id: jobId });
      }
      if (u.pathname === "/api/meetings/job") {
        observed = u.searchParams.get("job_id") ?? "";
        return Response.json({ ok: true, job: { session_id: sid, stage: "simulated" } });
      }
      if (u.searchParams.has("device_receipts")) {
        deviceVerified = u.searchParams.get("verify") === "1";
        return Response.json({ ok: true, complete: true, receipts: { "0": { len: blob.size, sha: await sha256Hex(blob) } } });
      }
      const transcribeStatus = recoveryReads < 2 ? "transcribing" : "completed";
      return Response.json({ ok: true, session: { session_id: sid,
        ...(devicePrincipal ? { status: "completed" } : {}), transcribe_status: transcribeStatus } });
    });
    localStorage.setItem("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "test-key", expiresAt: 4102444800, record: true }));
    try {
      await recoverLast();
      for (let i = 0; i < 25 && !observed; i++) await wait(20);
      assert.equal(observed, jobId);
      assert.equal(deviceVerified, Boolean(devicePrincipal));
      assert.ok(receivedDuringCleanup);
      assert.equal(minutesHandoff(deviceNotices.get().items, sid), undefined);
    } finally {
      pastStore.set({ viewSid: previousView });
      forgetIntake();
    }
  }

  it("follows the accepted minutes job when intake becomes unavailable after confirming handoff", async () => {
    await checkAcceptedMinutesHandoff();
  });

  it("keeps the minutes request visible through cleanup of a verified device copy", async () => {
    await checkAcceptedMinutesHandoff("a".repeat(64));
  });

  describe("pause signalling", () => {
    type Seen = { url: string; method: string; body: string };
    let seen: Seen[] = [];
    let pauseStatus = 200;
    let pauseDelay = 0;
    let cloudSealed = false;
    const pausesOf = (rows: Seen[]) => rows.filter((r) => r.url.endsWith("/pause")).map((r) => (JSON.parse(r.body) as { paused: boolean }).paused);

    beforeEach(() => {
      seen = [];
      pauseStatus = 200;
      pauseDelay = 0;
      cloudSealed = false;
      mock.restoreAll();
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const u = new URL(url, "http://localhost");
        const body = typeof init?.body === "string" ? init.body : "";
        seen.push({ url: u.hostname === "intake.example" ? u.pathname : u.pathname + u.search, method: init?.method ?? "GET", body });
        if (u.pathname.endsWith("/pause")) {
          if (pauseDelay) await wait(pauseDelay);
          return Response.json({ ok: pauseStatus === 200 }, { status: pauseStatus });
        }
        if (u.pathname.endsWith("/seal") && init?.method === "POST") cloudSealed = true;
        if (u.hostname === "intake.example" && (!init?.method || init.method === "GET") && cloudSealed) return Response.json({ ok: true, done: true, session_id: "cloud-pause-life" });
        if (u.pathname.endsWith("/stop")) { stops.push(JSON.parse(body)); return Response.json({ ok: true }); }
        if (u.pathname.endsWith("/start")) return Response.json({ ok: true, session_id: "recording-life" });
        return Response.json({ ok: true, parts: [] });
      });
    });

    it("direct: tells the server about pause and resume, in order, even when toggled quickly", async () => {
      pauseDelay = 15;
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      pauseRecording();
      resumeRecording();  // the first request is still in flight
      pauseRecording();
      resumeRecording();
      await wait(120);
      const sent = pausesOf(seen);
      assert.ok(sent.length >= 1 && sent.length <= 3, `coalesced: ${sent}`);
      assert.equal(sent[sent.length - 1], false, "the last wish wins");
      assert.ok(sent.every((v, i) => i === 0 || v !== sent[i - 1]), "never two equal in a row, never reordered");
      const row = seen.find((r) => r.url.includes("/api/meetings/pause"));
      assert.equal(row?.method, "POST");
      assert.deepEqual(JSON.parse(row!.body).session_id, "recording-life");
      pauseRecording();
      await wait(40);
      assert.equal(pausesOf(seen).pop(), true);
      await stopRecording();
    });

    it("direct: a refusal (old server) is quiet and the recording goes on", async () => {
      pauseStatus = 404;
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      pauseRecording();
      await wait(40);
      assert.equal(pausesOf(seen).length, 1, "not retried");
      assert.equal(flowStore.get().paused, true);
      assert.equal(flowStore.get().stateText, "일시정지 중");
      resumeRecording();
      await wait(40);
      assert.equal(pausesOf(seen).length, 1, "nothing is sent for a state the server never had");
      assert.equal(flowStore.get().isRecording, true);
    });

    it("direct: a connection failure is retried until it gets through without touching the status line", async () => {
      let failures = 1;
      Object.defineProperty(globalThis, "document", { configurable: true, value: {
        hidden: false, addEventListener: () => {}, removeEventListener: () => {},
      } });  // untilSent's wait listens for the tab coming back
      mock.restoreAll();
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        const u = new URL(url, "http://localhost");
        if (u.pathname.endsWith("/pause")) {
          seen.push({ url: u.pathname, method: "POST", body: init?.body as string });
          if (failures-- > 0) throw new TypeError("offline");
          return Response.json({ ok: true });
        }
        if (u.pathname.endsWith("/start")) return Response.json({ ok: true, session_id: "recording-life" });
        if (u.pathname.endsWith("/stop")) { stops.push(JSON.parse(init?.body as string)); return Response.json({ ok: true }); }
        return Response.json({ ok: true });
      });
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      pauseRecording();
      await wait(60);  // the test window's timers fire at once, so the retry follows immediately
      Reflect.deleteProperty(globalThis, "document");
      assert.equal(pausesOf(seen).length, 2);
      assert.equal(flowStore.get().stateText, "일시정지 중");
    });

    it("direct: a pause send stuck for one recording never carries the next recording's pause", async () => {
      let starts = 0;
      mock.restoreAll();
      mock.method(globalThis, "fetch", (url: string, init?: RequestInit) => {
        const u = new URL(url, "http://localhost");
        const body = typeof init?.body === "string" ? init.body : "";
        if (u.pathname.endsWith("/pause")) {
          seen.push({ url: u.pathname, method: "POST", body });
          if (JSON.parse(body).session_id === "rec-a") return new Promise<Response>(() => {});  // never answers
          return Promise.resolve(Response.json({ ok: true }));
        }
        if (u.pathname.endsWith("/start")) return Promise.resolve(Response.json({ ok: true, session_id: ++starts === 1 ? "rec-a" : "rec-b" }));
        if (u.pathname.endsWith("/stop")) { stops.push(JSON.parse(body)); return Promise.resolve(Response.json({ ok: true })); }
        return Promise.resolve(Response.json({ ok: true }));
      });
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      pauseRecording();
      await wait(30);
      await stopRecording();
      FakeRecorder.all = [];
      await startRecording();
      FakeRecorder.all[0].emit("c0");
      pauseRecording();
      await wait(40);
      const bodies = seen.map((r) => JSON.parse(r.body) as { session_id: string; paused: boolean });
      assert.deepEqual(bodies.filter((b) => b.session_id === "rec-b"), [{ session_id: "rec-b", paused: true }]);
      assert.deepEqual(bodies.filter((b) => b.session_id === "rec-a"), [{ session_id: "rec-a", paused: true }], "the stuck one stays on its own recording");
    });

    it("reload: a recording that was paused when the window closed is finished like an interrupted one", async () => {
      const { outbox } = await import("../../lib/outbox.ts");
      const { forgetIntake } = await import("../../lib/intake.ts");
      const { recoverLast } = await import("./flow.ts");
      const base = {
        origin: "recording" as const, step: "recording" as const, produced: 3, elapsedSec: 42, stopBody: {}, forceShort: false,
        extraPaths: [], attachments: [], updatedAt: 1, paused: true,
      };
      const run = async (job: Record<string, unknown>) => {
        mock.method(outbox, "jobs", async () => [job]);
        mock.method(outbox, "putJob", async () => {});
        mock.method(outbox, "delJob", async () => {});
        mock.method(outbox, "chunks", async () => []);
        mock.method(outbox, "delChunks", async () => {});
        await recoverLast();
        for (let i = 0; i < 100 && !seen.some((r) => r.url.endsWith("/seal") || r.url.endsWith("/stop")); i++) await wait(20);
      };
      try {
        // Cloud: the Worker's pause mark is cleared first, then the item is sealed as stop-only (interrupted).
        localStorage.setItem("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "k1", expiresAt: 4102444800, record: true }));
        await run({ ...base, key: "cloud-item-0001", sid: null, cloudStart: { title: "Demo" }, bytes: 10 });
        const order = seen.filter((r) => r.url.endsWith("/pause") || r.url.endsWith("/seal"));
        assert.deepEqual(order.map((r) => (r.url.endsWith("/seal") ? "seal" : String(JSON.parse(r.body).paused))), ["false", "seal"]);
        const seal = JSON.parse(seen.find((r) => r.url.endsWith("/seal"))!.body);
        assert.equal(seal.meta.after, "stop", "interrupted: archived, no minutes");

        // Direct: finished through the normal stop, which ends the pause on the server; with the recorded length (paused time excluded).
        seen = [];
        mock.restoreAll();
        mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
          const u = new URL(url, "http://localhost");
          const body = typeof init?.body === "string" ? init.body : "";
          seen.push({ url: u.pathname, method: init?.method ?? "GET", body });
          return Response.json({ ok: true });
        });
        await run({ ...base, key: "rec-direct", sid: "rec-direct" });
        const stop = JSON.parse(seen.find((r) => r.url.endsWith("/stop"))!.body);
        assert.equal(stop.duration_seconds, 42, "the recorded length, which excludes paused time");
        assert.ok(!seen.some((r) => r.url.endsWith("/pause")), "the stop itself ends a direct pause");
      } finally {
        forgetIntake();
      }
    });

    it("keeps the paused state in the saved job and the 4h limit counts recorded time only", async () => {
      const { outbox } = await import("../../lib/outbox.ts");
      const saved: boolean[] = [];
      mock.method(outbox, "putJob", async (j: { paused?: boolean }) => { saved.push(!!j.paused); });
      const realNow = Date.now;
      let now = 1700000000000;
      Date.now = () => now;
      try {
        await startRecording();
        now += 1000;
        FakeRecorder.all[0].emit("c0");
        pauseRecording();
        assert.equal(saved[saved.length - 1], true, "a reload after this sees a paused job");
        now += 5 * 3600 * 1000;  // longer than the server's 4h limit, but all of it paused
        tickTimer(now);
        await wait();
        assert.equal(flowStore.get().isRecording, true, "paused time does not trigger the 4h auto-stop");
        assert.equal(stops.length, 0);
        resumeRecording();
        assert.equal(saved[saved.length - 1], false);
        now += 1000;
        FakeRecorder.all[0].emit("c1");
        tickTimer(now);
        await wait();
        assert.equal(flowStore.get().isRecording, true);
      } finally {
        Date.now = realNow;
      }
    });

    it("cloud: the pause mark goes to the Worker and is cleared before the seal; an old Worker's 405 is quiet", async () => {
      const { forgetIntake } = await import("../../lib/intake.ts");
      localStorage.setItem("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "k1", expiresAt: 4102444800, record: true }));
      try {
        await startRecording();
        FakeRecorder.all[0].emit("c0");
        pauseRecording();
        await wait(40);
        const mark = seen.find((r) => r.url.endsWith("/pause"));
        assert.equal(mark?.method, "PUT");
        assert.ok(mark?.url.startsWith("/intake/v1/items/"));
        assert.deepEqual(JSON.parse(mark!.body), { paused: true });
        assert.ok(!seen.some((r) => r.url.includes("/api/meetings/pause")), "a cloud recording never calls the server");
        await stopRecording();
        for (let i = 0; i < 100 && !seen.some((r) => r.url.endsWith("/seal")); i++) await wait(20);
        const order = seen.filter((r) => r.url.endsWith("/pause") || r.url.endsWith("/seal"));
        assert.deepEqual(order.map((r) => (r.url.endsWith("/seal") ? "seal" : String(JSON.parse(r.body).paused))), ["true", "false", "seal"]);

        // An old Worker answers 405 to the pause route: nothing breaks, the seal still goes out.
        seen = [];
        pauseStatus = 405;
        stops = [];
        FakeRecorder.all = [];
        await startRecording();
        FakeRecorder.all[0].emit("c0");
        pauseRecording();
        await wait(40);
        assert.equal(flowStore.get().isRecording, true);
        await stopRecording();
        for (let i = 0; i < 100 && !seen.some((r) => r.url.endsWith("/seal")); i++) await wait(20);
        assert.ok(seen.some((r) => r.url.endsWith("/seal")));
      } finally {
        forgetIntake();
      }
    });
  });

  describe("screen-off safeguards (#313)", () => {
    it("warns in the recorder when the screen wake lock is not available", async () => {
      const { statusBarModel } = await import("./note-view.ts");
      await startRecording();
      await wait();
      assert.equal(flowStore.get().wakeUnsupported, true, "no wakeLock in this browser");
      const m = statusBarModel(flowStore.get());
      assert.ok(m.messages.some((x) => x.key === "wake" && x.text === WAKE_UNSUPPORTED_TEXT));
      assert.equal(m.tone, "warn");
    });

    it("does not warn when the screen wake lock is granted", async () => {
      const nav = globalThis.navigator as unknown as Record<string, unknown>;
      nav.wakeLock = { request: async () => ({ release: async () => {} }) };
      await startRecording();
      await wait();
      assert.equal(flowStore.get().wakeUnsupported, false);
    });

    it("on return a dead recorder is reconnected; the screen-off time goes only to the meeting record", async () => {
      const realNow = Date.now;
      let now = 1700000000000;
      Date.now = () => now;
      try {
        await startRecording();
        FakeRecorder.all[0].emit("c0");
        recorderHidden(now);
        now += 12000;  // screen off: no chunks, no timer
        FakeRecorder.all[0].state = "inactive";
        streams[0].track.readyState = "ended";
        recorderVisible(now);
        await wait();
        assert.equal(flowStore.get().isRecording, true, "the meeting is not ended");
        assert.equal(stops.length, 0, "no stop was sent");
        assert.equal(FakeRecorder.all.length, 2, "a new recorder takes over on return");
        assert.equal(flowStore.get().recNotice, RESTORED_TEXT, "only the real reconnection is announced");
        FakeRecorder.all[1].emit("c1");
        await wait();
        assert.deepEqual(chunkSeqs.sort(), [0, 1]);
        await stopRecording();
        assert.equal(events().find((e) => e.kind === "hidden")?.gap_sec, 12, "the device notes how long the screen was off");
        assert.equal(events().at(-1)?.kind, "end", "the stop carries the pause-free wall clock for the server");
        assert.ok((events().at(-1)?.sec ?? 0) >= 12);
        assert.ok(!events().some((e) => e.kind === "gap" || e.kind === "gapcheck"), "the gap verdict is the server's, from the received audio");
        assert.ok(!events().some((e) => e.kind === "suspended"));
      } finally {
        Date.now = realNow;
      }
    });

    it("does not judge on return: a silent live recorder is caught by the stall check instead", async () => {
      const realNow = Date.now;
      let now = 1700000000000;
      Date.now = () => now;
      try {
        await startRecording();
        recorderHidden(now);
        now += 1000;
        FakeRecorder.all[0].emit("early");
        now += 20000;
        recorderVisible(now);
        await wait();
        assert.equal(flowStore.get().recNotice, "");
        assert.notEqual(flowStore.get().stateText, CHUNK_STALL_TEXT, "the burst of buffered chunks gets its grace period");
        now += 4000;
        tickTimer(now);
        assert.equal(flowStore.get().stateText, CHUNK_STALL_TEXT);
        assert.equal(flowStore.get().isRecording, true);
      } finally { Date.now = realNow; }
    });

    it("buffered chunks that arrive after return are not counted as lost time", async () => {
      const realNow = Date.now;
      let now = 1700000000000;
      Date.now = () => now;
      try {
        await startRecording();
        FakeRecorder.all[0].emit("c0");
        recorderHidden(now);
        now += 12000;
        recorderVisible(now);
        for (let i = 1; i <= 12; i++) FakeRecorder.all[0].emit(`late${i}`);  // iOS hands over what it kept recording
        now += 1000;
        tickTimer(now);
        assert.ok(flowStore.get().elapsedSec >= 12, "the screen-off time stays on the recording clock");
        now += 10000;
        for (let i = 13; i <= 23; i++) FakeRecorder.all[0].emit(`c${i}`);
        tickTimer(now);
        await stopRecording();
        assert.deepEqual(events().filter((e) => e.kind === "hidden").map((e) => e.gap_sec), [12]);
        assert.ok(!events().some((e) => e.kind === "gap" || e.kind === "gapcheck" || e.kind === "suspended"));
      } finally { Date.now = realNow; }
    });

    it("a timer that wakes before the return signal does not judge the hidden time as sleep or a stall", async () => {
      const realNow = Date.now;
      let now = 1700000000000;
      Date.now = () => now;
      try {
        await startRecording();
        FakeRecorder.all[0].emit("c0");
        recorderHidden(now);
        now += 12000;
        tickTimer(now);  // iOS: the interval fires before visibilitychange
        for (let i = 1; i <= 12; i++) FakeRecorder.all[0].emit(`b${i}`);
        recorderVisible(now);
        tickTimer(now + 500);
        assert.equal(FakeRecorder.all.length, 1, "the live recorder is not restarted");
        assert.ok(flowStore.get().elapsedSec >= 12, "the hidden time is not cut from the clock");
        await stopRecording();
        assert.ok(!events().some((e) => e.kind === "suspended"));
      } finally { Date.now = realNow; }
    });

    it("says nothing and keeps the recorder when audio kept flowing while hidden", async () => {
      const realNow = Date.now;
      let now = 1700000000000;
      Date.now = () => now;
      try {
        await startRecording();
        FakeRecorder.all[0].emit("c0");
        recorderHidden(now);
        now += 12000;
        FakeRecorder.all[0].emit("c1");  // audio kept arriving with the screen off
        recorderVisible(now);
        await wait();
        assert.equal(FakeRecorder.all.length, 1, "a live recorder is not restarted");
        assert.ok(!/화면이 꺼진 동안/.test(flowStore.get().recNotice));
        assert.equal(flowStore.get().isRecording, true);
      } finally {
        Date.now = realNow;
      }
    });
  });
});
