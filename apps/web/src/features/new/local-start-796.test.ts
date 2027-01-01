import assert from "node:assert/strict";
import { after, before, beforeEach, describe, it, mock } from "node:test";
import { MeetingServer } from "../../../tests/meeting-server.ts";
import { noteInfoServers, unitsOf } from "../note/info-sync-fake.ts";

class FakeRecorder {
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;
  start() { setTimeout(() => this.ondataavailable?.({ data: new Blob(["synthetic chunk"]) }), 0); }
  stop() { this.state = "inactive"; this.onstop?.(); }
}

const keys = ["window", "navigator", "localStorage", "document", "MediaRecorder", "HTMLTextAreaElement", "HTMLInputElement", "location", "history", "sessionStorage"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const settle = async (n = 30) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 2)); };

const meetings = new Map<string, MeetingServer>();
const infos = noteInfoServers((sid) => unitsOf({ title: meeting(sid).title }));
const prepareBodies: Record<string, any>[] = [];
let started = 0;
let prepared = 0;
let holdStart: Promise<void> | null = null;
let failSessionReads = 0;
let holdReads: Promise<void> | null = null;
let deleteOnStart = false;
const gone = new Set<string>();

function meeting(sid: string): MeetingServer {
  let m = meetings.get(sid);
  if (!m) { m = new MeetingServer(); meetings.set(sid, m); }
  return m;
}

function create(sid: string, body: Record<string, any>): void {
  const m = meeting(sid);
  if (typeof body.title === "string") m.title = body.title;
  if (Array.isArray(body.memo_blocks)) m.memoFile = body.memo_blocks;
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
    MediaRecorder: FakeRecorder, HTMLTextAreaElement: class {}, HTMLInputElement: class {},
  })) Object.defineProperty(globalThis, key, { configurable: true, value });
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const u = new URL(url, "http://localhost");
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
    const sid = u.searchParams.get("id") ?? u.searchParams.get("session_id") ?? body?.session_id ?? "";
    if (u.pathname.endsWith("/start") && body?.prepare) {
      prepareBodies.push(body);
      const id = `example-next-${++prepared}`;
      create(id, body);
      return Response.json({ ok: true, session_id: id, session: { session_id: id, note_revision: "" } });
    }
    if (u.pathname.endsWith("/start")) {
      const id = body?.prepared_session_id ?? `example-started-${++started}`;
      if (!body?.prepared_session_id) create(id, body);
      if (deleteOnStart) gone.add(id);
      await holdStart;
      return Response.json({ ok: true, session_id: id, session: { session_id: id, note_revision: "" } });
    }
    if (/\/(session|inputs)$/.test(u.pathname)) await holdReads;
    if (gone.has(sid) && /\/(session|inputs|memo)$/.test(u.pathname)) return Response.json({ ok: false, error: "Example gone" }, { status: 404 });
    if (u.pathname.endsWith("/session")) {
      if (failSessionReads > 0) { failSessionReads -= 1; throw new TypeError("Synthetic network failure"); }
      return Response.json({ ok: true, session: { session_id: sid, status: "preparing", title: meeting(sid).title, note_revision: "" } });
    }
    if (u.pathname.endsWith("/inputs") && u.searchParams.get("part") === "info") return Response.json({ ok: true, ...infos.inputs(sid) });
    if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, ...meeting(sid).inputs(), participants_text: "", ...infos.inputs(sid) });
    if (u.pathname.endsWith("/memo") && body) {
      const saved = infos.memo(body);
      if (saved) {
        meeting(sid).title = infos.of(sid).units.title as string;
        return Response.json(saved);
      }
      return meeting(sid).memo(body);
    }
    if (u.pathname.endsWith("/transcribe")) return Response.json({ ok: true, job_id: `job-${sid}` });
    if (u.pathname.endsWith("/job")) return Response.json({ ok: true, job: { session_id: sid, stage: "awaiting_answer", result: {} } });
    return Response.json({ ok: true });
  });
});

