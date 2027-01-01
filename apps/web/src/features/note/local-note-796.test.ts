import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, it, mock } from "node:test";
import { liveStore } from "../../lib/live.ts";
import type { MemoBlock } from "../../types.ts";
import { promoteLocal } from "./carry.ts";
import { noteInfoServers, unitsOf } from "./info-sync-fake.ts";
import { EMPTY_LOCAL_INFO, clearLocalNote, importLegacyDraft, localNoteStore, readLocalNote, writeLocalNote } from "./local-note.ts";
import { LOCAL_UNSTORED, bindLocal, bindNote, noteMemo, noteStore, retainedNotes, setNoteInfo } from "./note-store.ts";
import { memoLinesOn, memoRead } from "./memo-sync-fake.ts";

const keys = ["window", "localStorage", "document", "HTMLTextAreaElement", "HTMLInputElement"] as const;
const original = keys.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const line = (id: string, text: string): MemoBlock => ({ id, text, clockTs: null, audioSec: null, source: "pre", updatedTs: null });

let store: Map<string, string>;
let blocked: boolean;
let server: { participants: string; memo: { id: string; text: string }[] };
let infos: ReturnType<typeof noteInfoServers>;
const SID = "example-promoted";
let posts: Record<string, unknown>[];

beforeEach(() => {
  store = new Map();
  blocked = false;
  posts = [];
  server = { participants: "", memo: [] };
  infos = noteInfoServers(() => unitsOf({}, server.participants));
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    setTimeout: (fn: () => void, ms = 0) => (ms >= 5000 ? 0 : setTimeout(fn, 0)),
    clearTimeout: (id: unknown) => clearTimeout(id as never), addEventListener() {},
  } });
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => { if (blocked) throw new DOMException("Synthetic quota", "QuotaExceededError"); store.set(k, String(v)); },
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
    if (raw.includes("/api/meetings/session")) {
      return Response.json({ ok: true, session: { session_id: SID, note_revision: "r1", status: "preparing" } });
    }
    if (raw.includes("/api/meetings/inputs")) return Response.json({ ok: true, memo_blocks: server.memo, ...memoRead(server.memo), ...infos.inputs(SID) });
    if (raw.includes("/api/meetings/memo") && init?.method === "POST") {
      const body = JSON.parse(init.body as string) as Record<string, unknown>;
      const infoSaved = infos.memo(body);
      if (infoSaved) return Response.json(infoSaved);
      posts.push(body);
      if (body.memo_lines) {
        const out = memoLinesOn(server.memo, body);
        server.memo = out.blocks;
        return Response.json(out.data, { status: out.status });
      }
      return Response.json({ ok: true });
    }
    return Response.json({ ok: true });
  });
  clearLocalNote();
});

afterEach(async () => {
  blocked = false;
  await bindNote(null, []);
  clearLocalNote();
  mock.restoreAll();
  keys.forEach((key, index) => {
    const descriptor = original[index];
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else Reflect.deleteProperty(globalThis, key);
  });
});

describe("the local note: this PC's meeting before the server named it (#796)", () => {
  it("keeps typed info and memo on this device and survives a reload", async () => {
    await bindLocal();
    assert.equal(noteStore.get().mode, "local");
    setNoteInfo({ title: "Example local title" });
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example local line");
    const stored = JSON.parse(store.get("ax-meetings-local-note") ?? "null");
    assert.equal(stored.info.title, "Example local title");
    assert.ok(stored.blocks.some((b: MemoBlock) => b.text === "Example local line"));
    assert.equal(posts.length, 0, "nothing goes to a server while the note has no meeting");
    const fresh = await import(`./local-note.ts?reload=${Date.now()}`) as typeof import("./local-note.ts");
    assert.equal(fresh.readLocalNote()?.info.title, "Example local title", "a reload reads the note back");
  });

  it("warns plainly when this device cannot keep the note", async () => {
    await bindLocal();
    blocked = true;
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example line that cannot be stored");
    assert.equal(noteStore.get().memoMsg, LOCAL_UNSTORED);
    assert.equal(localNoteStore.get().stored, false);
    blocked = false;
    noteMemo.updateText(noteStore.get().blocks[0].id, "Example line that can be stored");
    assert.match(noteStore.get().memoMsg, /^이 기기에 저장됨/);
    assert.equal(localNoteStore.get().stored, true);
  });

  it("imports the old device draft once and leaves its kept info recovery in place", () => {
    store.set("ax-meetings-draft", JSON.stringify({
      form: { ...EMPTY_LOCAL_INFO, title: "Example old draft", speechLanguage: "ko" },
      blocks: [line("old-1", "Example old line")],
      infoRecovery: [{ sid: "example-kept", info: EMPTY_LOCAL_INFO, changes: { title: "Example kept" } }],
    }));
    importLegacyDraft();
    assert.equal(readLocalNote()?.info.title, "Example old draft");
    assert.deepEqual(readLocalNote()?.blocks.map((b) => b.text), ["Example old line"]);
    const left = JSON.parse(store.get("ax-meetings-draft")!);
    assert.equal("form" in left, false);
    assert.equal(left.infoRecovery[0].changes.title, "Example kept");
    clearLocalNote();
    importLegacyDraft();
    assert.equal(readLocalNote(), null, "the import runs once");
  });

  it("does not import a draft that mirrored a prepared meeting", () => {
    store.set("ax-meetings-prepared-session", "example-prepared");
    store.set("ax-meetings-draft", JSON.stringify({ form: { ...EMPTY_LOCAL_INFO, title: "Example mirror" }, blocks: [] }));
    importLegacyDraft();
    assert.equal(readLocalNote(), null);
  });
});

