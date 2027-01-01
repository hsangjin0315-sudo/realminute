import { applySplice, compose, editOf, greedy, ident, mergeText, spliceProv, type Splice } from "./text-merge.ts";

export const FLUSH_MS = 300;
export const COPY_WATCH_MS = 15_000;
export const UNPASTED_CUT_MS = 15_000;
export const RETRY_FIRST_MS = 1000;
export const RETRY_MAX_MS = 10_000;
export const READ_RETRY_MS = 1000;
export const GROUP_SENDS_MAX = 5;
export const BODY_MAX_BYTES = 60_000;
const UNDO_MAX = 20;

export interface Meta { clock_ts: string | null; audio_sec: number | null; source: string }
export interface LineValue extends Meta { text: string }

export interface Remote { id: string; line: LineValue | null; token: string | null; after?: string | null; rev: number }
export interface MemoLineMsg extends Remote { t: "memo.line"; sid: string }
export interface SnapLine { id: string; value: LineValue; token: string; rev: number }
export interface Snapshot { memo_rev: number; memo_lines: SnapLine[] }

export interface PutOp { op: "put"; id: string; base: string | null; value: LineValue; after?: string | null; write: string; group?: string }
export interface DelOp { op: "del"; id: string; base: string; write: string; group?: string }
export type MemoOp = PutOp | DelOp;
export interface MemoBody { session_id: string; memo_lines: MemoOp[] }
export type LineStatus = "ok" | "landed" | "conflict" | "gone" | "invalid" | "pending";
export interface LineResult { id: string; status: LineStatus; token?: string; value?: LineValue | null; rev?: number; after?: string | null; group_failed?: boolean }
export interface WriteAnswer { memo_rev: number; results: LineResult[] }

export interface Post { body: MemoBody; attempt: number; keepalive: boolean }
export interface Kept { id: string; text: string }
export type NoticeKind = "overlap" | "move-refused" | "deleted-kept" | "delete-refused" | "kept-on-close";
export interface Notice { kind: NoticeKind; lineId: string; text: string }

interface Sending { op: PutOp; provS: number[]; sentText: string; seq: number }

export interface LineSync {
  id: string;
  text: string;
  meta: Meta;
  conf: LineValue | null;
  token: string | null;
  prov: number[];
  sending: Sending | null;
  composing: boolean;
  pending: Remote | null;
  onServer: boolean;
  rev: number;
  seq: number;
  confSeq: number;
  anchor: string | null;
  refused: boolean;
}

interface PendingDelete { line: LineSync; delBase: string | null; selfPending: boolean; sent: boolean; gone: boolean; restore: boolean }

export type MoveState = "open" | "done" | "canceled";
export type CutEnd = "timeout" | "clipboard replaced" | "page closed";
export interface Move {
  id: string;
  kind: "cut" | "copy";
  src: string;
  dst: string | null;
  text: string;
  srcDone: boolean;
  srcAt: number;
  dstSeq: number;
  t: number;
  state: MoveState;
  pasted: boolean;
  sends: number;
  end: string | null;
}

export interface MemoSync {
  sid: string;
  prefix: string;
  n: number;
  newLineId: () => string;
  stamp: (now: number) => Meta;
  active: Post | null;
  lines: Map<string, LineSync>;
  order: string[];
  mirror: string[];
  placeRev: Map<string, number>;
  placed: Remote[];
  tomb: Map<string, number>;
  localDel: Map<string, PendingDelete>;
  early: Remote[];
  loaded: boolean;
  rev: number;
  gone: boolean;
  closed: boolean;
  moves: Map<string, Move>;
  groups: Map<string, Move[]>;
  due: number | null;
  undo: { anchor: string | null; meta: Meta }[];
  kept: Kept[];
}

export type MemoInput =
  | { t: "hello" }
  | { t: "loaded"; snap: Snapshot }
  | { t: "readFailed"; status?: number }
  | { t: "remote"; msg: Remote }
  | { t: "input"; id: string; text: string; splice?: Splice }
  | { t: "compose"; id: string; on: boolean }
  | { t: "enter"; after: string }
  | { t: "remove"; id: string }
  | { t: "restore" }
  | { t: "clip"; kind: "cut" | "copy"; id: string; text: string }
  | { t: "paste"; id: string; text: string }
  | { t: "written"; post: Post; answer: WriteAnswer }
  | { t: "writeFailed"; post: Post; status?: number }
  | { t: "tick" }
  | { t: "leave" };
export type MemoEvent = MemoInput & { now: number };

export interface MemoEffects {
  send: Post[];
  retry: { post: Post; delay: number }[];
  read: number | null;
  retain: Kept[];
  forget: string[];
  notices: Notice[];
  timer: number | null;
  focus: string | null;
  screen: boolean;
  gone: boolean;
}

interface Ctx { s: MemoSync; fx: MemoEffects; now: number }

const noEffects = (): MemoEffects => ({ send: [], retry: [], read: null, retain: [], forget: [], notices: [], timer: null, focus: null, screen: false, gone: false });

export const norm = (t: string) => t.replace(/[ \t]+\n/g, "\n").trimEnd();
const cleanClip = (t: string) => t.replace(/\r\n?/g, "\n").replace(/ /g, " ");
const metaOf = (v: Meta): Meta => ({ clock_ts: v.clock_ts, audio_sec: v.audio_sec, source: v.source });
const valueOf = (v: LineValue): LineValue => ({ text: v.text, ...metaOf(v) });
const sameMeta = (a: Meta, b: Meta) => a.clock_ts === b.clock_ts && a.audio_sec === b.audio_sec && a.source === b.source;
const sameValue = (a: LineValue, b: LineValue) => norm(a.text) === norm(b.text) && sameMeta(a, b);
const EMPTY_META: Meta = { clock_ts: null, audio_sec: null, source: "none" };

function dirty(l: LineSync): boolean {
  return !l.conf ? !!l.text.trim() : norm(l.text) !== l.conf.text || !sameMeta(l.meta, l.conf);
}

export function openMemoSync(opts: { sid: string; prefix: string; newLineId: () => string; stamp: (now: number) => Meta; kept?: Kept[] }): MemoSync {
  return {
    sid: opts.sid, prefix: opts.prefix, n: 0, newLineId: opts.newLineId, stamp: opts.stamp, active: null,
    lines: new Map(), order: [], mirror: [], placeRev: new Map(), placed: [], tomb: new Map(), localDel: new Map(),
    early: [], loaded: false, rev: 0, gone: false, closed: false, moves: new Map(), groups: new Map(), due: null, undo: [],
    kept: [...(opts.kept ?? [])],
  };
}

