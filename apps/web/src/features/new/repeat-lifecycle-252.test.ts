import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { liveStore } from "../../lib/live.ts";
import { recSetupStore } from "./rec-setup.ts";
import { optionsStore } from "../note/options.ts";
import { flowStore } from "./flow-store.ts";
import { clearLocalNote, readLocalNote } from "../note/local-note.ts";
import { repeatPastIntoNew } from "./flow.ts";
import { setPrepared } from "./prepared.ts";
import { noteInfoServers, unitsOf } from "../note/info-sync-fake.ts";
import type { Session } from "../../types.ts";
import { memoRead } from "../note/memo-sync-fake.ts";

const initialFlow = structuredClone(flowStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

const session = (over: Partial<Session> = {}): Session => ({
  session_id: "past-1",
  project: "메콩 수자원",
  project_id: "p1",
  project_source: "fixed",
  venue: "마곡",
  speech_language: "ko-uz",
  audience: "domestic",
  ...over,
});
const past = { title: "데모 정례회의", projectValue: "p1", projectEtc: "", venue: "마곡", agenda: "진행 상황", meetingPurpose: "progress", participantsText: "B: 이", participantsStatus: "" };

describe("repeatPastIntoNew opens the next meeting with the same settings", () => {
  let startBodies: Record<string, unknown>[];
  let opened: string[];
  let openedLocal: number;
  const settle = () => new Promise((r) => setTimeout(r, 20));

  beforeEach(() => {
    flowStore.set(structuredClone(initialFlow));
    Object.assign(reg, originalReg);
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0), clearTimeout,
      setInterval: () => 0, clearInterval,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true } });
    opened = [];
    openedLocal = 0;
    startBodies = [];
    reg.past = { ...reg.past, refreshSessions: async () => {}, openLocal: async () => { openedLocal += 1; },
      openDetail: async (sid: string) => { opened.push(sid); } };
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
      if (u.pathname.endsWith("/start")) {
        startBodies.push(body);
        return Response.json({ ok: true, session_id: "prepared-252", session: { session_id: "prepared-252", status: "preparing" } });
      }
      return Response.json({ ok: true });
    });
    optionsStore.set({ projectOptions: [{ id: "p1", label: "메콩 수자원" }] });
    liveStore.set({ link: "down" });
    clearLocalNote();
    setPrepared(null);
  });
  afterEach(() => {
    mock.restoreAll();
    clearLocalNote();
    setPrepared(null);
    liveStore.set({ link: "connecting" });
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("puts the copied info on the device note when the server is down, recording settings kept", async () => {
    repeatPastIntoNew(session(), past, true);
    await settle();
    assert.equal(openedLocal, 1);
    assert.deepEqual(opened, []);
    const info = readLocalNote()?.info;
    assert.equal(info?.title, "데모 정례회의");
    assert.equal(info?.projectValue, "p1");
    assert.equal(info?.venue, "마곡");
    assert.equal(info?.agenda, "진행 상황");
    assert.equal(info?.meetingPurpose, "progress");
    assert.equal(info?.participantsText, "B: 이");
    assert.equal(recSetupStore.get().speechLanguage, "ko-uz");
    assert.equal(recSetupStore.get().audience, "domestic");
  });

  it("prepares the meeting with the copied info when the server is up", async () => {
    liveStore.set({ link: "up" });
    repeatPastIntoNew(session(), past, true);
    await settle();
    assert.deepEqual(opened, ["prepared-252"]);
    assert.equal(openedLocal, 0);
    assert.equal(startBodies.length, 1);
    assert.equal(startBodies[0].prepare, true);
    assert.equal(startBodies[0].title, "데모 정례회의");
    assert.equal(startBodies[0].project_id, "p1");
    assert.equal(startBodies[0].venue, "마곡");
    assert.equal(startBodies[0].agenda, "진행 상황");
    assert.equal(startBodies[0].meeting_purpose, "progress");
    assert.equal(startBodies[0].participants_text, "B: 이");
    assert.equal(startBodies[0].participants_status, "planned");
    assert.equal(startBodies[0].speech_language, "ko-uz");
  });

  it("fills the already prepared meeting's note once it has loaded", async () => {
    const { bindNote, noteStore } = await import("../note/note-store.ts");
    liveStore.set({ link: "up" });
    setPrepared("prepared-252");
    reg.past = { ...reg.past, openDetail: async (sid: string) => {
      opened.push(sid);
      await bindNote({ session_id: sid, status: "preparing", title: "" } as Session, [{ id: "p1", label: "메콩 수자원" }]);
    } };
    const infos = noteInfoServers(() => unitsOf({}));
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/inputs") && u.searchParams.get("part") === "info") return Response.json({ ok: true, ...infos.inputs("prepared-252") });
      if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, memo_blocks: [], ...memoRead([]), participants_text: "", ...infos.inputs("prepared-252") });
      if (u.pathname.endsWith("/memo")) { const saved = infos.memo(JSON.parse(String(init?.body ?? "null"))); if (saved) return Response.json(saved); }
      return Response.json({ ok: true, session: { session_id: "prepared-252", status: "preparing", title: "" } });
    });
    repeatPastIntoNew(session(), past, true);
    for (let i = 0; i < 50 && noteStore.get().info.venue !== "마곡"; i++) await settle();
    assert.deepEqual(opened, ["prepared-252"]);
    assert.equal(startBodies.length, 0, "no second meeting is prepared");
    const info = noteStore.get().info;
    assert.equal(info.title, "데모 정례회의");
    assert.equal(info.projectValue, "p1");
    assert.equal(info.venue, "마곡");
    assert.equal(info.agenda, "진행 상황");
    assert.equal(info.meetingPurpose, "progress");
    assert.equal(info.participantsText, "B: 이");
    await bindNote(null, []);
  });

  it("keeps what is already written on the prepared meeting and fills only the blanks", async () => {
    const { bindNote, noteStore } = await import("../note/note-store.ts");
    liveStore.set({ link: "up" });
    setPrepared("prepared-252");
    reg.past = { ...reg.past, openDetail: async (sid: string) => {
      opened.push(sid);
      await bindNote({ session_id: sid, status: "preparing", title: "오늘 임시 회의", agenda: "적어 둔 안건" } as Session, [{ id: "p1", label: "메콩 수자원" }]);
    } };
    const infos = noteInfoServers(() => unitsOf({ title: "오늘 임시 회의", agenda: "적어 둔 안건" }));
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/inputs") && u.searchParams.get("part") === "info") return Response.json({ ok: true, ...infos.inputs("prepared-252") });
      if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, memo_blocks: [], ...memoRead([]), participants_text: "", ...infos.inputs("prepared-252") });
      if (u.pathname.endsWith("/memo")) { const saved = infos.memo(JSON.parse(String(init?.body ?? "null"))); if (saved) return Response.json(saved); }
      return Response.json({ ok: true, session: { session_id: "prepared-252", status: "preparing", title: "오늘 임시 회의", agenda: "적어 둔 안건" } });
    });
    repeatPastIntoNew(session(), past, true);
    for (let i = 0; i < 50 && noteStore.get().info.venue !== "마곡"; i++) await settle();
    const info = noteStore.get().info;
    assert.equal(info.title, "오늘 임시 회의");
    assert.equal(info.agenda, "적어 둔 안건");
    assert.equal(info.venue, "마곡");
    assert.equal(info.meetingPurpose, "progress");
    assert.equal(info.participantsText, "B: 이");
    await bindNote(null, []);
  });

  it("does nothing while recording so the live note is never overwritten", async () => {
    flowStore.set({ isRecording: true });
    repeatPastIntoNew(session(), past, true);
    await settle();
    assert.equal(readLocalNote(), null);
    assert.equal(startBodies.length, 0);
    assert.deepEqual(opened, []);
    assert.equal(openedLocal, 0);
  });
});
