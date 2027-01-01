import { createHash } from "node:crypto";
import {
  expireTyping, ownInput, ownTick, ownDeadline, receiveTyping, typistsIn, type Owns, type Typists, type TypingSignal,
} from "../presence/typing-core.ts";
import {
  lineBusy, norm, openMemoSync, screenLines, stepMemo, unsavedMemo,
  type LineResult, type LineStatus, type LineValue, type MemoBody, type MemoEffects, type MemoInput, type MemoLineMsg, type MemoOp,
  type MemoEvent, type MemoSync, type Meta, type Notice, type Post, type PutOp, type SnapLine, type Snapshot, type WriteAnswer,
} from "./memo-sync.ts";

export const SID = "sid-demo";
export const T0 = Date.parse("2026-11-12T00:00:00.000Z");
export const META0: Meta = { clock_ts: "2026-11-12T00:00:00.000Z", audio_sec: 1, source: "recording" };
export const val = (text: string, meta: Meta = META0): LineValue => ({ text, ...meta });
export const tokenOf = (v: LineValue) => createHash("sha256").update(JSON.stringify([norm(v.text), v.clock_ts, v.audio_sec, v.source])).digest("hex").slice(0, 16);

export function memoRead(blocks: unknown, rev = 0): Snapshot {
  const lines = Array.isArray(blocks) ? blocks as Record<string, unknown>[] : [];
  return {
    memo_rev: rev,
    memo_lines: lines.filter((b) => b && typeof b.id === "string").map((b) => {
      const value: LineValue = {
        text: typeof b.text === "string" ? b.text : "",
        clock_ts: typeof b.clock_ts === "string" ? b.clock_ts : null,
        audio_sec: typeof b.audio_sec === "number" ? b.audio_sec : null,
        source: typeof b.source === "string" ? b.source : "none",
      };
      return { id: b.id as string, value, token: tokenOf(value), rev };
    }),
  };
}

const LINE_ID = /^[\w\-.]{1,64}$/;
const WRITE_ID = /^[A-Za-z0-9_-]{1,64}$/;
const TEXT_MAX = 5000;
const SOURCES = ["pre", "recording", "post", "none"];
const WRITES_KEPT = 32;
const LINES_MAX = 1000;
const NONEMPTY_MAX = 500;
const TOTAL_MAX = 20_000;
const BASE_MAX = 64;

interface SrvLine extends LineValue { id: string; token: string; rev: number; w: string; recent: string[] }

function cleanValue(v: unknown): LineValue | null {
  if (!v || typeof v !== "object") return null;
  const o = v as Record<string, unknown>;
  if (typeof o.text !== "string" || o.text.length > TEXT_MAX) return null;
  if (o.clock_ts !== null && (typeof o.clock_ts !== "string" || o.clock_ts.length > 64)) return null;
  if (o.audio_sec !== null && (typeof o.audio_sec !== "number" || !Number.isFinite(o.audio_sec) || o.audio_sec < 0 || o.audio_sec > 86400)) return null;
  if (typeof o.source !== "string" || !SOURCES.includes(o.source)) return null;
  return { text: norm(o.text), clock_ts: o.clock_ts as string | null, audio_sec: o.audio_sec as number | null, source: o.source };
}

function wellFormed(body: unknown): body is MemoBody {
  if (!body || typeof body !== "object") return false;
  const b = body as Record<string, unknown>;
  if (Object.keys(b).sort().join() !== "memo_lines,session_id" || typeof b.session_id !== "string" || !Array.isArray(b.memo_lines)) return false;
  if (!b.memo_lines.length || b.memo_lines.length > LINES_MAX) return false;
  const ids = new Set<string>();
  for (const raw of b.memo_lines as unknown[]) {
    if (!raw || typeof raw !== "object") return false;
    const op = raw as Record<string, unknown>;
    if (typeof op.id !== "string" || !LINE_ID.test(op.id) || ids.has(op.id)) return false;
    ids.add(op.id);
    if (typeof op.write !== "string" || !WRITE_ID.test(op.write)) return false;
    if (op.group !== undefined && (typeof op.group !== "string" || !WRITE_ID.test(op.group))) return false;
    const baseOk = typeof op.base === "string" && op.base.length > 0 && op.base.length <= BASE_MAX;
    if (op.op === "put") {
      if (op.base !== null && !baseOk) return false;
      if (!("value" in op)) return false;
      if (op.after !== undefined && op.after !== null && typeof op.after !== "string") return false;
    } else if (op.op === "del") {
      if (!baseOk) return false;
    } else return false;
  }
  return true;
}

