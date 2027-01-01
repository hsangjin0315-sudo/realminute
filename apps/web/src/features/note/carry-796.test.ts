import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import { liveStore } from "../../lib/live.ts";
import { accessStore } from "../access/access-store.ts";
import { pastStore, recheckAccess } from "../past/past-store.ts";
import type { Session } from "../../types.ts";
import { carryNote, carryRecordingNote, takeRecordingNoteIntoStop } from "./carry.ts";
import { noteInfoServers, unitsOf } from "./info-sync-fake.ts";
import type { InfoCasBody } from "./info-sync.ts";
import { openRecordingNote, readLocalNote, writeLocalNote, clearLocalNote } from "./local-note.ts";
import { memoLinesOn, memoRead } from "./memo-sync-fake.ts";
import {
  bindNote, flushNoteInfo, forceReloadNoteAfterRestore, noteMemo, noteStore, refreshNoteInfo, retainRefusedInfo, retainedNotes, setNoteInfo, type NoteInfo,
} from "./note-store.ts";

const keys = ["window", "localStorage", "document", "HTMLTextAreaElement", "HTMLInputElement"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const tick = () => new Promise((r) => setTimeout(r, 2));
const settle = async (n = 15) => { for (let i = 0; i < n; i++) await tick(); };

const emptyInfo: NoteInfo = {
  title: "", projectValue: "", projectEtc: "", venue: "", agenda: "", meetingPurpose: "auto", authorModel: "spark", participantsStatus: "", participantsText: "",
};
const line = (id: string, text: string) => ({ id, text, clockTs: null, audioSec: null, source: "pre" as const, updatedTs: null });

let seq = 0;
let directOk: boolean;
let memos: Map<string, unknown>;
let infoOk: boolean;
let infos: ReturnType<typeof noteInfoServers>;
let posts: Record<string, unknown>[];
let infoTries: InfoCasBody[];
let held: { release: () => void } | null;

const session = (sid: string, title = "") => ({
  session_id: sid, title, venue: "", agenda: "", project: "", project_source: "", project_id: "",
  meeting_purpose: "auto", author_model: "spark", note_revision: "", status: "preparing",
}) as unknown as Session;

beforeEach(() => {
  seq += 1;
  directOk = true;
  memos = new Map();
  infoOk = true;
  infos = noteInfoServers((sid) => unitsOf(session(sid)));
  posts = [];
  infoTries = [];
  held = null;
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    setTimeout: (fn: () => void, ms = 0) => (ms >= 3000 ? 0 : setTimeout(fn, 0)),
    clearTimeout: (id: unknown) => clearTimeout(id as never),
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
  liveStore.set({ link: "up" });
  clearLocalNote();
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const raw = String(url);
    if ((init?.method ?? "GET").toUpperCase() === "POST" && raw.includes("/api/meetings/memo")) {
      const body = JSON.parse(init?.body as string) as Record<string, unknown>;
      if (body.info_cas) {
        infoTries.push(body as unknown as InfoCasBody);
        if (held) await new Promise<void>((resolve) => { held!.release = resolve; });
        return infoOk ? Response.json(infos.memo(body)) : Response.json({ ok: false, error: "Example failure" }, { status: 503 });
      }
      posts.push(body);
      if (held) await new Promise<void>((resolve) => { held!.release = resolve; });
      if (!directOk) return Response.json({ ok: false, error: "Example failure" }, { status: 500 });
      const out = memoLinesOn(memos.get(String(body.session_id)) ?? [], body);
      memos.set(String(body.session_id), out.blocks);
      return Response.json(out.data, { status: out.status });
    }
    if (raw.includes("/api/meetings/inputs")) {
      const sid = new URL(raw, "http://localhost").searchParams.get("session_id") ?? "";
      const memo = memos.get(sid) ?? [];
      return Response.json({ ok: true, memo_blocks: memo, ...memoRead(memo), participants_text: "", ...infos.inputs(sid) });
    }
    return Response.json({ ok: true });
  });
});

