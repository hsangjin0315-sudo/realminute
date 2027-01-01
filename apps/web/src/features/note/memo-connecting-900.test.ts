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
let failMemo: "network" | null;
let blockReads = false;
let readReleases: (() => void)[] = [];
let areas: FakeArea[];
let active: FakeArea | null;
const infos = noteInfoServers();
let notes: typeof import("./note-store.ts");

const tick = () => new Promise<void>((done) => setImmediate(done));
async function flush(rounds = 6) {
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
      if (u.pathname.endsWith("/inputs")) {
        if (blockReads) await new Promise<void>((resolve) => { readReleases.push(resolve); });
        return Response.json({ ok: true, memo_blocks: memo, ...memoRead(memo), ...infos.inputs(sid) });
      }
      if (u.pathname.endsWith("/memo")) {
        const info = infos.memo(body);
        if (info) return Response.json(info);
        if (failMemo === "network") throw new TypeError("offline");
        const out = memoLinesOn(memo, body);
        memo = out.blocks;
        return Response.json(out.data, { status: out.status });
      }
      return Response.json({ ok: true });
    },
  })) Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  notes = await import("./note-store.ts");
  const live = await import("../../lib/live.ts");
  live.startLive();
  Socket.current.onopen?.();
});

after(async () => {
  await notes.bindNote(null, []);
});

beforeEach(async () => {
  await notes.bindNote(null, []);
  sid = `example-connecting-${++seq}`;
  memo = [line("b1", "First example line"), line("b2", "Second example line")];
  failMemo = null;
  blockReads = false;
  readReleases = [];
  areas = [];
  active = null;
  timers.clear();
});

describe("typing while the memo link connects", () => {
  it("a teammate line broadcast before the first snapshot joins without a recovery choice", async () => {
    blockReads = true;
    const binding = notes.bindNote(session(sid), []);
    await tick(); await tick(); await tick(); await tick(); await tick();
    const [v] = memoRead([line("b9", "Teammate early line")]).memo_lines;
    Socket.current.emit({ t: "memo.line", sid, id: "b9", line: v.value, token: v.token, after: "b2", rev: 999 });
    blockReads = false;
    for (const release of readReleases.splice(0)) release();
    await binding;
    await flush();
    const texts = notes.noteStore.get().blocks.map((b) => b.text);
    assert.equal(texts.filter((t) => t === "Teammate early line").length, 1, `the early line lands exactly once: ${JSON.stringify(texts)}`);
    assert.deepEqual(notes.retainedNotes(sid), []);
    assert.equal(notes.noteStore.get().memoMsg, "");
  });

  it("a syllable being composed survives an incoming snapshot and still saves", async () => {
    await notes.bindNote(session(sid), []);
    await flush();
    active = area("b1", "First example line", 18);
    notes.noteMemo.beginComposition("b1");
    active.value = "First example line 회의";
    active.selectionStart = active.selectionEnd = 24;
    notes.noteMemo.updateText("b1", active.value, active);
    memo = [line("b1", "[Q4] First example line"), line("b2", "Second example line")];
    notes.rereadNoteMemo(sid);
    await flush();
    assert.equal(notes.noteStore.get().blocks.find((b) => b.id === "b1")?.text, "First example line 회의");
    assert.equal(active.value, "First example line 회의");
    notes.noteMemo.endComposition("b1", active.value);
    await flush();
    const stored = memo.find((b) => b.id === "b1")?.text ?? "";
    assert.ok(stored.includes("회의"), `the composed text reaches the server: ${JSON.stringify(stored)}`);
    assert.ok(stored.includes("[Q4]"), `the teammate prefix survives the merge: ${JSON.stringify(stored)}`);
  });

  it("a line typed while saves fail still joins once the link is back", async () => {
    await notes.bindNote(session(sid), []);
    await flush();
    failMemo = "network";
    notes.noteMemo.updateText("b1", "First example line offline note");
    await flush();
    assert.match(notes.noteStore.get().memoMsg, /^저장하지 못했습니다: 서버에 연결되지 않습니다\(.+부터\) · 연결되면 자동으로 다시 저장합니다\.$/);
    failMemo = null;
    await flush();
    await flush();
    assert.deepEqual(memo.map((b) => b.text), ["First example line offline note", "Second example line"]);
    assert.match(notes.noteStore.get().memoMsg, /^저장됨/);
  });
});