const L = (s: MemoSync, id: string) => s.lines.get(id);
const nextId = (s: MemoSync, k: string) => `${s.prefix}${k}${(++s.n).toString(36)}`;

function newLine(id: string, text: string, meta: Meta, anchor: string | null): LineSync {
  return { id, text, meta, conf: null, token: null, prov: [], sending: null, composing: false, pending: null, onServer: false, rev: 0, seq: 0, confSeq: 0, anchor, refused: false };
}

function serverLine(id: string, v: LineValue, token: string, rev: number): LineSync {
  return { ...newLine(id, v.text, metaOf(v), null), conf: valueOf(v), token, prov: ident(v.text.length), onServer: true, rev };
}

function confirmedAnchor(s: MemoSync, id: string): string | null {
  const i = s.order.indexOf(id);
  for (let j = i - 1; j >= 0; j--) {
    const l = L(s, s.order[j]);
    if (!l) continue;
    if (!l.onServer) continue;
    return s.order[j];
  }
  return null;
}

const sameBody = (a: MemoBody, b: MemoBody) => JSON.stringify(a) === JSON.stringify(b);

function schedule(c: Ctx, ms = FLUSH_MS): void {
  c.s.due = c.now + ms;
}

function mirrorPlace(s: MemoSync, id: string, anchor: string | null | undefined): void {
  s.mirror = s.mirror.filter((x) => x !== id);
  if (anchor === undefined) return;
  const i = anchor === null ? -1 : s.mirror.indexOf(anchor);
  if (anchor !== null && i < 0) s.mirror.push(id);
  else s.mirror.splice(i + 1, 0, id);
}

function rebuild(c: Ctx): void {
  const s = c.s;
  const out = s.mirror.filter((x) => s.lines.has(x));
  const placed = new Set(out);
  let left = [...s.lines.values()].filter((l) => !placed.has(l.id));
  while (left.length) {
    const next: LineSync[] = [];
    for (const l of left) {
      const i = l.anchor === null ? -1 : out.indexOf(l.anchor);
      if (l.anchor !== null && i < 0 && s.lines.has(l.anchor) && !placed.has(l.anchor)) { next.push(l); continue; }
      if (l.anchor !== null && i < 0) out.push(l.id);
      else out.splice(i + 1, 0, l.id);
      placed.add(l.id);
    }
    if (next.length === left.length) { for (const l of next) out.push(l.id); break; }
    left = next;
  }
  s.order = out;
  c.fx.screen = true;
}

function notice(c: Ctx, kind: NoticeKind, lineId: string, text: string): void {
  c.fx.notices.push({ kind, lineId, text });
}

function showConf(c: Ctx, l: LineSync): void {
  if (!l.conf) return;
  l.text = l.conf.text;
  l.meta = metaOf(l.conf);
  l.prov = ident(l.text.length);
  c.fx.screen = true;
}

function keepAsNewLine(c: Ctx, l: LineSync): void {
  const s = c.s;
  const i = s.order.indexOf(l.id);
  const nl = newLine(s.newLineId(), l.text, l.meta, i > 0 ? s.order[i - 1] : null);
  nl.seq = 1;
  s.lines.set(nl.id, nl);
  rebuild(c);
  notice(c, "deleted-kept", l.id, l.text);
}

const openMoves = (s: MemoSync) => [...s.moves.values()].filter((m) => m.state === "open");
const confirmed = (s: MemoSync, m: Move) => { const d = m.dst ? L(s, m.dst) : undefined; return !!d && d.confSeq >= m.dstSeq; };

function cancelMove(c: Ctx, m: Move, why: string): void {
  if (m.state !== "open") return;
  const s = c.s;
  m.state = "canceled";
  m.end = why;
  const kept: string[] = [];
  const d = m.dst ? L(s, m.dst) : undefined, src = L(s, m.src), e = s.localDel.get(m.src);
  if (d && !d.sending && dirty(d)) { kept.push(d.text); if (d.onServer) showConf(c, d); else s.lines.delete(d.id); }
  if (src && !src.sending && dirty(src)) { kept.push(src.text); if (src.onServer) showConf(c, src); }
  if (e && !e.sent && !e.selfPending) {
    s.localDel.delete(m.src);
    if (!e.gone) { showConf(c, e.line); s.lines.set(m.src, e.line); }
  } else if (e) e.restore = true;
  rebuild(c);
  notice(c, "move-refused", m.dst ?? m.src, kept.join("\n"));
}

export function abandonCut(m: Move, why: CutEnd): void {
  m.state = "done";
  m.end = why;
}

function onOverlap(c: Ctx, id: string): void {
  for (const m of openMoves(c.s)) {
    if (m.dst === id) cancelMove(c, m, "destination overlap");
    else if (m.src === id && m.srcDone) cancelMove(c, m, "source overlap");
  }
}

function onGone(c: Ctx, id: string): void {
  for (const m of openMoves(c.s)) {
    if (m.dst === id) cancelMove(c, m, "destination deleted");
    else if (m.src === id) { m.state = "done"; m.end = "source deleted"; }
  }
}

function settle(c: Ctx): void {
  const s = c.s;
  for (const m of openMoves(s)) {
    if (m.dst) {
      const d = L(s, m.dst);
      if (!d) { cancelMove(c, m, "destination missing"); continue; }
      if (confirmed(s, m)) {
        if (m.srcDone) { m.state = "done"; m.end = "saved"; continue; }
        m.pasted = true;
        if (c.now >= m.t + COPY_WATCH_MS) { m.state = "done"; m.end = "copy kept"; }
        continue;
      }
      const carriedOn = openMoves(s).some((x) => x !== m && x.src === m.dst);
      if (!dirty(d) && !d.sending && !carriedOn) {
        const moved = norm(m.text).trim();
        if ([...s.lines.values()].some((l) => l.conf && norm(l.conf.text).includes(moved))) { m.state = "done"; m.end = "saved"; }
        else cancelMove(c, m, "paste not on server");
      }
    } else if (m.kind === "cut" && c.now >= m.t + UNPASTED_CUT_MS) abandonCut(m, "timeout");
    else if (m.kind === "copy" && c.now >= m.t + COPY_WATCH_MS) { m.state = "done"; m.end = "copy not pasted"; }
  }
}

