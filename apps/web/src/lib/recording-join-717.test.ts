import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../registry.ts";
import { liveStore } from "./live.ts";
import { applySession, viewersOf, type LiveSummary, type Presence } from "./live-core.ts";
import { activeBackup, joinableRecordings, recordingJoinChoice, recordingPresenceText, sameProjectRecordings } from "./recording-join.ts";
import { forgetIntake } from "./intake.ts";
import { bindLocal, bindNote, noteStore } from "../features/note/note-store.ts";
import { EMPTY_LOCAL_INFO, clearLocalNote, readLocalNote, writeLocalNote } from "../features/note/local-note.ts";
import { flowStore } from "../features/new/flow-store.ts";
import { startRecording, stopRecording } from "../features/new/flow.ts";

const portalAlpha: LiveSummary = {
  session_id: "sess-a", status: "recording", recording_source: "portal_recording",
  project: "Project Alpha", project_id: "p1", project_source: "demo",
  title: "Alpha sync", owner_name: "Kim Demo",
};
const nonportal: LiveSummary = {
  session_id: "sess-np", status: "recording", recording_source: "browser",
  project: "Project Beta", project_id: "p2", project_source: "demo",
  title: "Beta sync", owner_name: "Lee Demo",
};

describe("cross-project join candidates", () => {
  it("another project still lists the recording", () => {
    assert.deepEqual(joinableRecordings([portalAlpha], null).map((s) => s.session_id), ["sess-a"]);
    assert.deepEqual(joinableRecordings([portalAlpha], "sess-a"), []);
    assert.deepEqual(joinableRecordings([{ ...portalAlpha, status: "completed" }], null), []);
    assert.deepEqual(sameProjectRecordings([portalAlpha], { project: "Project Beta", projectId: "p2", projectSource: "demo" }), []);
  });
  it("non-portal recordings stay memo candidates", () => {
    assert.deepEqual(joinableRecordings([nonportal], null).map((s) => s.session_id), ["sess-np"]);
  });
});

describe("backup eligibility", () => {
  it("portal without an active backup can take one", () => {
    assert.equal(portalAlpha.recording_source === "portal_recording" && !activeBackup(portalAlpha), true);
  });
  it("non-portal never takes a backup", () => {
    assert.equal(nonportal.recording_source === "portal_recording" && !activeBackup(nonportal), false);
  });
  it("portal with an active backup is closed", () => {
    const taken = { ...portalAlpha, backup_sources: [{ session_id: "sess-b", status: "recording" }] };
    assert.equal(activeBackup(taken)?.session_id, "sess-b");
    assert.equal(taken.recording_source === "portal_recording" && !activeBackup(taken), false);
  });
});

describe("recorder identity", () => {
  it("owner name is the recorder", () => {
    assert.equal(recordingPresenceText(portalAlpha), "녹음 중 · Kim Demo");
  });
  it("unknown recorder stays generic", () => {
    assert.equal(recordingPresenceText({ status: "recording" }), "녹음 중");
    assert.equal(recordingPresenceText({ status: "recording", owner_name: "  " }), "녹음 중");
  });
  it("viewers never stand in for the recorder", () => {
    const viewers = viewersOf({
      online: ["Ben"],
      editing: {},
      people: [{ screen: "screen-b", who: "who-b", name: "Ben", color: 1, sid: "sess-a", field: "" }],
    }, "sess-a", "screen-a").map((p) => p.name);
    assert.deepEqual(viewers, ["Ben"]);
    assert.equal(recordingPresenceText({ status: "recording", owner_name: "  " }), "녹음 중");
  });
  it("settled states show no recording line", () => {
    assert.equal(recordingPresenceText(undefined), "");
    assert.equal(recordingPresenceText({ status: "completed", owner_name: "Kim" }), "");
    assert.equal(recordingPresenceText({ status: "recording", owner_name: "Kim", paused: true }), "");
    assert.equal(recordingPresenceText({ status: "recording", owner_name: "Kim", recording_stalled: true }), "");
    assert.equal(recordingPresenceText({ status: "recording", owner_name: "Kim", relay_sealed: true }), "");
  });
});

