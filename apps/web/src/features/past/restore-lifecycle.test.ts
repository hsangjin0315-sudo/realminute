// Synthetic regressions through the real note, room, live and past handlers.
import { after, afterEach, before, beforeEach, describe, it } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { bucketOf } from "../../lib/policy.ts";
import type { MemoBlock, Session } from "../../types.ts";
import { fromWire, toWire } from "../note/memo-core.ts";
import { memoLinesOn, memoRead } from "../note/memo-sync-fake.ts";
import { noteInfoServers, tokenOf, unitsOf } from "../note/info-sync-fake.ts";
import { INFO_UNITS, type InfoUnit } from "../note/info-sync.ts";

type MemoPayload = Pick<Session, "session_id" | "title" | "venue" | "agenda" | "meeting_purpose" | "project" | "project_source" | "project_id" | "author_model"> & {
  participants_text?: string;
  memo_blocks?: ReturnType<typeof toWire>;
  via?: string;
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
const tick = () => new Promise<void>((done) => setImmediate(done));
const block = (text: string): MemoBlock => ({ id: "b1", text, clockTs: null, audioSec: null, source: "post", updatedTs: null });
const meeting = (sid: string): Session => ({ session_id: sid, title: `Example ${sid}`, status: "completed", status_bucket: "active" });

class Socket {
  static OPEN = 1;
  static CONNECTING = 0;
  static current: Socket;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  sent: Record<string, any>[] = [];
  constructor() { Socket.current = this; }
  send(data: string) { this.sent.push(JSON.parse(data)); }
  emit(message: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(message) }); }
}

const globals = ["window", "document", "location", "history", "sessionStorage", "localStorage", "WebSocket", "HTMLTextAreaElement", "fetch"] as const;
const savedGlobals = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const savedReg = { ...reg };
const timers = new Map<number, () => void>();
let timer = 0;
let serial = 0;
let cacheNow = Date.now();
let notes: typeof import("../note/note-store.ts");
let past: typeof import("./past-store.ts");
let a: string;
let b: string;
let restoring = false;
let deleted = false;
let restores = 0;
let goneStatus = 404;
let posts: Record<string, any>[];
let sends: { session_id: string; kind: string; keepalive: boolean }[];
let inputsRead = 0;
let workspace: string | null = null;
let pause: ((path: string, sid: string, body: Record<string, any>) => Promise<void> | void) | null;
let records: Map<string, { session: Session; blocks: MemoBlock[]; participants: string }>;
let infos: ReturnType<typeof noteInfoServers>;

function syncInfo(sid: string) {
  const record = records.get(sid);
  if (!record) return;
  const server = infos.of(sid);
  const want = unitsOf(record.session, record.participants);
  for (const unit of INFO_UNITS) if (tokenOf(want[unit]) !== tokenOf(server.units[unit])) server.outside(unit, want[unit]);
}
function mirrorInfo(sid: string, results: Record<string, any>, sent: Record<string, any>) {
  const record = records.get(sid);
  if (!record) return;
  const units = infos.of(sid).units;
  for (const unit of Object.keys(sent) as InfoUnit[]) {
    if (results[unit]?.status !== "ok") continue;
    const value = units[unit];
    if (unit === "participants") {
      const v = value as { text: string; status: string };
      record.participants = v.text;
      record.session = { ...record.session, participants_status: v.status };
    } else if (unit === "project") record.session = { ...record.session, ...(value as object) };
    else record.session = { ...record.session, [unit]: value };
  }
}
function legacyInfo(body: Record<string, any>): Record<string, unknown> {
  const out: Record<string, unknown> = { session_id: body.session_id };
  for (const [unit, entry] of Object.entries<any>(body.info_cas)) {
    if (unit === "participants") {
      out.participants_text = entry.value.text;
      if (entry.value.status) out.participants_status = entry.value.status;
    } else if (unit === "project") Object.assign(out, entry.value);
    else out[unit] = entry.value;
  }
  return out;
}

function savedPutsAsBlocks(body: Record<string, any>): Record<string, unknown> {
  const puts = (body.memo_lines as Record<string, any>[]).filter((op) => op.op === "put");
  return { session_id: body.session_id, memo_blocks: puts.map((op) => ({ id: op.id, ...op.value, updated_ts: op.value.clock_ts })) };
}

const FRESH_LINE_ID = /^b[\w\-.]{1,64}$/;

function assertRestoredPost(actual: Record<string, any>, sessionId: string, text: string, oldId: string): void {
  assert.equal(actual.session_id, sessionId);
  const rows = actual.memo_blocks as Record<string, any>[];
  assert.equal(rows.length, 1);
  const row = rows[0];
  assert.equal(row.text, text);
  assert.equal(row.source, "post");
  assert.equal(row.audio_sec, null);
  assert.match(row.id, FRESH_LINE_ID);
  assert.notEqual(row.id, oldId, "a restored line returns with a fresh identity, never the deleted id");
  assert.equal(typeof row.clock_ts, "string");
  assert.ok(!Number.isNaN(Date.parse(row.clock_ts)), "the restored stamp is a parseable time");
  assert.equal(row.updated_ts, row.clock_ts);
}

const restoredTexts = (blocks: MemoBlock[]): string[] => blocks.map((b) => b.text);

async function flushTimers() {
  const pending = [...timers.values()];
  timers.clear();
  for (const fn of pending) fn();
  await tick();
  await tick();
}
function state(sid: string, updates: string[] = [], seed = true) {
  Socket.current.emit({ t: "edit.state", sid, doc: "memo", updates, seed, seq: 0 });
}
async function open(sid: string) {
  await past.openDetail(sid);
  await notes.bindNote(past.pastStore.get().selected, []);
}

async function openWhileSaveHeld(sid: string) {
  const opening = open(sid);
  const done = await Promise.race([opening.then(() => true), new Promise<boolean>((resolve) => setTimeout(() => resolve(false), 300))]);
  assert.equal(done, true, `opening ${sid} must finish while the outgoing meeting's save is still held`);
}

/** Real storage enumeration/removal for the memo recovery and trash integration. */
async function withRecoveryStorage(run: (entries: Map<string, string>) => Promise<void>) {
  const original = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  const entries = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    get length() { return entries.size; },
    key: (i: number) => [...entries.keys()][i] ?? null,
    getItem: (key: string) => entries.get(key) ?? null,
    setItem: (key: string, value: string) => { entries.set(key, value); },
    removeItem: (key: string) => { entries.delete(key); },
  } });
  try { await run(entries); }
  finally {
    if (original) Object.defineProperty(globalThis, "localStorage", original);
    else Reflect.deleteProperty(globalThis, "localStorage");
  }
}

