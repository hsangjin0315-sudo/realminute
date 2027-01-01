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
  const live = await import("../../lib/live.ts");
  live.startLive();
  Socket.current.onopen?.();
});

after(async () => {
  await notes.bindNote(null, []);
});

beforeEach(async () => {
  await notes.bindNote(null, []);
  sid = `example-caret-${++seq}`;
  memo = [line("b1", "First example line"), line("b2", "Second example line")];
  posts = [];
  failMemo = null;
  areas = [];
  active = null;
  timers.clear();
});

const bind = async () => { await notes.bindNote(session(sid), []); await flush(); };

describe("caret while sharing one memo line", () => {
  it("a teammate saving into my line keeps my caret after my text", async () => {
    await bind();
    active = area("b1", "First example line", 5);
    const [v] = memoRead([line("b1", "[Q4] First example line")]).memo_lines;
    Socket.current.emit({ t: "memo.line", sid, id: "b1", line: v.value, token: v.token, after: null, rev: 7 });
    await flush();
    assert.equal(active.value, "[Q4] First example line");
    assert.deepEqual([active.selectionStart, active.selectionEnd], [10, 10]);
    assert.equal(notes.noteStore.get().blocks[0].text, "[Q4] First example line");
  });

  it("a late teammate line does not touch my focused field", async () => {
    await bind();
    active = area("b1", "First example line", 5);
    const [v] = memoRead([line("b2", "Second example line, revised")]).memo_lines;
    Socket.current.emit({ t: "memo.line", sid, id: "b2", line: v.value, token: v.token, after: "b1", rev: 9 });
    await flush();
    assert.equal(active.value, "First example line");
    assert.deepEqual([active.selectionStart, active.selectionEnd], [5, 5]);
    assert.equal(notes.noteStore.get().blocks.find((b) => b.id === "b2")?.text, "Second example line, revised");
  });
});