export function createMemoServer(init: readonly (readonly [string, string])[], meta: Meta = META0) {
  const srv = {
    up: true, gone: false, revision: "rev0", rev: 0,
    lines: new Map<string, SrvLine>(), order: [] as string[],
    onLine: (_msg: MemoLineMsg) => {},
  };
  for (const [id, text] of init) {
    const v = val(text, meta);
    srv.lines.set(id, { id, ...v, token: tokenOf(v), rev: 0, w: "", recent: [] });
    srv.order.push(id);
  }
  const view = (l: SrvLine): LineValue => ({ text: l.text, clock_ts: l.clock_ts, audio_sec: l.audio_sec, source: l.source });
  const prevOf = (id: string) => { const i = srv.order.indexOf(id); return i > 0 ? srv.order[i - 1] : null; };
  const broadcast = (id: string) => {
    const l = srv.lines.get(id);
    srv.onLine({ t: "memo.line", sid: SID, id, line: l ? view(l) : null, token: l?.token ?? null, after: l ? prevOf(id) : null, rev: srv.rev });
  };
  const place = (id: string, anchor: string | null | undefined) => {
    srv.order = srv.order.filter((x) => x !== id);
    const i = anchor === null ? -1 : anchor === undefined ? -2 : srv.order.indexOf(anchor);
    if (i === -1 && anchor === null) srv.order.unshift(id);
    else if (i < 0) srv.order.push(id);
    else srv.order.splice(i + 1, 0, id);
  };
  const remember = (l: SrvLine, w: string) => { l.w = w; l.recent.push(w); if (l.recent.length > WRITES_KEPT) l.recent.shift(); };
  const current = (l: SrvLine, status: LineStatus): LineResult => ({ id: l.id, status, token: l.token, value: view(l), rev: l.rev });

  function fits(id: string, text: string): boolean {
    const others = [...srv.lines.values()].filter((l) => l.id !== id);
    return others.length < LINES_MAX
      && others.filter((l) => l.text.trim()).length + (text.trim() ? 1 : 0) <= NONEMPTY_MAX
      && others.reduce((n, l) => n + l.text.length, 0) + text.length <= TOTAL_MAX;
  }
  const valueOf = (op: PutOp) => { const v = cleanValue(op.value); return v && fits(op.id, v.text) ? v : null; };

  const grouped = (ops: MemoOp[]): Map<string, MemoOp[]> => {
    const out = new Map<string, MemoOp[]>();
    for (const op of ops) if (op.group) out.set(op.group, [...(out.get(op.group) ?? []), op]);
    return out;
  };

  function groupFinalFits(ops: MemoOp[]): boolean {
    const texts = new Map<string, string>();
    let total = 0, nonEmpty = 0;
    for (const [id, l] of srv.lines) { texts.set(id, l.text); total += l.text.length; if (l.text.trim()) nonEmpty += 1; }
    for (const op of ops) {
      if (op.op === "del") {
        const old = texts.get(op.id);
        if (old !== undefined) { texts.delete(op.id); total -= old.length; if (old.trim()) nonEmpty -= 1; }
        continue;
      }
      const v = cleanValue(op.value);
      if (!v) return false;
      const old = texts.get(op.id);
      if (old === undefined) { if (v.text.trim()) nonEmpty += 1; }
      else {
        total -= old.length;
        if (old.trim() && !v.text.trim()) nonEmpty -= 1;
        else if (!old.trim() && v.text.trim()) nonEmpty += 1;
      }
      texts.set(op.id, v.text);
      total += v.text.length;
    }
    return texts.size <= LINES_MAX && nonEmpty <= NONEMPTY_MAX && total <= TOTAL_MAX;
  }

  function judge(op: MemoOp): LineStatus {
    const l = srv.lines.get(op.id);
    if (op.op === "del") return !l || op.base === l.token ? "ok" : "conflict";
    const v = valueOf(op);
    if (!v) return "invalid";
    if (!l) return op.base === null ? "ok" : "gone";
    if (l.recent.includes(op.write)) return tokenOf(v) === l.token ? "ok" : "landed";
    return tokenOf(v) === l.token || op.base === l.token ? "ok" : "conflict";
  }

  function apply(op: MemoOp, skipFits = false): LineResult {
    const l = srv.lines.get(op.id);
    if (op.op === "del") {
      if (!l) return { id: op.id, status: "ok", rev: srv.rev };
      if (op.base !== l.token) return { ...current(l, "conflict"), after: prevOf(op.id) };
      srv.lines.delete(op.id);
      srv.order = srv.order.filter((x) => x !== op.id);
      srv.rev += 1;
      broadcast(op.id);
      return { id: op.id, status: "ok", rev: srv.rev };
    }
    const v = skipFits ? cleanValue(op.value) : valueOf(op);
    if (!v) return l ? current(l, "invalid") : { id: op.id, status: "invalid" };
    if (!l) {
      if (op.base !== null) return { id: op.id, status: "gone" };
      const nl: SrvLine = { id: op.id, ...v, token: tokenOf(v), rev: ++srv.rev, w: "", recent: [] };
      remember(nl, op.write);
      srv.lines.set(op.id, nl);
      place(op.id, op.after);
      broadcast(op.id);
      return current(nl, "ok");
    }
    if (l.recent.includes(op.write)) return current(l, tokenOf(v) === l.token ? "ok" : "landed");
    if (tokenOf(v) === l.token) { remember(l, op.write); return current(l, "ok"); }
    if (op.base !== l.token) return current(l, "conflict");
    Object.assign(l, v);
    l.token = tokenOf(v);
    remember(l, op.write);
    l.rev = ++srv.rev;
    broadcast(op.id);
    return current(l, "ok");
  }

  const refused = (status: number) => ({ status, data: { ok: false, block: status === 404 ? "note-gone" : "note-revision" } as unknown });

  return {
    srv,
    post(body: unknown, revision: string): { status: number; data: unknown } {
      if (srv.gone) return refused(404);
      if (revision !== srv.revision) return refused(412);
      if (!wellFormed(body)) return { status: 400, data: { ok: false } };
      const alreadyApplied = new Set(body.memo_lines.filter((op) => op.group && srv.lines.get(op.id)?.recent.includes(op.write)).map((op) => op.group));
      const failed = new Set<string>();
      for (const op of body.memo_lines) if (op.group && !alreadyApplied.has(op.group) && ["conflict", "gone", "invalid"].includes(judge(op))) failed.add(op.group);
      for (const [group, members] of grouped(body.memo_lines)) {
        if (failed.has(group) || alreadyApplied.has(group)) continue;
        if (!groupFinalFits(members)) failed.add(group);
      }
      const results = body.memo_lines.map((op): LineResult => {
        if (!op.group || !failed.has(op.group)) {
          if (op.op === "put" && op.group && alreadyApplied.has(op.group) && !srv.lines.has(op.id)) return { id: op.id, status: "gone" };
          return apply(op, !!op.group && !alreadyApplied.has(op.group));
        }
        const alone = judge(op);
        const status: LineStatus = alone === "ok" || alone === "landed" ? "pending" : alone;
        const l = srv.lines.get(op.id);
        return l ? { ...current(l, status), after: prevOf(op.id), group_failed: true } : { id: op.id, status, group_failed: true };
      });
      return { status: 200, data: { ok: true, session_id: body.session_id, memo_rev: srv.rev, results } satisfies WriteAnswer & { ok: boolean; session_id: string } };
    },
    read(revision: string): { status: number; data: unknown } {
      if (srv.gone) return refused(404);
      if (revision !== srv.revision) return refused(412);
      const memo_lines: SnapLine[] = srv.order.map((id) => { const l = srv.lines.get(id)!; return { id, value: view(l), token: l.token, rev: l.rev }; });
      return { status: 200, data: { ok: true, session_id: SID, memo_rev: srv.rev, memo_lines } };
    },
    blocks: () => srv.order.map((id) => srv.lines.get(id)!).filter((l) => l.text.trim()).map((l) => ({ id: l.id, text: l.text })),
    restartKeepingLastWrites() { for (const l of srv.lines.values()) l.recent = l.w ? [l.w] : []; },
  };
}
export type MemoServer = ReturnType<typeof createMemoServer>;