after(() => {
  mock.restoreAll();
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

async function app() {
  const { liveStore } = await import("../../lib/live.ts");
  const { reg } = await import("../../registry.ts");
  const flow = await import("./flow.ts");
  const { flowStore } = await import("./flow-store.ts");
  const { pastStore } = await import("../past/past-store.ts");
  const notes = await import("../note/note-store.ts");
  const local = await import("../note/local-note.ts");
  reg.wsPast = { sid: () => null, bind() {}, reveal() {}, hide() {}, onStageChange() {}, async refreshChat() {}, async refreshDoc() {}, async refreshWikiStatus() {} };
  return { liveStore, flow, flowStore, pastStore, notes, local };
}

let subscribed = false;
beforeEach(async () => {
  const { pastStore, notes, local } = await app();
  if (!subscribed) {
    subscribed = true;
    pastStore.subscribe(() => {
      const s = pastStore.get().selected;
      if (s && notes.noteStore.get().sid !== s.session_id) void notes.bindNote(s, []);
    });
  }
  local.clearLocalNote();
});

async function typeOnLocalNote(title: string, text: string) {
  const { liveStore, notes } = await app();
  liveStore.set({ link: "down" });
  await notes.bindLocal();
  notes.setNoteInfo({ title });
  notes.noteMemo.updateText(notes.noteStore.get().blocks[0].id, text);
  liveStore.set({ link: "up" });
}

async function recordAndFinish() {
  const { flow, flowStore } = await app();
  await flow.startRecording();
  await settle();
  assert.equal(flowStore.get().isRecording, true);
  await flow.stopRecording();
  await settle(60);
}

describe("a local note carried into a meeting belongs to that meeting (#796)", () => {
  it("a direct start takes the local note, and the next new meeting starts empty", async () => {
    const { flow, local } = await app();
    await typeOnLocalNote("Example meeting A", "Example line of A");
    await recordAndFinish();
    const sid = "example-started-1";
    assert.equal(meeting(sid).title, "Example meeting A");
    assert.ok(meeting(sid).lines().includes("Example line of A"));
    await flow.newMeeting();
    await settle();
    const body = prepareBodies.at(-1);
    assert.ok(body, "the next new meeting was prepared");
    assert.notEqual(body.title, "Example meeting A", "the next meeting does not inherit meeting A's title");
    assert.ok(!(body.memo_blocks ?? []).some((b: { text: string }) => b.text === "Example line of A"), "nor its lines");
    assert.equal(local.localNoteStore.get().active, false, "the device keeps no copy once the meeting holds the note");
  });

  it("a line typed while the start request is out lands in that meeting exactly once", async () => {
    const { flow, flowStore, notes } = await app();
    if (flowStore.get().preparedSid) await (await import("./prepared.ts")).discardUntouchedPrepared();
    flowStore.set({ preparedSid: null });
    await typeOnLocalNote("Example meeting C", "Example line of C");
    let release!: () => void;
    holdStart = new Promise<void>((resolve) => { release = resolve; });
    const starting = flow.startRecording();
    await settle(5);
    const added = notes.noteMemo.split(notes.noteStore.get().blocks.at(-1)!.id)!;
    notes.noteMemo.updateText(added, "Example line typed while starting");
    release();
    holdStart = null;
    await starting;
    await settle(60);
    try {
      const lines = meeting(`example-started-${started}`).lines();
      assert.equal(lines.filter((t) => t === "Example line of C").length, 1, `(has ${JSON.stringify(lines)})`);
      assert.equal(lines.filter((t) => t === "Example line typed while starting").length, 1, `(has ${JSON.stringify(lines)})`);
    } finally {
      await flow.stopRecording();
      await settle(60);
    }
  });

  it("what a start has not carried yet survives a reload until it reaches that meeting, and nothing is left once it does", async () => {
    const { liveStore, flow, flowStore, notes, pastStore } = await app();
    flowStore.set({ preparedSid: null });
    await typeOnLocalNote("Example meeting R", "Example line of R");
    liveStore.set({ link: "down" });
    pastStore.set({ localView: true, viewSid: null, selected: null });
    let releaseStart!: () => void;
    let releaseReads!: () => void;
    holdStart = new Promise<void>((resolve) => { releaseStart = resolve; });
    holdReads = new Promise<void>((resolve) => { releaseReads = resolve; });
    const sid = () => `example-started-${started}`;
    const stored = () => Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i)!)
      .map((key) => [key, localStorage.getItem(key) ?? ""] as const);
    const slots = () => stored().filter(([key]) => key === `rmh:memo-kept:${sid()}`).map(([, raw]) => raw).join("\n");
    const infoDrafts = () => stored().filter(([key]) => key === "ax-meetings-draft").map(([, raw]) => raw).join("\n");
    const starting = flow.startRecording();
    try {
      await settle(5);
      notes.setNoteInfo({ title: "Example meeting R, renamed" });
      const added = notes.noteMemo.split(notes.noteStore.get().blocks.at(-1)!.id)!;
      notes.noteMemo.updateText(added, "Example line typed while R starts");
      releaseStart();
      holdStart = null;
      await settle(30);
      assert.ok(slots().includes("Example line typed while R starts"), "a reload before the reconcile still finds the late line for that meeting");
      assert.ok(infoDrafts().includes("Example meeting R, renamed"), "a reload before the reconcile still finds the late title for that meeting");
      releaseReads();
      holdReads = null;
      await starting;
      await settle(60);
      const lines = meeting(sid()).lines();
      assert.equal(lines.filter((t) => t === "Example line typed while R starts").length, 1, `(has ${JSON.stringify(lines)})`);
      assert.equal(meeting(sid()).title, "Example meeting R, renamed");
      assert.ok(!slots().includes("Example line typed while R starts"), "the kept line is gone once the meeting has it");
      assert.ok(!infoDrafts().includes("Example meeting R, renamed"), "the kept title is gone once the meeting has it");
      assert.equal(notes.noteStore.get().sid, sid());
      assert.equal((await import("../past/past-store.ts")).pastStore.get().restoreOffer, null, "the meeting does not open on a restore offer");
    } finally {
      releaseStart();
      holdStart = null;
      releaseReads();
      holdReads = null;
      await starting;
      await flow.stopRecording();
      await settle(60);
    }
  });

  it("a prepared meeting whose first promotion failed is not copied into the next one", async () => {
    const { flow, flowStore, local } = await app();
    flowStore.set({ preparedSid: null });
    await typeOnLocalNote("Example meeting B", "Example line of B");
    failSessionReads = 1;
    await flow.newMeeting();
    await settle();
    const first = flowStore.get().preparedSid;
    assert.ok(first, "the meeting was prepared");
    assert.equal(meeting(first).title, "Example meeting B");
    await recordAndFinish();
    await flow.newMeeting();
    await settle();
    const next = flowStore.get().preparedSid;
    assert.ok(next && next !== first, "a new meeting was prepared");
    assert.notEqual(meeting(next).title, "Example meeting B", "the next meeting does not inherit meeting B's title");
    assert.ok(!meeting(next).lines().includes("Example line of B"), "nor its lines");
    assert.equal(local.localNoteStore.get().active, false);
  });
});

