import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import type { MemoBlock } from "../../types.ts";
import { MeetingServer } from "../../../tests/meeting-server.ts";
import { promoteLocal } from "./carry.ts";
import { noteInfoServers, unitsOf } from "./info-sync-fake.ts";
import { EMPTY_LOCAL_INFO, clearLocalNote, readLocalNote, writeLocalNote } from "./local-note.ts";
import { toWire } from "./memo-core.ts";

const line = (id: string, text: string): MemoBlock => ({ id, text, clockTs: null, audioSec: null, source: "pre", updatedTs: null });
const keys = ["window", "navigator", "localStorage", "sessionStorage", "document", "location", "history", "MediaRecorder", "HTMLTextAreaElement", "HTMLInputElement"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

afterEach(() => {
  mock.restoreAll();
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

describe("promoteLocal never replaces a meeting's memo room", () => {
  let meeting: MeetingServer;
  let infos: ReturnType<typeof noteInfoServers>;

  beforeEach(() => {
    meeting = new MeetingServer();
    infos = noteInfoServers(() => unitsOf());
    const store = new Map<string, string>();
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void, ms = 0) => (ms >= 5000 ? 0 : setTimeout(fn, 0)),
      clearTimeout: (id: unknown) => clearTimeout(id as never), addEventListener() {},
    } });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => { store.set(k, String(v)); },
      removeItem: (k: string) => { store.delete(k); }, get length() { return store.size; }, key: (i: number) => [...store.keys()][i] ?? null,
    } });
    Object.defineProperty(globalThis, "document", { configurable: true, value: { activeElement: null, addEventListener() {} } });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const raw = String(url);
      if (raw.includes("/api/meetings/session")) {
        return Response.json({ ok: true, session: { session_id: "example-room-meeting", title: meeting.title, note_revision: "", status: "recording" } });
      }
      if (raw.includes("/api/meetings/inputs")) return Response.json({ ok: true, ...meeting.inputs(), ...infos.inputs("example-room-meeting") });
      if (raw.includes("/api/meetings/memo") && init?.method === "POST") {
        const body = JSON.parse(init.body as string);
        const infoSaved = infos.memo(body);
        return infoSaved ? Response.json(infoSaved) : meeting.memo(body);
      }
      return Response.json({ ok: true });
    });
    clearLocalNote();
  });

  it("lines a peer typed in the room stay, and this device's line joins them", async () => {
    meeting.peerTypes([line("peer-1", "Example peer line one"), line("peer-2", "Example peer line two")]);
    writeLocalNote({ info: { ...EMPTY_LOCAL_INFO }, blocks: [line("local-1", "Example device line")], sent: null });
    assert.equal(await promoteLocal("example-room-meeting"), "done");
    const lines = meeting.lines();
    for (const text of ["Example peer line one", "Example peer line two", "Example device line"]) {
      assert.ok(lines.includes(text), `the meeting keeps "${text}" (has ${JSON.stringify(lines)})`);
    }
    assert.equal(lines.filter((text) => text === "Example device line").length, 1);
    assert.equal(readLocalNote(), null);
  });

  it("a line edited on this device after it was sent replaces the sent text, beside a peer's line", async () => {
    meeting.memoFile = toWire([line("local-1", "Example sent text")]);
    meeting.peerTypes([line("peer-1", "Example peer line")]);
    writeLocalNote({
      info: { ...EMPTY_LOCAL_INFO },
      blocks: [line("local-1", "Example edited text")],
      sent: { info: { ...EMPTY_LOCAL_INFO }, blocks: [line("local-1", "Example sent text")] },
    });
    assert.equal(await promoteLocal("example-room-meeting"), "done");
    assert.deepEqual(meeting.lines().sort(), ["Example edited text", "Example peer line"]);
  });
});