function moveSets(s: MemoSync): { gid: string; lines: Set<string>; moves: Move[] }[] {
  const sets: { gid: string; lines: Set<string>; moves: Move[] }[] = [];
  for (const m of openMoves(s)) {
    if (!m.srcDone) continue;
    const lines = new Set<string>([m.src, ...(m.dst ? [m.dst] : [])]);
    const hit = sets.filter((x) => [...lines].some((l) => x.lines.has(l)));
    const into = hit[0] ?? { gid: m.id, lines: new Set<string>(), moves: [] };
    if (!hit.length) sets.push(into);
    for (const x of hit.slice(1)) {
      for (const l of x.lines) into.lines.add(l);
      into.moves.push(...x.moves);
      sets.splice(sets.indexOf(x), 1);
    }
    for (const l of lines) into.lines.add(l);
    into.moves.push(m);
  }
  return sets;
}

function sourceChanged(c: Ctx, id: string): void {
  for (const m of openMoves(c.s)) {
    if (m.src !== id || !m.dst || m.srcDone) continue;
    const src = L(c.s, id);
    if (src && norm(src.text).includes(norm(m.text).trim())) continue;
    if (m.pasted) { m.state = "done"; m.end = "saved"; continue; }
    m.srcDone = true;
    m.srcAt = c.now;
  }
}

function rebase(c: Ctx, l: LineSync, theirs: LineValue, token: string, rev: number): void {
  let overlapped = false;
  if (!dirty(l)) {
    l.text = theirs.text;
    l.meta = metaOf(theirs);
    l.prov = ident(theirs.text.length);
  } else {
    const base: LineValue = l.conf ?? { text: "", ...l.meta };
    const merged = mergeText(base.text, l.text, l.prov, theirs.text);
    const meta: Meta = {
      clock_ts: l.meta.clock_ts !== base.clock_ts ? l.meta.clock_ts : theirs.clock_ts,
      audio_sec: l.meta.audio_sec !== base.audio_sec ? l.meta.audio_sec : theirs.audio_sec,
      source: l.meta.source !== base.source ? l.meta.source : theirs.source,
    };
    if (merged) { l.text = merged.text; l.prov = merged.prov; l.meta = meta; }
    else {
      notice(c, "overlap", l.id, l.text);
      l.text = theirs.text;
      l.prov = ident(theirs.text.length);
      l.meta = metaOf(theirs);
      overlapped = true;
    }
  }
  l.conf = valueOf(theirs);
  l.token = token;
  l.rev = rev;
  l.onServer = true;
  c.fx.screen = true;
  if (overlapped) onOverlap(c, l.id);
  if (dirty(l)) schedule(c);
}

function dropLine(c: Ctx, l: LineSync): void {
  if (dirty(l) && l.text.trim() && norm(l.text) !== l.conf?.text) keepAsNewLine(c, l);
  c.s.lines.delete(l.id);
  rebuild(c);
  onGone(c, l.id);
}

function updateDeleted(e: PendingDelete, msg: Remote): void {
  if (!msg.line) { e.gone = true; return; }
  if (msg.rev <= e.line.rev) return;
  e.line.conf = valueOf(msg.line);
  e.line.token = msg.token;
  e.line.rev = msg.rev;
  e.line.onServer = true;
  e.line.text = msg.line.text;
  e.line.meta = metaOf(msg.line);
  e.line.prov = ident(msg.line.text.length);
}

function applyRemote(c: Ctx, msg: Remote, fromLoad = false): void {
  const s = c.s;
  if (!fromLoad && msg.rev > (s.placeRev.get(msg.id) ?? -1) && msg.rev > s.rev) {
    s.placeRev.set(msg.id, msg.rev);
    mirrorPlace(s, msg.id, msg.line ? msg.after ?? null : undefined);
    s.placed.push(msg);
    rebuild(c);
  }
  if (!msg.line) s.tomb.set(msg.id, Math.max(s.tomb.get(msg.id) ?? 0, msg.rev));
  else if ((s.tomb.get(msg.id) ?? -1) >= msg.rev) return;
  const e = s.localDel.get(msg.id);
  if (e) { updateDeleted(e, msg); return; }
  const l = L(s, msg.id);
  if (l && msg.rev <= l.rev) return;
  if (l && (l.sending || l.composing)) { if (!l.pending || l.pending.rev < msg.rev) l.pending = msg; return; }
  if (!msg.line) { if (l) dropLine(c, l); return; }
  if (!l) { s.lines.set(msg.id, serverLine(msg.id, msg.line, msg.token!, msg.rev)); rebuild(c); return; }
  rebase(c, l, msg.line, msg.token!, msg.rev);
}

function settlePending(c: Ctx, l: LineSync): void {
  if (!l.pending || l.sending || l.composing) return;
  const m = l.pending;
  l.pending = null;
  applyRemote(c, m, true);
}

function writeId(s: MemoSync): string {
  return nextId(s, "w");
}

function putOp(s: MemoSync, l: LineSync, group?: string): PutOp {
  return {
    op: "put", id: l.id, base: l.onServer ? l.token : null, value: { text: l.text, ...l.meta },
    ...(l.onServer ? {} : { after: confirmedAnchor(s, l.id) }), write: writeId(s), ...(group ? { group } : {}),
  };
}

function putOpAfter(_s: MemoSync, l: LineSync, after: string | null, write: string, group?: string, base?: string | null): PutOp {
  const useBase = base !== undefined ? base : l.onServer ? l.token : null;
  if (l.onServer) return { op: "put", id: l.id, base: useBase, value: { text: l.text, ...l.meta }, write, ...(group ? { group } : {}) };
  return { op: "put", id: l.id, base: useBase, value: { text: l.text, ...l.meta }, after, write, ...(group ? { group } : {}) };
}

const byteLength = (v: unknown) => new TextEncoder().encode(JSON.stringify(v)).length;

export function chunkOps(sid: string, ops: readonly MemoOp[], max = BODY_MAX_BYTES, keepaliveBudget = Infinity): MemoBody[] {
  const units: MemoOp[][] = [];
  const byGroup = new Map<string, MemoOp[]>();
  for (const op of ops) {
    if (!op.group) { units.push([op]); continue; }
    const u = byGroup.get(op.group);
    if (u) { u.push(op); continue; }
    const fresh = [op];
    byGroup.set(op.group, fresh);
    units.push(fresh);
  }
  const empty = byteLength({ session_id: sid, memo_lines: [] });
  const bodies: MemoBody[] = [];
  let cur: MemoOp[] = [], size = empty, used = 0;
  const close = () => { if (cur.length) { bodies.push({ session_id: sid, memo_lines: cur }); used += size; } cur = []; size = empty; };
  for (const u of units) {
    const add = u.reduce((n, op) => n + byteLength(op) + 1, 0);
    if (cur.length && size + add > max) close();
    if (used + (cur.length ? size : empty) + add > keepaliveBudget) break;
    cur.push(...u);
    size += add;
  }
  close();
  return bodies;
}

interface Unit { ids: string[]; group?: string; first: number }

