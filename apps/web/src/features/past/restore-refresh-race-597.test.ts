// A restore notice arriving during an in-flight list read must not lose its
// list refresh when the 800 ms callback finds loading true (#597 review).
// List-only screen: deletion of A, a list request whose stale snapshot still
// excludes A, then A's completed restore notice; the old response resolves
// after the callback. Without the pending-refresh fix the row stays missing.
import { after, before, describe, it } from "node:test";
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
let past: typeof import("./past-store.ts");
let records: Map<string, Session>;
let listCalls = 0;
let releaseStale: () => void = () => {};

const tick = () => new Promise<void>((done) => { setImmediate(done); });

describe("restore refresh survives an overlapping list request (#597)", () => {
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

  after(() => {
    Object.assign(reg, savedReg);
    globals.forEach((key, i) => {
      if (savedGlobals[i]) Object.defineProperty(globalThis, key, savedGlobals[i]!);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("a deferred pre-restore list response still brings the restored row back", async () => {
    timers.clear();
    const a = "restore-race-a";
    const b = "restore-race-b";
    records = new Map([meeting(a), meeting(b)].map((s) => [s.session_id, s]));
    reg.flow = {} as typeof reg.flow;
    reg.wsPast = {
      sid: () => null, bind: () => {}, reveal: () => {}, hide: () => {}, onStageChange: () => {},
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
    listCalls = 0;
    releaseStale = () => {};
    globalThis.fetch = (async (url: unknown) => {
      const u = new URL(String(url), "https://realminute.example");
      if (u.pathname.endsWith("/sessions")) {
        listCalls += 1;
        if (listCalls === 1) {
          // Stale snapshot taken before the restore: excludes A. Held until
          // after the 800 ms restore callback fires.
          const stale = [...records.values()];
          await new Promise<void>((resolve) => { releaseStale = resolve; });
          return Response.json({ ok: true, sessions: stale, total: stale.length });
        }
        return Response.json({ ok: true, sessions: [...records.values()], total: records.size });
      }
      return Response.json({ ok: true });
    }) as typeof fetch;
    // List-only screen watching the other meeting.
    past.pastStore.set({
      sessions: [meeting(a), meeting(b)], total: 2, listStatus: "총 2건 중 2건 표시",
      selected: meeting(b), viewSid: b, trashedSid: null, detailError: "", restoreOffer: null, loading: false,
    });
    // Another screen deletes A; this screen sees it go away.
    Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "rev-1" } });
    assert.deepEqual(past.pastStore.get().sessions.map((s) => s.session_id), [b]);
    // A list request starts while the server still excludes A.
    records.delete(a);
    const pending = past.refreshSessions(true, true);
    await tick();
    assert.equal(past.pastStore.get().loading, true);
    // Another screen restores A; the server has it again from here on.
    records.set(a, meeting(a));
    Socket.current.emit({ t: "session", session: { session_id: a, title: `Example ${a}`, status: "completed" } });
    // The 800 ms restore callback fires while the stale request is in flight.
    for (const fn of [...timers.values()]) fn();
    timers.clear();
    await tick();
    await tick();
    assert.equal(listCalls, 1, "the restore callback performs no request while loading");
    // The stale response lands after the callback.
    releaseStale();
    await pending;
    for (let i = 0; i < 20 && !past.pastStore.get().sessions.some((s) => s.session_id === a); i++) await tick();
    assert.deepEqual(past.pastStore.get().sessions.map((s) => s.session_id).sort(), [a, b].sort());
  });
});