describe("the moment a meeting takes the local note, the device note is gone (#796 round 2)", () => {
  it("after a start whose reads fail, the next local note is a new one and meeting B never lands in meeting A", async () => {
    const { flow, flowStore, liveStore, notes } = await app();
    flowStore.set({ preparedSid: null });
    await typeOnLocalNote("Example meeting A", "Example line of A");
    failSessionReads = 2;
    await recordAndFinish();
    failSessionReads = 0;
    const a = `example-started-${started}`;
    liveStore.set({ link: "down" });
    await flow.newMeeting();
    await notes.bindLocal();
    assert.equal(notes.noteStore.get().info.title, "", "the new local note starts empty");
    notes.setNoteInfo({ title: "Example meeting B" });
    notes.noteMemo.updateText(notes.noteStore.get().blocks[0].id, "Example line of B");
    liveStore.set({ link: "up" });
    await recordAndFinish();
    const b = `example-started-${started}`;
    assert.notEqual(b, a);
    assert.equal(meeting(a).title, "Example meeting A", "meeting A keeps its title");
    assert.ok(!meeting(a).lines().includes("Example line of B"), "meeting A gets none of meeting B's lines");
    assert.equal(meeting(b).title, "Example meeting B");
    assert.ok(meeting(b).lines().includes("Example line of B"));
  });

  it("a repeat new meeting after a start whose read failed seeds the new meeting and leaves meeting A alone", async () => {
    const { flow, flowStore } = await app();
    flowStore.set({ preparedSid: null });
    await typeOnLocalNote("Example meeting R", "Example line of R");
    failSessionReads = 1;
    await recordAndFinish();
    failSessionReads = 0;
    const a = `example-started-${started}`;
    flowStore.set({ preparedSid: null });
    await flow.newMeeting({ title: "", projectValue: "", projectEtc: "", venue: "Example venue R", agenda: "", meetingPurpose: "auto", participantsText: "Example person", participantsStatus: "" });
    await settle(60);
    assert.equal(meeting(a).title, "Example meeting R", "meeting A keeps its title");
    const body = prepareBodies.at(-1);
    assert.ok(body, "the repeat was prepared");
    assert.equal(body.venue, "Example venue R", "the new meeting gets the repeated venue");
    assert.equal(body.participants_text, "Example person", "and the repeated participants");
    assert.ok(!body.title, "but not meeting A's title");
  });

  it("a meeting deleted before the late lines reach it keeps them for that meeting, and the device note is gone", async () => {
    const { flow, flowStore, notes, local } = await app();
    flowStore.set({ preparedSid: null });
    await typeOnLocalNote("Example meeting D", "Example line of D");
    let release!: () => void;
    holdStart = new Promise<void>((resolve) => { release = resolve; });
    deleteOnStart = true;
    const starting = flow.startRecording();
    await settle(5);
    notes.setNoteInfo({ title: "Example late title of D" });
    const added = notes.noteMemo.split(notes.noteStore.get().blocks.at(-1)!.id)!;
    notes.noteMemo.updateText(added, "Example late line of D");
    release();
    holdStart = null;
    await starting;
    deleteOnStart = false;
    await settle(60);
    const d = `example-started-${started}`;
    try {
      assert.equal(local.readLocalNote(), null, "the device keeps no local note once the meeting took it");
      assert.ok(notes.retainedNotes(d).some((n) => n.changes.title === "Example late title of D"), "the late title is kept for meeting D");
      const kept: string[] = [];
      for (let i = 0; i < localStorage.length; i++) {
        const key = localStorage.key(i);
        if (key === `rmh:memo-kept:${d}`) kept.push(localStorage.getItem(key) ?? "");
      }
      assert.ok(kept.some((raw) => raw.includes("Example late line of D")), "the late line is kept for meeting D");
    } finally {
      await flow.stopRecording();
      await settle(60);
    }
    flowStore.set({ preparedSid: null });
    await flow.newMeeting();
    await settle(60);
    const body = prepareBodies.at(-1);
    assert.ok(body, "the next meeting was prepared");
    assert.ok(!String(body.title ?? "").includes("of D"), "the next meeting does not inherit meeting D's title");
    assert.ok(!(body.memo_blocks ?? []).some((b: { text: string }) => b.text.includes("of D")), "nor its lines");
  });

  it("the screen leaves the local note the moment a start takes it, even when the meeting cannot be read yet", async () => {
    const { flow, flowStore, notes, local } = await app();
    flowStore.set({ preparedSid: null });
    await typeOnLocalNote("Example meeting E", "Example line of E");
    failSessionReads = 1;
    await flow.startRecording();
    assert.notEqual(notes.noteStore.get().mode, "local", "the screen no longer edits the local note");
    await settle();
    failSessionReads = 0;
    notes.setNoteInfo({ title: "Example edit after the start" });
    assert.equal(local.readLocalNote(), null, "an edit after the start does not bring the local note back");
    await flow.stopRecording();
    await settle(60);
    flowStore.set({ preparedSid: null });
    await flow.newMeeting();
    await settle(60);
    const body = prepareBodies.at(-1);
    assert.ok(body, "the next meeting was prepared");
    assert.notEqual(body.title, "Example meeting E", "the next meeting does not inherit meeting E's title");
    assert.ok(!(body.memo_blocks ?? []).some((b: { text: string }) => b.text === "Example line of E"), "nor its lines");
  });
});
