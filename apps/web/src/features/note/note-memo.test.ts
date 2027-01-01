import assert from "node:assert/strict";
import { after, before, beforeEach, describe, it } from "node:test";
import type { Session } from "../../types.ts";
import { noteInfoServers } from "./info-sync-fake.ts";
import { memoLinesOn, memoRead, type WireLine } from "./memo-sync-fake.ts";

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  static current: Socket;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  sent: Record<string, unknown>[] = [];
  constructor() { Socket.current = this; }
  send(data: string) { this.sent.push(JSON.parse(data)); }
  emit(message: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(message) }); }
}

class FakeTextArea {}
interface FakeArea extends FakeTextArea { dataset: { block: string }; value: string; selectionStart: number; selectionEnd: number; focused: boolean; setSelectionRange(a: number, b: number): void; closest(): object; focus(): void }

const storage = new Map<string, string>();
const timers = new Map<number, () => void>();
let timer = 0;
let seq = 0;
let sid = "";
let memo: WireLine[];
let posts: { body: Record<string, any>; keepalive: boolean }[];
let failMemo: "network" | 412 | null;
let areas: FakeArea[];
let active: FakeArea | null;
const infos = noteInfoServers();
let notes: typeof import("./note-store.ts");
let gone: { sid: string; restored?: boolean }[];

const tick = () => new Promise<void>((done) => setImmediate(done));
async function flush(rounds = 4) {
  for (let i = 0; i < rounds; i++) {
    const pending = [...timers.values()];
    timers.clear();
    for (const fn of pending) fn();
    await tick();
    await tick();
  }
}
const line = (id: string, text: string): WireLine => ({ id, text, clock_ts: "2026-11-12T00:00:00.000Z", audio_sec: 1, source: "recording", updated_ts: null });
const session = (id: string) => ({ session_id: id, title: "Example memo meeting", status: "completed", note_revision: "r1" }) as Session;
const textsOnServer = () => memo.map((b) => b.text);

function area(id: string, value: string, caret = value.length): FakeArea {
  const el: FakeArea = Object.assign(new FakeTextArea(), {
    dataset: { block: id }, value, selectionStart: caret, selectionEnd: caret, focused: false,
    setSelectionRange(a: number, b: number) { el.selectionStart = a; el.selectionEnd = b; },
    closest: () => ({}),
    focus() { active = el; },
  });
  areas.push(el);
  return el;
}

before(async () => {
  for (const [key, value] of Object.entries({
    window: {
      setTimeout: (fn: () => void) => { timers.set(++timer, fn); return timer; },
      clearTimeout: (id: number) => { timers.delete(id); },
      setInterval: () => 0, clearInterval() {}, addEventListener() {},
    },
    document: {
      get activeElement() { return active; },
      getElementById: () => null, addEventListener() {},
      querySelector: (sel: string) => areas.find((a) => sel.includes(`"${a.dataset.block}"`)) ?? null,
    },
    location: { protocol: "https:", host: "realminute.example", hash: "" },
    history: { replaceState() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    localStorage: {
      getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); }, get length() { return storage.size; }, key: (i: number) => [...storage.keys()][i] ?? null,
    },
    WebSocket: Socket, HTMLTextAreaElement: FakeTextArea, HTMLInputElement: class {},
    fetch: async (url: string, init?: RequestInit) => {
      const u = new URL(url, "https://realminute.example");
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, memo_blocks: memo, ...memoRead(memo), ...infos.inputs(sid) });
      if (u.pathname.endsWith("/memo")) {
        const info = infos.memo(body);
        if (info) return Response.json(info);
        posts.push({ body, keepalive: !!init?.keepalive });
        if (failMemo === "network") throw new TypeError("offline");
        if (failMemo === 412) return Response.json({ ok: false, block: "note-revision", error: "Example restored" }, { status: 412 });
        const out = memoLinesOn(memo, body);
        memo = out.blocks;
        return Response.json(out.data, { status: out.status });
      }
      return Response.json({ ok: true });
    },
  })) Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  notes = await import("./note-store.ts");
  notes.onNoteGone((s, restored) => { gone.push({ sid: s, restored }); });
  const live = await import("../../lib/live.ts");
  live.startLive();
  Socket.current.onopen?.();
});