function deriveUnits(s: MemoSync): { units: Unit[]; gidOf: Map<string, string>; byGid: Map<string, { lines: Set<string>; moves: Move[] }> } {
  const sets = moveSets(s);
  const gidOf = new Map<string, string>();
  for (const set of sets) for (const id of set.lines) if (!gidOf.has(id)) gidOf.set(id, set.gid);
  const byGid = new Map<string, { lines: Set<string>; moves: Move[] }>();
  for (const set of sets) if (!byGid.has(set.gid)) byGid.set(set.gid, { lines: set.lines, moves: set.moves });
  const pos = new Map<string, number>();
  s.order.forEach((id, i) => pos.set(id, i));
  const busy = (l: LineSync | undefined) => !!l && (!!l.sending || l.composing);
  const units: Unit[] = [];
  const seenG = new Set<string>();
  for (const id of s.order) {
    const gid = gidOf.get(id);
    if (gid !== undefined) {
      if (seenG.has(gid)) continue;
      seenG.add(gid);
      const set = byGid.get(gid)!;
      const members = [...set.lines].sort((a, b) => (pos.get(a) ?? 0) - (pos.get(b) ?? 0));
      units.push({ ids: members, group: gid, first: Math.min(...members.map((m) => pos.get(m) ?? 1e9)) });
      continue;
    }
    units.push({ ids: [id], first: pos.get(id) ?? 1e9 });
  }
  for (const e of [...s.localDel.values()]) {
    if (gidOf.has(e.line.id)) continue;
    if (units.some((u) => u.ids.includes(e.line.id))) continue;
    const at = pos.get(e.line.id) ?? 1e9;
    units.push({ ids: [e.line.id], first: at });
  }
  units.sort((a, b) => a.first - b.first);
  void busy;
  return { units, gidOf, byGid };
}

function unitAvailable(s: MemoSync, u: Unit): boolean {
  for (const id of u.ids) {
    const l = L(s, id);
    const e = s.localDel.get(id);
    if (l) {
      if (l.sending || l.composing || l.refused) return false;
      if (!l.onServer && !dirty(l)) {
        const hasDel = e && !e.selfPending && !e.sent && e.delBase !== null;
        if (!hasDel) continue;
      }
      if (l.onServer && !dirty(l) && !(e && !e.selfPending && !e.sent)) continue;
    } else if (!e) continue;
    if (e && (e.selfPending || e.sent)) return false;
  }
  const setMoves = u.group ? moveSets(s).find((x) => x.gid === u.group)?.moves ?? [] : [];
  if (setMoves.some((m) => !m.dst)) return false;
  return true;
}

function planNormal(s: MemoSync, maxBytes: number): MemoOp[] | null {
  const { units } = deriveUnits(s);
  const empty = byteLength({ session_id: s.sid, memo_lines: [] });
  const pos = new Map<string, number>();
  s.order.forEach((id, i) => pos.set(id, i));
  const kept: MemoOp[][] = [];
  let size = empty;
  for (const u of units) {
    if (!unitAvailable(s, u)) continue;
    const ops = planNormalSized(s, [u], pos);
    if (!ops.length) continue;
    const add = ops.reduce((n, op) => n + byteLength(op) + 1, 0);
    if (size + add > maxBytes) continue;
    size += add;
    kept.push(ops);
  }
  if (!kept.length) return null;
  const all = kept.flatMap((ops) => ops);
  const at = (id: string) => pos.get(id) ?? 0;
  const exist = all.filter((o): o is PutOp => o.op === "put" && !!L(s, o.id)?.onServer)
    .sort((a, b) => at(a.id) - at(b.id));
  const fresh = all.filter((o): o is PutOp => o.op === "put" && !L(s, o.id)?.onServer)
    .sort((a, b) => at(b.id) - at(a.id));
  const dels = all.filter((o) => o.op === "del").sort((a, b) => at(a.id) - at(b.id));
  return [...exist, ...fresh, ...dels];
}

function planNormalSized(s: MemoSync, admitted: Unit[], pos: Map<string, number>): MemoOp[] {
  const newIds: string[] = [], existIds: string[] = [], delIds: string[] = [];
  for (const u of admitted) for (const id of u.ids) {
    const l = L(s, id);
    if (l && dirty(l) && !l.sending && !l.composing && !l.refused) (l.onServer ? existIds : newIds).push(id);
    const e = s.localDel.get(id);
    if (e && !e.selfPending && !e.sent && e.delBase !== null) delIds.push(id);
  }
  newIds.sort((a, b) => (pos.get(b) ?? 0) - (pos.get(a) ?? 0));
  existIds.sort((a, b) => (pos.get(a) ?? 0) - (pos.get(b) ?? 0));
  delIds.sort((a, b) => (pos.get(a) ?? 0) - (pos.get(b) ?? 0));
  const ops: MemoOp[] = [];
  for (const id of existIds) {
    const l = L(s, id)!;
    const u = admitted.find((x) => x.ids.includes(id));
    ops.push(putOp(s, l, u?.group));
  }
  for (const id of newIds) {
    const l = L(s, id)!;
    const u = admitted.find((x) => x.ids.includes(id));
    ops.push(putOp(s, l, u?.group));
  }
  for (const id of delIds) {
    const e = s.localDel.get(id)!;
    const u = admitted.find((x) => x.ids.includes(id));
    ops.push({ op: "del", id: e.line.id, base: e.delBase as string, write: writeId(s), ...(u?.group ? { group: u.group } : {}) });
  }
  return ops;
}

function flush(c: Ctx): void {
  const s = c.s;
  if (s.closed || s.gone || !s.loaded) return;
  settle(c);
  if (s.active) { s.due = null; return; }
  for (const e of [...s.localDel.values()]) if (!e.selfPending && !e.sent && e.delBase === null) resolveUnbasedDelete(c, e);
  const ops = planNormal(s, BODY_MAX_BYTES);
  if (!ops || !ops.length) { s.due = null; return; }
  if (byteLength({ session_id: s.sid, memo_lines: ops }) > BODY_MAX_BYTES) { s.due = null; return; }
  const body: MemoBody = { session_id: s.sid, memo_lines: ops };
  const post: Post = { body, attempt: 0, keepalive: false };
  s.active = post;
  const { byGid } = deriveUnits(s);
  for (const op of ops) {
    if (op.op === "put") {
      const l = L(s, op.id);
      if (l) l.sending = { op, provS: ident(l.text.length), sentText: l.text, seq: l.seq };
    } else {
      const e = s.localDel.get(op.id);
      if (e) e.sent = true;
    }
  }
  const sentGroups = new Set(ops.map((o) => o.group).filter((g): g is string => !!g));
  for (const g of sentGroups) {
    const set = byGid.get(g);
    if (set) {
      for (const m of set.moves) m.sends += 1;
      s.groups.set(g, set.moves);
    }
  }
  c.fx.send.push(post);
  s.due = null;
}

