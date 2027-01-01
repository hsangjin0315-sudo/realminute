import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import type { Session } from "../../types.ts";
import {
  DELETE_WHILE_RECORDING, DELETE_WHILE_SENDING, deleteCap, deviceMeeting, dockShown, isDeviceView, ownsNote,
  type DeviceFacts, type DeviceMeeting, type NoteView,
} from "./device.ts";
import { memoRead } from "./memo-sync-fake.ts";

const none: DeviceFacts = { recording: false, recordingSid: null, preparedSid: null, backupOf: null, held: null, local: false };
const at = (patch: Partial<DeviceFacts>): DeviceMeeting => deviceMeeting({ ...none, ...patch });
const meeting = (sid: string): NoteView => ({ kind: "meeting", sid });
const row = (sid: string, status: string) => ({ session_id: sid, status }) as unknown as Session;

describe("deviceMeeting: this PC's one meeting comes from this PC's facts, never the server status", () => {
  const cases: [string, Partial<DeviceFacts>, DeviceMeeting][] = [
    ["nothing held", {}, { at: "none" }],
    ["a prepared meeting", { preparedSid: "p" }, { at: "meeting", sid: "p", phase: "preparing", backupOf: null }],
    ["a local note", { local: true }, { at: "local", phase: "preparing" }],
    ["recording the adopted prepared meeting (cloud, id not learned)", { recording: true, preparedSid: "p" }, { at: "meeting", sid: "p", phase: "recording", backupOf: null }],
    ["recording a learned meeting", { recording: true, recordingSid: "r", preparedSid: "p" }, { at: "meeting", sid: "r", phase: "recording", backupOf: null }],
    ["recording before any id (server down)", { recording: true, local: true }, { at: "local", phase: "recording" }],
    ["recording as a backup of another meeting", { recording: true, backupOf: "m", recordingSid: null }, { at: "meeting", sid: "m", phase: "recording", backupOf: "m" }],
    ["finishing a meeting", { held: { sid: "r", backupOf: null, sending: true }, recordingSid: "r" }, { at: "meeting", sid: "r", phase: "finishing", backupOf: null, sending: true }],
    ["finishing before the id", { held: { sid: null, backupOf: null, sending: true }, local: true }, { at: "local", phase: "finishing", sending: true }],
    ["finishing a backup", { held: { sid: "b", backupOf: "m", sending: true } }, { at: "meeting", sid: "m", phase: "finishing", backupOf: "m", sending: true }],
    ["finishing wins over a newer prepared meeting", { held: { sid: "r", backupOf: null, sending: true }, preparedSid: "p" }, { at: "meeting", sid: "r", phase: "finishing", backupOf: null, sending: true }],
  ];
  for (const [name, facts, expected] of cases) {
    it(name, () => assert.deepEqual(at(facts), expected));
  }
});

describe("dock and stamp ownership follow the viewed note", () => {
  it("the dock is on this PC's meeting and on the landing, never on another meeting", () => {
    const rec = at({ recording: true, recordingSid: "r" });
    assert.equal(dockShown(rec, meeting("r")), true);
    assert.equal(dockShown(rec, meeting("other")), false);
    assert.equal(dockShown(rec, { kind: "none" }), false, "while recording the landing has no second dock");
    assert.equal(dockShown(at({}), { kind: "none" }), true, "the landing offers one-click recording");
    assert.equal(dockShown(at({ local: true }), { kind: "local" }), true);
    assert.equal(isDeviceView(at({ preparedSid: "p" }), meeting("p")), true);
  });
  it("this PC stamps only the note it owns, and never as a backup", () => {
    assert.equal(ownsNote(at({ recording: true, recordingSid: "r" }), { mode: "meeting", sid: "r" }), true);
    assert.equal(ownsNote(at({ recording: true, recordingSid: "r" }), { mode: "meeting", sid: "other" }), false);
    assert.equal(ownsNote(at({ recording: true, backupOf: "m" }), { mode: "meeting", sid: "m" }), false);
    assert.equal(ownsNote(at({ local: true }), { mode: "local", sid: null }), true);
  });
});