after(async () => {
  await notes.bindNote(null, []);
});

beforeEach(async () => {
  await notes.bindNote(null, []);
  sid = `example-memo-${++seq}`;
  memo = [line("b1", "First example line"), line("b2", "Second example line")];
  posts = [];
  failMemo = null;
  areas = [];
  active = null;
  gone = [];
  timers.clear();
});

const bind = async () => { await notes.bindNote(session(sid), []); await flush(); };

describe("note memo connector: per-line saves", () => {
  it("saves each changed line with the token it read, never the whole memo", async () => {
    await bind();
    assert.deepEqual(notes.noteStore.get().blocks.map((b) => b.text), ["First example line", "Second example line"]);
    notes.noteMemo.updateText("b2", "Second example line, edited");
    await flush();
    assert.deepEqual(textsOnServer(), ["First example line", "Second example line, edited"]);
    const sent = posts.flatMap((p) => p.body.memo_lines ?? []);
    assert.deepEqual(sent.map((op: { id: string }) => op.id), ["b2"], "only the edited line goes");
    assert.equal(typeof sent[0].base, "string");
    assert.ok(posts.every((p) => !("memo_blocks" in p.body)));
    assert.match(notes.noteStore.get().memoMsg, /^저장됨/);
    assert.equal(notes.noteUnsaved().memo, false);
  });

  it("an invalid line shows why it was not saved and stays unsaved (#617)", async () => {
    await bind();
    notes.noteMemo.updateText("b1", "x".repeat(5001));
    await flush();
    assert.match(notes.noteStore.get().memoMsg, /형식이 올바르지 않아/);
    assert.equal(notes.noteUnsaved().memo, true);
    assert.deepEqual(textsOnServer(), ["First example line", "Second example line"]);
  });

  it("lets a sign-out go on with the server down once the unsent memo is kept on the device", async () => {
    await bind();
    failMemo = "network";
    notes.noteMemo.updateText("b1", "Typed while the server was down");
    await flush();
    assert.equal(notes.noteUnsaved().memo, true);

    assert.equal(notes.noteHoldsSignOut(true), true, "a save that can still land holds the sign-out");
    const setItem = localStorage.setItem;
    localStorage.setItem = () => { throw new Error("Synthetic quota"); };
    assert.equal(notes.noteHoldsSignOut(false), true, "words that cannot be kept hold the sign-out");
    localStorage.setItem = setItem;
    assert.equal(notes.noteHoldsSignOut(false), false);
    assert.match([...storage.values()].join(), /Typed while the server was down/);
  });

  it("holds a sign-out over an unsent title of a meeting that was moved to the trash", async () => {
    await bind();
    failMemo = "network";
    notes.setNoteInfo({ title: "Typed before the trash" });
    notes.observeNoteDeletion(sid);
    assert.equal(notes.noteUnsaved().info, true);

    assert.equal(notes.noteHoldsSignOut(false), true);
    notes.unfreezeNoteSaves(sid);
  });

  it("a revision refusal stops writing and reports the restored meeting", async () => {
    await bind();
    failMemo = 412;
    notes.noteMemo.updateText("b1", "First example line, after restore elsewhere");
    await flush();
    assert.deepEqual(gone, [{ sid, restored: true }]);
    const calls = posts.length;
    await flush();
    assert.equal(posts.length, calls, "no retry after 412");
    assert.ok((storage.get(`rmh:memo-kept:${sid}`) ?? "").includes("after restore elsewhere"), "the unsaved line is kept on this device");
  });
});

