import assert from "node:assert/strict";
import { afterEach, beforeEach, it, mock } from "node:test";
import { liveStore } from "../../lib/live.ts";
import type { Session } from "../../types.ts";
import { carryNote } from "./carry.ts";
import { noteInfoServers, unitsOf } from "./info-sync-fake.ts";
import type { InfoCasBody } from "./info-sync.ts";
import { bindNote, flushNoteInfo, freezeNoteSaves, noteStore, retainedNotes, setNoteInfo } from "./note-store.ts";
import { memoRead } from "./memo-sync-fake.ts";

const keys = ["window", "localStorage", "document", "HTMLTextAreaElement", "HTMLInputElement"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));

let seq = 0;
let sidA = "";
let sidB = "";
let timers: Map<number, () => void>;
let posts: { sid: string; body: InfoCasBody; release: (ok: boolean) => void; released: boolean }[];
let applied: string[];
let people: Record<string, string>;
let heldInputs: { sid: string; release: () => void } | null;
let infos: ReturnType<typeof noteInfoServers>;

const session = (sid: string, title: string) => ({
  session_id: sid, title, venue: "", agenda: "", project: "", project_source: "", project_id: "",
  meeting_purpose: "auto", author_model: "spark", note_revision: "", status: "preparing",
}) as unknown as Session;

const pump = async (n = 60) => { for (let i = 0; i < n; i++) await Promise.resolve(); };
const pending = () => posts.filter((p) => !p.released);
const titleOf = (p: { body: InfoCasBody }) => p.body.info_cas.title?.value;
const serverTitle = (sid: string) => infos.of(sid).units.title;
const fireTimers = () => { for (const [id, fn] of [...timers]) { timers.delete(id); fn(); } };
async function drain(): Promise<void> {
  for (let guard = 0; guard < 12; guard++) {
    const open = pending();
    if (open.length) open[0].release(true);
    else if (timers.size) fireTimers();
    else return;
    await pump();
  }
}

beforeEach(() => {
  seq += 1;
  sidA = `example-order-a-${seq}`;
  sidB = `example-order-b-${seq}`;
  timers = new Map();
  posts = [];
  applied = [];
  people = {};
  heldInputs = null;
  infos = noteInfoServers((sid) => unitsOf({ title: sid === sidA ? "Example base title" : "Example other title" }, people[sid] ?? ""));
  let next = 0;
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    setTimeout: (fn: () => void) => { timers.set(++next, fn); return next; },
    clearTimeout: (id: number) => { timers.delete(id); },
    addEventListener() {},
  } });
  const store = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => { store.set(k, String(v)); },
    removeItem: (k: string) => { store.delete(k); },
    get length() { return store.size; },
    key: (i: number) => [...store.keys()][i] ?? null,
  } });
  Object.defineProperty(globalThis, "document", { configurable: true, value: { activeElement: null, addEventListener() {} } });
  Object.defineProperty(globalThis, "HTMLTextAreaElement", { configurable: true, value: class {} });
  Object.defineProperty(globalThis, "HTMLInputElement", { configurable: true, value: class {} });
  liveStore.set({ link: "down" });
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const raw = String(url);
    if ((init?.method ?? "GET").toUpperCase() === "POST" && raw.includes("/api/meetings/memo")) {
      const body = JSON.parse(init?.body as string) as InfoCasBody;
      const entry = { sid: String(body.session_id), body, release: (_ok: boolean) => {}, released: false };
      posts.push(entry);
      return new Promise<Response>((resolve) => {
        entry.release = (ok) => {
          if (entry.released) return;
          entry.released = true;
          if (!ok) { resolve(Response.json({ ok: false, error: "Example failure" }, { status: 500 })); return; }
          if (titleOf(entry)) applied.push(titleOf(entry) as string);
          resolve(Response.json(infos.memo(body)));
        };
      });
    }
    if (raw.includes("/api/meetings/inputs")) {
      const url2 = new URL(raw, "http://localhost");
      const sid = url2.searchParams.get("session_id") ?? "";
      if (url2.searchParams.get("part") === "info") return Response.json({ ok: true, ...infos.inputs(sid) });
      if (url2.searchParams.get("part") === "memo") return Response.json({ ok: true, ...memoRead([]) });
      if (heldInputs?.sid === sid) await new Promise<void>((resolve) => { heldInputs!.release = resolve; });
      return Response.json({ ok: true, memo_blocks: [], ...memoRead([]), participants_text: people[sid] ?? "", ...infos.inputs(sid) });
    }
    return Response.json({ ok: true });
  });
});