function resolveUnbasedDelete(c: Ctx, e: PendingDelete): void {
  const s = c.s;
  s.localDel.delete(e.line.id);
  if (!e.line.onServer || !e.line.conf || e.gone) return;
  const back = serverLine(e.line.id, e.line.conf, e.line.token!, e.line.rev);
  s.lines.set(back.id, back);
  rebuild(c);
  notice(c, "delete-refused", back.id, back.text);
}

function written(c: Ctx, post: Post, answer: WriteAnswer): void {
  const s = c.s;
  if (s.active) {
    const same = post.body === s.active.body || sameBody(post.body, s.active.body);
    if (!same) return;
  }
  const ops = new Map(post.body.memo_lines.map((o) => [o.id, o]));
  const failed = new Map<string, { op: MemoOp; r: LineResult }[]>();
  for (const r of answer.results) {
    const op = ops.get(r.id);
    if (!op) continue;
    if (r.status === "gone") s.tomb.set(r.id, Math.max(s.tomb.get(r.id) ?? 0, answer.memo_rev));
    if (op.group && r.group_failed) { failed.set(op.group, [...(failed.get(op.group) ?? []), { op, r }]); continue; }
    if (op.op === "del") { delResult(c, op, r); continue; }
    const e = s.localDel.get(r.id), l = L(s, r.id) ?? e?.line;
    if (!l || !l.sending || l.sending.op.write !== op.write) continue;
    const sd = l.sending;
    l.sending = null;
    if (e?.restore && r.value) {
      s.localDel.delete(r.id);
      s.lines.set(r.id, serverLine(r.id, r.value, r.token!, r.rev!));
      rebuild(c);
      continue;
    }
    if (e) {
      e.selfPending = false;
      e.delBase = r.status === "ok" ? r.token ?? null : sd.op.base;
      if (r.value) { e.line.conf = valueOf(r.value); e.line.token = r.token!; e.line.rev = r.rev!; e.line.onServer = true; }
      schedule(c, 0);
      continue;
    }
    if ((r.status === "ok" || r.status === "landed") && r.value) {
      const sentVal: LineValue = { ...sd.op.value, text: norm(sd.sentText) };
      l.prov = r.value.text === sd.sentText ? sd.provS : compose(sd.provS, greedy(sd.sentText, r.value.text));
      l.conf = sentVal;
      l.onServer = true;
      l.confSeq = Math.max(l.confSeq, sd.seq);
      if (r.status === "landed" || !sameValue(r.value, sentVal)) rebase(c, l, r.value, r.token!, r.rev!);
      else { l.conf = valueOf(r.value); l.token = r.token!; l.rev = Math.max(l.rev, r.rev!); }
    } else if (r.status === "conflict" && r.value) rebase(c, l, r.value, r.token!, r.rev!);
    else if (r.status === "gone") dropLine(c, l);
    else if (r.status === "invalid") l.refused = true;
    const now = L(s, r.id);
    if (now) settlePending(c, now);
    if (now && dirty(now)) schedule(c);
  }
  for (const [g, members] of failed) groupFailed(c, g, members);
  if (s.active && (post.body === s.active.body || sameBody(post.body, s.active.body))) s.active = null;
  settle(c);
  if ([...s.lines.values()].some((l) => !l.sending && !l.refused && dirty(l)) || s.localDel.size) schedule(c);
}

function delResult(c: Ctx, _op: DelOp, r: LineResult): void {
  const s = c.s, e = s.localDel.get(r.id);
  if (!e) return;
  e.sent = false;
  if (r.status === "ok") {
    s.localDel.delete(r.id);
    s.tomb.set(r.id, Math.max(s.tomb.get(r.id) ?? 0, r.rev ?? 0));
    return;
  }
  if (r.status === "conflict" && r.value) {
    s.localDel.delete(r.id);
    s.lines.set(r.id, serverLine(r.id, r.value, r.token!, r.rev!));
    rebuild(c);
    notice(c, "delete-refused", r.id, r.value.text);
  }
}

function bringBack(c: Ctx, e: PendingDelete): void {
  c.s.localDel.delete(e.line.id);
  if (e.gone || !e.line.conf) return;
  showConf(c, e.line);
  c.s.lines.set(e.line.id, e.line);
  rebuild(c);
}

function groupFailed(c: Ctx, g: string, members: { op: MemoOp; r: LineResult }[]): void {
  const s = c.s;
  const moves = s.groups.get(g) ?? [];
  for (const { op, r } of members) {
    const e = s.localDel.get(r.id);
    if (op.op === "del") {
      if (e) {
        e.sent = false;
        if (r.value && (r.rev ?? -1) >= e.line.rev) { e.line.conf = valueOf(r.value); e.line.token = r.token!; e.line.rev = r.rev!; e.line.onServer = true; }
        if (e.restore) bringBack(c, e);
      }
      continue;
    }
    const l = L(s, r.id) ?? e?.line;
    if (l?.sending?.op.write === op.write) l.sending = null;
    if (e?.selfPending) { e.selfPending = false; e.delBase = op.base; }
    if (e?.restore) bringBack(c, e);
  }
  const settleAll = () => { for (const { r } of members) { const l = L(s, r.id); if (l) settlePending(c, l); } };
  let ok = moves.length > 0 && moves.every((m) => m.state === "open" && m.sends <= GROUP_SENDS_MAX);
  for (const { op, r } of members) {
    if (!ok) break;
    if (op.op === "del") { if (r.status === "conflict" && r.token !== op.base) ok = false; continue; }
    const l = L(s, r.id);
    if (!l || r.status === "gone" || r.status === "invalid") { ok = false; continue; }
    if (r.status === "conflict" && r.value && dirty(l) && !mergeText(l.conf?.text ?? "", l.text, l.prov, r.value.text)) ok = false;
  }
  const conflicts = members.filter(({ op, r }) => op.op === "put" && r.status === "conflict" && r.value);
  if (!ok) {
    for (const { r } of conflicts) {
      const l = L(s, r.id);
      if (l) { l.conf = valueOf(r.value!); l.token = r.token!; l.rev = r.rev!; l.onServer = true; }
    }
    for (const m of moves) cancelMove(c, m, "server refused");
    for (const { op, r } of members) if (op.op === "put" && r.status === "gone") { const l = L(s, r.id); if (l?.onServer) dropLine(c, l); }
    for (const { r } of conflicts) {
      const l = L(s, r.id);
      if (l && dirty(l)) { notice(c, "overlap", l.id, l.text); showConf(c, l); }
    }
    settleAll();
    return;
  }
  for (const { r } of conflicts) { const l = L(s, r.id); if (l) rebase(c, l, r.value!, r.token!, r.rev!); }
  settleAll();
  schedule(c);
}

