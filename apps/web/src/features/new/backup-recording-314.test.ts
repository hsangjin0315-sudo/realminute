import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { liveStore } from "../../lib/live.ts";
import { forgetIntake } from "../../lib/intake.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { bindLocal, bindNote, noteMemo, noteStore } from "../note/note-store.ts";
import { EMPTY_LOCAL_INFO, clearLocalNote, readLocalNote, writeLocalNote } from "../note/local-note.ts";
import { flowStore } from "./flow-store.ts";
import { clock, noticeAudio, onAttachmentsChosen, startRecording, stopRecording, tickTimer } from "./flow.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";
import { JOIN_REASONS, clearJoinRefusal, joinRefusal } from "../../lib/recording-join.ts";
import { noteInfoServers } from "../note/info-sync-fake.ts";
import { memoRead } from "../note/memo-sync-fake.ts";

const MEETING = "demo-meeting-314";
const BACKUP = "demo-meeting-314-backup";
const OWN = "demo-own-meeting";
const INTAKE = "https://intake.example";
const tick = () => new Promise((r) => setTimeout(r, 5));
const until = async (ok: () => boolean) => { for (let i = 0; i < 200 && !ok(); i++) await tick(); };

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
  static current: FakeRecorder | null = null;
  state = "recording";
  finalChunk: string | null = null;
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor() { FakeRecorder.current = this; }
  emit(text: string) { this.ondataavailable?.({ data: new Blob([text]) }); }
  start() { setTimeout(() => this.ondataavailable?.({ data: new Blob(["synthetic chunk"]) }), 0); }
  stop() {
    this.state = "inactive";
    if (this.finalChunk) { this.emit(this.finalChunk); }
    this.onstop?.();
  }
}