describe("a refused adoption hands the note to the real meeting without replacing its room (#304)", () => {
  const INTAKE = "https://intake.example";
  const HANDED = "example-room-handed";
  const REAL = "example-room-real";
  let real: MeetingServer;
  let statusSid: string | null;
  let intakeStart: Record<string, any> | null;
  let infos: ReturnType<typeof noteInfoServers>;

  class FakeRecorder {
    state = "recording";
    ondataavailable: ((evt: { data: Blob }) => void) | null = null;
    onstop: (() => void) | null = null;
    onerror: (() => void) | null = null;
    start() { setTimeout(() => this.ondataavailable?.({ data: new Blob(["synthetic chunk"]) }), 0); }
    stop() { this.state = "inactive"; this.onstop?.(); }
  }

  beforeEach(() => {
    real = new MeetingServer();
    infos = noteInfoServers(() => unitsOf());
    statusSid = null;
    intakeStart = null;
    const storage = new Map<string, string>();
    storage.set("realminute-intake", JSON.stringify({ url: INTAKE, key: "k1", expiresAt: 4102444800, record: true }));
    for (const [key, value] of Object.entries({
      window: {
        setTimeout: (fn: () => void, ms = 0) => (ms >= 5000 ? 0 : setTimeout(fn, 0)),
        clearTimeout: (id: unknown) => clearTimeout(id as never), setInterval: () => 0, clearInterval() {},
        addEventListener() {}, removeEventListener() {}, confirm: () => false,
      },
      navigator: { onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [], getAudioTracks: () => [] }) } },
      localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); }, removeItem: (k: string) => { storage.delete(k); }, length: 0, key: () => null },
      sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
      document: { activeElement: null, visibilityState: "visible", getElementById: () => null, addEventListener() {}, removeEventListener() {} },
      location: { protocol: "https:", host: "realminute.example", hash: "", pathname: "/", search: "" },
      history: { replaceState() {} },
      MediaRecorder: FakeRecorder, HTMLTextAreaElement: class {}, HTMLInputElement: class {},
    })) Object.defineProperty(globalThis, key, { configurable: true, value });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      if (url.startsWith(INTAKE)) {
        if (new URL(url).pathname.endsWith("/start")) intakeStart = body?.start ?? null;
        if (!init?.method || init.method === "GET") return Response.json({ ok: true, parts: [], ...(statusSid ? { session_id: statusSid, done: true } : {}) });
        return Response.json({ ok: true });
      }
      const u = new URL(url, "http://localhost");
      const sid = u.searchParams.get("id") ?? u.searchParams.get("session_id") ?? body?.session_id;
      if (u.pathname.endsWith("/start") && body?.prepare) return Response.json({ ok: true, session_id: HANDED });
      if (u.pathname.endsWith("/memo")) {
        const infoSaved = infos.memo(body);
        if (infoSaved) return Response.json(infoSaved);
      }
      if (u.pathname.endsWith("/memo") && sid === REAL) return real.memo(body);
      if (u.pathname.endsWith("/session")) return Response.json({ ok: true, session: { session_id: sid, status: sid === HANDED ? "preparing" : "recording", title: "", note_revision: "" } });
      if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, ...(sid === REAL ? real.inputs() : new MeetingServer().inputs()), ...infos.inputs(String(sid)) });
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, job_id: "job-room" });
      if (u.pathname.endsWith("/job")) return Response.json({ ok: true, job: { session_id: REAL, stage: "awaiting_answer", result: {} } });
      return Response.json({ ok: true });
    });
  });

  it("the peer's lines in the real meeting's room stay and the handed line joins them", async () => {
    const { liveStore } = await import("../../lib/live.ts");
    const { reg } = await import("../../registry.ts");
    const flow = await import("../new/flow.ts");
    const { pastStore } = await import("../past/past-store.ts");
    const { bindNote, noteMemo, noteStore } = await import("./note-store.ts");
    const settle = async (n = 20) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 2)); };
    reg.wsPast = { sid: () => null, bind() {}, reveal() {}, hide() {}, onStageChange() {}, async refreshChat() {}, async refreshDoc() {}, async refreshWikiStatus() {} };
    pastStore.subscribe(() => {
      const s = pastStore.get().selected;
      if (s && noteStore.get().sid !== s.session_id) void bindNote(s, []);
    });
    liveStore.set({ link: "up" });
    await flow.newMeeting();
    await settle();
    assert.equal(pastStore.get().viewSid, HANDED);
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example handed line");
    await settle();
    await flow.startRecording();
    await settle();
    assert.ok(intakeStart, "the cloud start reached the intake");
    real.memoFile = intakeStart.memo_blocks ?? [];
    real.peerTypes([line("peer-real", "Example line typed in the real meeting")]);
    const added = noteMemo.split(noteStore.get().blocks.at(-1)!.id)!;
    noteMemo.updateText(added, "Example line typed after the start");
    await settle();
    statusSid = REAL;
    await flow.stopRecording();
    await settle(40);
    const lines = real.lines();
    assert.ok(lines.includes("Example line typed in the real meeting"), `the peer's line stays (has ${JSON.stringify(lines)})`);
    for (const text of ["Example handed line", "Example line typed after the start"]) {
      assert.equal(lines.filter((t) => t === text).length, 1, `"${text}" reaches the real meeting once (has ${JSON.stringify(lines)})`);
    }
  });
});