export interface ApplyCase {
  row: string;
  lines?: [string, string][];
  before?: MemoOp[];
  ops: MemoOp[];
  statuses: LineStatus[];
  groupFailed?: boolean;
  order?: string[];
  texts?: Record<string, string | null>;
}

const T = (text: string) => tokenOf(val(text));
const put = (id: string, base: string | null, text: unknown, write: string, extra: { after?: string | null; group?: string } = {}) =>
  ({ op: "put", id, base, value: typeof text === "string" ? val(text) : { ...META0, text }, write, ...extra }) as MemoOp;
const del = (id: string, base: string, write: string, group?: string): MemoOp => ({ op: "del", id, base, write, ...(group ? { group } : {}) });

export const APPLY_CASES: ApplyCase[] = [
  { row: "`write` is in that line's recent writes: current value == that write's value", before: [put("L1", T("one"), "uno", "w1")], ops: [put("L1", T("one"), "uno", "w1")], statuses: ["ok"], texts: { L1: "uno" } },
  { row: "`write` is in that line's recent writes: current value != that write's value", before: [put("L1", T("one"), "uno", "w1"), put("L1", T("uno"), "dos", "w2")], ops: [put("L1", T("one"), "uno", "w1")], statuses: ["landed"], texts: { L1: "dos" } },
  { row: "put, line exists, sent value == current value", ops: [put("L1", T("stale"), "one", "w1")], statuses: ["ok"], texts: { L1: "one" } },
  { row: "put, line exists, base == current token", ops: [put("L1", T("one"), "uno", "w1")], statuses: ["ok"], texts: { L1: "uno" } },
  { row: "put, line exists, base != current token", ops: [put("L1", T("stale"), "uno", "w1")], statuses: ["conflict"], texts: { L1: "one" } },
  { row: "put, no line, base == null: after a known line", ops: [put("N", null, "new", "w1", { after: "L1" })], statuses: ["ok"], order: ["L1", "N", "L2"] },
  { row: "put, no line, base == null: unknown anchor goes to the end", ops: [put("N", null, "new", "w1", { after: "gone" })], statuses: ["ok"], order: ["L1", "L2", "N"] },
  { row: "put, no line, base == null: missing anchor goes to the end", ops: [put("N", null, "new", "w1")], statuses: ["ok"], order: ["L1", "L2", "N"] },
  { row: "put, no line, base == null: after null goes to the front", ops: [put("N", null, "new", "w1", { after: null })], statuses: ["ok"], order: ["N", "L1", "L2"] },
  { row: "put, no line, base != null", ops: [put("N", T("x"), "new", "w1")], statuses: ["gone"], order: ["L1", "L2"] },
  { row: "del, no line", ops: [del("N", T("x"), "w1")], statuses: ["ok"], order: ["L1", "L2"] },
  { row: "del, base == current token", ops: [del("L1", T("one"), "w1")], statuses: ["ok"], order: ["L2"], texts: { L1: null } },
  { row: "del, base != current token", ops: [del("L1", T("stale"), "w1")], statuses: ["conflict"], order: ["L1", "L2"] },
  { row: "malformed value", ops: [put("L1", T("one"), 5, "w1")], statuses: ["invalid"], texts: { L1: "one" } },
  { row: "group: every member passes, all apply", ops: [put("L1", T("one"), "on", "w1", { group: "g" }), put("N", null, "e", "w2", { after: "L1", group: "g" })], statuses: ["ok", "ok"], order: ["L1", "N", "L2"], texts: { L1: "on", N: "e" } },
  { row: "group: a conflict refuses the whole group", ops: [put("L1", T("one"), "on", "w1", { group: "g" }), put("L2", T("stale"), "tw", "w2", { group: "g" }), put("N", null, "e", "w3", { group: "g" })], statuses: ["pending", "conflict", "pending"], groupFailed: true, order: ["L1", "L2"], texts: { L1: "one", L2: "two", N: null } },
  { row: "group: a gone member refuses the whole group", ops: [put("M", T("x"), "m", "w1", { group: "g" }), del("L1", T("one"), "w2", "g")], statuses: ["gone", "pending"], groupFailed: true, order: ["L1", "L2"] },
  { row: "group: an invalid member refuses the whole group", ops: [put("L1", T("one"), 1, "w1", { group: "g" }), put("L2", T("two"), "tw", "w2", { group: "g" })], statuses: ["invalid", "pending"], groupFailed: true, texts: { L1: "one", L2: "two" } },
  {
    row: "group resent with a write the server has: no group check, each op by the table",
    before: [put("N", null, "e", "w2", { after: "L1" }), del("L2", T("two"), "w9")],
    ops: [put("N", null, "e", "w2", { after: "L1", group: "g" }), put("L2", T("two"), "tw", "w3", { group: "g" })],
    statuses: ["ok", "gone"], order: ["L1", "N"],
  },
  { row: "ops outside groups apply one by one", ops: [put("L1", T("one"), "uno", "w1"), put("L2", T("stale"), "dos", "w2"), put("N", null, "e", "w3", { after: "L2", group: "g" })], statuses: ["ok", "conflict", "ok"], order: ["L1", "L2", "N"], texts: { L1: "uno", L2: "two" } },
  {
    row: "group resent after its new line was deleted: the missing put answers gone, the survivor ok",
    lines: [["X", "cargo"]],
    before: [put("X", T("cargo"), "", "w1"), put("N", null, "cargo", "w2", { after: "X" }), del("N", T("cargo"), "w9")],
    ops: [put("X", T("cargo"), "", "w1", { group: "g" }), put("N", null, "cargo", "w2", { after: "X", group: "g" })],
    statuses: ["ok", "gone"], order: ["X"], texts: { X: "", N: null },
  },
  {
    row: "group: members fit alone but the final total breaks the cap, so the whole group refuses",
    lines: [["L1", "a".repeat(3999)], ["L2", "b".repeat(4000)], ["L3", "c".repeat(4000)], ["L4", "d".repeat(4000)], ["L5", "e".repeat(4000)]],
    ops: [put("L1", T("a".repeat(3999)), "a".repeat(4000), "w1", { group: "g" }), put("L2", T("b".repeat(4000)), "b".repeat(4001), "w2", { group: "g" })],
    statuses: ["pending", "pending"], groupFailed: true, order: ["L1", "L2", "L3", "L4", "L5"],
    texts: { L1: "a".repeat(3999), L2: "b".repeat(4000) },
  },
  {
    row: "group: members fit alone but the final non-empty count breaks the cap, so the whole group refuses",
    lines: [["L0", "seed"], ...Array.from({ length: 498 }, (_, i): [string, string] => [`E${i}`, `e${i}`])],
    ops: [put("A", null, "a", "w1", { after: "L0", group: "g" }), put("B", null, "b", "w2", { after: "A", group: "g" })],
    statuses: ["pending", "pending"], groupFailed: true, texts: { A: null, B: null },
  },
];