const globals = ["window", "navigator", "localStorage", "document", "location", "MediaRecorder", "WebSocket",
  "HTMLTextAreaElement", "HTMLInputElement"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

describe("recording along with another device's meeting (#314)", () => {
  let posts: { path: string; body: Record<string, any> | null }[];
  let backupReply: Record<string, unknown>;
  let storage: Map<string, string>;
  let intake: { path: string; body: Record<string, any> | null }[];
  let unreachable: string[];
  let targetReply: Record<string, unknown> | null;
  let intakeReply: Record<string, unknown>;
  let finishAt: string | null;
  let serverClock: boolean;
  let chunkRequests: URL[];
  let beforeChunk: ((url: URL) => Promise<void>) | undefined;
  let afterFirstSealPoll: (() => void) | undefined;
  const originalReg = { ...reg };
  const localAudio = () => {
    const chunks: OutChunk[] = [];
    const jobs = new Map<string, OutJob>();
    mock.method(outbox, "putChunk", async (c: OutChunk) => { chunks.push(c); return [c.sid, c.seq]; });
    mock.method(outbox, "chunks", async (sid: string) => chunks.filter((c) => c.sid === sid));
    mock.method(outbox, "chunkInventory", async (sid: string) => chunks.filter((c) => c.sid === sid));
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, { ...j }); return j.key; });
    mock.method(outbox, "jobs", async () => [...jobs.values()]);
    const removed = mock.method(outbox, "delChunks", async () => undefined);
    return { chunks, jobs, removed };
  };

  beforeEach(async () => {
    storage = new Map<string, string>();
    const browser: Record<string, unknown> = {
      window: {
        setTimeout: (fn: () => void, ms?: number) => ((ms ?? 0) >= 5000 ? 0 : setTimeout(fn, 0)),
        clearTimeout: (id: unknown) => clearTimeout(id as never),
        setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {}, removeEventListener: () => {},
      },
      navigator: { onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [], getAudioTracks: () => [] }) } },
      localStorage: {
        getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); },
        removeItem: (k: string) => { storage.delete(k); }, length: 0, key: () => null,
      },
      document: { activeElement: null, addEventListener: () => {}, removeEventListener: () => {}, visibilityState: "visible" },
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
    intake = [];
    unreachable = [];
    finishAt = null;
    serverClock = false;
    beforeChunk = undefined;
    afterFirstSealPoll = undefined;
    chunkRequests = [];
    deviceNotices.set({ items: {} });
    targetReply = { session_id: MEETING, status: "recording", recording_source: "portal_recording", backup_sources: [] };
    clearJoinRefusal();
    intakeReply = { ok: true, parts: [], session_id: BACKUP, done: true };
    backupReply = { ok: true, session_id: BACKUP, backup_of: MEETING, session: { note_revision: "rev-backup" } };
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      let body: Record<string, any> | null = null;
      try { body = typeof init?.body === "string" ? JSON.parse(init.body) : null; } catch { /* binary */ }
      if (url.startsWith(INTAKE)) {
        if (init?.method && init.method !== "GET") intake.push({ path: u.pathname, body });
        const response = Response.json(intakeReply, { status: intakeReply.ok === false ? 503 : 200 });
        if (init?.method === "GET" && intake.some((p) => p.path.endsWith("/seal")) && afterFirstSealPoll) {
          const done = afterFirstSealPoll;
          afterFirstSealPoll = undefined;
          done();
        }
        return response;
      }
      if (init?.method === "POST") posts.push({ path: u.pathname, body });
      // The server answers a backup's number only on these recording routes (recording/backups.py ROUTES).
      const routes = ["/chunk", "/stop", "/stop-stalled", "/finalize-received", "/relay-seen", "/pause", "/transcribe", "/discard"];
      if (`${url}${init?.body ?? ""}`.includes(BACKUP) && !(init?.method === "POST" && routes.some((r) => u.pathname.endsWith(r)))) {
        unreachable.push(`${init?.method ?? "GET"} ${u.pathname}`);
        return Response.json({ ok: false, error: "녹음 세션을 찾을 수 없습니다." }, { status: 404 });
      }
      if (u.pathname === "/api/meetings/session" && init?.method !== "POST") {
        const session = u.searchParams.get("id") === OWN && targetReply?.session_id !== OWN
          ? { session_id: OWN, status: "recording" } : targetReply;
        return session ? Response.json({ ok: true, session, ...(serverClock ? { server_now: new Date().toISOString() } : {}) })
          : Response.json({ ok: false, error: "회의가 없습니다" }, { status: 404 });
      }
      if (u.pathname.endsWith("/start")) {
        if (body?.backup_of && (backupReply as { ok?: boolean }).ok === false) {
          return Response.json(backupReply, { status: Number((backupReply as { status?: number }).status ?? 404) });
        }
        return Response.json(body?.backup_of ? backupReply : { ok: true, session_id: OWN });
      }
      if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, ...memoRead([]), ...noteInfoServers().inputs(MEETING) });
      if (u.pathname.endsWith("/chunk")) {
        chunkRequests.push(u);
        await beforeChunk?.(u);
        if (finishAt && (u.searchParams.get("recording_finish_at") !== finishAt
          || !(Date.parse(u.searchParams.get("captured_before") ?? "") <= Date.parse(finishAt)))) {
          return Response.json({ ok: false, block: "finish-cutoff", error: "녹음 종료 이후 음성" }, { status: 409 });
        }
        return Response.json({ ok: true, received: true });
      }
      if (u.pathname.endsWith("/stop")) return Response.json({ ok: true, session: { session_id: BACKUP, status: "completed" } });
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, job_id: "demo-job" });
      return Response.json({ ok: true });
    });
    const live = await import("../../lib/live.ts");
    live.startLive();
    Socket.current?.onopen?.();
    liveStore.set({ link: "up", sessions: {} });
    flowStore.set({ isRecording: false, recordingSid: null, preparedSid: null, backupOf: null });
    clearLocalNote();
    writeLocalNote({ info: EMPTY_LOCAL_INFO, blocks: [{ id: "d1", text: "my own draft line", clockTs: null, audioSec: null, source: "recording", updatedTs: null }], sent: null });
    noteStore.set({ mode: "meeting", sid: null });
    await bindLocal();
    const { attachStore } = await import("./flow.ts");
    attachStore.set({ items: [] });
  });

  afterEach(async () => {
    assert.deepEqual(unreachable, [], "nothing asks the server for the backup outside its recording routes");
    if (flowStore.get().isRecording) { try { await stopRecording(); } catch { /* cleanup */ } }
    await bindNote(null, []);
    clearLocalNote();
    flowStore.set({ isRecording: false, recordingSid: null, preparedSid: null, backupOf: null });
    mock.restoreAll();
    forgetIntake();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("records a backup: memos stay with the meeting, this device's note is untouched, no minutes are asked", async () => {
    await startRecording(MEETING);
    const start = posts.find((p) => p.path.endsWith("/start"))!;
    assert.equal(start.body!.backup_of, MEETING);
    assert.equal(start.body!.memo_blocks, undefined, "the draft's memo does not go into the meeting");
    assert.equal(start.body!.prepared_session_id, undefined);
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(flowStore.get().backupOf, MEETING);
    assert.equal(flowStore.get().recordingSid, null, "this device's note is not bound to the backup");
    assert.deepEqual((reg.past!.openDetail as any).mock.calls.at(-1).arguments, [MEETING]);
    await stopRecording();
    await until(() => posts.some((p) => p.path.endsWith("/stop")));
    await tick();
    const stop = posts.find((p) => p.path.endsWith("/stop"))!;
    assert.equal(stop.body!.session_id, BACKUP);
    assert.equal(stop.body!.memo_blocks, undefined);
    assert.equal(stop.body!.participants_text, undefined);
    assert.ok(!posts.some((p) => p.path.endsWith("/transcribe")), "a backup asks for no minutes");
    assert.ok(!posts.some((p) => p.path.endsWith("/memo")), "nothing writes a memo");
    assert.equal(readLocalNote()!.blocks[0].text, "my own draft line", "this device's note stays as it was");
    assert.equal(noteStore.get().blocks[0].text, "my own draft line");
    assert.equal(flowStore.get().backupOf, null);
  });

  it("keeps the memo clock of the meeting, not this device's, while the note shows the meeting being backed up", async () => {
    const startedAt = new Date(Date.now() - 60_000).toISOString();
    await bindNote({ session_id: MEETING, status: "recording", recording_source: "portal_recording", recording_started_at: startedAt, backup_sources: [] } as never, []);
    assert.equal(noteStore.get().sid, MEETING);
    await startRecording(MEETING);
    assert.equal(flowStore.get().backupOf, MEETING);
    assert.equal(clock(), null, "the backup device does not own the note's clock");
    const tail = noteStore.get().blocks.at(-1)!;
    noteMemo.updateText(tail.id, "Example line typed on the backup device");
    const line = noteStore.get().blocks.find((b) => b.id === tail.id)!;
    assert.equal(line.source, "recording");
    assert.ok(line.audioSec !== null && line.audioSec >= 59 && line.audioSec < 120, `stamped by the meeting's own clock (audioSec ${line.audioSec})`);
  });

  it("stops with the meeting stopped on its device, but keeps recording when the server ended it", async () => {
    await startRecording(MEETING);
    Socket.current!.emit({ t: "session", session: { session_id: MEETING, status: "completed", stop_reason: "auto" } });
    await tick();
    assert.equal(flowStore.get().isRecording, true, "the main device may be gone: keep the backup");
    Socket.current!.emit({ t: "session", session: { session_id: "demo-other", status: "completed", stop_reason: "manual" } });
    await tick();
    assert.equal(flowStore.get().isRecording, true);
    Socket.current!.emit({ t: "session", session: { session_id: MEETING, status: "completed", stop_reason: "manual" } });
    await until(() => posts.some((p) => p.path.endsWith("/stop")));
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(posts.find((p) => p.path.endsWith("/stop"))!.body!.session_id, BACKUP);
  });

  it("stops the primary once for a matching request and asks for no minutes", async () => {
    await startRecording(null);
    await until(() => chunkRequests.length > 0);
    const marker = { at: new Date().toISOString(), by: "editor" };
    const session = { session_id: OWN, status: "recording", recording_finish_requested: marker };
    Socket.current!.emit({ t: "session", session: { ...session, session_id: MEETING } });
    assert.equal(flowStore.get().isRecording, true);
    Socket.current!.emit({ t: "session", session });
    Socket.current!.emit({ t: "session", session });
    await until(() => flowStore.get().stateText.includes("녹음을 저장했습니다"));
    assert.equal(FakeRecorder.current?.state, "inactive");
    assert.deepEqual(posts.filter((p) => p.path.endsWith("/stop")).map((p) =>
      [p.body?.session_id, p.body?.recording_finish_at, p.body?.chunk_total]), [[OWN, marker.at, 1]]);
    assert.ok(!posts.some((p) => p.path.endsWith("/transcribe")));
  });

  it("reconciles a missed request, recovers known pre-cutoff audio, and retains the final uncertain frame", async () => {
    const { chunks, jobs, removed } = localAudio();
    serverClock = true;
    await startRecording(MEETING);
    await until(() => chunkRequests.length > 0);
    const recorder = FakeRecorder.current!;
    recorder.finalChunk = "uncertain terminal audio";
    let reconnect = () => {};
    const disconnected = new Promise<void>((resolve) => { reconnect = resolve; });
    beforeChunk = async (url) => {
      if (url.searchParams.get("seq") === "1" && !url.searchParams.has("recording_finish_at")) await disconnected;
    };
    recorder.emit("known pre-cutoff audio");
    await new Promise((resolve) => setTimeout(resolve, 350));
    finishAt = new Date().toISOString();
    targetReply = { ...targetReply, recording_finish_requested: { at: finishAt, by: "editor" } };
    tickTimer(Date.now() + 16_000);
    await until(() => !flowStore.get().isRecording);
    reconnect();
    await until(() => jobs.get(BACKUP)?.remoteFinishHeld === true && !!deviceNotices.get().items[BACKUP]?.wholeAudio);
    assert.equal(recorder.state, "inactive");
    const proven = chunkRequests.find((u) => u.searchParams.get("seq") === "1" && u.searchParams.get("recording_finish_at") === finishAt);
    assert.ok(proven && Date.parse(proven.searchParams.get("captured_before") ?? "") <= Date.parse(finishAt));
    const stop = posts.find((p) => p.path.endsWith("/stop"))?.body;
    assert.equal(stop?.session_id, BACKUP);
    assert.equal(stop?.chunk_total, 2);
    assert.equal(stop?.recording_finish_unverified, true);
    assert.deepEqual(chunks.map((c) => c.seq), [0, 1, 2]);
    assert.equal(removed.mock.callCount(), 0);
    assert.match((await (await noticeAudio(BACKUP))?.text()) ?? "", /uncertain terminal audio/);
    assert.deepEqual(noticeView(deviceNotices.get().items[BACKUP]).actions, ["save", "open", "discard"]);
    assert.ok(!posts.some((p) => p.path.endsWith("/transcribe")));
  });

  it("seals a cloud backup for storage on the hello snapshot and keeps the uncertain copy", async () => {
    const { chunks, jobs, removed } = localAudio();
    storage.set("realminute-intake", JSON.stringify({ url: INTAKE, key: "k1", expiresAt: 4102444800, record: true }));
    intakeReply = { ok: true, parts: [], session_id: BACKUP, done: false };
    window.setTimeout = ((fn: () => void) => setTimeout(fn, 0)) as typeof window.setTimeout;
    await startRecording(MEETING);
    await until(() => chunks.length > 0);
    FakeRecorder.current!.finalChunk = "uncertain cloud terminal audio";
    const marker = { at: new Date().toISOString(), by: "editor" };
    hello([{ ...portal, recording_finish_requested: marker }]);
    await until(() => [...jobs.values()].some((j) => j.remoteFinishHeld));
    const seal = intake.find((p) => p.path.endsWith("/seal"))?.body;
    assert.equal(seal?.meta.after, "stop");
    assert.equal(seal?.meta.stop.recording_finish_at, marker.at);
    assert.equal(seal?.meta.stop.recording_finish_unverified, true);
    assert.equal(FakeRecorder.current!.state, "inactive");
    assert.equal(removed.mock.callCount(), 0);
    assert.equal(chunks.length, 2);
    assert.ok(!posts.some((p) => p.path.endsWith("/transcribe")));
  });

  for (const after of ["stop", "client"]) {
    it(`retains the cloud copy when the cutoff appears after the first ${after} handoff poll`, async () => {
      const { chunks, jobs, removed } = localAudio();
      storage.set("realminute-intake", JSON.stringify({ url: INTAKE, key: "k1", expiresAt: 4102444800, record: true }));
      intakeReply = { ok: true, parts: [], session_id: OWN, done: false };
      window.setTimeout = ((fn: () => void) => setTimeout(fn, 0)) as typeof window.setTimeout;
      const { shortConfirmSec } = flowStore.get();
      flowStore.set({ shortConfirmSec: 0 });
      let stopping: Promise<void> | undefined;
      try {
        await startRecording(null);
        await until(() => chunks.length > 0);
        if (after === "client") onAttachmentsChosen([new File(["synthetic"], "reference.txt")]);
        FakeRecorder.current!.finalChunk = "held after cloud seal";
        const firstPoll = new Promise<void>((resolve) => { afterFirstSealPoll = resolve; });
        stopping = stopRecording();
        await firstPoll;
        const marker = { at: new Date().toISOString(), by: "editor" };
        targetReply = { session_id: OWN, status: "recording", recording_finish_requested: marker };
        intakeReply = { ok: false };
        await until(() => [...jobs.values()].some((j) => j.remoteFinishHeld));
        const kept = [...jobs.values()].find((j) => j.remoteFinishHeld);
        assert.ok(kept);
        await stopping;
        assert.equal(kept.remoteFinishAt, marker.at);
        assert.equal(intake.find((p) => p.path.endsWith("/seal"))?.body?.meta.after, after);
        assert.equal(removed.mock.callCount(), 0);
        assert.match((await (await noticeAudio(kept.key))?.text()) ?? "", /held after cloud seal/);
        assert.ok(!posts.some((p) => ["/discard", "/transcribe"].some((end) => p.path.endsWith(end))));
        assert.equal(deviceNotices.get().items[kept.key]?.state.kind, "halted");
      } finally {
        intakeReply = { ok: true, parts: [], session_id: OWN, done: true };
        flowStore.set({ shortConfirmSec });
        await stopping;
      }
    });
  }

  it("a meeting the server no longer has is refused without a separate meeting", async () => {
    Socket.current!.emit({
      t: "hello",
      me: { id: "b", name: "B", screen: "screen-b" },
      sessions: [{ session_id: MEETING, status: "recording", recording_source: "portal_recording", backup_sources: [] }],
      presence: { online: [], editing: {}, people: [] },
    });
    backupReply = { ok: false, block: "no-meeting", error: "함께 녹음할 회의를 찾을 수 없습니다." };
    await startRecording(MEETING);
    assert.equal(flowStore.get().backupOf, null);
    assert.equal(flowStore.get().recordingSid, null);
    assert.equal(flowStore.get().isRecording, false);
    assert.equal(flowStore.get().tone, "danger");
    assert.equal(readLocalNote()!.blocks[0].text, "my own draft line");
    assert.equal(posts.filter((p) => p.path.endsWith("/start")).length, 1);
    assert.equal(posts.find((p) => p.path.endsWith("/start"))!.body!.backup_of, MEETING);
  });

  it("through the cloud: the start carries the mark and the seal asks only to stop", async () => {
    forgetIntake();
    storage.set("realminute-intake", JSON.stringify({ url: INTAKE, key: "k1", expiresAt: 4102444800, record: true }));
    await startRecording(MEETING);
    assert.equal(flowStore.get().backupOf, MEETING);
    assert.equal(flowStore.get().recordingSid, null);
    await stopRecording();
    await until(() => intake.some((p) => p.path.endsWith("/seal")));
    const seal = intake.find((p) => p.path.endsWith("/seal"))!.body!;
    assert.equal(seal.meta.after, "stop", "the server must not make minutes from the backup");
    assert.equal(seal.meta.start.backup_of, MEETING);
    assert.equal(seal.meta.start.memo_blocks, undefined);
    assert.equal(seal.meta.stop.memo_blocks, undefined);
    assert.ok(!posts.some((p) => p.path.endsWith("/memo") || p.path.endsWith("/transcribe")));
  });
  const hello = (sessions: Record<string, unknown>[]) => Socket.current!.emit({
    t: "hello", me: { id: "b", name: "B", screen: "screen-b" }, sessions, presence: { online: [], editing: {}, people: [] },
  });
  const shown = () => { const { sid, reason, again } = joinRefusal.get(); return { sid, reason, again }; };
  const portal = { session_id: MEETING, status: "recording", recording_source: "portal_recording" };
  const separateMeeting = () => posts.filter((p) => p.path.endsWith("/start") && !p.body?.backup_of);

  for (const [name, row, code] of [
    ["a backup is already taken", { ...portal, backup_sources: [{ session_id: "b0", status: "recording", owner_name: "Example Peer" }] }, "backup-taken"],
    ["the recorder is already sealing", { ...portal, relay_sealed: true }, "sealed"],
    ["the meeting is not a portal recording", { ...portal, recording_source: "browser" }, "not-portal"],
    ["the meeting has ended", { ...portal, status: "completed" }, "ended"],
  ] as const) {
    it(`says why when ${name}, and starts nothing`, async () => {
      hello([row]);
      targetReply = row;
      await startRecording(MEETING);
      assert.deepEqual(shown(), { sid: MEETING, reason: JOIN_REASONS[code], again: false });
      assert.equal(flowStore.get().isRecording, false);
      assert.equal(posts.filter((p) => p.path.endsWith("/start")).length, 0, "no start of any kind");
      assert.equal(readLocalNote()!.blocks[0].text, "my own draft line");
    });
  }

  it("says the meeting could not be checked when the server does not answer for it", async () => {
    targetReply = null;
    await startRecording(MEETING);
    assert.equal(joinRefusal.get().sid, MEETING);
    assert.equal(joinRefusal.get().reason, JOIN_REASONS.unverified);
    assert.equal(joinRefusal.get().again, true, "nothing was refused: the same button may try again");
    assert.equal(posts.filter((p) => p.path.endsWith("/start")).length, 0);
  });

  for (const [block, status] of [["backup-taken", 409], ["sealed", 409], ["ended", 410], ["no-meeting", 404], ["not-portal", 409]] as const) {
    it(`a server refusal "${block}" reads from the same table and starts no separate meeting`, async () => {
      backupReply = { ok: false, block, status, error: "서버가 한 말" };
      await startRecording(MEETING);
      assert.deepEqual(shown(), { sid: MEETING, reason: JOIN_REASONS[block], again: false });
      assert.equal(flowStore.get().isRecording, false);
      assert.equal(flowStore.get().backupOf, null);
      assert.deepEqual(separateMeeting(), []);
      assert.equal(posts.filter((p) => p.path.endsWith("/start")).length, 1);
    });
  }

  it("a block the table does not know keeps the server's own sentence", async () => {
    backupReply = { ok: false, block: "brand-new", status: 409, error: "서버가 한 말" };
    await startRecording(MEETING);
    assert.equal(joinRefusal.get().reason, "");
    assert.equal(flowStore.get().stateText.includes("서버가 한 말"), true);
  });

  it("follows the recorder's stop as soon as a cloud recording is sealed, not when the server finishes moving it", async () => {
    await startRecording(MEETING);
    Socket.current!.emit({ t: "session", session: { session_id: MEETING, status: "recording", relay_sealed: false } });
    await tick();
    assert.equal(flowStore.get().isRecording, true);
    Socket.current!.emit({ t: "session", session: { session_id: "demo-other", status: "recording", relay_sealed: true } });
    await tick();
    assert.equal(flowStore.get().isRecording, true, "another meeting's seal is not ours");
    Socket.current!.emit({ t: "session", session: { session_id: MEETING, status: "recording", relay_sealed: true } });
    await until(() => !flowStore.get().isRecording);
    assert.equal(flowStore.get().isRecording, false);
    await until(() => posts.some((p) => p.path.endsWith("/stop")));
    assert.equal(posts.find((p) => p.path.endsWith("/stop"))!.body!.session_id, BACKUP);
  });

  it("a new try clears the last refusal", async () => {
    hello([{ ...portal, relay_sealed: true }]);
    await startRecording(MEETING);
    assert.equal(joinRefusal.get().sid, MEETING);
    hello([portal]);
    await startRecording(MEETING);
    assert.equal(joinRefusal.get().sid, "");
    assert.equal(flowStore.get().backupOf, MEETING);
  });

  it("cloud: when the server later refuses the backup, this device stops and says why", async () => {
    forgetIntake();
    storage.set("realminute-intake", JSON.stringify({ url: INTAKE, key: "k1", expiresAt: 4102444800, record: true }));
    intakeReply = { ok: true, parts: [] };
    (globalThis as any).window.setTimeout = (fn: () => void, ms?: number) => setTimeout(fn, (ms ?? 0) >= 15000 ? 20 : 0);
    await startRecording(MEETING);
    assert.equal(flowStore.get().isRecording, true);
    assert.equal(flowStore.get().backupOf, MEETING);
    assert.equal(posts.filter((p) => p.path.endsWith("/start")).length, 0, "a cloud start does not ask the server");
    hello([{ ...portal, backup_sources: [{ session_id: "b0", status: "recording", owner_name: "Example Peer" }] }]);
    intakeReply = { ok: true, parts: [], failure: "/api/meetings/start HTTP 409: 다른 기기가 이미" };
    await until(() => !flowStore.get().isRecording);
    assert.equal(flowStore.get().isRecording, false, "it does not keep recording into nothing");
    assert.equal(joinRefusal.get().sid, MEETING);
    assert.ok(joinRefusal.get().reason.startsWith(JOIN_REASONS["backup-taken"]), joinRefusal.get().reason);
    assert.deepEqual(separateMeeting(), []);
    await until(() => intake.some((p) => p.path.endsWith("/seal")));
    assert.equal(intake.find((p) => p.path.endsWith("/seal"))!.body!.meta.after, "discard");
    for (let i = 0; i < 60; i++) await tick();
    assert.ok(flowStore.get().stateText.startsWith(JOIN_REASONS["backup-taken"]), "the dock keeps saying why, not that the meeting's recording goes on");
    assert.equal(flowStore.get().tone, "danger");
  });
});