describe("promoteLocal: the one seam into a server meeting", () => {
  it("adds only what was typed after the body was sent, keeps the server's other lines, and is idempotent", async () => {
    writeLocalNote({
      info: { ...EMPTY_LOCAL_INFO, title: "Example sent title" },
      blocks: [line("a", "Example sent line"), line("b", "Example line typed after the stop")],
      sent: { info: { ...EMPTY_LOCAL_INFO, title: "Example sent title" }, blocks: [line("a", "Example sent line")] },
    });
    infos.of(SID).outside("title", "Example sent title");
    server.memo = [{ id: "a", text: "Example sent line" }, { id: "peer", text: "Example peer line" }];
    assert.equal(await promoteLocal(SID), "done");
    assert.ok(server.memo.some((b) => b.text === "Example peer line"), "a line another viewer added stays");
    assert.ok(server.memo.some((b) => b.text === "Example line typed after the stop"));
    assert.deepEqual(infos.posts, [], "an unchanged title is not sent again");
    assert.equal(posts.every((body) => !("title" in body)), true, "a memo write never carries info fields");
    assert.equal(readLocalNote(), null, "the local note is gone once the meeting holds it");
    assert.equal(await promoteLocal(SID), "nothing");
  });

  it("sends what was typed after the body was sent as a checked save, and the meeting holds it", async () => {
    writeLocalNote({
      info: { ...EMPTY_LOCAL_INFO, title: "Example later title", venue: "Example hall" },
      blocks: [],
      sent: { info: { ...EMPTY_LOCAL_INFO, title: "Example sent title" }, blocks: [] },
    });
    infos.of(SID).outside("title", "Example sent title");
    assert.equal(await promoteLocal(SID), "done");
    assert.equal(infos.of(SID).units.title, "Example later title");
    assert.equal(infos.of(SID).units.venue, "Example hall");
    assert.equal(infos.posts.length, 1);
    assert.equal(infos.posts[0].session_id, SID);
    assert.deepEqual(Object.keys(infos.posts[0].info_cas).sort(), ["title", "venue"]);
    assert.deepEqual(retainedNotes(SID), [], "nothing is left over");
    assert.equal(readLocalNote(), null);
  });

  it("keeps the server's title when another viewer changed it, and keeps this device's for a choice", async () => {
    writeLocalNote({
      info: { ...EMPTY_LOCAL_INFO, title: "Example device title" },
      blocks: [],
      sent: { info: { ...EMPTY_LOCAL_INFO, title: "Example sent title" }, blocks: [] },
    });
    infos.of(SID).outside("title", "Example peer title");
    assert.equal(await promoteLocal(SID), "done");
    assert.equal(infos.of(SID).units.title, "Example peer title");
    assert.ok(retainedNotes(SID).some((n) => n.changes.title === "Example device title"));
  });

  it("a field the server changed is kept for a choice while the other typed fields still land", async () => {
    writeLocalNote({
      info: { ...EMPTY_LOCAL_INFO, title: "Example device title", venue: "Example device hall" },
      blocks: [],
      sent: { info: { ...EMPTY_LOCAL_INFO, title: "Example sent title" }, blocks: [] },
    });
    infos.of(SID).outside("title", "Example peer title");
    assert.equal(await promoteLocal(SID), "done");
    assert.equal(infos.of(SID).units.title, "Example peer title");
    assert.equal(infos.of(SID).units.venue, "Example device hall", "the field nobody else changed lands");
    const kept = retainedNotes(SID);
    assert.ok(kept.some((n) => n.changes.title === "Example device title"));
    assert.equal(kept.some((n) => "venue" in n.changes), false);
  });

  it("a meeting that cannot be read keeps what it lacks for that meeting, and the device note is gone", async () => {
    writeLocalNote({
      info: { ...EMPTY_LOCAL_INFO, title: "Example waiting" },
      blocks: [line("a", "Example sent line"), line("b", "Example waiting line")],
      sent: { info: EMPTY_LOCAL_INFO, blocks: [line("a", "Example sent line")] },
    });
    mock.method(globalThis, "fetch", async () => { throw new TypeError("offline"); });
    assert.equal(await promoteLocal(SID), "kept");
    assert.equal(readLocalNote(), null, "the device note never outlives the meeting that took it");
    assert.ok(retainedNotes(SID).some((n) => n.changes.title === "Example waiting"), "the title is kept for that meeting");
    const kept = [...store.entries()].filter(([key]) => key === `rmh:memo-kept:${SID}`);
    assert.ok(kept.some(([, raw]) => raw.includes("Example waiting line")), "the lines are kept for that meeting's restore offer");
  });
});
