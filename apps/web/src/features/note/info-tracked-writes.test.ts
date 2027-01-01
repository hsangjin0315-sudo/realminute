import assert from "node:assert/strict";
import { afterEach, before, beforeEach, describe, it, mock } from "node:test";
import type { Session } from "../../types.ts";
import { liveStore, startLive } from "../../lib/live.ts";
import { noteInfoServers, unitsOf } from "./info-sync-fake.ts";
import type { InfoCasBody } from "./info-sync.ts";
import { memoRead } from "./memo-sync-fake.ts";

const BASE = "Example base title";
const PROJECTS = [{ id: "p1", label: "Example Alpha" }];

class MemoryStorage {
  values = new Map<string, string>();
  broken = false;
  get length() { return this.values.size; }
  key(index: number) { return [...this.values.keys()][index] ?? null; }
  getItem(key: string) { return this.values.get(key) ?? null; }
  setItem(key: string, value: string) { if (this.broken) throw new Error("Example quota"); this.values.set(key, value); }
  removeItem(key: string) { this.values.delete(key); }
}
class Socket {
  static OPEN = 1;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  constructor() { socket = this; }
  send() {}
  message(msg: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(msg) }); }
}

let socket: Socket;
let note: typeof import("./note-store.ts");
let carry: typeof import("./carry.ts");
let timers: Map<number, { fn: () => void; ms: number }>;
let nextTimer = 0;
const events = new Map<string, () => void>();
let infos: ReturnType<typeof noteInfoServers>;
let infoPosts: { body: InfoCasBody; keepalive: boolean }[];
let held: { release(ok: boolean): void }[];
let hold: boolean;
let failNext: number;
let goneNext: number;
let infoReads: number;
let heldOpen: { sid: string; gate: Promise<void>; open(): void } | null;
let seq = 0;
let sid = "";

const pump = async () => { for (let i = 0; i < 60; i++) await Promise.resolve(); };
const session = (id: string) => ({
  session_id: id, title: BASE, venue: "", agenda: "", project: "", project_source: "", project_id: "",
  meeting_purpose: "auto", author_model: "spark", note_revision: "", status: "preparing",
}) as unknown as Session;
const titlePosts = () => infoPosts.filter((p) => p.body.info_cas.title);
const server = () => infos.of(sid).units;
const screen = () => note.noteStore.get().info;
const signal = () => socket.message({ t: "session", session: { session_id: sid, status: "preparing", info_rev: infos.of(sid).rev() } });
async function run(ms: number): Promise<void> {
  for (const [id, timer] of [...timers]) if (timer.ms === ms) { timers.delete(id); timer.fn(); }
  await pump();
}
async function drain(): Promise<void> {
  await pump();
  for (let i = 0; i < 20 && timers.size; i++) {
    for (const [id, timer] of [...timers]) { timers.delete(id); timer.fn(); }
    await pump();
  }
}
async function open(projects: { id: string; label: string }[] = []): Promise<void> {
  await note.bindNote(session(sid), projects);
  assert.equal(note.noteStore.get().loaded, true);
}

