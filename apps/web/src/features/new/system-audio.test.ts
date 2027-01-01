import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import { liveStore } from "../../lib/live.ts";
import { recordingJoinChoice } from "../../lib/recording-join.ts";
import { reg } from "../../registry.ts";
import { pastStore } from "../past/past-store.ts";
import { flowStore } from "./flow-store.ts";
import { cancelRecording, pauseRecording, resumeRecording, startRecording, stopRecording } from "./flow.ts";
import { setPickedInput } from "./mic.ts";

class Track extends EventTarget {
  readyState = "live";
  muted = false;
  enabled = true;
  stop() { this.readyState = "ended"; }
  end() { this.stop(); this.dispatchEvent(new Event("ended")); }
}

class DisplayStream {
  readonly video = new Track();
  readonly audio = new Track();
  private videos = [this.video];
  private readonly withAudio: boolean;
  constructor(withAudio = true) { this.withAudio = withAudio; }
  getVideoTracks() { return [...this.videos]; }
  getAudioTracks() { return this.withAudio ? [this.audio] : []; }
  getTracks() { return [...this.getVideoTracks(), ...this.getAudioTracks()]; }
  removeTrack(track: Track) { this.videos = this.videos.filter((video) => video !== track); }
}

const initialFlow = structuredClone(flowStore.get());
const initialLive = structuredClone(liveStore.get());
const originalReg = { ...reg };
const keys = ["window", "navigator", "localStorage", "AudioContext", "MediaRecorder"] as const;
const descriptors = Object.getOwnPropertyDescriptors(globalThis);
const target = "synthetic-meeting";