export function unsavedMemo(s: MemoSync): Kept[] {
  const out: Kept[] = [];
  for (const l of s.lines.values()) if (dirty(l) || l.sending || l.refused) out.push({ id: l.id, text: l.text });
  for (const m of openMoves(s)) if (m.srcDone) out.push({ id: `${m.id}:moved`, text: m.text });
  return out;
}

function goneNow(c: Ctx): void {
  if (c.s.gone) return;
  c.s.gone = true;
  c.s.active = null;
  c.fx.gone = true;
  c.fx.retain.push(...unsavedMemo(c.s));
}

function load(c: Ctx, snap: Snapshot): void {
  const s = c.s;
  const R = snap.memo_rev;
  if (s.loaded && R < s.rev) return;
  const seen = new Set<string>();
  let prev: string | null = null;
  s.mirror = snap.memo_lines.map((x) => x.id);
  s.placed = s.placed.filter((m) => m.rev > R).sort((a, b) => a.rev - b.rev);
  for (const m of s.placed) mirrorPlace(s, m.id, m.line ? m.after ?? null : undefined);
  for (const sl of snap.memo_lines) {
    seen.add(sl.id);
    if ((s.tomb.get(sl.id) ?? -1) > R) continue;
    const e = s.localDel.get(sl.id);
    if (e) { updateDeleted(e, { id: sl.id, line: sl.value, token: sl.token, rev: sl.rev }); prev = sl.id; continue; }
    const l = L(s, sl.id);
    if (!l) s.lines.set(sl.id, serverLine(sl.id, sl.value, sl.token, sl.rev));
    else if (l.sending || l.composing) {
      if (!l.pending || l.pending.rev < sl.rev) l.pending = { id: sl.id, line: sl.value, token: sl.token, rev: sl.rev, after: prev };
    } else if (sl.rev > l.rev) rebase(c, l, sl.value, sl.token, sl.rev);
    prev = sl.id;
  }
  for (const e of s.localDel.values()) if (!seen.has(e.line.id) && e.line.rev <= R) e.gone = true;
  for (const l of s.lines.values()) {
    if (l.onServer && !seen.has(l.id) && (l.sending || l.composing) && l.rev <= R && !(l.pending && l.pending.rev > R)) l.pending = { id: l.id, line: null, token: null, rev: R };
  }
  for (const l of [...s.lines.values()]) if (l.onServer && !seen.has(l.id) && !l.sending && !l.composing && l.rev <= R) dropLine(c, l);
  rebuild(c);
  s.rev = R;
  s.loaded = true;
  for (const m of s.early.splice(0)) if (m.rev > R) applyRemote(c, m);
  judgeKept(c, snap);
  if ([...s.lines.values()].some(dirty)) schedule(c);
}

function judgeKept(c: Ctx, snap: Snapshot): void {
  for (const k of c.s.kept.splice(0)) {
    const text = norm(k.text);
    const on = snap.memo_lines.find((x) => x.id === k.id);
    const saved = !text.trim()
      || (!!on && on.value.text.includes(text))
      || (k.id.endsWith(":moved") && snap.memo_lines.some((x) => x.value.text.includes(text.trim())));
    if (!saved) notice(c, "kept-on-close", k.id, k.text);
    c.fx.forget.push(k.id);
  }
}

function del(c: Ctx, l: LineSync): void {
  const s = c.s;
  s.lines.delete(l.id);
  rebuild(c);
  if (l.onServer || l.sending) {
    s.localDel.set(l.id, { line: l, delBase: l.sending ? null : l.token, selfPending: !!l.sending, sent: false, gone: false, restore: false });
    schedule(c, 0);
  }
  sourceChanged(c, l.id);
}

function liveActiveCreators(s: MemoSync): string[] {
  if (!s.active) return [];
  const out: string[] = [];
  for (const op of s.active.body.memo_lines) {
    if (op.op !== "put") continue;
    const l = L(s, op.id);
    if (l && !l.onServer) out.push(op.id);
  }
  return out;
}

function unsafeClosureIds(s: MemoSync): Set<string> {
  const bad = new Set<string>();
  for (const set of moveSets(s)) {
    let tainted = false;
    for (const id of set.lines) {
      const e = s.localDel.get(id);
      if (e && e.selfPending) { tainted = true; break; }
    }
    if (tainted) for (const id of set.lines) bad.add(id);
  }
  for (const [id, e] of s.localDel) if (e.selfPending) bad.add(id);
  return bad;
}