export class Rng {
  s: number;
  constructor(seed: number) { this.s = seed >>> 0 || 1; }
  u32() { this.s = (this.s + 0x6d2b79f5) >>> 0; let t = this.s; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return (t ^ (t >>> 14)) >>> 0; }
  f() { return this.u32() / 4294967296; }
  int(a: number, b: number) { return a + Math.floor(this.f() * (b - a + 1)); }
  pick<T>(xs: readonly T[]): T { return xs[Math.floor(this.f() * xs.length)]; }
  chance(p: number) { return this.f() < p; }
  normal() { let u = 0, v = 0; while (u === 0) u = this.f(); while (v === 0) v = this.f(); return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v); }
  logn(median: number, sigma = 0.6) { return median * Math.exp(sigma * this.normal()); }
}

export interface Ev { t: number; n: number; fn: () => void; owner: { closed: boolean } | null; dead: boolean }

export class Clock {
  now = 0;
  q: Ev[] = [];
  n = 0;
  errors: string[] = [];
  at(t: number, fn: () => void, owner: { closed: boolean } | null = null): Ev {
    const ev: Ev = { t, n: ++this.n, fn, owner, dead: false };
    let lo = 0, hi = this.q.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (this.q[mid].t < t || (this.q[mid].t === t && this.q[mid].n < ev.n)) lo = mid + 1; else hi = mid; }
    this.q.splice(lo, 0, ev);
    return ev;
  }
  run(until: number): void {
    let still = 0;
    while (this.q.length && this.q[0].t <= until) {
      const ev = this.q.shift()!;
      if (ev.dead || ev.owner?.closed) continue;
      still = ev.t > this.now ? 0 : still + 1;
      if (still > 100_000) { this.errors.push(`livelock at ${this.now}: ${ev.fn.toString().slice(0, 200)}`); this.q = []; break; }
      this.now = Math.max(this.now, ev.t);
      try { ev.fn(); } catch (e) { this.errors.push(String((e as Error)?.stack ?? e)); }
    }
    this.now = Math.max(this.now, until);
  }
}