describe("system sound recording", () => {
  let display: DisplayStream;
  let acquire: () => Promise<DisplayStream>;
  let acquireMic: () => Promise<DisplayStream>;
  let names: string[];
  let captures: DisplayStream[];
  let playbackPeak: number;
  let analyserState: "running" | "suspended";
  let clock: number;

  function elapse(ms: number) {
    for (let elapsed = 0; elapsed < ms; elapsed += 100) {
      const step = Math.min(100, ms - elapsed);
      clock += step;
      mock.timers.tick(step);
    }
  }

  beforeEach(() => {
    display = new DisplayStream();
    acquire = async () => display;
    acquireMic = async () => { throw new Error("unexpected microphone request"); };
    names = [];
    captures = [];
    playbackPeak = 0;
    analyserState = "running";
    clock = 0;
    mock.timers.enable({ apis: ["setInterval"] });
    mock.method(performance, "now", () => clock);
    flowStore.set(structuredClone(initialFlow));
    liveStore.set(structuredClone(initialLive));
    Object.assign(reg, { ...originalReg, past: { ...originalReg.past, refreshSessions: async () => {}, openDetail: async () => {} } });
    const storage = new Map<string, string>();
    const values = {
      window: { setTimeout, clearTimeout, setInterval, clearInterval, addEventListener() {} },
      localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, val: string) => storage.set(k, val), removeItem: (k: string) => storage.delete(k) },
      navigator: {
        onLine: true,
        permissions: { query: async () => { names.push("microphone permission"); return undefined; } },
        mediaDevices: {
          getDisplayMedia: (options: unknown) => {
            names.push("display picker");
            assert.deepEqual(options, { video: true, audio: true, systemAudio: "include" });
            return acquire();
          },
          getUserMedia: () => { names.push("microphone"); return acquireMic(); },
        },
      },
      AudioContext: class {
        readonly sampleRate = 48_000;
        get state() { return analyserState; }
        createMediaStreamSource() { return { connect() {} }; }
        createAnalyser() {
          return { fftSize: 0, getFloatTimeDomainData(samples: Float32Array) { samples[samples.length - 1] = playbackPeak; } };
        }
        async resume() {}
        async close() {}
      },
      MediaRecorder: class {
        state = "recording";
        onstop: (() => void) | null = null;
        constructor(stream: DisplayStream) { captures.push(stream); }
        start() {}
        pause() { this.state = "paused"; }
        resume() { this.state = "recording"; }
        stop() { this.state = "inactive"; this.onstop?.(); }
      },
    };
    for (const key of keys) Object.defineProperty(globalThis, key, { configurable: true, value: values[key] });
    setPickedInput({ kind: "system" });
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "https://realminute.example").pathname;
      names.push(path);
      if (path === "/api/meetings/session") return Response.json({ session: { session_id: target, status: "completed" } });
      if (path === "/api/meetings/start") return Response.json({ ok: true, session_id: "synthetic-audio" });
      return Response.json({ ok: true, done: true });
    });
  });

  afterEach(async () => {
    await cancelRecording();
    mock.timers.reset();
    mock.restoreAll();
    Object.assign(reg, originalReg);
    liveStore.set(structuredClone(initialLive));
    for (const key of keys) {
      const descriptor = descriptors[key];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    }
  });

  it("passes only playback audio to the recorder and releases it on stop", async () => {
    await startRecording();
    assert.equal(flowStore.get().recordingInputKind, "system", flowStore.get().stateText);
    assert.equal(display.video.readyState, "ended");
    assert.deepEqual(captures[0]?.getTracks(), [display.audio]);
    assert.equal(display.audio.readyState, "live");
    assert.ok(!names.includes("microphone permission"));
    await stopRecording();
    assert.equal(display.audio.readyState, "ended");
  });

  it("forgets the stopped desktop stream when finishing normally", async () => {
    const listeners: Array<() => void> = [];
    Object.assign(window, { realminuteDesktop: {
      systemAudio: { supported: true, mac: true },
      onReleaseCapture: (listener: () => void) => listeners.push(listener),
    } });
    await startRecording();
    const stop = mock.method(display.audio, "stop");
    await stopRecording();
    assert.equal(display.audio.readyState, "ended");
    assert.ok(listeners.length);
    for (const listener of listeners) listener();
    assert.equal(stop.mock.callCount(), 1);
  });

  it("keeps the microphone closed after sharing ends", async () => {
    await startRecording();
    assert.equal(flowStore.get().recordingInputKind, "system", flowStore.get().stateText);
    setPickedInput({ kind: "mic", deviceId: "" });
    display.audio.end();
    const fault = flowStore.get().systemAudioFeedback;
    assert.ok(fault?.kind === "fault");
    assert.equal(fault.reason, "ended");
    for (let i = 0; i < 100 && flowStore.get().recStartDisabled; i++) await new Promise((resolve) => setImmediate(resolve));
    assert.equal(flowStore.get().isRecording, false);
    assert.match(flowStore.get().recNotice, /소리 공유가 끝나/);
    assert.equal(names.filter((name) => name === "display picker").length, 1);
    assert.ok(!names.includes("microphone"));
  });

  it("uses the selected input when the browser refuses to save it", async () => {
    setPickedInput({ kind: "mic", deviceId: "" });
    mock.method(localStorage, "setItem", () => { throw new DOMException("Example quota exceeded", "QuotaExceededError"); });
    setPickedInput({ kind: "system" });
    await startRecording();
    assert.equal(flowStore.get().recordingInputKind, "system", flowStore.get().stateText);
    assert.ok(!names.includes("microphone"));
  });

  it("asks for playback audio before a backup lookup and releases it if the meeting has ended", async () => {
    const started = startRecording(target);
    assert.deepEqual(names, ["display picker"]);
    await started;
    assert.deepEqual(names, ["display picker", "/api/meetings/session"]);
    assert.equal(display.audio.readyState, "ended");
    assert.equal(display.video.readyState, "ended");
    assert.equal(flowStore.get().isRecording, false);
  });

  it("does not prompt to share when choosing the meeting note", async () => {
    liveStore.set({ sessions: { [target]: { session_id: target, status: "recording" } } });
    const started = startRecording();
    recordingJoinChoice.get().pending?.choose(target);
    await started;
    assert.deepEqual(names, []);
  });

  it("rejects a display share without audio and releases the video track", async () => {
    display = new DisplayStream(false);
    await startRecording();
    assert.equal(display.video.readyState, "ended");
    assert.deepEqual(names, ["display picker"]);
    assert.match(flowStore.get().stateText, /소리를 받지 못했습니다/);
    const fault = flowStore.get().systemAudioFeedback;
    assert.ok(fault?.kind === "fault");
    assert.equal(fault.reason, "no-audio");
  });

  it("shows that sharing ended before a pending backup lookup returns", async () => {
    let finishLookup = () => {};
    const lookup = new Promise<Response>((resolve) => {
      finishLookup = () => resolve(Response.json({ session: { session_id: target, status: "completed" } }));
    });
    let lookupStarted = () => {};
    const lookingUp = new Promise<void>((resolve) => { lookupStarted = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      assert.match(url, /\/api\/meetings\/session/);
      lookupStarted();
      return lookup;
    });
    const started = startRecording(target);
    await lookingUp;
    display.audio.end();
    const fault = flowStore.get().systemAudioFeedback;
    try {
      assert.ok(fault?.kind === "fault");
      assert.equal(fault.reason, "ended");
      assert.equal(fault.alongWith, target);
      assert.equal(flowStore.get().isRecording, false);
    } finally {
      finishLookup();
      await started;
    }
    assert.equal(display.video.readyState, "ended");
    assert.equal(captures.length, 0);
  });

  it("flags ten seconds of exact initial silence and accepts even a faint signal", async () => {
    await startRecording();
    elapse(9_900);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "initial-quiet");
    elapse(100);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "no-signal");
    assert.equal(flowStore.get().micText, "");
    playbackPeak = 1e-8;
    elapse(100);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "signal");
    playbackPeak = 0;
    elapse(100);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "signal");
    elapse(10_100);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "quiet");
    assert.equal(flowStore.get().micText, "");
    await stopRecording();
    assert.equal(flowStore.get().systemAudioFeedback, null);
  });

  it("counts neither paused time nor time with a suspended analyser", async () => {
    analyserState = "suspended";
    await startRecording();
    elapse(11_000);
    assert.equal(flowStore.get().systemAudioFeedback, null);
    analyserState = "running";
    elapse(6_100);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "initial-quiet");
    pauseRecording();
    elapse(11_000);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "initial-quiet");
    resumeRecording();
    elapse(4_000);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "initial-quiet");
    elapse(100);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "no-signal");
  });

  it("does not count a timer gap as observed silence", async () => {
    await startRecording();
    elapse(9_000);
    clock += 20_000;
    elapse(100);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "initial-quiet");
  });

  async function withAlerts(run: (shown: Array<{ title: string; body?: string }>) => Promise<void>) {
    const shown: Array<{ title: string; body?: string }> = [];
    const original = Object.getOwnPropertyDescriptor(globalThis, "Notification");
    Object.defineProperty(globalThis, "Notification", { configurable: true, value: class {
      static permission = "granted";
      constructor(title: string, options?: { body?: string }) { shown.push({ title, body: options?.body }); }
    } });
    localStorage.setItem("realminute-completion-alerts", "on");
    try {
      await run(shown);
    } finally {
      if (original) Object.defineProperty(globalThis, "Notification", original);
      else Reflect.deleteProperty(globalThis, "Notification");
    }
  }

  it("warns once shared sound has been gone for a minute, and clears when it returns", () => withAlerts(async (shown) => {
    playbackPeak = 0.2;
    await startRecording();
    elapse(100);
    playbackPeak = 0;
    elapse(59_900);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "quiet");
    assert.equal(shown.length, 0);
    elapse(200);
    assert.deepEqual(flowStore.get().systemAudioFeedback, { kind: "silent", minutes: 1 });
    elapse(60_000);
    assert.deepEqual(flowStore.get().systemAudioFeedback, { kind: "silent", minutes: 2 });
    assert.equal(shown.length, 1);
    assert.match(shown[0].body ?? "", /공유한 소리가 1분째 들어오지 않습니다/);
    playbackPeak = 0.2;
    elapse(100);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "signal");
  }));

  it("alerts for a muted microphone only after a full minute, and only once", () => withAlerts(async (shown) => {
    setPickedInput({ kind: "mic", deviceId: "" });
    acquireMic = async () => display;
    display.audio.muted = true;
    await startRecording();
    elapse(50_000);
    assert.equal(flowStore.get().micProblem, "muted");
    assert.equal(shown.length, 0);
    elapse(30_000);
    assert.equal(shown.length, 1);
    assert.match(shown[0].body ?? "", /막혀 있습니다/);
  }));

  it("does not warn for short pauses or for silence while recording is paused", async () => {
    playbackPeak = 0.2;
    await startRecording();
    elapse(100);
    for (let turn = 0; turn < 4; turn++) {
      playbackPeak = 0;
      elapse(45_000);
      playbackPeak = 0.2;
      elapse(100);
    }
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "signal");
    playbackPeak = 0;
    elapse(45_000);
    pauseRecording();
    elapse(120_000);
    resumeRecording();
    elapse(45_000);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "quiet");
  });

  it("still warns in a hidden tab where only audio chunks keep arriving", async () => {
    const recorders: Array<{ ondataavailable?: (e: { data: Blob }) => void }> = [];
    const Base = (globalThis as unknown as { MediaRecorder: new (s: DisplayStream) => object }).MediaRecorder;
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class extends Base {
      constructor(stream: DisplayStream) { super(stream); recorders.push(this); }
    } });
    playbackPeak = 0.2;
    await startRecording();
    elapse(100);
    playbackPeak = 0;
    for (let second = 0; second <= 61; second++) {
      clock += 1_000;
      recorders.at(-1)?.ondataavailable?.({ data: new Blob(["chunk"]) });
    }
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "silent");
  });

  it("keeps the microphone's own warning when a muted microphone is selected", async () => {
    setPickedInput({ kind: "mic", deviceId: "" });
    acquireMic = async () => display;
    display.audio.muted = true;
    await startRecording();
    elapse(500);
    assert.equal(flowStore.get().recordingInputKind, "mic");
    assert.equal(flowStore.get().micProblem, "muted");
    assert.equal(flowStore.get().systemAudioFeedback, null);
    assert.ok(!names.includes("display picker"));
  });

  it("reshares the original separate recording only after the short gate is handled", async () => {
    display = new DisplayStream(false);
    await startRecording();
    const fault = flowStore.get().systemAudioFeedback;
    assert.ok(fault?.kind === "fault");
    assert.equal(fault.alongWith, null);
    flowStore.set({ mode: "short-gate" });
    await startRecording(fault.alongWith, { kind: "system" });
    assert.deepEqual(names, ["display picker"]);
    assert.equal(flowStore.get().mode, "short-gate");
    flowStore.set({ mode: "idle" });
    liveStore.set({ sessions: { [target]: { session_id: target, status: "recording" } } });
    display = new DisplayStream();
    const started = startRecording(fault.alongWith, { kind: "system" });
    assert.equal(recordingJoinChoice.get().pending, null);
    await started;
    assert.equal(flowStore.get().recordingInputKind, "system");
    elapse(100);
    assert.equal(flowStore.get().systemAudioFeedback?.kind, "initial-quiet");
  });

  it("keeps the user's view when resharing finishes after they navigate away", async () => {
    const { viewSid, localView } = pastStore.get();
    const opened: string[] = [];
    Object.assign(reg, { past: { ...reg.past, openDetail: async (sid: string) => { opened.push(sid); } } });
    let finishSharing = () => {};
    const pending = new Promise<DisplayStream>((resolve) => { finishSharing = () => resolve(display); });
    acquire = () => pending;
    try {
      pastStore.set({ viewSid: target, localView: false });
      const started = startRecording(null, { kind: "system" });
      pastStore.set({ viewSid: null });
      finishSharing();
      await started;
      assert.equal(flowStore.get().recordingInputKind, "system");
      assert.deepEqual(opened, []);
    } finally {
      pastStore.set({ viewSid, localView });
    }
  });
});