describe("deleteCap: the delete entry on every path", () => {
  it("this PC's cloud recording of a meeting the server still calls preparing stops and trashes it", () => {
    const d = at({ recording: true, preparedSid: "p" });
    assert.deepEqual(deleteCap(row("p", "preparing"), d, meeting("p")), { via: "cancel-recording" });
  });
  it("this PC's direct recording stops and trashes it", () => {
    assert.deepEqual(deleteCap(row("r", "recording"), at({ recording: true, recordingSid: "r" }), meeting("r")), { via: "cancel-recording" });
  });
  it("another PC's recording shows delete disabled with the reason", () => {
    assert.deepEqual(deleteCap(row("x", "recording"), at({}), meeting("x")), { via: "none", reason: DELETE_WHILE_RECORDING });
  });
  it("this PC backing up the viewed meeting cannot delete it", () => {
    assert.deepEqual(deleteCap(row("m", "recording"), at({ recording: true, backupOf: "m" }), meeting("m")), { via: "none", reason: DELETE_WHILE_RECORDING });
  });
  it("a halted finish keeps the dock for its error but no longer blocks delete as sending", () => {
    const halted = at({ held: { sid: "r", backupOf: null, sending: false } });
    assert.deepEqual(halted, { at: "meeting", sid: "r", phase: "finishing", backupOf: null, sending: false });
    assert.equal(dockShown(halted, meeting("r")), true);
    assert.deepEqual(deleteCap(row("r", "completed"), halted, meeting("r")), { via: "trash" });
    assert.deepEqual(deleteCap(row("r", "recording"), halted, meeting("r")), { via: "none", reason: DELETE_WHILE_RECORDING });
  });
  it("a halted local finish keeps the dock for its error but no longer blocks clearing as sending", () => {
    const halted = at({ held: { sid: null, backupOf: null, sending: false }, local: true });
    assert.deepEqual(halted, { at: "local", phase: "finishing", sending: false });
    assert.equal(dockShown(halted, { kind: "local" }), true);
    assert.deepEqual(deleteCap(null, halted, { kind: "local" }), { via: "clear-local" });
  });
  it("a meeting whose audio this PC is still sending waits", () => {
    assert.deepEqual(deleteCap(row("r", "completed"), at({ held: { sid: "r", backupOf: null, sending: true } }), meeting("r")), { via: "none", reason: DELETE_WHILE_SENDING });
  });
  it("a local note clears, or stops its recording", () => {
    assert.deepEqual(deleteCap(null, at({ local: true }), { kind: "local" }), { via: "clear-local" });
    assert.deepEqual(deleteCap(null, at({ recording: true, local: true }), { kind: "local" }), { via: "cancel-recording" });
    assert.deepEqual(deleteCap(null, at({ held: { sid: null, backupOf: null, sending: true }, local: true }), { kind: "local" }), { via: "none", reason: DELETE_WHILE_SENDING }, "a local note whose stop is still being sent is not cleared");
  });
  it("everything else moves to the trash", () => {
    assert.deepEqual(deleteCap(row("p", "preparing"), at({ preparedSid: "p" }), meeting("p")), { via: "trash" });
    assert.deepEqual(deleteCap(row("f", "completed"), at({ recording: true, recordingSid: "r" }), meeting("f")), { via: "trash" });
  });
});

describe("learnedSid: a refused adoption moves the note, the view and the dock to the real meeting (#304)", () => {
  const INTAKE = "https://intake.example";
  const HANDED = "example-handed-304";
  const REAL = "example-real-304";
  const keys = ["window", "navigator", "localStorage", "document", "MediaRecorder", "HTMLTextAreaElement", "HTMLInputElement", "location", "history", "sessionStorage"] as const;
  const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
  let seals: Record<string, any>[];
  let memoPosts: Record<string, any>[];
  let statusSid: string | null;

  class FakeRecorder {
    state = "recording";
    ondataavailable: ((evt: { data: Blob }) => void) | null = null;
    onstop: (() => void) | null = null;
    onerror: (() => void) | null = null;
    start() { setTimeout(() => this.ondataavailable?.({ data: new Blob(["synthetic chunk"]) }), 0); }
    stop() { this.state = "inactive"; this.onstop?.(); }
  }

  beforeEach(() => {
    seals = [];
    memoPosts = [];
    statusSid = null;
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
        if (new URL(url).pathname.endsWith("/seal")) seals.push(body);
        if (!init?.method || init.method === "GET") return Response.json({ ok: true, parts: [], ...(statusSid ? { session_id: statusSid, done: true } : {}) });
        return Response.json({ ok: true });
      }
      const u = new URL(url, "http://localhost");
      const sid = u.searchParams.get("id") ?? u.searchParams.get("session_id");
      if (u.pathname.endsWith("/start") && body?.prepare) return Response.json({ ok: true, session_id: HANDED });
      if (u.pathname.endsWith("/memo") && body) memoPosts.push(body);
      if (u.pathname.endsWith("/session")) return Response.json({ ok: true, session: { session_id: sid, status: sid === HANDED ? "preparing" : "recording", title: "", note_revision: "" } });
      if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, memo_blocks: [], ...memoRead([]), participants_text: "" });
      if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, job_id: "job-304" });
      if (u.pathname.endsWith("/job")) return Response.json({ ok: true, job: { session_id: REAL, stage: "awaiting_answer", result: {} } });
      return Response.json({ ok: true });
    });
  });

  afterEach(() => {
    mock.restoreAll();
    keys.forEach((key, index) => {
      const descriptor = original[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("the real meeting gets the handed note in full and the screen follows it", async () => {
    const { liveStore } = await import("../../lib/live.ts");
    const { reg } = await import("../../registry.ts");
    const flow = await import("../new/flow.ts");
    const { flowStore } = await import("../new/flow-store.ts");
    const { pastStore } = await import("../past/past-store.ts");
    const { bindNote, setNoteInfo, noteStore } = await import("./note-store.ts");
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
    setNoteInfo({ title: "Example handed meeting" });
    await settle();
    await flow.startRecording();
    await settle();
    assert.deepEqual(flow.device(), { at: "meeting", sid: HANDED, phase: "recording", backupOf: null });
    statusSid = REAL;
    await flow.stopRecording();
    await settle(40);
    const stop = seals[0]?.meta?.stop ?? seals[0]?.stop;
    const toReal = [stop, ...memoPosts.filter((p) => p.session_id === REAL)].filter(Boolean);
    assert.ok(toReal.some((b) => b.title === "Example handed meeting"), "the real meeting gets the handed note's content");
    assert.equal(pastStore.get().viewSid, REAL, "the view moves to the real meeting");
    assert.equal(flowStore.get().recordingSid, REAL);
  });
});