afterEach(async () => {
  heldInputs?.release();
  for (let guard = 0; guard < 6 && (pending().length || timers.size); guard++) {
    for (const entry of pending()) entry.release(true);
    await pump();
    timers.clear();
  }
  await pump();
  await bindNote(null, []);
  mock.restoreAll();
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

async function openA(): Promise<void> {
  await bindNote(session(sidA, "Example base title"), []);
  assert.equal(noteStore.get().loaded, true);
}

it("keeps info saves in typed order: the second waits for the first, so the network cannot reorder them", async () => {
  await openA();
  setNoteInfo({ title: "Example pending title" });
  flushNoteInfo();
  await pump();
  setNoteInfo({ title: "Example latest title" });
  flushNoteInfo();
  await pump();
  assert.equal(posts.length, 1, "the second save waits for the first");
  posts[0].release(true);
  await pump();
  const afterFirst = infos.of(sidA).read().info.title.token;
  flushNoteInfo();
  await pump();
  assert.equal(posts.length, 2);
  assert.equal(posts[1].body.info_cas.title?.base, afterFirst, "the second save builds on what the first one stored");
  posts[1].release(true);
  await pump();
  assert.deepEqual(applied, ["Example pending title", "Example latest title"]);
  assert.equal(serverTitle(sidA), "Example latest title");
});

it("keeps a later timer save behind the save already in flight", async () => {
  await openA();
  setNoteInfo({ title: "Example pending title" });
  flushNoteInfo();
  await pump();
  assert.equal(posts.length, 1);
  setNoteInfo({ title: "Example third title" });
  fireTimers();
  await pump();
  assert.equal(posts.length, 1, "the timer save waits for the request in flight");
  posts[0].release(true);
  await pump();
  fireTimers();
  await pump();
  assert.equal(posts.length, 2);
  assert.equal(titleOf(posts[1]), "Example third title");
  posts[1].release(true);
  await pump();
  assert.equal(serverTitle(sidA), "Example third title");
});

it("leaving a note after a failed save keeps the latest value, not the failed one, for the restore offer and the stop", async () => {
  await openA();
  setNoteInfo({ title: "Example pending title" });
  flushNoteInfo();
  await pump();
  posts[0].release(false);
  await pump();
  assert.match(noteStore.get().infoMsg, /저장하지 못했습니다/);
  setNoteInfo({ title: "Example latest title" });
  await bindNote(session(sidB, "Example other title"), []);
  await pump();
  assert.equal(pending().length, 1, "leaving sends the waiting retry at once");
  pending()[0].release(false);
  await pump();
  assert.equal(noteStore.get().sid, sidB);
  const kept = retainedNotes(sidA).filter((entry) => entry.changes.title === "Example latest title");
  assert.equal(kept.length, 1, "a departure that could not save keeps the latest title for the restore offer");
  assert.equal(retainedNotes(sidA).some((entry) => entry.changes.title === "Example pending title"), false);
  const carry = await carryNote("stop", sidA);
  assert.equal(carry.body.title, "Example latest title", "the stop carries the latest title");
});

it("a save queued behind one in flight goes to its own meeting after the note moves on", async () => {
  people[sidA] = "Example A people";
  people[sidB] = "Example B people";
  await openA();
  setNoteInfo({ title: "Example first title" });
  flushNoteInfo();
  await pump();
  setNoteInfo({ title: "Example queued title" });
  flushNoteInfo();
  await pump();
  assert.equal(posts.length, 1, "the second save waits for the first");
  heldInputs = { sid: sidB, release: () => {} };
  const leaving = bindNote(session(sidB, "Example other title"), []);
  await pump();
  await drain();
  heldInputs.release();
  await leaving;
  assert.equal(noteStore.get().sid, sidB);
  assert.deepEqual(posts.filter((p) => p.sid === sidB), [], "nothing typed on A is written into B");
  assert.equal(serverTitle(sidA), "Example queued title", "A gets the title typed last");
  assert.equal(serverTitle(sidB), "Example other title");
});

it("a timer set while a save waits is still cancelled and sent when the note is left", async () => {
  people[sidA] = "Example A people";
  people[sidB] = "Example B people";
  await openA();
  setNoteInfo({ title: "Example first title" });
  flushNoteInfo();
  await pump();
  setNoteInfo({ title: "Example queued title" });
  flushNoteInfo();
  await pump();
  setNoteInfo({ title: "Example last title" });
  posts[0].release(true);
  await pump();
  heldInputs = { sid: sidB, release: () => {} };
  const leaving = bindNote(session(sidB, "Example other title"), []);
  await pump();
  await drain();
  fireTimers();
  await pump();
  await drain();
  heldInputs.release();
  await leaving;
  assert.deepEqual(posts.filter((p) => p.sid === sidB), [], "a leftover timer never saves A's edits into B");
  assert.equal(serverTitle(sidA), "Example last title");
  assert.equal(serverTitle(sidB), "Example other title");
});

it("a meeting moved to the trash sends none of its queued saves", async () => {
  await openA();
  setNoteInfo({ title: "Example first title" });
  flushNoteInfo();
  await pump();
  setNoteInfo({ title: "Example queued title" });
  flushNoteInfo();
  await pump();
  assert.equal(posts.length, 1, "the second save waits for the first");
  freezeNoteSaves(sidA);
  posts[0].release(true);
  await pump();
  fireTimers();
  flushNoteInfo();
  await pump();
  assert.equal(posts.length, 1, "nothing more is sent to a meeting in the trash");
});

it("a departure save that succeeded leaves nothing for the stop to carry back", async () => {
  await openA();
  setNoteInfo({ title: "Example first title" });
  flushNoteInfo();
  await pump();
  setNoteInfo({ title: "Example last title" });
  heldInputs = { sid: sidB, release: () => {} };
  const leaving = bindNote(session(sidB, "Example other title"), []);
  await pump();
  await drain();
  heldInputs.release();
  await leaving;
  assert.equal(serverTitle(sidA), "Example last title");
  assert.deepEqual(retainedNotes(sidA), [], "nothing is left for a restore offer");
  const carry = await carryNote("stop", sidA);
  assert.equal(carry.body.title, undefined, "the stop does not send back a title the meeting already holds");
});