describe("two screens over one live hello", () => {
  it("B joins the same session from the live event", () => {
    const hello: { sessions: LiveSummary[]; presence: Presence } = {
      sessions: [{ ...portalAlpha }],
      presence: {
        online: ["Kim Demo"],
        editing: {},
        people: [{ screen: "screen-a", who: "who-a", name: "Kim Demo", color: 1, sid: "sess-a", field: "" }],
      },
    };
    let live: Record<string, LiveSummary> = {};
    for (const s of hello.sessions) live = applySession(live, s);
    assert.deepEqual(joinableRecordings(Object.values(live), null).map((s) => s.session_id), ["sess-a"]);
    assert.equal(recordingPresenceText(live["sess-a"]), "녹음 중 · Kim Demo");
  });
});

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  static current: Socket | null = null;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  constructor() { Socket.current = this; }
  send(_data: string) {}
  close() {}
  emit(message: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(message) }); }
}

class FakeRecorder {
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  start() { setTimeout(() => this.ondataavailable?.({ data: new Blob(["synthetic chunk"]) }), 0); }
  stop() { this.state = "inactive"; this.onstop?.(); }
}

const globals = ["window", "navigator", "localStorage", "document", "location", "MediaRecorder", "WebSocket",
  "HTMLTextAreaElement", "HTMLInputElement"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

describe("join flow over the live socket", () => {
  let posts: { path: string; body: Record<string, any> | null }[];
  let serverSessions: Map<string, Record<string, unknown>>;
  let deferSessionGet: Promise<void> | null = null;
  const originalReg = { ...reg };
  const tick = () => new Promise((r) => setTimeout(r, 5));

  beforeEach(async () => {
    const storage = new Map<string, string>();
    const browser: Record<string, unknown> = {
      window: {
        setTimeout: (fn: () => void, ms?: number) => ((ms ?? 0) >= 5000 ? 0 : setTimeout(fn, 0)),
        clearTimeout: (id: unknown) => clearTimeout(id as never),
        setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {}, removeEventListener: () => {},
        confirm: () => true,
      },
      navigator: { onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [], getAudioTracks: () => [] }) } },
      localStorage: {
        getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); },
        removeItem: (k: string) => { storage.delete(k); }, length: 0, key: () => null,
      },
      document: { activeElement: null, addEventListener: () => {}, removeEventListener: () => {}, visibilityState: "visible", hidden: false },
      location: { protocol: "https:", host: "realminute.example", hash: "" },
      MediaRecorder: FakeRecorder,
      WebSocket: Socket,
    };
    for (const [key, value] of Object.entries(browser)) Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
    if (!("HTMLTextAreaElement" in globalThis)) Object.defineProperty(globalThis, "HTMLTextAreaElement", { configurable: true, value: class {} });
    if (!("HTMLInputElement" in globalThis)) Object.defineProperty(globalThis, "HTMLInputElement", { configurable: true, value: class {} });
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: mock.fn(async () => {}) };
    posts = [];
    serverSessions = new Map();
    deferSessionGet = null;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      let body: Record<string, any> | null = null;
      try { body = typeof init?.body === "string" ? JSON.parse(init.body) : null; } catch { body = null; }
      if (init?.method === "POST") posts.push({ path: u.pathname, body });
      if (u.pathname === "/api/meetings/session" && init?.method !== "POST") {
        if (deferSessionGet) await deferSessionGet;
        const known = serverSessions.get(u.searchParams.get("id") ?? "");
        if (known) return Response.json({ ok: true, session: known });
        return Response.json({ ok: false, error: "회의를 찾을 수 없습니다." }, { status: 404 });
      }
      if (u.pathname.endsWith("/start")) {
        if (body?.backup_of) return Response.json({ ok: true, session_id: "demo-backup", backup_of: body.backup_of, session: { note_revision: "rev-b" } });
        return Response.json({ ok: true, session_id: "demo-own-meeting" });
      }
      if (u.pathname.endsWith("/chunk")) return Response.json({ ok: true, received: true });
      if (u.pathname.endsWith("/stop")) return Response.json({ ok: true, session: { session_id: "demo-backup", status: "completed" } });
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, job_id: "demo-job" });
      return Response.json({ ok: true });
    });
    const live = await import("./live.ts");
    live.startLive();
    Socket.current?.onopen?.();
    liveStore.set({ link: "up" });
    flowStore.set({ isRecording: false, recordingSid: null, preparedSid: null, backupOf: null });
    clearLocalNote();
    writeLocalNote({ info: EMPTY_LOCAL_INFO, blocks: [{ id: "d1", text: "my own draft line", clockTs: null, audioSec: null, source: "recording", updatedTs: null }], sent: null });
    noteStore.set({ mode: "meeting", sid: null });
    await bindLocal();
    const { attachStore } = await import("../features/new/flow.ts");
    attachStore.set({ items: [] });
  });

  afterEach(async () => {
    if (flowStore.get().isRecording) { try { await stopRecording(); } catch {} }
    await bindNote(null, []);
    clearLocalNote();
    flowStore.set({ isRecording: false, recordingSid: null, preparedSid: null, backupOf: null });
    liveStore.set({ sessions: {}, presence: { online: [], editing: {}, people: [] } });
    recordingJoinChoice.set({ pending: null });
    mock.restoreAll();
    forgetIntake();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("memo choice opens the same session and starts nothing", async () => {
    Socket.current!.emit({
      t: "hello",
      me: { id: "b", name: "B", screen: "screen-b" },
      sessions: [{ ...portalAlpha }],
      presence: { online: ["Kim Demo"], editing: {}, people: [{ screen: "screen-a", who: "who-a", name: "Kim Demo", color: 1, sid: "sess-a", field: "" }] },
    });
    await tick();
    assert.deepEqual(Object.keys(liveStore.get().sessions), ["sess-a"]);
    const started = startRecording();
    await tick();
    const pending = recordingJoinChoice.get().pending;
    assert.ok(pending, "the join dialog opens from the live event");
    assert.deepEqual(pending.meetings.map((m) => m.session_id), ["sess-a"]);
    pending.choose("sess-a");
    await started;
    assert.deepEqual((reg.past!.openDetail as any).mock.calls.at(-1).arguments, ["sess-a"]);
    assert.ok(!posts.some((p) => p.path.endsWith("/start")), "no new meeting is created");
  });

  it("backup choice on a non-portal meeting falls back to its memo", async () => {
    Socket.current!.emit({
      t: "hello",
      me: { id: "b", name: "B", screen: "screen-b" },
      sessions: [{ ...nonportal }],
      presence: { online: ["Lee Demo"], editing: {}, people: [] },
    });
    await tick();
    const started = startRecording();
    await tick();
    const pending = recordingJoinChoice.get().pending;
    assert.ok(pending);
    pending.choose({ record: "sess-np" });
    await started;
    assert.deepEqual((reg.past!.openDetail as any).mock.calls.at(-1).arguments, ["sess-np"]);
    assert.ok(!posts.some((p) => p.body?.backup_of === "sess-np"), "unsupported backup_of is never sent");
  });

  it("backup choice on a free portal meeting records along with it", async () => {
    Socket.current!.emit({
      t: "hello",
      me: { id: "b", name: "B", screen: "screen-b" },
      sessions: [{ ...portalAlpha }],
      presence: { online: ["Kim Demo"], editing: {}, people: [] },
    });
    await tick();
    const started = startRecording();
    await tick();
    const pending = recordingJoinChoice.get().pending;
    assert.ok(pending);
    pending.choose({ record: "sess-a" });
    await started;
    await tick();
    assert.equal(flowStore.get().backupOf, "sess-a");
    assert.equal(posts.find((p) => p.path.endsWith("/start"))!.body!.backup_of, "sess-a");
  });

  const helloB = (sessions: Record<string, unknown>[]) => {
    Socket.current!.emit({
      t: "hello",
      me: { id: "b", name: "B", screen: "screen-b" },
      sessions,
      presence: { online: ["Kim Demo"], editing: {}, people: [] },
    });
  };

  it("direct call to a non-portal meeting opens its memo", async () => {
    helloB([{ ...nonportal }]);
    await tick();
    await startRecording("sess-np");
    await tick();
    assert.deepEqual((reg.past!.openDetail as any).mock.calls.at(-1).arguments, ["sess-np"]);
    assert.ok(!posts.some((p) => p.body?.backup_of === "sess-np"));
    assert.equal(flowStore.get().isRecording, false);
  });

  it("direct call to an occupied portal meeting opens its memo", async () => {
    helloB([{ ...portalAlpha, backup_sources: [{ session_id: "sess-b", status: "recording" }] }]);
    await tick();
    await startRecording("sess-a");
    await tick();
    assert.deepEqual((reg.past!.openDetail as any).mock.calls.at(-1).arguments, ["sess-a"]);
    assert.ok(!posts.some((p) => p.body?.backup_of === "sess-a"));
    assert.equal(flowStore.get().isRecording, false);
  });

  it("direct call without authority reports retry and creates nothing", async () => {
    await startRecording("sess-a");
    await tick();
    assert.ok(!posts.some((p) => p.path.endsWith("/start")));
    assert.equal((reg.past!.openDetail as any).mock.calls.length, 0);
    assert.equal(flowStore.get().tone, "danger");
    assert.equal(flowStore.get().backupOf, null);
    assert.equal(readLocalNote()!.blocks[0].text, "my own draft line");
    assert.equal(flowStore.get().isRecording, false);
  });

  it("stale dialog choice after completion opens the same memo", async () => {
    helloB([{ ...portalAlpha }]);
    serverSessions.set("sess-a", { ...portalAlpha, status: "completed" });
    await tick();
    const started = startRecording();
    await tick();
    const pending = recordingJoinChoice.get().pending;
    assert.ok(pending);
    Socket.current!.emit({ t: "session", session: { ...portalAlpha, status: "completed" } });
    await tick();
    pending.choose({ record: "sess-a" });
    await started;
    await tick();
    assert.deepEqual((reg.past!.openDetail as any).mock.calls.at(-1).arguments, ["sess-a"]);
    assert.ok(!posts.some((p) => p.body?.backup_of === "sess-a"));
    assert.equal(flowStore.get().isRecording, false);
  });

  it("completion while the microphone is pending aborts to the same memo", async () => {
    helloB([{ ...portalAlpha }]);
    serverSessions.set("sess-a", { ...portalAlpha, status: "completed" });
    await tick();
    const stopMic = mock.fn();
    let releaseMic: (v: unknown) => void = () => {};
    (globalThis.navigator as any).mediaDevices.getUserMedia = () => new Promise((resolve) => { releaseMic = resolve as (v: unknown) => void; });
    const started = startRecording("sess-a");
    await tick();
    Socket.current!.emit({ t: "session", session: { ...portalAlpha, status: "completed" } });
    await tick();
    releaseMic({ getTracks: () => [{ stop: stopMic }], getAudioTracks: () => [] });
    await started;
    await tick();
    assert.deepEqual((reg.past!.openDetail as any).mock.calls.at(-1).arguments, ["sess-a"]);
    assert.ok(!posts.some((p) => p.body?.backup_of === "sess-a"));
    assert.equal(stopMic.mock.calls.length, 1);
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(flowStore.get().backupOf, null);
  });

  it("dialog choice without authority reports retry and keeps this device's note", async () => {
    helloB([{ ...portalAlpha }]);
    await tick();
    const started = startRecording();
    await tick();
    const pending = recordingJoinChoice.get().pending;
    assert.ok(pending);
    Socket.current!.emit({ t: "session", session: { ...portalAlpha, status: "completed" } });
    await tick();
    pending.choose({ record: "sess-a" });
    await started;
    await tick();
    assert.ok(!posts.some((p) => p.path.endsWith("/start")));
    assert.equal((reg.past!.openDetail as any).mock.calls.length, 0);
    assert.equal(flowStore.get().tone, "danger");
    assert.ok(flowStore.get().stateText.length > 0);
    assert.equal(readLocalNote()!.blocks[0].text, "my own draft line");
    assert.equal(flowStore.get().isRecording, false);
  });

  it("device enumeration pending while the meeting ends aborts to the same memo", async () => {
    helloB([{ ...portalAlpha }]);
    serverSessions.set("sess-a", { ...portalAlpha, status: "completed" });
    await tick();
    const stopMic = mock.fn();
    let releaseEnum: (v: unknown) => void = () => {};
    (globalThis.navigator as any).mediaDevices.getUserMedia = async () => ({ getTracks: () => [{ stop: stopMic }], getAudioTracks: () => [] });
    (globalThis.navigator as any).mediaDevices.enumerateDevices = () => new Promise((resolve) => { releaseEnum = resolve as (v: unknown) => void; });
    const started = startRecording("sess-a");
    await tick();
    Socket.current!.emit({ t: "session", session: { ...portalAlpha, status: "completed" } });
    await tick();
    releaseEnum([]);
    await started;
    await tick();
    assert.deepEqual((reg.past!.openDetail as any).mock.calls.at(-1).arguments, ["sess-a"]);
    assert.ok(!posts.some((p) => p.path.endsWith("/start")));
    assert.equal(stopMic.mock.calls.length, 1);
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(flowStore.get().backupOf, null);
  });

  it("a newer live row wins over a stale eligible HTTP snapshot", async () => {
    helloB([{ ...portalAlpha }]);
    await tick();
    const started = startRecording();
    await tick();
    const pending = recordingJoinChoice.get().pending;
    assert.ok(pending);
    Socket.current!.emit({ t: "session", session: { ...portalAlpha, status: "completed" } });
    await tick();
    let releaseGet: () => void = () => {};
    deferSessionGet = new Promise<void>((resolve) => { releaseGet = resolve; });
    serverSessions.set("sess-a", { ...portalAlpha });
    const choosing = (async () => { pending.choose({ record: "sess-a" }); await started; })();
    await tick();
    Socket.current!.emit({ t: "session", session: { ...portalAlpha, status: "recording", backup_sources: [{ session_id: "sess-b", status: "recording" }] } });
    await tick();
    releaseGet();
    await choosing;
    await tick();
    assert.deepEqual((reg.past!.openDetail as any).mock.calls.at(-1).arguments, ["sess-a"]);
    assert.ok(!posts.some((p) => p.body?.backup_of === "sess-a"));
    assert.equal(flowStore.get().isRecording, false);
  });

  it("a completion tombstone during the entry read voids the old HTTP target", async () => {
    let releaseGet: () => void = () => {};
    deferSessionGet = new Promise<void>((resolve) => { releaseGet = resolve; });
    serverSessions.set("sess-a", { ...portalAlpha });
    const started = startRecording("sess-a");
    await tick();
    Socket.current!.emit({ t: "session", session: { ...portalAlpha, status: "completed" } });
    await tick();
    releaseGet();
    await started;
    await tick();
    assert.ok(!posts.some((p) => p.path.endsWith("/start")));
    assert.equal((reg.past!.openDetail as any).mock.calls.length, 0);
    assert.equal(flowStore.get().tone, "danger");
    assert.equal(readLocalNote()!.blocks[0].text, "my own draft line");
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(flowStore.get().backupOf, null);
  });

  it("a completion tombstone during the final read voids the old HTTP target", async () => {
    helloB([{ ...portalAlpha }]);
    await tick();
    const stopMic = mock.fn();
    let releaseEnum: (v: unknown) => void = () => {};
    (globalThis.navigator as any).mediaDevices.getUserMedia = async () => ({ getTracks: () => [{ stop: stopMic }], getAudioTracks: () => [] });
    (globalThis.navigator as any).mediaDevices.enumerateDevices = () => new Promise((resolve) => { releaseEnum = resolve as (v: unknown) => void; });
    const started = startRecording("sess-a");
    await tick();
    Socket.current!.emit({ t: "session", session: { ...portalAlpha, status: "completed" } });
    await tick();
    releaseEnum([]);
    let releaseGet: () => void = () => {};
    deferSessionGet = new Promise<void>((resolve) => { releaseGet = resolve; });
    serverSessions.set("sess-a", { ...portalAlpha });
    await tick();
    Socket.current!.emit({ t: "session", session: { ...portalAlpha, status: "completed" } });
    await tick();
    releaseGet();
    await started;
    await tick();
    assert.ok(!posts.some((p) => p.path.endsWith("/start")));
    assert.equal((reg.past!.openDetail as any).mock.calls.length, 0);
    assert.equal(flowStore.get().tone, "danger");
    assert.equal(stopMic.mock.calls.length, 1);
    assert.equal(readLocalNote()!.blocks[0].text, "my own draft line");
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(flowStore.get().backupOf, null);
  });
});