describe("restore ownership and retained drafts", () => {
  it("preserves an accepted info-only copy until its HTTP save is confirmed, including failed navigation", async () => {
    await withRecoveryStorage(async (entries) => {
      await open(a);
      notes.retainNoteInfo(a, { ...notes.noteStore.get().info, title: "Demo accepted offline title" }, { title: "Demo accepted offline title" });
      await open(b);
      await open(a);
      const pending = deferred<void>();
      pause = async (path, sid) => {
        if (path.endsWith("/memo") && sid === a) {
          await pending.promise;
          throw new Error("Synthetic save failure");
        }
      };
      past.acceptRestoreOffer();
      await tick();
      assert.equal(notes.retainedNote(a)?.changes.title, "Demo accepted offline title");
      assert.equal(JSON.parse(entries.get(notes.DEVICE_DRAFT_KEY)!).infoRecovery[0].changes.title, "Demo accepted offline title");
      await openWhileSaveHeld(b);
      pending.resolve();
      await tick();
      pause = null;
      await open(a);
      assert.equal(past.pastStore.get().restoreOffer?.info?.title, "Demo accepted offline title");
      past.acceptRestoreOffer();
      await flushTimers();
      assert.equal(records.get(a)!.session.title, "Demo accepted offline title");
      assert.equal(notes.retainedNoteCount(a), 0);
    });
  });

  it("accepts retained info without changing a later peer memo", async () => {
    await withRecoveryStorage(async () => {
      await open(a);
      notes.retainNoteInfo(a, { ...notes.noteStore.get().info, title: "Demo offline title" }, { title: "Demo offline title" });
      records.get(a)!.blocks = [block("Demo later peer memo")];
      await open(b);
      await open(a);
      assert.equal(past.pastStore.get().restoreOffer?.infoOnly, true);
      assert.equal(past.pastStore.get().restoreOffer?.memoChanged, false);
      assert.deepEqual(past.pastStore.get().restoreOffer?.info, { title: "Demo offline title" });
      const memo = structuredClone(notes.noteStore.get().blocks);
      past.acceptRestoreOffer();
      await flushTimers();
      assert.deepEqual(notes.noteStore.get().blocks, memo);
      assert.ok(posts.some((body) => body.title === "Demo offline title"));
      assert.ok(posts.filter((body) => body.title === "Demo offline title").every((body) => !("memo_blocks" in body)));
      assert.equal(notes.retainedNoteCount(a), 0);
    });
  });

  it("dismisses only the retained info choice and restores durable info copies without memo content", async () => {
    await withRecoveryStorage(async (entries) => {
      await open(a);
      const title = notes.noteStore.get().info.title;
      notes.retainNoteInfo(a, { ...notes.noteStore.get().info, title: "Demo preserved title" }, { title: "Demo preserved title" });
      const stored = JSON.parse(entries.get(notes.DEVICE_DRAFT_KEY)!);
      assert.equal(stored.infoRecovery[0].sid, a);
      assert.equal("blocks" in stored.infoRecovery[0], false);
      notes.consumeRetainedNote(a);
      notes.restoreRetainedInfo(stored.infoRecovery);
      await open(b);
      await open(a);
      assert.equal(past.pastStore.get().restoreOffer?.infoOnly, true);
      const memo = structuredClone(notes.noteStore.get().blocks);
      past.dismissRestoreOffer();
      await flushTimers();
      assert.equal(notes.noteStore.get().info.title, title);
      assert.deepEqual(notes.noteStore.get().blocks, memo);
      assert.equal(notes.retainedNoteCount(a), 0);
      assert.deepEqual(JSON.parse(entries.get(notes.DEVICE_DRAFT_KEY)!).infoRecovery, []);
    });
  });

  it("keeps one retained info copy per field, the newest, and still drops a copy equal to the saved value", async () => {
    await withRecoveryStorage(async (entries) => {
      await open(a);
      const info = notes.noteStore.get().info;
      for (const venue of ["Demo venue 1", "Demo venue 2"]) notes.retainNoteInfo(a, { ...info, venue }, { venue });
      notes.retainNoteInfo(a, { ...info, title: "Demo kept title" }, { title: "Demo kept title" });
      notes.retainNoteInfo(a, { ...info, venue: "Demo venue 3" }, { venue: "Demo venue 3" });
      const stored = () => JSON.parse(entries.get(notes.DEVICE_DRAFT_KEY)!).infoRecovery.map((e: { changes: object }) => e.changes);
      assert.deepEqual(stored(), [{ title: "Demo kept title" }, { venue: "Demo venue 3" }]);
      notes.restoreRetainedInfo([{ sid: a, info: { ...info, venue: "Demo venue 0" }, changes: { venue: "Demo venue 0" } }]);
      assert.equal(notes.retainedNoteCount(a), 2, "copies an older build left behind collapse too");
      records.get(a)!.session.venue = "Demo venue 0";
      await open(b);
      await open(a);
      assert.deepEqual(notes.retainedNotes(a).map((n) => n.changes), [{ title: "Demo kept title" }], "a copy equal to the saved value is dropped quietly");
      past.dismissRestoreOffer();
      await flushTimers();
      assert.equal(notes.retainedNoteCount(a), 0);
      assert.deepEqual(JSON.parse(entries.get(notes.DEVICE_DRAFT_KEY)!).infoRecovery, []);
    });
  });

  before(async () => {
    const storage = new Map<string, string>();
    const browser: Record<string, unknown> = {
      window: {
        setTimeout: (fn: () => void) => { timers.set(++timer, fn); return timer; },
        clearTimeout: (id: number) => { timers.delete(id); },
        setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {},
      },
      document: { activeElement: null, getElementById: () => null, addEventListener: () => {} },
      location: { protocol: "https:", host: "realminute.example", hash: "" },
      history: { replaceState: () => {} },
      sessionStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => storage.set(k, v) },
      localStorage: { getItem: (k: string) => storage.get(k) ?? null, setItem: (k: string, v: string) => storage.set(k, v) },
      WebSocket: Socket, HTMLTextAreaElement: class {},
    };
    Object.defineProperties(browser.localStorage, {
      length: { get: () => storage.size },
      key: { value: (i: number) => [...storage.keys()][i] ?? null },
      removeItem: { value: (k: string) => { storage.delete(k); } },
    });
    for (const [key, value] of Object.entries(browser)) Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
    notes = await import("../note/note-store.ts");
    // TtlCache captures its clock at construction; expire real cached rows without sleeps.
    const systemNow = Date.now;
    Date.now = () => cacheNow;
    try {
      past = await import("./past-store.ts");
    } finally {
      Date.now = systemNow;
    }
    // MeetingList installs this connection in the rendered application.
    notes.onNoteSaved((s) => { if (s) past.patchSession(s); });
    const live = await import("../../lib/live.ts");
    live.startLive();
    Socket.current.onopen?.();
  });

  beforeEach(async () => {
    a = `restore-a-${++serial}`;
    b = `restore-b-${serial}`;
    posts = [];
    sends = [];
    inputsRead = 0;
    restoring = deleted = false;
    restores = 0;
    goneStatus = 404;
    workspace = null;
    pause = null;
    timers.clear();
    Socket.current.sent = [];
    records = new Map([a, b].map((sid) => [sid, { session: meeting(sid), blocks: [block(`Saved ${sid}`)], participants: "Example participant" }]));
    infos = noteInfoServers((sid) => unitsOf(records.get(sid)?.session, records.get(sid)?.participants ?? ""));
    reg.flow = {} as typeof reg.flow;
    reg.wsPast = {
      sid: () => workspace, bind: (sid) => { workspace = sid; }, reveal: () => {}, hide: () => {}, onStageChange: () => {},
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
    globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
      const u = new URL(String(url), "https://realminute.example");
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      const sid = String(body.session_id ?? u.searchParams.get("session_id") ?? u.searchParams.get("id") ?? "");
      if (u.pathname.endsWith("/inputs")) inputsRead++;
      if (u.pathname.endsWith("/memo")) {
        sends.push({ session_id: sid, kind: body.info_cas ? "info" : body.memo_lines ? "memo_lines" : body.memo_blocks ? "memo_blocks" : "other", keepalive: !!init?.keepalive });
        posts.push(body.info_cas ? legacyInfo(body) : body.memo_lines ? savedPutsAsBlocks(body) : body);
      }
      await pause?.(u.pathname, sid, body);
      const record = records.get(sid);
      let data: unknown = { ok: true };
      if (u.pathname.endsWith("/restore")) { restores++; restoring = true; deleted = false; }
      if (u.pathname.endsWith("/sessions")) data = { ok: true, sessions: [...records.values()].map((r) => r.session), total: records.size };
      if (u.pathname.endsWith("/session")) {
        if (deleted && sid === a) return Response.json({ ok: false }, { status: 404 });
        data = { ok: true, session: record?.session };
      }
      if (u.pathname.endsWith("/inputs")) {
        syncInfo(sid);
        data = { ok: true, ...(u.searchParams.get("part") === "info" ? {} : { memo_blocks: toWire(record!.blocks), ...memoRead(toWire(record!.blocks)), participants_text: record!.participants }), ...infos.inputs(sid) };
      }
      if (u.pathname.endsWith("/memo")) {
        if (deleted && sid === a) return Response.json({ ok: false }, { status: goneStatus });
        if (body.info_cas) {
          syncInfo(sid);
          const saved = infos.memo(body)!;
          mirrorInfo(sid, saved.info_results as Record<string, any>, body.info_cas);
          return Response.json(saved);
        }
        if (body.memo_lines) {
          const out = memoLinesOn(toWire(record!.blocks), body);
          record!.blocks = fromWire(out.blocks);
          return Response.json(out.data, { status: out.status });
        }
        if (body.memo_blocks) return Response.json({ ok: false, block: "note-revision" }, { status: 412 });
        if (body.participants_text !== undefined) record!.participants = body.participants_text;
        record!.session = { ...record!.session, ...Object.fromEntries(Object.entries(body).filter(([key]) => !["session_id", "memo_blocks", "participants_text", "via"].includes(key))) };
      }
      return Response.json(data);
    }) as typeof fetch;
    past.pastStore.set({ viewSid: null, selected: null, sessions: [...records.values()].map((r) => r.session), total: 2, restoreOffer: null, trashedSid: null, loading: false, localView: false });
    await notes.bindNote(null, []);
  });

  afterEach(async () => {
    pause = null;
    const sid = notes.noteStore.get().sid;
    if (sid) notes.freezeNoteSaves(sid);
    await notes.bindNote(null, []);
    for (const id of [a, b]) { notes.unfreezeNoteSaves(id); notes.discardRetainedNote(id); }
    timers.clear();
  });
  after(() => {
    Object.assign(reg, savedReg);
    globals.forEach((key, i) => {
      if (savedGlobals[i]) Object.defineProperty(globalThis, key, savedGlobals[i]!);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  for (const source of ["live", "prefetch", "cached detail"]) {
  it(`a captured ${source} read cannot replace acknowledged fields or newer typing on reopen`, async () => {
    await open(a);
    const { detailCache, prefetchSession } = await import("./prefetch.ts");
    const entered = deferred<void>(), reply = deferred<void>();
    const fetchBefore = globalThis.fetch;
    let captured = false;
    globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
      const response = await fetchBefore(url as string, init);
      const u = new URL(String(url), "https://realminute.example");
      if (!captured && u.pathname.endsWith("/session") && u.searchParams.get("id") === a) {
        captured = true;
        entered.resolve();
        await reply.promise; // Actual response bytes were captured before the save.
      }
      return response;
    }) as typeof fetch;
    try {
      if (source === "live") Socket.current.emit({ t: "session", session: records.get(a)!.session });
      else if (source === "prefetch") { detailCache.delete(a); prefetchSession(records.get(a)!.session); }
      else await open(a);
      await entered.promise;
      notes.setNoteInfo({ title: "First example title", agenda: "First example agenda", meetingPurpose: "progress" });
      notes.flushNoteInfo();
      await flushTimers();
      assert.equal(past.pastStore.get().selected?.agenda, "First example agenda");
      notes.setNoteInfo({ title: "Second example title", agenda: "Second example agenda" });
      reply.resolve();
      await tick(); await tick();
      assert.equal(past.pastStore.get().selected?.agenda, "First example agenda", "the older read cannot replace the acknowledgment");
      assert.equal(detailCache.get(a)?.agenda, "First example agenda", "the acknowledged cache must survive every detail producer");
      await notes.bindNote(past.pastStore.get().selected, []); // Real same-note React refresh.
      assert.equal(notes.noteStore.get().info.agenda, "Second example agenda", "typing during the old response remains local");
      await flushTimers();
      assert.deepEqual<MemoPayload[]>(posts, [
        { session_id: a, title: "First example title", agenda: "First example agenda", meeting_purpose: "progress" },
        { session_id: a, title: "Second example title", agenda: "Second example agenda" },
      ]);
      await notes.bindNote(null, []);
      await open(a);
      assert.equal(notes.noteStore.get().info.title, "Second example title");
      assert.equal(notes.noteStore.get().info.agenda, "Second example agenda");
      assert.equal(notes.noteStore.get().info.meetingPurpose, "progress");
      assert.equal(records.get(a)!.session.agenda, "Second example agenda");
    } finally {
      reply.resolve();
      globalThis.fetch = fetchBefore;
    }
  });
  }

  for (const winner of ["cached row", "newer row", "device note"] as const) {
    it(`a newer navigation wins over a prefetched older one (${winner})`, async () => {
      const { detailCache, prefetchSession } = await import("./prefetch.ts");
      await open(a);
      prefetchSession(records.get(b)!.session);
      await tick();
      assert.equal(detailCache.get(b)?.session_id, b, "the real row prefetch fills an unexpired cache");
      const refresh = deferred<void>();
      pause = async (path, sid) => { if (path.endsWith("/session") && sid === b) await refresh.promise; };
      const openingB = past.openDetail(b);
      await tick();
      assert.equal(past.pastStore.get().viewSid, b);
      assert.equal(past.pastStore.get().selected?.session_id, b, "the cached row opens without waiting for the read");
      let openingC: Promise<void> | undefined;
      const c = `${b}-c`;
      if (winner === "newer row") {
        records.set(c, { session: meeting(c), blocks: [block(`Saved ${c}`)], participants: "Example C guest" });
        openingC = past.openDetail(c);
      } else if (winner === "device note") await past.openLocal();
      refresh.resolve();
      await Promise.all([openingB, openingC]);
      await tick();
      if (winner === "device note") {
        assert.equal(past.pastStore.get().localView, true);
        assert.equal(past.pastStore.get().viewSid, null);
        assert.equal(past.pastStore.get().selected, null, "the older read cannot bring its meeting back");
        return;
      }
      const sid = winner === "newer row" ? c : b;
      await notes.bindNote(past.pastStore.get().selected, []);
      assert.equal(past.pastStore.get().localView, false);
      assert.equal(past.pastStore.get().viewSid, sid);
      assert.equal(past.pastStore.get().selected?.session_id, sid);
      assert.equal(notes.noteStore.get().sid, sid);
      assert.equal(notes.noteStore.get().blocks[0].text, `Saved ${sid}`);
      assert.equal(workspace, sid);
    });
  }

  it("a fresh trash-list row supersedes an unexpired cached active detail", async () => {
    const { detailCache } = await import("./prefetch.ts");
    await open(a);
    await open(b);
    assert.equal(detailCache.get(a)?.status, "completed");
    const beforeFetch = globalThis.fetch;
    const filters = past.pastStore.get().filters;
    deleted = true;
    globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
      const u = new URL(String(url), "https://realminute.example");
      if (u.pathname.endsWith("/sessions") && u.searchParams.get("status") === "deleted") {
        return Response.json({ ok: true, sessions: [{ ...meeting(a), status_bucket: "deleted" }], total: 1 });
      }
      return beforeFetch(url as string, init);
    }) as typeof fetch;
    try {
      past.pastStore.set({ filters: { ...filters, status: "deleted" } });
      await past.refreshSessions(true);
      assert.equal(detailCache.get(a)?.status, "completed", "do not expire the cache to disguise this supported path");
      assert.equal(past.pastStore.get().sessions[0]?.status, "completed", "trash retains the historical status");
      assert.equal(bucketOf(past.pastStore.get().sessions[0]), "deleted");
      await past.openDetail(a);
      assert.equal(past.pastStore.get().viewSid, a);
      assert.equal(past.pastStore.get().selected?.session_id, a);
      assert.equal(past.pastStore.get().selected?.status, "completed");
      assert.equal(bucketOf(past.pastStore.get().selected), "deleted", "the cached active detail cannot make trash editable");
      await notes.bindNote(null, []); // The real PastNote effect for an unbound trash row.
      assert.equal(notes.noteStore.get().sid, null);
      assert.equal(posts.length, 0);
      await past.restoreSession(a);
      assert.equal(past.pastStore.get().selected?.status, "completed");
      assert.equal(notes.noteStore.get().sid, a);
      assert.equal(notes.noteStore.get().loaded, true);
      assert.equal(notes.isNoteFrozen(a), false);
      assert.equal(workspace, a);
    } finally {
      globalThis.fetch = beforeFetch;
      past.pastStore.set({ filters });
    }
  });

  for (const status of [200, 409]) {
  for (const boundary of ["trash", "opened revision"]) {
    it(`a delayed stalled-stop ${status} detail cannot cross the ${boundary} boundary`, async () => {
      await open(a);
      const { detailCache } = await import("./prefetch.ts");
      const entered = deferred<void>(), reply = deferred<void>();
      const fetchBefore = globalThis.fetch;
      globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
        if (String(url).endsWith("/stop-stalled")) {
          const response = Response.json({ ok: status === 200, session: records.get(a)!.session,
            error: "Example recording is no longer stalled" }, { status });
          entered.resolve();
          await reply.promise; // The success/error payload was captured before trash.
          return response;
        }
        return fetchBefore(url as string, init);
      }) as typeof fetch;
      try {
        const stopping = past.stopStalled(a);
        await entered.promise;
        const epoch = notes.noteDeletionEpoch(a);
        records.get(a)!.session = { ...records.get(a)!.session, note_revision: "example-restored-stop-revision" };
        if (boundary === "trash") {
          past.markTrashed(a);
          await past.restoreSession(a);
        } else {
          await notes.forceReloadNoteAfterRestore(records.get(a)!.session, [], () => past.pastStore.get().viewSid === a);
          assert.equal(notes.noteDeletionEpoch(a), epoch, "an authoritative incarnation change needs no deletion notice or information acknowledgment");
        }
        const opened = notes.noteStore.get();
        const selected = past.pastStore.get().selected;
        assert.equal(opened.sid, a);
        assert.equal(notes.isNoteFrozen(a), false);
        const cached = detailCache.get(a);
        reply.resolve();
        await stopping;
        assert.deepEqual(past.pastStore.get().selected, selected);
        assert.deepEqual(detailCache.get(a), cached, "the old success or conflict must not repopulate the current cache");
        assert.deepEqual(notes.noteStore.get(), opened);
        assert.equal(past.pastStore.get().detailError, "");
        assert.equal(posts.length, 0);
        Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: records.get(a)!.session.note_revision } });
        assert.equal(notes.isNoteFrozen(a), true, "the restored copy still accepts its genuine deletion notice");
        assert.equal(past.pastStore.get().trashedSid, a);
      } finally {
        reply.resolve();
        globalThis.fetch = fetchBefore;
      }
    });
  }
  }


  it("a reload already in flight when trash arrives cannot replace the kept note", async () => {
    await open(a);
    state(a);
    notes.noteMemo.updateText("b1", "Kept while reload waits");
    const entered = deferred<void>(), reply = deferred<void>();
    pause = (path) => { if (path.endsWith("/inputs")) { entered.resolve(); return reply.promise; } };
    Socket.current.emit({ t: "hello" });
    await entered.promise;
    past.markTrashed(a);
    reply.resolve();
    await tick();
    assert.equal(notes.noteStore.get().blocks[0].text, "Kept while reload waits");
  });


  it("a second trash transition keeps the newest draft and the earlier unchosen offer", async () => {
    await open(a);
    state(a);
    notes.setNoteInfo({ title: "First retained title", venue: "First retained room", participantsText: "First example guest", projectValue: notes.PROJECT_ETC, projectEtc: "First example project" });
    notes.noteMemo.updateText("b1", "First retained memo");
    past.markTrashed(a);
    past.markTrashed(a);
    assert.equal(notes.retainedNoteCount(a), 1, "duplicate notices belong to one trash transition");
    await past.restoreSession(a);
    assert.equal(past.pastStore.get().restoreOffer?.blocks[0].text, "First retained memo");
    notes.setNoteInfo({ title: "Second retained title", venue: "Second retained room", participantsText: "Second example guest", projectValue: notes.PROJECT_ETC, projectEtc: "Second example project" });
    notes.noteMemo.updateText("b1", "Second retained memo");
    const latest = notes.noteStore.get();
    past.markTrashed(a);
    past.markTrashed(a);
    assert.equal(notes.retainedNoteCount(a), 2);
    assert.deepEqual(notes.retainedNote(a)?.info, latest.info, "the copyable trash view reads the latest information");
    assert.deepEqual(notes.retainedNote(a)?.blocks, latest.blocks, "the copyable trash view reads the latest memo");
    await flushTimers();
    assert.equal(posts.length, 0, "neither trash cycle auto-saves a retained draft");
    await past.restoreSession(a);
    assert.equal(notes.noteStore.get().blocks[0].text, `Saved ${a}`);
    assert.equal(past.pastStore.get().restoreOffer?.blocks[0].text, "Second retained memo");
    assert.equal(past.pastStore.get().restoreOffer?.remaining, 2);
    await open(b);
    await open(a);
    assert.equal(past.pastStore.get().restoreOffer?.info?.title, "Second retained title", "navigation preserves both choices");
    assert.equal(notes.retainedNoteCount(a), 2);
    past.acceptRestoreOffer();
    await flushTimers();
    assert.deepEqual(posts[0], {
      session_id: a, title: "Second retained title", venue: "Second retained room", participants_text: "Second example guest",
      project: "Second example project", project_source: "etc", project_id: "",
    });
    assertRestoredPost(posts[1], a, "Second retained memo", "b1");
    assert.equal(posts.length, 2);
    assert.deepEqual(restoredTexts(records.get(a)!.blocks), [`Saved ${a}`, "Second retained memo"]);
    assert.equal(records.get(a)!.session.title, "Second retained title");
    assert.equal(records.get(a)!.participants, "Second example guest");
    assert.equal(past.pastStore.get().restoreOffer?.blocks[0].text, "First retained memo", "the first choice is still available");
    assert.equal(past.pastStore.get().restoreOffer?.remaining, 1);
    past.dismissRestoreOffer();
    await flushTimers();
    assert.equal(past.pastStore.get().restoreOffer, null);
    assert.equal(notes.retainedNoteCount(a), 0);
    assert.equal(posts.length, 2, "dismissing the older draft does not publish or reload over the newer one");
    await notes.bindNote(null, []);
    await notes.bindNote(records.get(a)!.session, []);
    assert.deepEqual(restoredTexts(notes.noteStore.get().blocks), [`Saved ${a}`, "Second retained memo"]);
    assert.equal(notes.noteStore.get().info.title, "Second retained title");
    assert.equal(notes.noteStore.get().info.projectEtc, "Second example project");
  });

  it("accepting an offer consumes the displayed older entry, and a newest copy the server already has is settled when the note opens", async () => {
    await open(a);
    const serverTitle = records.get(a)!.session.title;
    assert.ok(serverTitle);
    notes.retainNoteInfo(a, { ...notes.noteStore.get().info, venue: "Demo older kept venue" }, { venue: "Demo older kept venue" });
    notes.retainNoteInfo(a, { ...notes.noteStore.get().info, title: serverTitle }, { title: serverTitle });
    await open(b);
    await open(a);
    assert.equal(past.pastStore.get().restoreOffer?.info?.venue, "Demo older kept venue");
    assert.equal(past.pastStore.get().restoreOffer?.remaining, 1, "the copy equal to the saved title needs no choice");
    past.acceptRestoreOffer();
    await flushTimers();
    await tick();
    assert.equal(records.get(a)!.session.venue, "Demo older kept venue");
    assert.equal(past.pastStore.get().restoreOffer, null);
    assert.equal(notes.retainedNoteCount(a), 0);
  });

  it("dismissing an offer consumes the displayed older entry, and a newest copy the server already has is settled when the note opens", async () => {
    await open(a);
    const serverTitle = records.get(a)!.session.title;
    assert.ok(serverTitle);
    notes.retainNoteInfo(a, { ...notes.noteStore.get().info, venue: "Demo older kept venue" }, { venue: "Demo older kept venue" });
    notes.retainNoteInfo(a, { ...notes.noteStore.get().info, title: serverTitle }, { title: serverTitle });
    await open(b);
    await open(a);
    assert.equal(past.pastStore.get().restoreOffer?.info?.venue, "Demo older kept venue");
    past.dismissRestoreOffer();
    assert.equal(past.pastStore.get().restoreOffer, null);
    assert.equal(notes.retainedNoteCount(a), 0);
    assert.equal(records.get(a)!.session.title, serverTitle);
  });

  for (const boundary of ["detail", "inputs", "leave"] as const) {
    it(`navigation to B during restore A's ${boundary} keeps selection, note and workspace on B`, async () => {
      await open(a);
      const entered = deferred<void>(), reply = deferred<void>();
      if (boundary === "leave") {
        state(a);
        pause = (path, sid) => { if (sid === a && path.endsWith("/memo")) { entered.resolve(); return reply.promise; } };
        notes.noteMemo.updateText("b1", "Pending room write");
        await flushTimers();
        await entered.promise;
        notes.noteMemo.updateText("b1", "Retained after pending write");
      } else {
        pause = (path, sid) => {
          if (restoring && sid === a && path.endsWith(boundary === "detail" ? "/session" : "/inputs")) {
            entered.resolve(); return reply.promise;
          }
        };
      }
      past.markTrashed(a);
      // Calling the real reload handler reaches its awaited leave synchronously;
      // the pending room write above makes that boundary deterministic.
      const restore = boundary === "leave"
        ? notes.forceReloadNoteAfterRestore(records.get(a)!.session, [], () => past.pastStore.get().viewSid === a)
        : past.restoreSession(a);
      if (boundary !== "leave") await entered.promise;
      await open(b);
      reply.resolve();
      await restore;
      assert.equal(past.pastStore.get().viewSid, b);
      assert.equal(past.pastStore.get().selected?.session_id, b);
      assert.equal(notes.noteStore.get().sid, b);
      assert.equal(workspace, b);
      assert.equal(past.pastStore.get().restoreOffer, null);
      // Returning later still offers A's retained draft, without having selected A during B's visit.
      pause = null;
      notes.unfreezeNoteSaves(a);
      await open(a);
      if (boundary === "leave") assert.equal(past.pastStore.get().restoreOffer?.sid, a);
    });
  }

  it("delete A, visit B, reopen trash A, restore and save information-only edits", async () => {
    await open(a);
    notes.setNoteInfo({ title: "Retained title", participantsText: "Example guest", venue: "Example room", projectValue: notes.PROJECT_ETC, projectEtc: "Example project" });
    past.markTrashed(a);
    deleted = true;
    await open(b);
    past.pastStore.set({ sessions: [{ ...meeting(a), status: "deleted", status_bucket: "deleted" }, meeting(b)] });
    await past.openDetail(a);
    await notes.bindNote(null, []); // PastNote's binding for a trash-list row.
    assert.equal(notes.noteStore.get().sid, null);
    assert.equal(notes.retainedNote(a)?.info.title, "Retained title");
    await past.restoreSession(a);
    assert.equal(notes.isNoteFrozen(a), false);
    assert.equal(notes.noteStore.get().info.title, `Example ${a}`);
    const offer = past.pastStore.get().restoreOffer;
    assert.equal(offer?.memoChanged, false, "unchanged memo still offers information edits");
    assert.equal(offer?.info?.projectEtc, "Example project");
    assert.equal(posts.length, 0);
    past.acceptRestoreOffer();
    await flushTimers();
    assert.deepEqual<MemoPayload[]>(posts, [{ session_id: a, title: "Retained title", venue: "Example room", participants_text: "Example guest", project: "Example project", project_source: "etc", project_id: "" }]);
    notes.setNoteInfo({ title: "Edited after restore" });
    notes.noteMemo.updateText("b1", "Memo after restore");
    await flushTimers();
    assert.ok(posts.some((p) => p.title === "Edited after restore" && p.session_id === a));
    assert.ok(posts.some((p) => p.memo_blocks?.[0].text === "Memo after restore" && p.session_id === a));
    await notes.bindNote(null, []);
    await notes.bindNote(records.get(a)!.session, []);
    assert.equal(notes.noteStore.get().info.title, "Edited after restore");
    assert.equal(notes.noteStore.get().info.participantsText, "Example guest");
    assert.equal(notes.noteStore.get().blocks[0].text, "Memo after restore");
  });

  it("agenda and purpose alone survive unbound restoration, explicit acceptance and clearing", async () => {
    Object.assign(records.get(a)!.session, { agenda: "Saved example agenda", meeting_purpose: "cooperation" });
    Object.assign(records.get(b)!.session, { agenda: "Other example agenda", meeting_purpose: "research" });
    await open(a);
    state(a);
    const agenda = "Retained example agenda\nReview example next steps";
    notes.setNoteInfo({ agenda, meetingPurpose: "progress" });
    past.markTrashed(a);
    past.markTrashed(a);
    assert.deepEqual(notes.retainedNote(a)?.changes, { agenda, meetingPurpose: "progress" });
    assert.equal(notes.retainedNoteCount(a), 1);
    deleted = true;
    await open(b);
    past.pastStore.set({ sessions: [{ ...records.get(a)!.session, status: "deleted", status_bucket: "deleted" }, records.get(b)!.session] });
    await past.openDetail(a);
    await notes.bindNote(null, []);
    assert.equal(notes.noteStore.get().sid, null);
    await past.restoreSession(a);
    assert.equal(notes.isNoteFrozen(a), false);
    assert.equal(notes.noteStore.get().info.agenda, "Saved example agenda");
    assert.equal(notes.noteStore.get().info.meetingPurpose, "cooperation");
    assert.equal(past.pastStore.get().restoreOffer?.memoChanged, false);
    assert.deepEqual(past.pastStore.get().restoreOffer?.info, { agenda, meetingPurpose: "progress" });
    await flushTimers();
    assert.equal(posts.length, 0, "restoring information alone never posts it before acceptance");
    past.acceptRestoreOffer();
    await flushTimers();
    assert.deepEqual<MemoPayload[]>(posts, [{ session_id: a, agenda, meeting_purpose: "progress" }]);
    await open(b);
    assert.equal(notes.noteStore.get().info.agenda, "Other example agenda");
    assert.equal(notes.noteStore.get().info.meetingPurpose, "research");
    await open(a);
    assert.equal(notes.noteStore.get().info.agenda, agenda);
    assert.equal(notes.noteStore.get().info.meetingPurpose, "progress");
    // Empty agenda and auto are deliberate changes, not absent information.
    notes.setNoteInfo({ agenda: "", meetingPurpose: "auto" });
    past.markTrashed(a);
    await past.restoreSession(a);
    assert.deepEqual(past.pastStore.get().restoreOffer?.info, { agenda: "", meetingPurpose: "auto" });
    assert.equal(past.pastStore.get().restoreOffer?.memoChanged, false);
    assert.equal(notes.noteStore.get().info.agenda, agenda);
    past.acceptRestoreOffer();
    await flushTimers();
    assert.deepEqual<MemoPayload[]>(posts, [
      { session_id: a, agenda, meeting_purpose: "progress" },
      { session_id: a, agenda: "", meeting_purpose: "auto" },
    ]);
    await notes.bindNote(null, []);
    await notes.bindNote(records.get(a)!.session, []);
    assert.equal(notes.noteStore.get().info.agenda, "");
    assert.equal(notes.noteStore.get().info.meetingPurpose, "auto");
    assert.equal(notes.noteStore.get().blocks[0].text, `Saved ${a}`, "information choices never replace the memo");
    assert.equal(records.get(b)!.session.agenda, "Other example agenda");
    assert.equal(records.get(b)!.session.meeting_purpose, "research");
  });

  it("repeated trash keeps agenda and purpose with each memo without overwriting peer information", async () => {
    Object.assign(records.get(a)!.session, { agenda: "Saved example agenda", meeting_purpose: "advisory" });
    await open(a);
    state(a);
    notes.setNoteInfo({ agenda: "First example agenda", meetingPurpose: "research" });
    notes.noteMemo.updateText("b1", "First example purpose memo");
    past.markTrashed(a);
    await past.restoreSession(a);
    assert.deepEqual(past.pastStore.get().restoreOffer?.info, { agenda: "First example agenda", meetingPurpose: "research" });
    notes.setNoteInfo({ agenda: "Second example agenda\nReview next steps", meetingPurpose: "progress" });
    notes.noteMemo.updateText("b1", "Second example purpose memo");
    // Same-note peer metadata updates still preserve this viewer's dirty fields.
    Object.assign(records.get(a)!.session, { meeting_purpose: "cooperation", venue: "Peer example room" });
    syncInfo(a);
    Socket.current.emit({ t: "session", session: { ...records.get(a)!.session, info_rev: infos.of(a).rev() } });
    await tick(); await tick();
    assert.equal(notes.noteStore.get().info.agenda, "Second example agenda\nReview next steps");
    assert.equal(notes.noteStore.get().info.meetingPurpose, "progress");
    assert.equal(notes.noteStore.get().info.venue, "Peer example room");
    const latest = notes.noteStore.get();
    past.markTrashed(a);
    past.markTrashed(a);
    assert.equal(notes.retainedNoteCount(a), 2);
    assert.deepEqual(notes.retainedNote(a)?.info, latest.info);
    assert.deepEqual(notes.retainedNote(a)?.blocks, latest.blocks);
    await past.restoreSession(a);
    await flushTimers();
    assert.equal(posts.length, 0);
    assert.equal(notes.noteStore.get().info.agenda, "Saved example agenda");
    assert.equal(notes.noteStore.get().info.meetingPurpose, "cooperation");
    await open(b);
    await open(a);
    assert.deepEqual(past.pastStore.get().restoreOffer?.info, { agenda: latest.info.agenda, meetingPurpose: "progress" });
    assert.equal(past.pastStore.get().restoreOffer?.remaining, 2);
    past.acceptRestoreOffer();
    await flushTimers();
    assert.equal(posts.length, 2);
    assert.deepEqual(posts[0], { session_id: a, agenda: latest.info.agenda, meeting_purpose: "progress" });
    assertRestoredPost(posts[1], a, "Second example purpose memo", "b1");
    assert.deepEqual(past.pastStore.get().restoreOffer?.info, { agenda: "First example agenda", meetingPurpose: "research" });
    assert.equal(past.pastStore.get().restoreOffer?.blocks[0].text, "First example purpose memo");
    past.dismissRestoreOffer();
    await flushTimers();
    assert.equal(posts.length, 2, "dismissing an older choice never saves its agenda, purpose or memo");
    assert.equal(notes.retainedNoteCount(a), 0);
    await notes.bindNote(null, []);
    await notes.bindNote(records.get(a)!.session, []);
    assert.equal(notes.noteStore.get().info.agenda, latest.info.agenda);
    assert.equal(notes.noteStore.get().info.meetingPurpose, "progress");
    assert.equal(notes.noteStore.get().info.venue, "Peer example room");
    assert.deepEqual(restoredTexts(notes.noteStore.get().blocks), [`Saved ${a}`, "Second example purpose memo"]);
  });

  for (const away of [false, true]) {
    it(`peer restoration reopens ${away ? "an unbound" : "the bound"} frozen note only from fresh saved inputs`, async () => {
      await open(a);
      state(a);
      const info = { title: "Peer retained title", agenda: "Peer retained agenda\nExample next steps", meetingPurpose: "progress", participantsText: "Example retained guest" };
      notes.setNoteInfo(info);
      notes.noteMemo.updateText("b1", "Peer retained memo");
      const draft = notes.noteStore.get();
      const stale = Socket.current.sent.filter((m) => m.t === "edit.update" && m.sid === a).map((m) => m.u as string);
      deleted = true;
      Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
      if (away) await open(b);
      // A second viewer restores through the shared server, without invoking
      // this viewer's restoreSession or clearing its local frozen state.
      await fetch("/api/meetings/restore", { method: "POST", body: JSON.stringify({ session_id: a }) });
      await past.refreshSessions(true);
      const { detailCache } = await import("./prefetch.ts");
      detailCache.set(a, { ...records.get(a)!.session });
      const entered = deferred<void>(), reply = deferred<void>();
      pause = (path, sid) => { if (path.endsWith("/session") && sid === a) { entered.resolve(); return reply.promise; } };
      const reopening = past.openDetail(a);
      await entered.promise;
      assert.equal(notes.isNoteFrozen(a), true, "a cached active row does not lift the lock");
      assert.deepEqual(notes.retainedNote(a)?.info, draft.info);
      reply.resolve();
      await reopening;
      pause = null;
      await notes.bindNote(past.pastStore.get().selected, []);
      assert.equal(restores, 1, "reopening never submits a second restore request");
      assert.equal(notes.isNoteFrozen(a), false);
      assert.equal(past.pastStore.get().trashedSid, null);
      assert.equal(past.pastStore.get().selected?.status, "completed");
      assert.equal(notes.noteStore.get().sid, a);
      assert.equal(notes.noteStore.get().loaded, true);
      assert.equal(notes.noteStore.get().info.title, `Example ${a}`);
      assert.equal(notes.noteStore.get().blocks[0].text, `Saved ${a}`);
      assert.equal(workspace, a);
      state(a, stale, false);
      Socket.current.emit({ t: "edit.reset", sid: a, doc: "memo" });
      await flushTimers();
      assert.equal(posts.length, 0, "neither fresh reads nor stale room frames publish the retained draft");
      assert.equal(notes.noteStore.get().blocks[0].text, `Saved ${a}`);
      assert.deepEqual(past.pastStore.get().restoreOffer?.info, info);
      assert.deepEqual(past.pastStore.get().restoreOffer?.blocks, draft.blocks);
      past.acceptRestoreOffer();
      await flushTimers();
      assert.equal(posts.length, 2);
      assert.deepEqual(posts[0], { session_id: a, title: info.title, agenda: info.agenda, meeting_purpose: "progress", participants_text: info.participantsText });
      assertRestoredPost(posts[1], a, "Peer retained memo", "b1");
      state(a);
      notes.setNoteInfo({ title: "Edited after peer restore", agenda: "", meetingPurpose: "auto" });
      notes.noteMemo.updateText("b1", "Ordinary memo after peer restore");
      await flushTimers();
      assert.equal(posts.at(-1)?.session_id, a);
      assert.equal(posts.at(-1)?.via, undefined, "an ordinary memo edit saves direct per line, never through a room");
      assert.deepEqual((posts.at(-1)?.memo_blocks as Record<string, any>[]).map((b) => b.text), ["Ordinary memo after peer restore"]);
      assert.equal(records.get(a)!.session.agenda, "");
      assert.equal(records.get(a)!.session.meeting_purpose, "auto");
      await notes.bindNote(null, []);
      await notes.bindNote(records.get(a)!.session, []);
      assert.equal(notes.noteStore.get().info.title, "Edited after peer restore");
      assert.equal(notes.noteStore.get().info.participantsText, info.participantsText);
      assert.equal(notes.noteStore.get().blocks[0].text, "Ordinary memo after peer restore");
      assert.equal(records.get(b)!.blocks[0].text, `Saved ${b}`);
    });
  }

  it("a detail response begun before trash cannot masquerade as peer restoration", async () => {
    await open(a);
    state(a);
    notes.noteMemo.updateText("b1", "Retained during stale detail response");
    const reply = deferred<Response>();
    const fetchBefore = globalThis.fetch;
    globalThis.fetch = ((url: unknown, init?: RequestInit) => {
      const path = new URL(String(url), "https://realminute.example").pathname;
      return path.endsWith("/session") ? reply.promise : fetchBefore(url as string, init);
    }) as typeof fetch;
    Socket.current.emit({ t: "session", session: records.get(a)!.session });
    Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
    reply.resolve(Response.json({ ok: true, session: records.get(a)!.session }));
    await tick();
    await tick();
    assert.equal(notes.isNoteFrozen(a), true);
    assert.equal(past.pastStore.get().trashedSid, a);
    assert.equal(past.pastStore.get().selected?.status, "deleted");
    assert.equal(notes.noteStore.get().blocks[0].text, "Retained during stale detail response");
    assert.equal(posts.length, 0);
    globalThis.fetch = fetchBefore;
  });

  it("a fresh live detail reconciles peer restoration without a local restore request", async () => {
    await open(a);
    state(a);
    notes.noteMemo.updateText("b1", "Retained for live peer restoration");
    deleted = true;
    Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
    await fetch("/api/meetings/restore", { method: "POST", body: JSON.stringify({ session_id: a }) });
    Socket.current.emit({ t: "session", session: records.get(a)!.session });
    await tick();
    await tick();
    assert.equal(restores, 1);
    assert.equal(notes.isNoteFrozen(a), false);
    assert.equal(past.pastStore.get().trashedSid, null);
    assert.equal(past.pastStore.get().selected?.status, "completed");
    assert.equal(notes.noteStore.get().blocks[0].text, `Saved ${a}`);
    assert.equal(past.pastStore.get().restoreOffer?.blocks[0].text, "Retained for live peer restoration");
    assert.equal(posts.length, 0);
  });

  it("navigation during a peer-restoration inputs read keeps B selected and retains A's choice", async () => {
    await open(a);
    notes.noteMemo.updateText("b1", "Peer restore navigation draft");
    deleted = true;
    past.markTrashed(a);
    await fetch("/api/meetings/restore", { method: "POST", body: JSON.stringify({ session_id: a }) });
    const entered = deferred<void>(), reply = deferred<void>();
    pause = (path, sid) => { if (path.endsWith("/inputs") && sid === a) { entered.resolve(); return reply.promise; } };
    const reopening = past.openDetail(a);
    await entered.promise;
    await open(b);
    reply.resolve();
    await reopening;
    assert.equal(past.pastStore.get().viewSid, b);
    assert.equal(past.pastStore.get().selected?.session_id, b);
    assert.equal(notes.noteStore.get().sid, b);
    assert.equal(workspace, b);
    assert.equal(notes.retainedNote(a)?.blocks[0].text, "Peer restore navigation draft");
    assert.equal(posts.length, 0);
    pause = null;
    await open(a);
    assert.equal(notes.isNoteFrozen(a), false);
    assert.equal(past.pastStore.get().restoreOffer?.blocks[0].text, "Peer restore navigation draft");
  });

  it("trashing the outgoing note does not cancel B's pending detail read", async () => {
    await open(a);
    notes.noteMemo.updateText("b1", "Retained while opening B");
    const entered = deferred<void>(), reply = deferred<void>();
    pause = (path, sid) => { if (path.endsWith("/session") && sid === b) { entered.resolve(); return reply.promise; } };
    const opening = open(b);
    await entered.promise;
    deleted = true;
    Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
    reply.resolve();
    await opening;
    assert.equal(past.pastStore.get().viewSid, b);
    assert.equal(past.pastStore.get().selected?.session_id, b);
    assert.equal(notes.noteStore.get().sid, b);
    assert.equal(notes.noteStore.get().loaded, true);
    assert.equal(workspace, b);
    assert.equal(notes.retainedNote(a)?.blocks[0].text, "Retained while opening B");
    assert.equal(posts.length, 0);
  });

  for (const [kind, status] of [["info", 404], ["memo", 410], ["memo", 404]] as const) {
    it(`a departure ${kind} save rejected with ${status} retains A and finishes binding B`, async () => {
      await open(a);
      if (kind === "info") notes.setNoteInfo({ title: "Departure retained title", agenda: "Departure retained agenda", meetingPurpose: "research", participantsText: "Example departure guest" });
      notes.noteMemo.updateText("b1", "Departure retained memo");
      const draft = notes.noteStore.get();
      deleted = true;
      goneStatus = status;
      await open(b); // The deletion notification has not arrived yet.
      const sentOut = kind === "info" ? 2 : 1;
      assert.equal(posts.length, sentOut, "the rejected outgoing save stops further draft writes");
      assert.equal(posts[0].session_id, a);
      assert.equal(notes.isNoteFrozen(a), true);
      assert.deepEqual(notes.retainedNote(a)?.info, draft.info);
      assert.deepEqual(notes.retainedNote(a)?.blocks, draft.blocks);
      assert.equal(notes.retainedNoteCount(a), 1, "the information and memo of one departure are one copy");
      assert.equal(past.pastStore.get().selected?.session_id, b);
      assert.equal(past.pastStore.get().viewSid, b);
      assert.equal(past.pastStore.get().trashedSid, null);
      assert.equal(notes.noteStore.get().sid, b);
      assert.equal(notes.noteStore.get().loaded, true, "retaining A must not cancel B's binding");
      assert.equal(workspace, b);
      Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
      await flushTimers();
      assert.equal(posts.length, sentOut, "no outgoing retry survives the gone response");
      assert.equal(notes.retainedNoteCount(a), 1);
      past.pastStore.set({ sessions: [{ ...records.get(a)!.session, status: "deleted", status_bucket: "deleted" }, records.get(b)!.session] });
      await past.openDetail(a);
      await notes.bindNote(null, []);
      await past.restoreSession(a);
      assert.equal(posts.length, sentOut, "restoration does not write the rejected draft");
      assert.equal(past.pastStore.get().restoreOffer?.blocks[0].text, "Departure retained memo");
      if (kind === "info") assert.equal(past.pastStore.get().restoreOffer?.info?.agenda, "Departure retained agenda");
      past.acceptRestoreOffer();
      await flushTimers();
      const accepted = posts.slice(sentOut);
      assert.equal(accepted.length, kind === "info" ? 2 : 1);
      if (kind === "info") assert.deepEqual(accepted[0], { session_id: a, title: "Departure retained title", agenda: "Departure retained agenda", meeting_purpose: "research", participants_text: "Example departure guest" });
      assertRestoredPost(accepted.at(-1)!, a, "Departure retained memo", "b1");
      assert.deepEqual(restoredTexts(records.get(a)!.blocks), [`Saved ${a}`, "Departure retained memo"]);
      assert.equal(records.get(b)!.session.title, `Example ${b}`);
      assert.equal(records.get(b)!.blocks[0].text, `Saved ${b}`);
      await notes.bindNote(null, []);
      await notes.bindNote(records.get(a)!.session, []);
      assert.equal(notes.noteStore.get().info.title, draft.info.title);
      assert.deepEqual(restoredTexts(notes.noteStore.get().blocks), [`Saved ${a}`, "Departure retained memo"]);
    });
  }
  for (const kind of ["info", "memo", "both"] as const) {
    for (const noticeFirst of [false, true]) {
      it(`in-flight ${kind} rejection after binding B retains A (${noticeFirst ? "notice" : "response"} first)`, async () => {
        await open(a); // No edit.state: the real saver must take its direct path.
        const info = { title: "In-flight example title", agenda: "In-flight example agenda\nExample next steps", meetingPurpose: "research", participantsText: "Example in-flight guest" };
        if (kind !== "memo") notes.setNoteInfo(info);
        if (kind !== "info") notes.noteMemo.updateText("b1", "In-flight example memo");
        const draft = notes.noteStore.get();
        const entered = deferred<void>(), reply = deferred<void>();
        deleted = true;
        goneStatus = kind === "memo" ? 410 : 404;
        pause = (path, sid) => {
          if (path.endsWith("/memo") && sid === a) { entered.resolve(); return reply.promise; }
        };
        await flushTimers(); // Begin POST before navigation, leaving no save timer to flush.
        await entered.promise;
        const rejected = kind === "both" ? 2 : 1;
        assert.equal(posts.length, rejected);
        await openWhileSaveHeld(b);
        assert.equal(notes.noteStore.get().sid, b);
        assert.equal(notes.noteStore.get().loaded, true);
        const bStart = posts.length;
        notes.setNoteInfo({ title: "Pending example B title" });
        notes.noteMemo.updateText("b1", "Pending example B memo");
        const current = notes.noteStore.get();
        if (noticeFirst) Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
        reply.resolve();
        await tick();
        await tick();
        pause = null;
        assert.equal(past.pastStore.get().viewSid, b);
        assert.equal(past.pastStore.get().selected?.session_id, b);
        assert.equal(past.pastStore.get().trashedSid, null);
        assert.equal(workspace, b);
        assert.deepEqual(notes.noteStore.get(), current, "A's late rejection cannot change B's note or save status");
        assert.equal(notes.isNoteFrozen(b), false);
        assert.equal(notes.isNoteFrozen(a), true);
        assert.deepEqual(notes.retainedNote(a)?.info, draft.info);
        assert.deepEqual(notes.retainedNote(a)?.blocks, draft.blocks);
        assert.equal(notes.retainedNoteCount(a), 1, "concurrent rejections and notices retain one draft");
        Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
        await flushTimers();
        assert.deepEqual(posts.slice(bStart), [
          { session_id: b, title: "Pending example B title" },
          { session_id: b, memo_blocks: toWire(current.blocks) },
        ], "A's rejection leaves B's pending save timers intact and schedules no A retry");
        const aMemoSends = sends.filter((s) => s.session_id === a && s.kind === "memo_lines");
        assert.ok(aMemoSends.slice(1).every((s) => s.keepalive), "after the held save, A sends only departure keepalives");
        assert.equal(notes.retainedNoteCount(a), 1);
        past.pastStore.set({ sessions: [{ ...records.get(a)!.session, status: "deleted", status_bucket: "deleted" }, records.get(b)!.session] });
        await past.openDetail(a);
        await notes.bindNote(null, []);
        await past.restoreSession(a);
        const beforeChoice = posts.length;
        await flushTimers();
        assert.equal(posts.length, beforeChoice, "restoring never publishes the rejected draft");
        assert.equal(past.pastStore.get().restoreOffer?.sid, a);
        past.acceptRestoreOffer();
        await flushTimers();
        const accepted = posts.slice(beforeChoice);
        assert.equal(accepted.length, kind === "both" ? 2 : 1);
        if (kind !== "memo") assert.deepEqual(accepted[0], { session_id: a, title: info.title, agenda: info.agenda, meeting_purpose: "research", participants_text: info.participantsText });
        if (kind !== "info") assertRestoredPost(accepted.at(-1)!, a, "In-flight example memo", "b1");
        await notes.bindNote(null, []);
        await notes.bindNote(records.get(a)!.session, []);
        if (kind === "info") assert.deepEqual(notes.noteStore.get().blocks, draft.blocks);
        else assert.deepEqual(restoredTexts(notes.noteStore.get().blocks), [`Saved ${a}`, "In-flight example memo"]);
        assert.equal(notes.noteStore.get().info.title, draft.info.title);
        assert.equal(notes.noteStore.get().info.agenda, draft.info.agenda);
        assert.equal(notes.noteStore.get().info.participantsText, draft.info.participantsText);
        assert.equal(records.get(b)!.session.title, "Pending example B title");
        assert.equal(records.get(b)!.blocks[0].text, "Pending example B memo");
      });
    }
  }

  it("an already in-flight memo rejection retains its final draft while B finishes opening", async () => {
    await open(a);
    state(a);
    notes.setNoteInfo({ title: "Example in-flight room title" });
    notes.noteMemo.updateText("b1", "Example in-flight room memo");
    const draft = notes.noteStore.get();
    const entered = deferred<void>(), reply = deferred<void>();
    deleted = true;
    pause = (path, sid) => { if (path.endsWith("/memo") && sid === a) { entered.resolve(); return reply.promise; } };
    await flushTimers();
    await entered.promise;
    assert.deepEqual(posts.map((p) => p.via), [undefined, undefined], "both saves go direct per line; no room transport remains");
    assert.deepEqual(posts[0], { session_id: a, title: "Example in-flight room title" });
    assert.equal(posts[1].title, undefined);
    const heldB = openWhileSaveHeld(b);
    await heldB;
    reply.resolve();
    await tick();
    await tick();
    pause = null;
    assert.equal(notes.noteStore.get().sid, b);
    assert.equal(notes.noteStore.get().loaded, true);
    assert.equal(past.pastStore.get().trashedSid, null);
    assert.equal(workspace, b);
    assert.deepEqual(notes.retainedNote(a)?.info, draft.info);
    assert.deepEqual(notes.retainedNote(a)?.blocks, draft.blocks);
    assert.equal(notes.retainedNoteCount(a), 1);
    await flushTimers();
    assert.equal(posts.length, 3, "the held saves resolve once; the departure resend is a keepalive, not a retry");
    assert.deepEqual(sends.filter((s) => s.session_id === a).map((s) => s.keepalive), [false, false, true]);
    await fetch("/api/meetings/restore", { method: "POST", body: JSON.stringify({ session_id: a }) });
    await open(a);
    assert.equal(posts.length, 3);
    past.acceptRestoreOffer();
    await flushTimers();
    assert.equal(posts.length, 5);
    assert.deepEqual(posts[3], { session_id: a, title: "Example in-flight room title" });
    assertRestoredPost(posts[4], a, "Example in-flight room memo", "b1");
    assert.equal(records.get(b)!.blocks[0].text, `Saved ${b}`);
  });

  it("old direct rejections cannot refreeze a restored note after its offer was dismissed", async () => {
    await open(a);
    const entered = deferred<void>(), reply = deferred<void>();
    const fetchBefore = globalThis.fetch;
    deleted = true;
    globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
      const response = await fetchBefore(url as string, init);
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (String(url).endsWith("/memo") && body.session_id === a && response.status === 404) {
        entered.resolve();
        await reply.promise;
      }
      return response;
    }) as typeof fetch;
    try {
      notes.setNoteInfo({ title: "Dismissed example title" });
      notes.noteMemo.updateText("b1", "Dismissed example memo");
      await flushTimers();
      await entered.promise;
      Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
      await past.restoreSession(a);
      assert.equal(notes.retainedNoteCount(a), 1);
      past.dismissRestoreOffer();
      const restored = notes.noteStore.get();
      reply.resolve();
      await tick();
      await tick();
      await flushTimers();
      assert.equal(notes.isNoteFrozen(a), false);
      assert.equal(past.pastStore.get().trashedSid, null);
      assert.equal(past.pastStore.get().restoreOffer, null);
      assert.equal(notes.retainedNoteCount(a), 0);
      assert.deepEqual(notes.noteStore.get(), restored);
      assert.equal(posts.length, 2, "stale failures neither retry nor restore a discarded choice");
    } finally {
      reply.resolve();
      globalThis.fetch = fetchBefore;
    }
  });

  for (const how of ["local", "peer", "reload"] as const) {
    for (const boundary of how === "reload" ? ["inputs"] : ["session", "inputs"]) {
      it(`another deletion during ${how} restoration's ${boundary} read keeps the trash lock`, async () => {
        await open(a);
        state(a);
        notes.setNoteInfo({ agenda: "Retained example intent", meetingPurpose: "progress" });
        notes.noteMemo.updateText("b1", "Retained across interrupted restoration");
        const draft = notes.noteStore.get();
        deleted = true;
        Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
        if (how !== "local") await fetch("/api/meetings/restore", { method: "POST", body: JSON.stringify({ session_id: a }) });
        const entered = deferred<void>(), reply = deferred<void>();
        const fetchBefore = globalThis.fetch;
        let captured = false;
        globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
          const response = await fetchBefore(url as string, init);
          const u = new URL(String(url), "https://realminute.example");
          const sid = u.searchParams.get("session_id") ?? u.searchParams.get("id");
          if (!captured && sid === a && u.pathname.endsWith(`/${boundary}`)) {
            assert.equal(response.status, 200, "capture successful bytes before the second deletion");
            captured = true;
            entered.resolve();
            await reply.promise;
          }
          return response;
        }) as typeof fetch;
        try {
          const restoring = how === "local" ? past.restoreSession(a) : how === "peer" ? past.openDetail(a)
            : notes.forceReloadNoteAfterRestore(records.get(a)!.session, [], () => past.pastStore.get().viewSid === a);
          await entered.promise;
          assert.equal(notes.isNoteFrozen(a), true);
          deleted = true;
          Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
          Socket.current.emit({ t: "session", session: { session_id: a, status: "deleted", note_revision: "" } });
          const joins = Socket.current.sent.filter((m) => m.t === "edit.join" && m.sid === a).length;
          reply.resolve();
          const result = await restoring;
          if (how === "reload") assert.equal(result, false, "the common reload fences deletion independently of navigation");
          await tick();
          await flushTimers();
          assert.equal(notes.isNoteFrozen(a), true);
          assert.equal(past.pastStore.get().trashedSid, a);
          assert.equal(past.pastStore.get().selected?.status, "deleted");
          assert.equal(past.pastStore.get().restoreOffer, null);
          assert.deepEqual(notes.noteStore.get().blocks, draft.blocks);
          assert.deepEqual(notes.retainedNote(a)?.info, draft.info);
          assert.equal(notes.retainedNoteCount(a), 1, "duplicate notices do not invent another choice");
          assert.equal(Socket.current.sent.filter((m) => m.t === "edit.join" && m.sid === a).length, joins);
          assert.equal(posts.length, 0, "stale reads cannot resume any writer");
        } finally {
          reply.resolve();
          globalThis.fetch = fetchBefore;
        }
        await past.restoreSession(a);
        assert.equal(notes.isNoteFrozen(a), false);
        assert.equal(past.pastStore.get().restoreOffer?.blocks[0].text, draft.blocks[0].text);
        assert.equal(posts.length, 0);
        past.acceptRestoreOffer();
        await flushTimers();
        assert.equal(posts.length, 2);
        assert.deepEqual(posts[0], { session_id: a, agenda: "Retained example intent", meeting_purpose: "progress" });
        assertRestoredPost(posts[1], a, "Retained across interrupted restoration", "b1");
        assert.deepEqual(restoredTexts(records.get(a)!.blocks), [`Saved ${a}`, "Retained across interrupted restoration"]);
        assert.equal(records.get(a)!.session.agenda, "Retained example intent");
      });
    }
  }






  it("a detail refresh never upgrades the revision on a pending direct retry", async () => {
    await open(a);
    const fetchBefore = globalThis.fetch;
    const revisions: Array<string | null> = [];
    globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
      if (String(url).endsWith("/memo")) {
        revisions.push(new Headers(init?.headers).get("X-Meeting-Revision"));
        if (revisions.length === 1) return Response.json({ ok: false }, { status: 500 });
      }
      return fetchBefore(url as string, init);
    }) as typeof fetch;
    try {
      notes.noteMemo.updateText("b1", "Example pending retry draft");
      await flushTimers();
      assert.deepEqual(revisions, [""]);
      records.get(a)!.session = { ...records.get(a)!.session, note_revision: "example-next-incarnation" };
      await notes.bindNote(records.get(a)!.session, []);
      await tick();
      await tick();
      await flushTimers();
      assert.deepEqual(revisions, [""], "the old retry is frozen instead of receiving the new revision");
      assert.equal(posts.length, 0);
      assert.equal(notes.noteStore.get().blocks[0].text, `Saved ${a}`);
      assert.equal(past.pastStore.get().restoreOffer?.blocks[0].text, "Example pending retry draft");
      past.acceptRestoreOffer();
      await flushTimers();
      assert.deepEqual(revisions, ["", "example-next-incarnation"]);
      assert.equal(posts[0].memo_blocks[0].text, "Example pending retry draft");
    } finally {
      globalThis.fetch = fetchBefore;
    }
  });

  it("a direct revision rejection discovers an unnoticed peer restore without retrying the draft", async () => {
      await open(a);
      const fetchBefore = globalThis.fetch;
      const revision = "example-restored-revision";
      records.get(a)!.session.note_revision = revision;
      const sent: Array<{ body: Record<string, any>; revision: string | null }> = [];
      globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
        const body = init?.body ? JSON.parse(String(init.body)) : {};
        if (String(url).endsWith("/memo") && body.session_id === a) {
          const header = new Headers(init?.headers).get("X-Meeting-Revision");
          sent.push({ body, revision: header });
          if (header !== revision) return Response.json({ ok: false, block: "note-revision" }, { status: 412 });
        }
        return fetchBefore(url as string, init);
      }) as typeof fetch;
      try {
        const info = { title: "Unnoticed example title", agenda: "Unnoticed example agenda", meetingPurpose: "progress", participantsText: "Unnoticed example guest" };
        notes.setNoteInfo(info);
        notes.noteMemo.updateText("b1", "Unnoticed example memo");
        const draft = notes.noteStore.get();
        await flushTimers();
        await tick();
        await tick();
        assert.equal(restores, 0, "revision rejection must read the peer's restored copy, not restore again");
        assert.equal(notes.isNoteFrozen(a), false);
        assert.equal(past.pastStore.get().trashedSid, null);
        assert.equal(notes.noteStore.get().info.title, `Example ${a}`);
        assert.equal(notes.noteStore.get().blocks[0].text, `Saved ${a}`);
        assert.deepEqual(notes.retainedNote(a)?.info, draft.info);
        assert.deepEqual(past.pastStore.get().restoreOffer?.blocks, draft.blocks);
        assert.equal(sent.length, 2, "the information save and the memo save are both refused");
        assert.equal(posts.length, 0, "stale requests never mutate the restored records");
        past.acceptRestoreOffer();
        await flushTimers();
        assert.equal(sent.length, 4);
        assert.ok(sent.slice(2).every((request) => request.revision === revision));
        assert.equal(posts.length, 2);
        assert.deepEqual(posts[0], { session_id: a, title: info.title, agenda: info.agenda, meeting_purpose: info.meetingPurpose, participants_text: info.participantsText });
        assertRestoredPost(posts[1], a, "Unnoticed example memo", "b1");
      } finally {
        globalThis.fetch = fetchBefore;
      }
  });


  for (const [kind, status] of [["info", 404], ["memo", 410]] as const) {
    for (const boundary of ["trash view", "explicit restore"] as const) {
      it(`late ${kind} ${status} after ${boundary} restoration cannot revive a discarded draft without a live notice`, async () => {
        await open(a); // No edit.state: start the real direct saver before navigation.
        const { detailCache, DETAIL_TTL_MS } = await import("./prefetch.ts");
        assert.ok(detailCache.get(a), "A starts with its normal active detail cache");
        const filters = past.pastStore.get().filters;
        const entered = deferred<void>(), reply = deferred<void>();
        const fetchBefore = globalThis.fetch;
        deleted = true;
        goneStatus = status;
        globalThis.fetch = (async (url: unknown, init?: RequestInit) => {
          const u = new URL(String(url), "https://realminute.example");
          if (u.pathname.endsWith("/sessions") && u.searchParams.get("status") === "deleted") {
            const sessions = deleted ? [{ ...records.get(a)!.session, status: "deleted", status_bucket: "deleted" }] : [];
            return Response.json({ ok: true, sessions, total: sessions.length });
          }
          const response = await fetchBefore(url as string, init);
          const body = init?.body ? JSON.parse(String(init.body)) : {};
          if (u.pathname.endsWith("/memo") && body.session_id === a && response.status === status) {
            entered.resolve();
            await reply.promise; // Hold already-rejected bytes across restore, not the server operation.
          }
          return response;
        }) as typeof fetch;
        try {
          if (kind === "info") notes.setNoteInfo({ title: "Discarded example title", participantsText: "Example discarded guest" });
          else notes.noteMemo.updateText("b1", "Discarded example memo");
          const draft = notes.noteStore.get();
          await flushTimers();
          await entered.promise;
          assert.equal(posts.length, 1);
          await openWhileSaveHeld(b);
          assert.equal(notes.noteStore.get().sid, b, "B finishes binding while A's rejected response waits");
          assert.equal(notes.retainedNoteCount(a), 0);
          assert.equal(notes.isNoteFrozen(a), false, "no deletion notice or rejection has arrived here");
          cacheNow += DETAIL_TTL_MS + 1;
          assert.equal(detailCache.get(a), undefined, "the active cache expires on its real TTL path");
          past.pastStore.set({ filters: { ...filters, status: "deleted" } });
          await past.refreshSessions(true);
          assert.equal(past.pastStore.get().sessions[0]?.status, "deleted", "read a fresh synthetic trash list");
          await past.openDetail(a);
          assert.equal(past.pastStore.get().selected?.status, "deleted");
          const epoch = notes.noteDeletionEpoch(a);
          if (boundary === "trash view") {
            notes.freezeNoteSaves(a); // PastNote's real effect, without rendering React in this store test.
            const frozenEpoch = notes.noteDeletionEpoch(a);
            assert.ok(frozenEpoch > epoch, "first trash-view freeze fences the held request");
            notes.freezeNoteSaves(a);
            assert.equal(notes.noteDeletionEpoch(a), frozenEpoch, "repeated view effects do not invalidate an ongoing restore");
            assert.equal(notes.retainedNoteCount(a), 1, "duplicate view freezes retain one exact draft");
            await notes.bindNote(null, []);
          }
          const preRestore = posts.length;
          if (kind === "memo") assert.deepEqual(sends.filter((s) => s.session_id === a).map((s) => s.keepalive), [false, true], "the only repeat of the refused save is the departure keepalive");
          await past.restoreSession(a); // The direct caller also works before PastNote's freeze effect.
          assert.ok(notes.noteDeletionEpoch(a) > epoch, "every first-freeze caller fences old requests");
          assert.equal(notes.isNoteFrozen(a), false);
          assert.equal(past.pastStore.get().selected?.status, "completed");
          assert.equal(notes.noteStore.get().sid, a);
          assert.equal(notes.noteStore.get().loaded, true);
          assert.equal(workspace, a);
          assert.equal(past.pastStore.get().restoreOffer?.sid, a);
          assert.deepEqual(notes.retainedNote(a)?.info, draft.info);
          assert.deepEqual(notes.retainedNote(a)?.blocks, draft.blocks);
          assert.equal(notes.retainedNoteCount(a), 1);
          assert.equal(posts.length, preRestore, "restore never writes the retained draft before a choice");
          past.dismissRestoreOffer();
          const restored = notes.noteStore.get();
          reply.resolve();
          await tick();
          await tick();
          await flushTimers();
          assert.deepEqual(notes.noteStore.get(), restored, "the old failure cannot change the restored note");
          assert.equal(notes.isNoteFrozen(a), false);
          assert.equal(past.pastStore.get().selected?.status, "completed");
          assert.equal(past.pastStore.get().trashedSid, null);
          assert.equal(past.pastStore.get().restoreOffer, null);
          assert.equal(notes.retainedNoteCount(a), 0, "dismissal remains final after the held response");
          assert.equal(posts.length, preRestore, "old failures never retry or resubmit discarded text");
          notes.setNoteInfo({ title: "Editable example title" });
          notes.noteMemo.updateText("b1", "Editable example memo");
          const edited = notes.noteStore.get();
          await flushTimers();
          assert.deepEqual<MemoPayload[]>(posts.slice(preRestore), [
            { session_id: a, title: "Editable example title" },
            { session_id: a, memo_blocks: toWire(edited.blocks) },
          ], "new information and memo edits persist through the real savers");
          assert.equal(records.get(a)!.session.title, "Editable example title");
          assert.equal(records.get(a)!.blocks[0].text, "Editable example memo");
          assert.equal(records.get(a)!.participants, "Example participant");
          assert.equal(records.get(b)!.session.title, `Example ${b}`);
          assert.equal(records.get(b)!.blocks[0].text, `Saved ${b}`);
          await notes.bindNote(null, []);
          await notes.bindNote(records.get(a)!.session, []);
          assert.equal(notes.noteStore.get().info.title, "Editable example title");
          assert.equal(notes.noteStore.get().blocks[0].text, "Editable example memo");
          assert.equal(past.pastStore.get().restoreOffer, null, "reload cannot resurface the discarded draft");
          assert.equal(restores, 1);
        } finally {
          reply.resolve();
          await tick();
          globalThis.fetch = fetchBefore;
          past.pastStore.set({ filters });
        }
      });
    }
  }
});