export const MARK = /\[[A-Z]\d{3}\]/g;
export const markersOf = (t: string) => t.match(MARK) ?? [];

export class Ledger {
  typed = new Map<string, string | null>();
  deleted = new Set<string>();
  retained = new Map<string, Set<string>>();
  notices: { t: number; who: string; kind: string; line?: string }[] = [];
  addTyped(by: string, ms: string[]) { for (const m of ms) this.typed.set(m, by); }
  addSaved(ms: string[]) { for (const m of ms) this.typed.set(m, null); }
  addDeleted(ms: string[]) { for (const m of ms) this.deleted.add(m); }
  intent = new Set<string>();
  moved = new Set<string>();
  addIntent(ms: string[], moved: string[] = []) { for (const m of ms) this.intent.add(m); for (const m of moved) this.moved.add(m); }
  retain(by: string, text: string) { const s = this.retained.get(by) ?? new Set(); for (const m of markersOf(text)) s.add(m); this.retained.set(by, s); }
  judge(finalText: string) {
    const count = new Map<string, number>();
    for (const m of markersOf(finalText)) count.set(m, (count.get(m) ?? 0) + 1);
    const lost: string[] = [], retainedOnly: string[] = [], dup: string[] = [], resurrected: string[] = [];
    const lostOld: string[] = [], lostStrict: string[] = [], intentBack: string[] = [];
    for (const [m, by] of this.typed) {
      const n = count.get(m) ?? 0;
      if (n > 1) dup.push(m);
      if (n >= 1) {
        if (this.deleted.has(m)) resurrected.push(m);
        if (this.intent.has(m) && !this.moved.has(m)) intentBack.push(m);
        continue;
      }
      if (this.deleted.has(m)) continue;
      const kept = by === null
        ? [...this.retained.values()].some((markers) => markers.has(m))
        : this.retained.get(by)?.has(m);
      if (kept) { retainedOnly.push(m); continue; }
      lostOld.push(m);
      if (!this.intent.has(m) || this.moved.has(m)) lostStrict.push(m);
      if (!this.intent.has(m)) lost.push(m);
    }
    return { typed: this.typed.size, lost, retainedOnly, dup, resurrected, lostOld, lostStrict, intentBack };
  }
}

const NOTICE_KEEPS_TEXT = new Set(["overlap", "move-refused", "kept-on-close"]);

interface Conn { page: Page; alive: boolean; upLast: number; downLast: number; held: Set<string> }
export interface Page {
  id: string;
  inc: number;
  closed: boolean;
  httpUp: boolean;
  sockUp: boolean;
  conn: Conn | null;
  revision: string;
  storage: Map<string, string>;
  sync: MemoSync;
  owns: Owns;
  others: Typists;
  wake: Ev | null;
  typingWake: Ev | null;
  moveEnds: Map<string, string>;
}

export interface WorldOpts {
  lat: number;
  latUp?: number;
  latDown?: number;
  lose: number;
  initLines: [string, string][];
  startOffline?: boolean;
  lock: boolean;
}

export type Composing = "begin" | "mid" | "end";

