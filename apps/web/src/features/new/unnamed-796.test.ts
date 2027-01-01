import assert from "node:assert/strict";
import { after, before, it, mock } from "node:test";
import { memoRead } from "../note/memo-sync-fake.ts";

class FakeRecorder {
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  start() { setTimeout(() => this.ondataavailable?.({ data: new Blob(["synthetic chunk"]) }), 0); }
  stop() { this.state = "inactive"; this.onstop?.(); }
}

const INTAKE = "https://intake.example";
const keys = ["window", "navigator", "localStorage", "document", "MediaRecorder", "HTMLTextAreaElement", "HTMLInputElement", "location", "history", "sessionStorage"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const settle = async (n = 30) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 2)); };
const prepareBodies: Record<string, any>[] = [];
const online = new Set<() => void>();
let namedAs: string | null = null;

before(() => {
  const storage = new Map<string, string>();
  storage.set("realminute-intake", JSON.stringify({ url: INTAKE, key: "k1", expiresAt: 4102444800, record: true }));
  for (const [key, value] of Object.entries({
    window: {
      setTimeout: (fn: () => void, ms = 0) => (ms >= 5000 ? 0 : setTimeout(fn, 0)),
      clearTimeout: (id: unknown) => clearTimeout(id as never), setInterval: () => 0, clearInterval() {},
      addEventListener: (type: string, fn: () => void) => { if (type === "online") online.add(fn); },
      removeEventListener: (type: string, fn: () => void) => { if (type === "online") online.delete(fn); },
      confirm: () => false,
    },
    navigator: { onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [], getAudioTracks: () => [] }) } },
    localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); }, removeItem: (k: string) => { storage.delete(k); }, get length() { return storage.size; }, key: (i: number) => [...storage.keys()][i] ?? null },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    document: { activeElement: null, visibilityState: "visible", getElementById: () => null, addEventListener() {}, removeEventListener() {} },
    location: { protocol: "https:", host: "realminute.example", hash: "", pathname: "/", search: "" },
    history: { replaceState() {} },
    MediaRecorder: FakeRecorder, HTMLTextAreaElement: class {}, HTMLInputElement: class {},
  })) Object.defineProperty(globalThis, key, { configurable: true, value });
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
    if (url.startsWith(INTAKE)) {
      return Response.json(namedAs ? { ok: true, parts: [], session_id: namedAs, done: true } : { ok: true, parts: [] });
    }
    const u = new URL(url, "http://localhost");
    if (u.pathname.endsWith("/start") && body?.prepare) {
      prepareBodies.push(body);
      const id = `example-next-${prepareBodies.length}`;
      return Response.json({ ok: true, session_id: id, session: { session_id: id, note_revision: "" } });
    }
    if (u.pathname.endsWith("/session")) {
      return Response.json({ ok: true, session: { session_id: u.searchParams.get("id"), status: "preparing", title: "", note_revision: "" } });
    }
    if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, memo_blocks: [], ...memoRead([]), participants_text: "" });
    return Response.json({ ok: true });
  });
});

after(() => {
  mock.restoreAll();
  keys.forEach((key, i) => {
    const d = original[i];
    if (d) Object.defineProperty(globalThis, key, d);
    else delete (globalThis as Record<string, unknown>)[key];
  });
});

it("+ new meeting keeps the local note on a cloud recording the server has not named, then works once it is named (#796)", async () => {
  const { liveStore } = await import("../../lib/live.ts");
  const { reg } = await import("../../registry.ts");
  const flow = await import("./flow.ts");
  const { pastStore } = await import("../past/past-store.ts");
  const notes = await import("../note/note-store.ts");
  const { readLocalNote } = await import("../note/local-note.ts");
  reg.wsPast = { sid: () => null, bind() {}, reveal() {}, hide() {}, onStageChange() {}, async refreshChat() {}, async refreshDoc() {}, async refreshWikiStatus() {} } as any;

  liveStore.set({ link: "down" });
  await notes.bindLocal();
  notes.setNoteInfo({ title: "Example meeting U" });
  notes.noteMemo.updateText(notes.noteStore.get().blocks[0].id, "Example line of U");
  await flow.startRecording();
  await settle();
  void flow.stopRecording();
  await settle(40);
  liveStore.set({ link: "up" });
  const owner = () => { const d = flow.device(); return d.at === "none" ? d : { at: d.at, phase: d.phase }; };
  assert.deepEqual(owner(), { at: "local", phase: "finishing" }, "the stopped recording is unnamed and owns the local note");

  await flow.newMeeting();
  await settle(40);
  assert.deepEqual(owner(), { at: "local", phase: "finishing" }, "the unnamed recording still owns the local note");
  assert.equal(prepareBodies.length, 0, "no new meeting is prepared while the recording is unnamed");
  assert.equal(pastStore.get().localView, true, "+ new meeting opens the recording's local note");
  assert.equal(readLocalNote()?.info.title, "Example meeting U");
  assert.ok(readLocalNote()?.blocks.some((b) => b.text === "Example line of U"));

  namedAs = "example-unnamed-1";
  for (const fn of [...online]) fn();
  await settle(60);
  assert.equal(readLocalNote(), null, "naming the meeting takes the local note");

  await flow.newMeeting();
  await settle(40);
  assert.equal(prepareBodies.length, 1, "+ new meeting prepares once the recording is named");
  const fresh = prepareBodies[0];
  assert.equal(fresh.title ?? "", "");
  assert.ok(!JSON.stringify(fresh).includes("Example line of U"), "the fresh meeting carries none of U's lines");
});