afterEach(async () => {
  directOk = true;
  infoOk = true;
  await bindNote(null, []);
  await settle();
  mock.restoreAll();
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

const textsOf = (sid: string) => memoRead(memos.get(sid)).memo_lines.map((l) => l.value.text);

describe("carryNote: the stop carries only what the server lacks (#793, #800, #569)", () => {
  it("a saved memo carries no memo and no info, and the note stays bound", async () => {
    const sid = `example-carry-shared-${seq}`;
    await bindNote(session(sid), []);
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example shared line");
    setNoteInfo({ title: "Example shared title" });
    await settle();
    assert.equal(infos.of(sid).units.title, "Example shared title", "the title was saved on its own request");
    assert.deepEqual(textsOf(sid), ["Example shared line"], "the line was saved on its own request");
    const carry = await carryNote("stop", sid);
    assert.equal("memo_blocks" in carry.body, false);
    assert.equal("title" in carry.body, false);
    assert.equal(noteStore.get().sid, sid, "the note stays bound after the stop body is built");
  });

  it("a line the meeting has not taken yet goes in the stop body, which only adds lines the server lacks", async () => {
    const sid = `example-carry-offline-${seq}`;
    await bindNote(session(sid), []);
    directOk = false;
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example line typed while offline");
    await settle();
    const carry = await carryNote("seal", sid, null);
    const blocks = carry.body.memo_blocks as { text: string }[];
    assert.ok(blocks.some((b) => b.text === "Example line typed while offline"), "the stop carries the device memo");
    assert.equal("memo_update" in carry.body, false, "no room document travels any more");
  });

  it("a saved line corrected while the server cannot be reached names every text the server may hold", async () => {
    const sid = `example-carry-corrected-${seq}`;
    await bindNote(session(sid), []);
    const id = noteStore.get().blocks[0].id;
    noteMemo.updateText(id, "Example first text");
    await settle();
    assert.deepEqual(textsOf(sid), ["Example first text"]);
    directOk = false;
    noteMemo.updateText(id, "Example corrected text");
    await settle();
    const carry = await carryNote("stop", sid);
    const [block] = carry.body.memo_blocks as { id: string; text: string; replaces?: { id: string; was: string[] } }[];
    assert.equal(block.text, "Example corrected text");
    assert.notEqual(block.id, id);
    assert.equal(block.replaces?.id, id);
    assert.ok(block.replaces?.was.includes("Example first text"));
  });

  it("a recording's own note names the line it corrects in its stop, on resume and once the meeting is known", async () => {
    const key = `example-recording-${seq}`;
    writeLocalNote({ info: emptyInfo, blocks: [line("a1", "Example corrected text")], sent: { info: emptyInfo, blocks: [line("a1", "Example first text")] } });
    openRecordingNote(key);
    const replaces = { id: "a1", was: ["Example first text"] };
    assert.deepEqual((carryRecordingNote("stop", key).body.memo_blocks as { replaces?: unknown }[])[0].replaces, replaces);
    const taken = takeRecordingNoteIntoStop(key, `example-meeting-${seq}`)?.memo_blocks as { replaces?: unknown }[];
    assert.deepEqual(taken[0].replaces, replaces);
  });

  it("a line left unsaved is handed to the stop until the note opens again", async () => {
    const sid = `example-carry-left-${seq}`;
    await bindNote(session(sid), []);
    directOk = false;
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example line left behind");
    await settle();
    await bindNote(null, []);
    assert.deepEqual((await carryNote("stop", sid)).leftMemo?.map((b) => b.text), ["Example line left behind"]);
    directOk = true;
    await bindNote(session(sid), []);
    await settle();
    assert.deepEqual((await carryNote("stop", sid)).leftMemo, []);
  });

  it("a failed info save keeps the edited title in the stop body, whatever the room did (#569)", async () => {
    const sid = `example-carry-failed-${seq}`;
    await bindNote(session(sid), []);
    infoOk = false;
    setNoteInfo({ title: "Example edited title 569" });
    await settle();
    assert.ok(infoTries.some((body) => body.info_cas.title?.value === "Example edited title 569"), "the title was sent on its own request");
    assert.equal(infos.of(sid).units.title, "", "the server never took it");
    const carry = await carryNote("stop", sid);
    assert.equal(carry.body.title, "Example edited title 569", "an unacknowledged save never marks the info saved");
  });

  it("a failed info save reaches the stop body, and accepting the body stops the resend", async () => {
    const sid = `example-carry-direct-${seq}`;
    liveStore.set({ link: "down" });
    await bindNote(session(sid), []);
    infoOk = false;
    setNoteInfo({ title: "Example offline title" });
    flushNoteInfo();
    await settle();
    const carry = await carryNote("stop", sid);
    assert.equal(carry.body.title, "Example offline title");
    infos.of(sid).outside("title", "Example offline title");
    carry.accepted(sid);
    infoOk = true;
    const before = infoTries.length;
    setNoteInfo({ venue: "Example room 5" });
    flushNoteInfo();
    await settle();
    const after = infoTries.slice(before);
    assert.ok(after.length >= 1);
    assert.deepEqual(Object.keys(after[0].info_cas), ["venue"], "the carried title is not sent again");
    assert.equal(infos.of(sid).units.venue, "Example room 5");
    assert.equal(noteStore.get().info.title, "Example offline title");
  });

  it("a title a peer saved is not sent back by the stop", async () => {
    const sid = `example-carry-peer-${seq}`;
    await bindNote(session(sid), []);
    infos.of(sid).outside("title", "Example peer title");
    refreshNoteInfo(sid);
    await settle();
    assert.equal(noteStore.get().info.title, "Example peer title", "the recorder's note shows the peer's title");
    const carry = await carryNote("stop", sid);
    assert.equal("title" in carry.body, false, "the stop does not resend a title the meeting already holds");
  });

  it("info the stop\'s answer says the server refused is retained, not lost", async () => {
    const sid = `example-carry-refused-${seq}`;
    await bindNote(session(sid), []);
    retainRefusedInfo(sid, { title: "Example refused title" }, { ...emptyInfo, title: "Example refused title" });
    assert.ok(retainedNotes(sid).some((n) => n.changes.title === "Example refused title"));
    assert.match(noteStore.get().infoMsg, /보관한 회의 정보/);
  });
});

describe("carryNote: full content when the server has none of it", () => {
  it("#304: a refused adoption carries the handed note in full to the real meeting", async () => {
    const handed = `example-carry-handed-${seq}`;
    const real = `example-carry-real-${seq}`;
    await bindNote(session(handed), []);
    setNoteInfo({ title: "Example handed title", participantsText: "Example Org: Kim" });
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example handed line");
    await settle();
    const carry = await carryNote("seal", real, handed);
    assert.equal(carry.body.title, "Example handed title");
    assert.equal(carry.body.participants_text, "Example Org: Kim");
    assert.ok((carry.body.memo_blocks as { text: string }[]).some((b) => b.text === "Example handed line"));
    assert.equal(noteStore.get().sid, handed, "the handed note stays as it was");
  });

  it("a released meeting carries nothing and waits for its departure save", async () => {
    const a = `example-carry-left-${seq}`;
    const b = `example-carry-next-${seq}`;
    liveStore.set({ link: "down" });
    await bindNote(session(a), []);
    setNoteInfo({ title: "Example departing title" });
    held = { release: () => {} };
    const leaving = bindNote(session(b), []);
    await settle(5);
    let done = false;
    const carrying = carryNote("stop", a).then((c) => { done = true; return c; });
    await settle(5);
    assert.equal(done, false, "the stop body waits for the departure save");
    held.release();
    held = null;
    await leaving;
    const carry = await carrying;
    assert.deepEqual(carry.body, {});
    assert.ok(infoTries.some((body) => body.session_id === a && body.info_cas.title?.value === "Example departing title"));
    assert.equal(infos.of(a).units.title, "Example departing title");
  });

  it("a released meeting whose departure save failed carries the unsent title; its lines stay on this device for that meeting", async () => {
    const a = `example-carry-unsent-${seq}`;
    const b = `example-carry-after-${seq}`;
    liveStore.set({ link: "down" });
    await bindNote(session(a), []);
    setNoteInfo({ title: "Example unsent title" });
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example unsent line");
    directOk = false;
    infoOk = false;
    await bindNote(session(b), []);
    await settle();
    assert.ok(infoTries.some((body) => body.session_id === a && body.info_cas.title?.value === "Example unsent title"), "the departure tried to save");
    assert.ok(posts.some((body) => body.session_id === a && JSON.stringify(body).includes("Example unsent line")), "the departure sent the line");
    directOk = true;
    infoOk = true;
    const carry = await carryNote("stop", a);
    assert.equal(carry.body.title, "Example unsent title");
    assert.equal("memo_blocks" in carry.body, false);
    assert.ok((localStorage.getItem(`rmh:memo-kept:${a}`) ?? "").includes("Example unsent line"), "the line waits on this device for the next open of that meeting");
  });

  it("a local note carries everything its route can store and remembers what it sent", async () => {
    writeLocalNote({
      info: { ...emptyInfo, title: "Example local title", agenda: "Example agenda", participantsText: "Example Org: Lee", participantsStatus: "planned" },
      blocks: [line("b1", "Example local line"), line("b2", "")],
      sent: null,
    });
    const carry = await carryNote("cloud-start", null);
    assert.equal(carry.body.title, "Example local title");
    assert.equal(carry.body.participants_text, "Example Org: Lee");
    assert.equal("agenda" in carry.body, false, "the cloud intake does not store the agenda");
    assert.equal("participants_status" in carry.body, false, "the cloud intake does not store the planned mark");
    carry.accepted(null);
    const sent = readLocalNote()?.sent;
    assert.equal(sent?.info.title, "Example local title");
    assert.equal(sent?.info.agenda, "", "an agenda the route dropped does not count as sent");
    assert.equal(sent?.info.participantsStatus, "", "a planned mark the route dropped does not count as sent");
    assert.deepEqual(sent?.blocks.map((b) => b.id), ["b1"], "empty lines never reach the server and are not counted as sent");
  });
});


describe("carryNote: a meeting the recorder was removed from", () => {
  async function typeUnsaved(sid: string): Promise<void> {
    await bindNote(session(sid), []);
    directOk = false;
    infoOk = false;
    setNoteInfo({ title: "Example late title", venue: "Example room", agenda: "Example agenda", participantsText: "Example person" });
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example late line");
    await settle();
  }

  async function removeFromMeeting(sid: string): Promise<void> {
    const answer = globalThis.fetch;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) =>
      String(url).includes("part=access") ? Response.json({ ok: false }, { status: 404 }) : answer(url, init));
    accessStore.set({ mode: "on" });
    pastStore.set({ viewSid: sid, selected: { ...session(sid), can_edit: true }, accessLost: null });
    await recheckAccess();
    assert.equal(pastStore.get().accessLost?.left, "none");
  }

  afterEach(() => {
    accessStore.set({ mode: "unknown" });
    pastStore.set({ viewSid: null, selected: null, accessLost: null });
  });

  it("a member's stop carries what the server has not taken yet", async () => {
    const sid = `example-carry-member-${seq}`;
    await typeUnsaved(sid);
    const { body } = await carryNote("stop", sid);
    assert.deepEqual([body.title, body.venue, body.agenda, body.participants_text],
      ["Example late title", "Example room", "Example agenda", "Example person"]);
    assert.ok((body.memo_blocks as unknown[]).length);
  });

  it("the stop carries no text, and what was typed stays on screen", async () => {
    const sid = `example-carry-removed-${seq}`;
    await typeUnsaved(sid);
    await removeFromMeeting(sid);
    const carry = await carryNote("stop", sid);
    assert.deepEqual([carry.body, carry.leftMemo ?? []], [{}, []]);
    carry.accepted(sid);
    await settle();
    assert.equal(noteStore.get().info.title, "Example late title");
    assert.equal(noteStore.get().blocks[0].text, "Example late line");
  });

  it("removal while the stop is being gathered also empties it", async () => {
    const sid = `example-carry-removed-midway-${seq}`;
    await typeUnsaved(sid);
    const gathering = carryNote("stop", sid);
    await removeFromMeeting(sid);
    assert.deepEqual((await gathering).body, {});
  });

  it("the stop carries no text after the recorder moved on to another note", async () => {
    const sid = `example-carry-removed-left-${seq}`;
    await typeUnsaved(sid);
    await removeFromMeeting(sid);
    await bindNote(null, []);
    const carry = await carryNote("stop", sid);
    assert.deepEqual([carry.body, carry.leftMemo ?? []], [{}, []]);
  });

  it("a new meeting started from the lost one keeps what was typed", async () => {
    for (const route of ["start", "cloud-start", "upload"] as const) {
      const sid = `example-carry-removed-${route}-${seq}`;
      await typeUnsaved(sid);
      await removeFromMeeting(sid);
      assert.equal((await carryNote(route, sid)).body.title, "Example late title", route);
      await bindNote(null, []);
    }
  });

  it("a note reloaded after access came back goes with the stop again", async () => {
    const sid = `example-carry-readmitted-${seq}`;
    await typeUnsaved(sid);
    await removeFromMeeting(sid);
    await bindNote(null, []);
    directOk = true;
    infoOk = true;
    assert.ok(await forceReloadNoteAfterRestore(session(sid), [], () => true));
    directOk = false;
    infoOk = false;
    setNoteInfo({ title: "Example title after return" });
    await settle();
    assert.equal((await carryNote("stop", sid)).body.title, "Example title after return");
  });
});