export function createMemoWorld(rng: Rng, opts: WorldOpts) {
  const clock = new Clock();
  const ledger = new Ledger();
  const server = createMemoServer(opts.initLines);
  const srv = server.srv;
  const conns = new Set<Conn>();
  const pages = new Map<string, Page>();
  const trace: string[] = [];
  const stats = { posts: 0, postUtf8: [] as number[], getUtf8: [] as number[], sockDown: 0, notices: {} as Record<string, number>, moveEnds: {} as Record<string, number> };
  const jitter = (base: number) => base * (0.8 + 0.4 * rng.f());
  const latUp = () => jitter(opts.latUp ?? opts.lat);
  const latDown = () => jitter(opts.latDown ?? opts.lat);
  const now = () => clock.now;
  const wholeMs = () => Math.round(clock.now);
  const log = (s: string) => { trace.push(`${Math.round(clock.now)} ${s}`); if (trace.length > 4000) trace.splice(0, 1000); };
  const utf8 = (v: unknown) => Buffer.byteLength(JSON.stringify(v));

  const deliver = (conn: Conn, msg: Record<string, unknown>) => {
    if (!conn.alive) return;
    stats.sockDown += JSON.stringify(msg).length;
    const t = Math.max(clock.now + latDown(), conn.downLast + 0.001);
    conn.downLast = t;
    clock.at(t, () => { if (conn.alive && !conn.page.closed) onSocket(conn.page, msg); });
  };
  srv.onLine = (msg) => { for (const c of conns) deliver(c, msg as unknown as Record<string, unknown>); };

  function step(p: Page, ev: MemoInput): MemoEffects {
    const fx = stepMemo(p.sync, { ...ev, now: now() });
    effects(p, fx);
    return fx;
  }

  function effects(p: Page, fx: MemoEffects): void {
    for (const post of fx.send) sendPost(p, post);
    for (const { post, delay } of fx.retry) clock.at(clock.now + delay, () => sendPost(p, post), p);
    if (fx.read !== null) clock.at(clock.now + fx.read, () => readNow(p), p);
    for (const k of fx.retain) p.storage.set(k.id, k.text);
    for (const id of fx.forget) p.storage.delete(id);
    for (const n of fx.notices) {
      ledger.notices.push({ t: clock.now, who: p.id, kind: n.kind, line: n.lineId });
      if (NOTICE_KEEPS_TEXT.has(n.kind)) ledger.retain(p.id, n.text);
      stats.notices[n.kind] = (stats.notices[n.kind] ?? 0) + 1;
      log(`${p.id} NOTICE ${n.kind} ${n.lineId} ${JSON.stringify(n.text.slice(0, 40))}`);
    }
    for (const m of p.sync.moves.values()) {
      if (m.state === "open" || p.moveEnds.has(m.id)) continue;
      const why = `${m.kind}:${m.state}:${m.end}`;
      p.moveEnds.set(m.id, why);
      stats.moveEnds[why] = (stats.moveEnds[why] ?? 0) + 1;
      log(`${p.id} move ${m.id} ${why} ${m.src}->${m.dst}`);
    }
    if (p.closed) return;
    if (p.wake && p.wake.t === fx.timer) return;
    if (p.wake) p.wake.dead = true;
    p.wake = fx.timer === null ? null : clock.at(Math.max(clock.now, fx.timer), () => { p.wake = null; step(p, { t: "tick" }); }, p);
  }

  function http(p: Page, body: MemoBody | null, keepalive: boolean, answer: (out: { status: number; data: unknown }) => void, fail: () => void): void {
    if (body) { stats.posts++; stats.postUtf8.push(utf8(body)); }
    if (!p.httpUp) { clock.at(clock.now + 5, fail, p); return; }
    const revision = p.revision;
    clock.at(clock.now + latUp(), () => {
      const out = srv.up ? (body ? server.post(body, revision) : server.read(revision)) : null;
      log(`${p.id}=>srv ${body ? body.memo_lines.map((o) => `${o.op}:${o.id}${o.group ? "@" + o.group : ""}`).join(",") : "GET"} ${out?.status ?? "down"} ${(out?.data as WriteAnswer | undefined)?.results?.map((r) => r.status).join(",") ?? ""}`);
      clock.at(clock.now + latDown(), () => {
        if (!out || (!keepalive && rng.chance(opts.lose))) { fail(); return; }
        if (!body) stats.getUtf8.push(utf8(out.data));
        answer(out);
      }, p);
    });
  }

  function sendPost(p: Page, post: Post): void {
    http(p, post.body, post.keepalive, (out) => {
      if (out.status === 200) step(p, { t: "written", post, answer: out.data as WriteAnswer });
      else step(p, { t: "writeFailed", post, status: out.status });
    }, () => step(p, { t: "writeFailed", post }));
  }

  function readNow(p: Page): void {
    http(p, null, false, (out) => {
      if (out.status === 200) step(p, { t: "loaded", snap: out.data as { memo_rev: number; memo_lines: SnapLine[] } });
      else step(p, { t: "readFailed", status: out.status });
    }, () => step(p, { t: "readFailed" }));
  }

  function onSocket(p: Page, msg: Record<string, unknown>): void {
    if (msg.t === "hello") { step(p, { t: "hello" }); return; }
    if (msg.t === "typing") { p.others = receiveTyping(p.others, msg, p.id, wholeMs()); return; }
    if (msg.t === "memo.line" && msg.sid === SID) step(p, { t: "remote", msg: msg as unknown as MemoLineMsg });
  }

  function sockSend(p: Page, msg: TypingSignal): void {
    const conn = p.conn;
    if (p.closed || !conn?.alive) return;
    const t = Math.max(clock.now + latUp(), conn.upLast + 0.001);
    conn.upLast = t;
    clock.at(t, () => {
      if (!conn.alive || !srv.up) return;
      if (msg.on) conn.held.add(msg.field); else conn.held.delete(msg.field);
      for (const c of conns) if (c !== conn) deliver(c, { ...msg, who: p.id, screen: p.id, name: p.id });
    });
  }

  const busy = (p: Page) => (spot: { field: string }) => lineBusy(p.sync, spot.field.slice("memo:".length));
  function typing(p: Page, send: TypingSignal[]): void {
    for (const m of send) sockSend(p, m);
    if (p.typingWake) p.typingWake.dead = true;
    const due = ownDeadline(p.owns);
    p.typingWake = due === null ? null : clock.at(Math.max(clock.now, due), () => {
      p.typingWake = null;
      const r = ownTick(p.owns, wholeMs(), busy(p));
      p.owns = r.owns;
      typing(p, r.send);
    }, p);
  }

  function openPage(id: string, storage: Map<string, string>, online: boolean): Page {
    const inc = (pages.get(id)?.inc ?? 0) + 1;
    let k = 0;
    const sync = openMemoSync({
      sid: SID, prefix: `${id}${inc}`, newLineId: () => `${id}${inc}n${(++k).toString(36)}`,
      stamp: (at) => ({ clock_ts: new Date(T0 + at).toISOString(), audio_sec: at / 1000, source: "recording" }),
      kept: [...storage].map(([kid, text]) => ({ id: kid, text })),
    });
    const p: Page = { id, inc, closed: false, httpUp: true, sockUp: false, conn: null, revision: srv.revision, storage, sync, owns: [], others: new Map(), wake: null, typingWake: null, moveEnds: new Map() };
    pages.set(id, p);
    if (online) connect(p);
    else clock.at(clock.now + 1, () => onSocket(p, { t: "hello" }), p);
    return p;
  }

  function connect(p: Page): void {
    if (p.closed) return;
    const conn: Conn = { page: p, alive: true, upLast: 0, downLast: 0, held: new Set() };
    p.conn = conn;
    p.sockUp = true;
    conns.add(conn);
    deliver(conn, { t: "hello" });
  }

  function disconnect(p: Page): void {
    if (!p.sockUp || !p.conn) return;
    p.sockUp = false;
    p.conn.alive = false;
    conns.delete(p.conn);
    if (srv.up) for (const field of p.conn.held) for (const c of conns) deliver(c, { t: "typing", sid: SID, field, on: false, who: p.id, screen: p.id });
    log(`${p.id} disconnect`);
  }

  function close(p: Page): void {
    step(p, { t: "leave" });
    disconnect(p);
    p.closed = true;
  }

  const client = (id: string) => {
    const p = () => pages.get(id)!;
    return {
      id,
      online: () => !!pages.get(id) && !p().closed && !p().sync.gone && p().sync.loaded,
      lines: () => screenLines(p().sync).map(({ id: lid, text }) => ({ id: lid, text })),
      setText(lid: string, text: string, composing?: Composing, sp?: { index: number; remove: number; insert: string }) {
        const pg = p();
        if (!pg.sync.lines.has(lid) || pg.sync.gone) return;
        if (composing === "begin") step(pg, { t: "compose", id: lid, on: true });
        step(pg, { t: "input", id: lid, text, splice: sp });
        if (composing === "end") step(pg, { t: "compose", id: lid, on: false });
        if (opts.lock) {
          const r = ownInput(pg.owns, { sid: SID, field: `memo:${lid}` }, wholeMs(), busy(pg));
          pg.owns = r.owns;
          typing(pg, r.send);
        }
      },
      enter: (lid: string) => step(p(), { t: "enter", after: lid }).focus,
      removeEmpty(lid: string) {
        const s = p().sync, l = s.lines.get(lid);
        if (!l || l.text.trim() || s.order.length < 2 || s.gone) return null;
        step(p(), { t: "remove", id: lid });
        return lid;
      },
      restore: () => step(p(), { t: "restore" }).focus,
      clip: (kind: "cut" | "copy", lid: string, text: string) => { if (pages.get(id) && !p().closed) step(p(), { t: "clip", kind, id: lid, text }); },
      pasted: (lid: string, text: string) => { if (pages.get(id) && !p().closed) step(p(), { t: "paste", id: lid, text }); },
    };
  };

  return {
    clock, ledger, server, srv, pages, trace, stats, client,
    connect: (id: string) => connect(pages.get(id)!),
    disconnect: (id: string) => disconnect(pages.get(id)!),
    setHttp(id: string, up: boolean) { pages.get(id)!.httpUp = up; },
    start(peers: string[]) {
      openPage("A", new Map(), !opts.startOffline);
      for (const id of peers) openPage(id, new Map(), true);
    },
    lockedFor(cid: string, lid: string): boolean {
      const p = pages.get(cid);
      return !!p && typistsIn(expireTyping(p.others, wholeMs()), SID, `memo:${lid}`).length > 0;
    },
    restartServer(downMs: number) {
      srv.up = false;
      for (const p of pages.values()) disconnect(p);
      server.restartKeepingLastWrites();
      clock.at(clock.now + downMs, () => {
        srv.up = true;
        for (const p of pages.values()) clock.at(clock.now + 300 + rng.f() * 1500, () => connect(p));
      });
    },
    trashAndRestore(goneMs: number) {
      srv.gone = true;
      clock.at(clock.now + goneMs, () => {
        srv.gone = false;
        srv.revision = `rev${srv.rev + 1000}`;
        for (const p of [...pages.values()]) clock.at(clock.now + latDown() + 300, () => {
          if (p.closed) return;
          for (const k of unsavedMemo(p.sync)) p.storage.set(k.id, k.text);
          disconnect(p);
          p.closed = true;
          openPage(p.id, p.storage, true);
        });
      });
    },
    closeSubject() { close(pages.get("A")!); },
    reopenSubject() { const old = pages.get("A")!; openPage("A", old.storage, true); },
    serverWire: () => server.blocks(),
    clientWire: (id: string) => screenLines(pages.get(id)!.sync).filter((l) => l.text.trim()).map((l) => ({ id: l.id, text: norm(l.text) })),
  };
}
export type MemoWorld = ReturnType<typeof createMemoWorld>;