function planLeaveFresh(s: MemoSync): MemoBody | null {
  const live = liveActiveCreators(s);
  const unsafe = unsafeClosureIds(s);
  if (live.some((id) => unsafe.has(id))) return null;
  const pos = new Map<string, number>();
  s.order.forEach((id, i) => pos.set(id, i));
  const sets = moveSets(s);
  const memberGid = new Map<string, string>();
  for (const set of sets) for (const id of set.lines) if (!memberGid.has(id)) memberGid.set(id, set.gid);
  const must = new Set<string>(live);
  let grown = true;
  while (grown) {
    grown = false;
    for (const set of sets) {
      if ([...set.lines].some((id) => must.has(id))) {
        for (const id of set.lines) if (!must.has(id)) { must.add(id); grown = true; }
      }
    }
  }
  for (const id of [...must]) if (unsafe.has(id)) return null;
  const { units } = deriveUnits(s);
  const wanted: Unit[] = [];
  for (const u of units) {
    if (u.ids.some((id) => unsafe.has(id))) continue;
    if (u.ids.some((id) => must.has(id))) { wanted.push(u); continue; }
    let hasWork = false;
    for (const id of u.ids) {
      const l = L(s, id);
      if (l && dirty(l) && !l.composing && !l.refused) { hasWork = true; break; }
      const e = s.localDel.get(id);
      if (e && !e.selfPending && !e.sent && e.delBase !== null) { hasWork = true; break; }
    }
    if (hasWork) wanted.push(u);
  }
  wanted.sort((a, b) => a.first - b.first);
  const freshGroup = nextId(s, "g");
  const mkBody = (keep: Unit[]): MemoBody | null => {
    const keepIds = new Set(keep.flatMap((u) => u.ids));
    for (const id of must) if (!keepIds.has(id)) return null;
    const creates: string[] = [];
    const exists: string[] = [];
    const dels: string[] = [];
    for (const u of keep) for (const id of u.ids) {
      const l = L(s, id);
      if (l) {
        const blankNew = !l.onServer && !l.text.trim();
        const include = dirty(l) || must.has(id) || (blankNew && must.has(id));
        if (include && !l.composing && !l.refused) {
          if (!l.onServer) creates.push(id);
          else if (dirty(l)) exists.push(id);
          else if (must.has(id)) creates.push(id);
          continue;
        }
        if (must.has(id) && !l.onServer) { creates.push(id); continue; }
      }
      const e = s.localDel.get(id);
      if (e && !e.selfPending && !e.sent && e.delBase !== null) dels.push(id);
    }
    const uniq = (xs: string[]) => [...new Set(xs)].sort((a, b) => (pos.get(a) ?? 0) - (pos.get(b) ?? 0));
    const cSorted = uniq(creates);
    const eSorted = uniq(exists).sort((a, b) => (pos.get(a) ?? 0) - (pos.get(b) ?? 0));
    const dSorted = uniq(dels).sort((a, b) => (pos.get(a) ?? 0) - (pos.get(b) ?? 0));
    if (!cSorted.length && !eSorted.length && !dSorted.length) return null;
    if (cSorted.length) {
      for (const id of must) if (!cSorted.includes(id)) {
        const l = L(s, id);
        if (l && !l.onServer) cSorted.push(id);
      }
      cSorted.sort((a, b) => (pos.get(a) ?? 0) - (pos.get(b) ?? 0));
    }
    const ops: MemoOp[] = [];
    const admitted = new Set<string>();
    for (const id of cSorted) {
      const l = L(s, id);
      if (!l) continue;
      let anchor: string | null = null;
      const i = pos.get(id) ?? 0;
      for (let j = s.order.indexOf(id) - 1; j >= 0; j--) {
        const aid = s.order[j];
        const al = L(s, aid);
        if (!al) continue;
        if (al.onServer) { anchor = aid; break; }
        if (admitted.has(aid)) { anchor = aid; break; }
        void i;
      }
      const base = l.onServer ? l.token : null;
      ops.push(putOpAfter(s, l, anchor, nextId(s, "w"), freshGroup, base));
      admitted.add(id);
    }
    for (const id of eSorted) {
      const l = L(s, id)!;
      ops.push({ op: "put", id, base: l.token, value: { text: l.text, ...l.meta }, write: nextId(s, "w"), group: freshGroup });
    }
    for (const id of dSorted) {
      const e = s.localDel.get(id)!;
      ops.push({ op: "del", id, base: e.delBase as string, write: nextId(s, "w"), group: freshGroup });
    }
    const body: MemoBody = { session_id: s.sid, memo_lines: ops };
    if (byteLength(body) > BODY_MAX_BYTES) return null;
    return body;
  };
  for (let keep = wanted.length; keep >= 0; keep--) {
    const cand = mkBody(wanted.slice(0, keep));
    if (cand) return cand;
    if (must.size && keep <= must.size) break;
    if (!must.size && keep === 0) break;
  }
  const mustUnits = wanted.filter((u) => u.ids.some((id) => must.has(id)));
  if (mustUnits.length) return mkBody(mustUnits);
  return null;
}

function leave(c: Ctx): void {
  const s = c.s;
  settle(c);
  for (const m of openMoves(s)) if (m.kind === "cut" && !m.dst) abandonCut(m, "page closed");
  c.fx.retain.push(...unsavedMemo(s));
  s.closed = true;
  s.due = null;
  if (!s.active) {
    for (const e of [...s.localDel.values()]) if (!e.selfPending && !e.sent && e.delBase === null) resolveUnbasedDelete(c, e);
    const ops = planNormal(s, BODY_MAX_BYTES);
    if (!ops || !ops.length) return;
    const body: MemoBody = { session_id: s.sid, memo_lines: ops };
    if (byteLength(body) > BODY_MAX_BYTES) return;
    c.fx.send.push({ body, attempt: 0, keepalive: true });
    return;
  }
  const fresh = planLeaveFresh(s);
  if (fresh) {
    c.fx.send.push({ body: fresh, attempt: 0, keepalive: true });
    return;
  }
  if (byteLength(s.active.body) <= BODY_MAX_BYTES) {
    c.fx.send.push({ body: s.active.body, attempt: 0, keepalive: true });
  }
}

function ensureLine(c: Ctx): void {
  const s = c.s;
  if (!s.loaded || s.closed || s.gone || s.order.length) return;
  const l = newLine(s.newLineId(), "", { ...EMPTY_META }, null);
  s.lines.set(l.id, l);
  rebuild(c);
}

function nextWake(s: MemoSync): number | null {
  if (s.closed || s.gone) return null;
  let at = s.due ?? Infinity;
  for (const m of openMoves(s)) {
    if (!m.dst) at = Math.min(at, m.t + (m.kind === "cut" ? UNPASTED_CUT_MS : COPY_WATCH_MS));
    else if (m.kind === "copy" && confirmed(s, m)) at = Math.min(at, m.t + COPY_WATCH_MS);
  }
  return at === Infinity ? null : at;
}

function newMove(c: Ctx, kind: "cut" | "copy", src: string, text: string): Move {
  const m: Move = { id: nextId(c.s, "v"), kind, src, dst: null, text, srcDone: kind === "cut", srcAt: c.now, dstSeq: 0, t: c.now, state: "open", pasted: false, sends: 0, end: null };
  c.s.moves.set(m.id, m);
  return m;
}

export function stepMemo(s: MemoSync, ev: MemoEvent): MemoEffects {
  const c: Ctx = { s, fx: noEffects(), now: ev.now };
  if (!s.closed) handle(c, ev);
  ensureLine(c);
  c.fx.timer = nextWake(s);
  return c.fx;
}