describe("note memo connector: a teammate's lines on my screen", () => {
  it("a teammate's save into the line I am in keeps my caret after my text (#351)", async () => {
    await bind();
    active = area("b1", "First example line", 5);
    const [v] = memoRead([line("b1", "[Q4] First example line")]).memo_lines;
    Socket.current.emit({ t: "memo.line", sid, id: "b1", line: v.value, token: v.token, after: null, rev: 7 });
    await flush();
    assert.equal(active.value, "[Q4] First example line");
    assert.deepEqual([active.selectionStart, active.selectionEnd], [10, 10]);
    assert.equal(notes.noteStore.get().blocks[0].text, "[Q4] First example line");
  });

  it("a teammate deleting the line I am in moves me to the line above and says so (#336)", async () => {
    await bind();
    area("b1", "First example line");
    active = area("b2", "Second example line");
    Socket.current.emit({ t: "memo.line", sid, id: "b2", line: null, token: null, after: null, rev: 9 });
    await flush();
    assert.deepEqual(notes.noteStore.get().blocks.map((b) => b.id), ["b1"]);
    assert.equal(notes.noteStore.get().remoteDeleteMsg, "같이 고치는 사람이 이 줄을 지웠습니다");
    assert.equal(active?.dataset.block, "b1");
  });
});

describe("note memo connector: closing the page and coming back", () => {
  it("pagehide sends unsaved lines with keepalive and keeps them here; a reopen that finds them saved is silent", async () => {
    await bind();
    notes.noteMemo.updateText("b1", "First example line typed before closing");
    notes.flushNoteOnHide();
    await tick();
    assert.ok(posts.some((p) => p.keepalive && JSON.stringify(p.body).includes("typed before closing")));
    assert.ok((storage.get(`rmh:memo-kept:${sid}`) ?? "").includes("typed before closing"));
    await notes.bindNote(null, []);
    await bind();
    assert.equal(storage.get(`rmh:memo-kept:${sid}`), undefined, "the kept copy is cleared once the server has it");
    assert.equal(notes.retainedNotes(sid).length, 0);
  });

  it("a keepalive that never arrived is offered back on reopen", async () => {
    await bind();
    notes.noteMemo.updateText("b2", "Second example line typed offline");
    failMemo = "network";
    notes.flushNoteOnHide();
    await tick();
    failMemo = null;
    await notes.bindNote(null, []);
    await bind();
    const kept = notes.retainedNotes(sid).find((n) => n.kind === "memo");
    assert.deepEqual(kept?.blocks.map((b) => b.text), ["Second example line typed offline"]);
    assert.match(notes.noteStore.get().memoMsg, /저장하지 못한 메모/);
    assert.equal(storage.get(`rmh:memo-kept:${sid}`), undefined);
  });

  it("a protocol-2 tab's stash is read once: lines the server has are dropped quietly, others are offered", async () => {
    const old = (blocks: WireLine[]) => JSON.stringify({ v: 2, sid, revision: "r1", blocks });
    storage.set(`rmh:memo-pending:${sid}`, old([line("b1", "First example line")]));
    storage.set(`rmh:memo-pending:${sid}:slot-a`, old([line("b1", "First example line"), line("old-tab", "Line only the old tab had")]));
    storage.set(`rmh:memo-pending:${sid}:inflight:x`, JSON.stringify({ sid, revision: "r1", blocks: [line("b2", "Second example line")] }));
    await bind();
    assert.deepEqual([...storage.keys()].filter((k) => k.startsWith("rmh:memo-") && k.includes(sid)), [], "old and new stash keys are gone");
    const kept = notes.retainedNotes(sid).find((n) => n.kind === "memo");
    assert.deepEqual(kept?.blocks.map((b) => b.text), ["Line only the old tab had"]);
  });

  it("a stash that only emptied a line needs no choice", async () => {
    storage.set(`rmh:memo-kept:${sid}`, JSON.stringify([{ id: "b1", text: "" }]));
    await bind();
    assert.equal(notes.retainedNotes(sid).length, 0);
    assert.equal(storage.get(`rmh:memo-kept:${sid}`), undefined);
  });
});