export interface BenchScreen {
  id: string;
  sync: MemoSync;
  inbox: MemoLineMsg[];
  outbox: Post[];
  retries: { post: Post; delay: number }[];
  kept: Map<string, string>;
  notices: Notice[];
  reads: number;
  timer: number | null;
}
export interface Flight { screen: BenchScreen; post: Post; out: { status: number; data: unknown } }

export function createBench(init: [string, string][]) {
  const server = createMemoServer(init);
  const screens: BenchScreen[] = [];
  let now = 0, opened = 0;
  server.srv.onLine = (m) => { for (const s of screens) s.inbox.push(m); };
  const step = (s: BenchScreen, ev: MemoInput): MemoEffects => {
    const fx = stepMemo(s.sync, { ...ev, now } as MemoEvent);
    s.outbox.push(...fx.send);
    s.retries.push(...fx.retry);
    s.notices.push(...fx.notices);
    if (fx.read !== null) s.reads++;
    s.timer = fx.timer;
    for (const k of fx.retain) s.kept.set(k.id, k.text);
    for (const id of fx.forget) s.kept.delete(id);
    return fx;
  };
  const bench = {
    server, screens, step,
    get now() { return now; },
    wait(ms: number) { now += ms; },
    open(id: string, kept: Map<string, string> = new Map(), load = true): BenchScreen {
      const inc = ++opened;
      let k = 0;
      const s: BenchScreen = {
        id, inbox: [], outbox: [], retries: [], kept, notices: [], reads: 0, timer: null,
        sync: openMemoSync({ sid: SID, prefix: `${id}${inc}`, newLineId: () => `${id}${inc}n${++k}`, stamp: () => ({ ...META0 }), kept: [...kept].map(([kid, text]) => ({ id: kid, text })) }),
      };
      screens.push(s);
      if (load) bench.load(s);
      return s;
    },
    load(s: BenchScreen) { step(s, { t: "loaded", snap: server.read(server.srv.revision).data as Snapshot }); },
    flush(s: BenchScreen) { now = Math.max(now, s.timer ?? now); return step(s, { t: "tick" }); },
    arrive(s: BenchScreen, i = 0): Flight {
      const [post] = s.outbox.splice(i, 1);
      return { screen: s, post, out: server.post(post.body, server.srv.revision) };
    },
    answer(f: Flight) {
      if (f.out.status === 200) return step(f.screen, { t: "written", post: f.post, answer: f.out.data as WriteAnswer });
      return step(f.screen, { t: "writeFailed", post: f.post, status: f.out.status });
    },
    lose(f: Flight) { return step(f.screen, { t: "writeFailed", post: f.post }); },
    deliver(s: BenchScreen) { for (const m of s.inbox.splice(0)) step(s, { t: "remote", msg: m }); },
    settle() {
      for (let i = 0; i < 200; i++) {
        let moved = false;
        for (const s of screens) {
          if (s.sync.closed) continue;
          if (s.inbox.length) { bench.deliver(s); moved = true; }
          if (s.outbox.length) { bench.answer(bench.arrive(s)); moved = true; }
          for (const r of s.retries.splice(0)) { s.outbox.push(r.post); moved = true; }
          if (s.timer !== null) { now = Math.max(now, s.timer); step(s, { t: "tick" }); moved = true; }
        }
        if (!moved) return;
      }
      throw new Error("bench did not settle");
    },
    text: (s: BenchScreen, id: string) => s.sync.lines.get(id)?.text,
    texts: (s: BenchScreen) => screenLines(s.sync).filter((l) => l.text.trim()).map((l) => [l.id, norm(l.text)]),
    serverTexts: () => server.blocks().map((b) => [b.id, b.text]),
  };
  return bench;
}
export type Bench = ReturnType<typeof createBench>;


export interface WireLine { id: string; text: string; clock_ts: string | null; audio_sec: number | null; source: string; updated_ts: string | null }

export function memoLinesOn(blocks: unknown, body: unknown): { blocks: WireLine[]; status: number; data: unknown } {
  const s = createMemoServer([]);
  for (const l of memoRead(blocks).memo_lines) {
    s.srv.lines.set(l.id, { id: l.id, ...l.value, token: l.token, rev: 0, w: "", recent: [] });
    s.srv.order.push(l.id);
  }
  const out = s.post(body, s.srv.revision);
  const stored = s.srv.order.map((id) => s.srv.lines.get(id)!).filter((l) => l.text.trim())
    .map((l) => ({ id: l.id, text: l.text, clock_ts: l.clock_ts, audio_sec: l.audio_sec, source: l.source, updated_ts: l.clock_ts }));
  return { blocks: stored, ...out };
}