describe("every info write this screen makes is a tracked info_cas write", () => {
  before(async () => {
    Object.assign(globalThis, {
      window: {
        setTimeout: (fn: () => void, ms: number) => { const id = ++nextTimer; timers.set(id, { fn, ms }); return id; },
        clearTimeout: (id: number) => { timers.delete(id); },
        addEventListener: (name: string, fn: () => void) => { events.set(name, fn); },
      },
      document: { activeElement: null, addEventListener: () => {} },
      HTMLTextAreaElement: class {},
      HTMLInputElement: class {},
      location: { protocol: "https:", host: "demo.example" },
      WebSocket: Socket,
    });
    timers = new Map();
    note = await import("./note-store.ts");
    carry = await import("./carry.ts");
    startLive();
    socket!.onopen?.();
  });

  beforeEach(() => {
    seq += 1;
    sid = `example-tracked-${seq}`;
    Object.assign(globalThis, { localStorage: new MemoryStorage() });
    timers.clear();
    infos = noteInfoServers(() => unitsOf({ title: BASE }));
    infoPosts = [];
    held = [];
    hold = false;
    failNext = 0;
    goneNext = 0;
    infoReads = 0;
    heldOpen = null;
    liveStore.set({ link: "up" });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = String(url);
      if (path.includes("/api/meetings/inputs")) {
        const q = new URL(path, "https://demo.example").searchParams;
        const id = q.get("session_id") ?? "";
        const data = infos.inputs(id);
        if (q.get("part") === "info") { infoReads += 1; return Response.json({ ok: true, ...data }); }
        if (heldOpen?.sid === id) await heldOpen.gate;
        return Response.json({ ok: true, memo_blocks: [], ...memoRead([]), ...data });
      }
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (body.info_cas) {
        infoPosts.push({ body, keepalive: !!init?.keepalive });
        if (failNext > 0) { failNext -= 1; return Response.json({ ok: false, error: "Example failure" }, { status: 500 }); }
        if (goneNext > 0) { goneNext -= 1; return Response.json({ ok: false, error: "Example gone" }, { status: 404 }); }
        if (!hold) return Response.json(infos.memo(body));
        return new Promise<Response>((resolve) => {
          held.push({ release: (ok) => resolve(ok ? Response.json(infos.memo(body)) : Response.json({ ok: false, error: "Example failure" }, { status: 500 })) });
        });
      }
      return Response.json({ ok: true });
    });
  });

  afterEach(async () => {
    hold = false;
    for (const h of held.splice(0)) h.release(true);
    heldOpen?.open();
    await pump();
    timers.clear();
    await note.bindNote(null, []);
    for (const h of held.splice(0)) h.release(true);
    await pump();
    mock.restoreAll();
  });

  it("a 기타 project typed as a listed project's label saves once and stops", async () => {
    await open(PROJECTS);
    note.setNoteInfo({ projectValue: note.PROJECT_ETC });
    note.setNoteInfo({ projectEtc: "Example Alpha" });
    note.flushNoteInfo();
    await pump();
    for (let i = 0; i < 5; i++) await run(300);
    const projectPosts = infoPosts.filter((p) => p.body.info_cas.project);
    assert.equal(projectPosts.length, 1, "the screen does not resend a value the server already holds");
    assert.deepEqual(server().project, { project: "Example Alpha", project_source: "etc", project_id: "" });
    assert.equal(note.noteUnsaved().info, false);
  });

  it("clicking stop right after typing (the field blurs first) waits for that save and carries nothing", async () => {
    await open();
    hold = true;
    note.setNoteInfo({ title: `${BASE} typed` });
    note.flushNoteInfo();
    await pump();
    assert.equal(titlePosts().length, 1);
    const carrying = carry.carryNote("stop", sid);
    await pump();
    held.shift()!.release(true);
    const c = await carrying;
    assert.equal(c.body.title, undefined, "the stop does not carry a title its own save already stored");
    c.accepted(sid);
    await pump();
    await drain();
    assert.equal(titlePosts().length, 1, "no second write of the same title");
    assert.equal(server().title, `${BASE} typed`);
    assert.equal(screen().title, `${BASE} typed`);
  });

  it("pressing stop before the save timer saves through info_cas first and carries nothing", async () => {
    await open();
    note.setNoteInfo({ title: `${BASE} typed` });
    const c = await carry.carryNote("stop", sid);
    assert.equal(c.body.title, undefined);
    assert.equal(server().title, `${BASE} typed`);
  });

  it("a stop that had to carry a title it could not save does not merge it back as a teammate's insert", async () => {
    await open();
    failNext = 2;
    note.setNoteInfo({ title: `${BASE} A` });
    note.flushNoteInfo();
    await pump();
    note.setNoteInfo({ title: `${BASE} AB` });
    const c = await carry.carryNote("stop", sid);
    assert.equal(c.body.title, `${BASE} AB`, "the stop still carries what the screen could not save");
    c.accepted(sid);
    await pump();
    infos.of(sid).outside("title", `${BASE} AB`);
    note.setNoteInfo({ title: `${BASE} ABC` });
    await drain();
    assert.equal(server().title, `${BASE} ABC`);
    assert.equal(screen().title, `${BASE} ABC`);
  });

  it("a stop body that lands after a newer save is undone, and a teammate's later title is kept", async () => {
    await open();
    failNext = 2;
    note.setNoteInfo({ title: `${BASE} A` });
    note.flushNoteInfo();
    await pump();
    const c = await carry.carryNote("stop", sid);
    assert.equal(c.body.title, `${BASE} A`);
    c.accepted(sid);
    await drain();
    assert.equal(server().title, `${BASE} A`);
    note.setNoteInfo({ title: `${BASE} AB` });
    await drain();
    assert.equal(server().title, `${BASE} AB`);
    infos.of(sid).outside("title", `${BASE} A`);
    signal();
    await drain();
    assert.equal(screen().title, `${BASE} AB`, "the late stop does not silently take back the newer title");
    assert.equal(server().title, `${BASE} AB`);
    infos.of(sid).outside("title", "Example teammate title");
    signal();
    await drain();
    assert.equal(screen().title, "Example teammate title");
    assert.equal(server().title, "Example teammate title");
  });

  it("a keepalive sent on hide is the field's write: after returning, typing on continues it without a duplicate", async () => {
    await open();
    note.setNoteInfo({ title: `${BASE} A` });
    events.get("pagehide")!();
    await pump();
    assert.equal(titlePosts().filter((p) => p.keepalive).length, 1);
    assert.equal(server().title, `${BASE} A`);
    note.setNoteInfo({ title: `${BASE} AB` });
    await drain();
    assert.equal(server().title, `${BASE} AB`);
    assert.equal(screen().title, `${BASE} AB`);
  });

  it("a keepalive'd title that a teammate removed is not written again on return", async () => {
    await open();
    note.setNoteInfo({ title: `${BASE} X` });
    events.get("pagehide")!();
    await pump();
    assert.equal(server().title, `${BASE} X`);
    infos.of(sid).outside("title", BASE);
    await drain();
    assert.equal(server().title, BASE, "the removed title stays removed");
    assert.equal(screen().title, BASE);
  });

  it("hiding twice sends the same write, not a second one", async () => {
    await open();
    hold = true;
    note.setNoteInfo({ title: `${BASE} X` });
    events.get("pagehide")!();
    events.get("pagehide")!();
    await pump();
    const writes = titlePosts().map((p) => p.body.info_cas.title!.write);
    assert.equal(writes.length, 2);
    assert.equal(writes[0], writes[1]);
  });

  it("a teammate's change announced while the note is opening is read after it opens", async () => {
    let openGate!: () => void;
    heldOpen = { sid, gate: new Promise<void>((resolve) => { openGate = resolve; }), open: () => openGate() };
    const opening = note.bindNote(session(sid), []);
    await pump();
    infos.of(sid).outside("title", "Example teammate title");
    signal();
    heldOpen.open();
    await opening;
    await pump();
    assert.equal(screen().title, "Example teammate title");
  });

  it("a conflict answered after the meeting went to the trash keeps no extra copy", async () => {
    await open();
    hold = true;
    note.setNoteInfo({ title: `${BASE} A` });
    note.flushNoteInfo();
    await pump();
    infos.of(sid).outside("title", BASE.slice(0, -1));
    note.freezeNoteSaves(sid);
    const kept = note.retainedNotes(sid).length;
    held.shift()!.release(true);
    await pump();
    assert.equal(note.retainedNotes(sid).length, kept);
  });

  it("info kept only in memory counts as unsaved, so an automatic reload waits", async () => {
    await open();
    const info = { ...screen() };
    await note.bindNote(null, []);
    await pump();
    assert.equal(note.noteUnsaved().info, false);
    (globalThis.localStorage as unknown as MemoryStorage).broken = true;
    note.retainNoteInfo(sid, info, { title: `${BASE} kept` });
    assert.equal(note.noteUnsaved().info, true);
  });

  it("stopping while a Korean syllable is still being composed carries it instead of sending it half-made, and the field stays composing", async () => {
    await open();
    note.noteInfoComposing("title", true);
    note.setNoteInfo({ title: `${BASE} ㅎ` });
    const c = await carry.carryNote("stop", sid);
    assert.equal(titlePosts().length, 0, "the half-made syllable is not saved through info_cas");
    assert.equal(c.body.title, `${BASE} ㅎ`, "the stop carries what the screen shows");
    infos.of(sid).outside("title", "Example teammate title");
    signal();
    await drain();
    assert.equal(screen().title, `${BASE} ㅎ`, "a teammate's title waits until the composition ends");
  });

  it("starting a recording does not wait for an info save to answer: it sends what is pending and goes on", async () => {
    await open();
    hold = true;
    note.setNoteInfo({ title: `${BASE} A` });
    note.flushNoteInfo();
    note.setNoteInfo({ venue: "Example venue" });
    let done = false;
    const starting = carry.carryNote("start", sid).then((c) => { done = true; return c; });
    await pump();
    assert.equal(done, true, "the start does not wait for the held title save");
    assert.equal(infoPosts.filter((p) => p.body.info_cas.venue).length, 1, "the unsent venue goes out as info_cas now");
    hold = false;
    for (const h of held.splice(0)) h.release(true);
    await starting;
    await drain();
    assert.equal(server().title, `${BASE} A`);
    assert.equal(server().venue, "Example venue");
  });

  it("returning from the background and opening another meeting within the retry wait still confirms the hide-time save", async () => {
    await open();
    note.setNoteInfo({ title: `${BASE} X` });
    events.get("pagehide")!();
    await pump();
    assert.equal(server().title, `${BASE} X`);
    const other = `${sid}-other`;
    await note.bindNote(session(other), []);
    await pump();
    infos.of(sid).outside("title", "Example teammate title");
    const c = await carry.carryNote("stop", sid);
    assert.equal(c.body.title, undefined, "the stop does not carry a title the hide-time save already stored");
    assert.equal(server().title, "Example teammate title");
  });

  it("a retry the screen can no longer send (the note was frozen) does not hold the field as in flight", async () => {
    await open();
    failNext = 1;
    note.setNoteInfo({ title: `${BASE} A` });
    note.flushNoteInfo();
    await pump();
    note.freezeNoteSaves(sid);
    await run(3000);
    infos.of(sid).outside("venue", "Example venue");
    signal();
    await drain();
    assert.equal(infoReads, 1, "a teammate's change is still read");
    assert.equal(titlePosts().length, 1, "the frozen note is not written again");
    assert.equal(note.noteUnsaved().info, true, "the title the server never stored still counts as unsaved");
    infos.of(sid).outside("title", `${BASE} A`);
    signal();
    await drain();
    assert.equal(note.noteUnsaved().info, false, "once the server holds the same title nothing is left unsaved, so an automatic reload can go on");
  });

  it("a save answered 404 does not hold the field as in flight", async () => {
    await open();
    goneNext = 1;
    note.setNoteInfo({ title: `${BASE} A` });
    note.flushNoteInfo();
    await pump();
    infos.of(sid).outside("venue", "Example venue");
    signal();
    await drain();
    assert.equal(screen().venue, "Example venue", "a teammate's change is still read");
    assert.equal(titlePosts().length, 1, "the gone note is not written again");
  });
});