function handle(c: Ctx, ev: MemoEvent): void {
  const s = c.s;
  switch (ev.t) {
    case "hello":
      c.fx.read = 0;
      return;
    case "loaded":
      if (!s.gone) load(c, ev.snap);
      return;
    case "readFailed":
      if (ev.status === 404 || ev.status === 412) goneNow(c);
      else if (!s.gone) c.fx.read = READ_RETRY_MS;
      return;
    case "remote":
      if (s.loaded) applyRemote(c, ev.msg);
      else s.early.push(ev.msg);
      return;
    case "input": {
      const l = L(s, ev.id);
      if (!l || s.gone) return;
      const sp = ev.splice && applySplice(l.text, ev.splice) === ev.text ? ev.splice : editOf(l.text, ev.text);
      spliceProv(l.prov, sp);
      if (l.sending) spliceProv(l.sending.provS, sp);
      l.text = ev.text;
      l.seq += 1;
      l.refused = false;
      if (!l.conf && ev.text.trim() && !l.meta.clock_ts) l.meta = s.stamp(c.now);
      c.fx.screen = true;
      sourceChanged(c, l.id);
      if (!l.composing) schedule(c);
      return;
    }
    case "compose": {
      const l = L(s, ev.id);
      if (!l) return;
      l.composing = ev.on;
      if (ev.on) return;
      settlePending(c, l);
      schedule(c);
      return;
    }
    case "enter": {
      if (!L(s, ev.after) || s.gone) return;
      const l = newLine(s.newLineId(), "", { ...EMPTY_META }, ev.after);
      s.lines.set(l.id, l);
      rebuild(c);
      c.fx.focus = l.id;
      return;
    }
    case "remove": {
      const l = L(s, ev.id);
      if (!l || l.text.trim() || s.order.length < 2 || s.gone) return;
      const i = s.order.indexOf(l.id);
      s.undo.push({ anchor: i > 0 ? s.order[i - 1] : null, meta: l.meta });
      if (s.undo.length > UNDO_MAX) s.undo.shift();
      del(c, l);
      c.fx.focus = s.order[Math.max(0, i - 1)] ?? null;
      return;
    }
    case "restore": {
      const u = s.undo.pop();
      if (!u || s.gone) return;
      const l = newLine(s.newLineId(), "", u.meta, u.anchor !== null && s.lines.has(u.anchor) ? u.anchor : null);
      s.lines.set(l.id, l);
      rebuild(c);
      c.fx.focus = l.id;
      return;
    }
    case "clip": {
      const text = cleanClip(ev.text);
      if (!L(s, ev.id) || !text.trim() || s.gone) return;
      let saved = false;
      for (const m of openMoves(s)) {
        if (m.dst) continue;
        if (m.kind === "cut") { abandonCut(m, "clipboard replaced"); saved = true; }
        else { m.state = "done"; m.end = "clipboard replaced"; }
      }
      if (saved) schedule(c);
      newMove(c, ev.kind, ev.id, text);
      return;
    }
    case "paste": {
      const text = cleanClip(ev.text);
      const m = [...s.moves.values()].reverse().find((x) => !x.dst && x.text === text && x.src !== ev.id);
      const d = L(s, ev.id);
      if (!m || m.state !== "open" || !d) return;
      m.dst = ev.id;
      const typedYet = cleanClip(d.text).includes(text);
      m.dstSeq = d.seq + (typedYet ? 0 : 1);
      sourceChanged(c, m.src);
      schedule(c);
      return;
    }
    case "written":
      written(c, ev.post, ev.answer);
      return;
    case "writeFailed":
      if (ev.status === undefined || ev.status >= 500) {
        if (!s.gone && !ev.post.keepalive && s.active && (ev.post.body === s.active.body || sameBody(ev.post.body, s.active.body))) {
          c.fx.retry.push({ post: { ...ev.post, body: s.active.body, attempt: ev.post.attempt + 1 }, delay: Math.min(RETRY_MAX_MS, RETRY_FIRST_MS * 2 ** ev.post.attempt) });
        }
      } else goneNow(c);
      return;
    case "tick": {
      const actionable = (m: Move) => {
        if (!m.dst) return c.now >= m.t + (m.kind === "cut" ? UNPASTED_CUT_MS : COPY_WATCH_MS);
        return m.kind === "copy" && confirmed(s, m) && c.now >= m.t + COPY_WATCH_MS;
      };
      const holdOver = openMoves(s).some(actionable);
      if (s.due !== null && c.now >= s.due) { s.due = null; flush(c); }
      else if (holdOver) flush(c);
      return;
    }
    case "leave":
      if (!s.gone) leave(c);
      else s.closed = true;
      return;
  }
}

export function textsSent(s: MemoSync, id: string): string[] {
  const l = s.lines.get(id);
  return l && !l.refused ? [l.conf?.text, l.sending?.sentText].filter((t) => t !== undefined).map(norm) : [];
}

export interface ScreenLine { id: string; text: string; meta: Meta }

export function screenLines(s: MemoSync): ScreenLine[] {
  return s.order.map((id) => { const l = s.lines.get(id)!; return { id, text: l.text, meta: l.meta }; });
}

export function lineBusy(s: MemoSync, id: string): boolean {
  const l = s.lines.get(id);
  return !!l && (!!l.sending || dirty(l));
}

export function memoSettled(s: MemoSync): boolean {
  return s.loaded && !s.localDel.size && !openMoves(s).length && [...s.lines.values()].every((l) => !l.sending && (l.refused || !dirty(l)));
}

export interface CarryLine { id: string; value: LineValue }

export function carryMemo(server: readonly SnapLine[], sent: readonly CarryLine[], now: readonly CarryLine[], prefix: string): { ops: MemoOp[]; kept: Kept[] } {
  const ops: MemoOp[] = [], kept: Kept[] = [];
  const onServer = new Map(server.map((l) => [l.id, l]));
  const before = new Map(sent.map((l) => [l.id, l.value]));
  const here = new Set(now.map((l) => l.id));
  const placed = new Set(server.map((l) => l.id));
  let n = 0;
  const write = () => `${prefix}${(++n).toString(36)}`;
  let prev: string | null = null;
  for (const l of now) {
    const srv = onServer.get(l.id), was = before.get(l.id);
    const value = { ...l.value, text: norm(l.value.text) };
    if (!srv) {
      if (!was && value.text.trim()) { ops.push({ op: "put", id: l.id, base: null, value, after: prev, write: write() }); placed.add(l.id); }
      else if (was && !sameValue(was, value) && value.text.trim()) kept.push({ id: l.id, text: l.value.text });
    } else if (!sameValue(srv.value, value) && (!was || !sameValue(was, value))) {
      if (was && sameValue(srv.value, was)) ops.push({ op: "put", id: l.id, base: srv.token, value, write: write() });
      else {
        const merged = was ? mergeText(norm(was.text), value.text, greedy(value.text, norm(was.text)), srv.value.text) : null;
        if (merged) ops.push({ op: "put", id: l.id, base: srv.token, value: { ...value, text: merged.text }, write: write() });
        else if (!srv.value.text.includes(value.text)) kept.push({ id: l.id, text: l.value.text });
      }
    }
    if (placed.has(l.id)) prev = l.id;
  }
  for (const [id, was] of before) {
    const srv = onServer.get(id);
    if (!here.has(id) && srv && sameValue(srv.value, was)) ops.push({ op: "del", id, base: srv.token, write: write() });
  }
  return { ops, kept };
}
