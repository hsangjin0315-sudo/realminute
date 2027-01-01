// Another screen's restore must reach this screen's list like its delete does (#597).
// The restore notice travels the real socket path; a completed meeting is neither
// live nor preparing, so the list must still bring its row back.
import { after, afterEach, before, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import type { Session } from "../../types.ts";

const meeting = (sid: string): Session => ({ session_id: sid, title: `Example ${sid}`, status: "completed", status_bucket: "active" });

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  static current: Socket;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  constructor() { Socket.current = this; }
  send(_data: string) {}
  emit(message: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(message) }); }
}

const globals = ["window", "document", "location", "history", "sessionStorage", "localStorage", "WebSocket", "fetch"] as const;
const savedGlobals = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const savedReg = { ...reg };
const timers = new Map<number, () => void>();
let timer = 0;
let serial = 0;
let past: typeof import("./past-store.ts");
let records: Map<string, Session>;
let a: string;
let b: string;

const tick = () => new Promise<void>((done) => { setImmediate(done); });
async function flushTimers() {
  const pending = [...timers.values()];
  timers.clear();
  for (const fn of pending) fn();
  await tick();
  await tick();
}

describe("restore broadcast reaches another screen (#597)", () => {
  before(async () => {
    const storage = new Map<string, string>();
    const browser: Record<string, unknown> = {
      window: {
        setTimeout: (fn: () => void) => { timers.set(++timer, fn); return timer; },
        clearTimeout: (id: number) => { timers.delete(id); },
        setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {},
      },
      document: { activeElement: null, getElementById: () => null, addEventListener: () => {}, visibilityState: "visible" },
      location: { protocol: "https:", host: "realminute.example", hash: "" },
      history: { replaceState: () => {} },
      sessionStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => storage.set(k, v) },
      localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => storage.set(k, v) },
      WebSocket: Socket,
    };
    for (const [key, value] of Object.entries(browser)) Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
    past = await import("./past-store.ts");
    const live = await import("../../lib/live.ts");
    live.startLive();
    Socket.current.onopen?.();
  });

  beforeEach(async () => {
    a = `restore-notice-a-${++serial}`;
    b = `restore-notice-b-${serial}`;
    timers.clear();
    records = new Map([a, b].map((sid) => [sid, meeting(sid)]));
    reg.flow = {} as typeof reg.flow;
    reg.wsPast = {
      sid: () => null, bind: () => {}, reveal: () => {}, hide: () => {}, onStageChange: () => {},
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
    globalThis.fetch = (async (url: unknown) => {
      const u = new URL(String(url), "https://realminute.example");
      if (u.pathname.endsWith("/sessions")) {
        return Response.json({ ok: true, sessions: [...records.values()], total: records.size });
      }
      return Response.json({ ok: true });
    }) as typeof fetch;
    // This screen lists both meetings while looking at the other one.
    past.pastStore.set({
      sessions: [meeting(a), meeting(b)], total: 2, listStatus: "총 2건 중 2건 표시",
      selected: meeting(b), viewSid: b, trashedSid: null, detailError: "", restoreOffer: null, loading: false,
    });
  });

  afterEach(async () => {
    timers.clear();
  });

  after(() => {
    Object.assign(reg, savedReg);
    globals.forEach((key, i) => {
      if (savedGlobals[i]) Object.defineProperty(globalThis, key, savedGlobals[i]!);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("a restore notice returns the deleted row to a list-only screen", async () => {
    // The delete notice this screen already saw took the row away.
    Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "rev-1" } });
    assert.deepEqual(past.pastStore.get().sessions.map((s) => s.session_id), [b]);
    // Another screen restores it: a completed meeting is neither live nor preparing.
    Socket.current.emit({ t: "session", session: { session_id: a, title: `Example ${a}`, status: "completed" } });
    await flushTimers();
    assert.deepEqual(past.pastStore.get().sessions.map((s) => s.session_id).sort(), [a, b].sort());
    assert.equal(past.pastStore.get().total, 2);
  });

  it("a notice for a meeting never seen trashed does not refetch the list", async () => {
    Socket.current.emit({ t: "session", session: { session_id: "unrelated-c", title: "Example C", status: "completed" } });
    await tick();
    assert.equal(timers.size, 0, "no list refetch is scheduled for an unknown completed meeting");
    assert.deepEqual(past.pastStore.get().sessions.map((s) => s.session_id), [a, b]);
  });
});
