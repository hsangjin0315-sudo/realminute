// A non-restoration live notice for an unseen meeting must not lose its list
// refresh when the 800 ms callback fires while a list load is in flight (#619).
// An in-flight stale snapshot excludes the new meeting; the timer fires before
// the load finishes. Without the fix the new row stays missing because the
// fallback refresh skips while the live link is up.
import { after, before, describe, it } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import type { Session } from "../../types.ts";

const meeting = (sid: string, status = "completed"): Session =>
  ({ session_id: sid, title: `Example ${sid}`, status, status_bucket: "active" }) as Session;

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

describe("live refresh survives an overlapping list request (#619)", () => {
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

  it("a deferred stale list response still brings the new live row back", async () => {
    timers.clear();
    const a = "live-new-a";
    const b = "live-new-b";
    records = new Map([meeting(b)].map((s) => [s.session_id, s]));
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
          // Stale snapshot taken before the new meeting exists. Held until
          // after the 800 ms live callback fires.
          const stale = [...records.values()];
          await new Promise<void>((resolve) => { releaseStale = resolve; });
          return Response.json({ ok: true, sessions: stale, total: stale.length });
        }
        return Response.json({ ok: true, sessions: [...records.values()], total: records.size });
      }
      return Response.json({ ok: true });
    }) as typeof fetch;
    // List-only screen showing the old meeting.
    past.pastStore.set({
      sessions: [meeting(b)], total: 1, listStatus: "총 1건 중 1건 표시",
      selected: meeting(b), viewSid: b, trashedSid: null, detailError: "", restoreOffer: null, loading: false,
    });
    // A list request starts while the server still excludes the new meeting.
    const pending = past.refreshSessions(true, true);
    await tick();
    assert.equal(past.pastStore.get().loading, true);
    // A new recording appears; the server has it from here on. This is not a
    // restoration, so no pending-restore flag is set.
    records.set(a, meeting(a, "recording"));
    Socket.current.emit({ t: "session", session: { session_id: a, title: `Example ${a}`, status: "recording" } });
    // The 800 ms live callback fires while the stale request is in flight.
    for (const fn of [...timers.values()]) fn();
    timers.clear();
    await tick();
    await tick();
    assert.equal(listCalls, 1, "the live callback performs no request while loading");
    // The stale response lands after the callback.
    releaseStale();
    await pending;
    for (let i = 0; i < 20 && !past.pastStore.get().sessions.some((s) => s.session_id === a); i++) await tick();
    assert.deepEqual(past.pastStore.get().sessions.map((s) => s.session_id).sort(), [a, b].sort());
  });
});
