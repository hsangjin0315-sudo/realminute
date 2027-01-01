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

const storage = new Map<string, string>();
const timers = new Map<number, () => void>();
let timer = 0;
let seq = 0;
let sid = "";
let memo: WireLine[];
let failMemo: "network" | 500 | null;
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
const textsOnServer = () => memo.map((b) => b.text);

before(async () => {
  for (const [key, value] of Object.entries({
    window: {
      setTimeout: (fn: () => void) => { timers.set(++timer, fn); return timer; },
      clearTimeout: (id: number) => { timers.delete(id); },
      setInterval: () => 0, clearInterval() {}, addEventListener() {},
    },
    document: {
      get activeElement() { return null; },
      getElementById: () => null, addEventListener() {},
      querySelector: () => null,
    },
    location: { protocol: "https:", host: "realminute.example", hash: "" },
    history: { replaceState() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    localStorage: {
      getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => { storage.set(k, v); },
      removeItem: (k: string) => { storage.delete(k); }, get length() { return storage.size; }, key: (i: number) => [...storage.keys()][i] ?? null,
    },
    WebSocket: Socket, HTMLTextAreaElement: class {}, HTMLInputElement: class {},
    fetch: async (url: string, init?: RequestInit) => {
      const u = new URL(url, "https://realminute.example");
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (u.pathname.endsWith("/inputs")) return Response.json({ ok: true, memo_blocks: memo, ...memoRead(memo), ...infos.inputs(sid) });
      if (u.pathname.endsWith("/memo")) {
        const info = infos.memo(body);
        if (info) return Response.json(info);
        if (failMemo === "network") throw new TypeError("offline");
        if (failMemo === 500) return Response.json({ ok: false, error: "Example server reason" }, { status: 500 });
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
  sid = `example-cause-${++seq}`;
  memo = [line("b1", "First example line"), line("b2", "Second example line")];
  failMemo = null;
  timers.clear();
});

const bind = async () => { await notes.bindNote(session(sid), []); await flush(); };

describe("a failed memo save shows the server reason", () => {
  it("a rejected line shape names the reason and stays unsaved", async () => {
    await bind();
    notes.noteMemo.updateText("b1", "x".repeat(5001));
    await flush();
    assert.match(notes.noteStore.get().memoMsg, /형식이 올바르지 않아/);
    assert.equal(notes.noteUnsaved().memo, true);
    assert.deepEqual(textsOnServer(), ["First example line", "Second example line"]);
  });

  it("a 500 names the server reason instead of a generic retry line", async () => {
    await bind();
    failMemo = 500;
    notes.noteMemo.updateText("b1", "First example line, edited");
    await flush();
    const shown = notes.noteStore.get().memoMsg;
    assert.match(shown, /^저장하지 못했습니다: /);
    assert.ok(shown.includes("Example server reason"), `memoMsg hides the reason: ${JSON.stringify(shown)}`);
    assert.equal(notes.noteUnsaved().memo, true);
    assert.deepEqual(textsOnServer(), ["First example line", "Second example line"]);
  });
});
