import assert from "node:assert/strict";
import { after, before, it, mock } from "node:test";
import { MeetingServer } from "../../../tests/meeting-server.ts";

const keys = ["window", "navigator", "localStorage", "document", "MediaRecorder", "HTMLTextAreaElement", "HTMLInputElement", "location", "history", "sessionStorage"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const settle = async (n = 30) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 2)); };
const meetings = new Map<string, MeetingServer>();
const prepareBodies: Record<string, any>[] = [];
let uploads = 0;
let failPrepare = false;
let openUpload!: () => void;
const uploadGate = new Promise<void>((r) => { openUpload = r; });

function meeting(sid: string): MeetingServer {
  let m = meetings.get(sid);
  if (!m) { m = new MeetingServer(); meetings.set(sid, m); }
  return m;
}

before(() => {
  const storage = new Map<string, string>();
  for (const [key, value] of Object.entries({
    window: {
      setTimeout: (fn: () => void, ms = 0) => (ms >= 5000 ? 0 : setTimeout(fn, 0)),
      clearTimeout: (id: unknown) => clearTimeout(id as never), setInterval: () => 0, clearInterval() {},
      addEventListener() {}, removeEventListener() {}, confirm: () => false,
    },
    navigator: { onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [], getAudioTracks: () => [] }) } },
    localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); }, removeItem: (k: string) => { storage.delete(k); }, get length() { return storage.size; }, key: (i: number) => [...storage.keys()][i] ?? null },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    document: { activeElement: null, visibilityState: "visible", getElementById: () => null, addEventListener() {}, removeEventListener() {} },
    location: { protocol: "https:", host: "realminute.example", hash: "", pathname: "/", search: "" },
    history: { replaceState() {} },
    MediaRecorder: class {}, HTMLTextAreaElement: class {}, HTMLInputElement: class {},
  })) Object.defineProperty(globalThis, key, { configurable: true, value });
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(url, "http://localhost");
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
    const sid = u.searchParams.get("id") ?? u.searchParams.get("session_id") ?? body?.session_id ?? "";
    if (u.pathname.endsWith("/upload")) {
      uploads += 1;
      await uploadGate;
      meeting("example-upload").title = u.searchParams.get("title") ?? "";
      return Response.json({ ok: true, session_id: "example-upload" });
    }
    if (u.pathname.endsWith("/start") && body?.prepare) {
      prepareBodies.push(body);
      if (failPrepare) return Response.json({ ok: false, error: "Synthetic prepare failure" }, { status: 503 });
      const id = `example-next-${prepareBodies.length}`;
      meeting(id).title = body.title ?? "";
      return Response.json({ ok: true, session_id: id, session: { session_id: id, note_revision: "" } });
    }
    if (u.pathname.endsWith("/stop")) {
      const m = meeting(sid);
      if (typeof body.title === "string") m.title = body.title;
      if (Array.isArray(body.memo_blocks)) m.memoFile = body.memo_blocks;
      return Response.json({ ok: true });
    }
    if (u.pathname.endsWith("/session")) {
      return Response.json({ ok: true, session: { session_id: sid, status: "preparing", title: meeting(sid).title, note_revision: "" } });
    }
    if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, ...meeting(sid).inputs(), participants_text: "" });
    if (u.pathname.endsWith("/memo") && body) return meeting(sid).memo(body);
    if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, job_id: `job-${sid}` });
    if (u.pathname.endsWith("/job")) return Response.json({ ok: true, job: { session_id: sid, stage: "awaiting_answer", result: {} } });
    return Response.json({ ok: true });
  });
});

after(() => {
  mock.restoreAll();
  keys.forEach((key, i) => {
    const d = original[i];
    if (d) Object.defineProperty(globalThis, key, d);
    else Reflect.deleteProperty(globalThis, key);
  });
});

it("an upload from the local note keeps that note until the upload names its meeting, and every edit reaches that meeting (#796)", async () => {
  const { liveStore } = await import("../../lib/live.ts");
  const { reg } = await import("../../registry.ts");
  const flow = await import("./flow.ts");
  const { pastStore } = await import("../past/past-store.ts");
  const notes = await import("../note/note-store.ts");
  const { readLocalNote } = await import("../note/local-note.ts");
  reg.wsPast = { sid: () => null, bind() {}, reveal() {}, hide() {}, onStageChange() {}, async refreshChat() {}, async refreshDoc() {}, async refreshWikiStatus() {} } as any;
  pastStore.subscribe(() => {
    const s = pastStore.get().selected;
    if (s && notes.noteStore.get().sid !== s.session_id) void notes.bindNote(s, []);
  });
  const line = () => notes.noteStore.get().blocks[0].id;

  liveStore.set({ link: "down" });
  await notes.bindLocal();
  notes.setNoteInfo({ title: "Example meeting U" });
  notes.noteMemo.updateText(line(), "Example line of U");
  liveStore.set({ link: "up" });
  flow.onFileChosen(new File(["synthetic audio"], "example-u.wav", { type: "audio/wav" }));
  void flow.uploadAndMake({ force_short: true });
  await settle(40);
  assert.equal(uploads, 1, "the upload is in flight");
  notes.noteMemo.updateText(line(), "Example line of U, typed during the upload");

  failPrepare = true;
  await flow.newMeeting();
  await settle(40);
  assert.equal(prepareBodies.length, 0, "no new meeting is prepared while the upload is unnamed");
  assert.equal(pastStore.get().localView, true, "+ new meeting opens the upload's local note");
  assert.equal(notes.noteStore.get().mode, "local");
  assert.equal(notes.noteStore.get().info.title, "Example meeting U");
  notes.setNoteInfo({ title: "Example meeting U, final" });
  await settle(10);
  assert.equal(readLocalNote()?.info.title, "Example meeting U, final");

  openUpload();
  await settle(150);
  const u = meeting("example-upload");
  assert.equal(u.title, "Example meeting U, final", "the last title reaches the uploaded meeting");
  assert.deepEqual(u.lines().filter(Boolean), ["Example line of U, typed during the upload"], "the line typed during the upload reaches it once");
  assert.equal(readLocalNote(), null, "the upload's meeting took the local note");
  assert.equal(notes.noteStore.get().sid, "example-upload", "the screen follows the note to its meeting");

  failPrepare = false;
  await flow.newMeeting();
  await settle(40);
  assert.equal(prepareBodies.length, 1, "+ new meeting prepares once the upload is named");
  assert.equal(prepareBodies[0].title ?? "", "");
  assert.ok(!JSON.stringify(prepareBodies[0]).includes("Example line of U"), "the fresh meeting carries none of U's lines");
});
