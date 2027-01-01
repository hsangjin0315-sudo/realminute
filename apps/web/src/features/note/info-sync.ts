import { diffSplice } from "../workspace/coedit-core.ts";
import { TYPED, applySplice, compose, editOf, greedy, ident, mergeText, spliceProv, type Splice } from "./text-merge.ts";
import type { NoteInfo } from "./note-store.ts";

export type InfoField = keyof NoteInfo;
export const PARTICIPANTS_PLANNED = "planned";
type RequiredInfoUnit = "title" | "venue" | "agenda" | "meeting_purpose" | "author_model" | "participants" | "project";
export type InfoUnit = RequiredInfoUnit | "speech_language";
export interface ParticipantsWire { text: string; status: string }
export interface ProjectWire { project: string; project_source: string; project_id: string }
export type UnitWire = string | ParticipantsWire | ProjectWire;
export interface UnitRead { value: UnitWire; token: string }
export type InfoRead = Record<RequiredInfoUnit, UnitRead> & Partial<Record<"speech_language", UnitRead>>;
export interface CasEntry { value: UnitWire; base: string; write: string }
export type InfoCas = Partial<Record<InfoUnit, CasEntry>>;
export interface InfoCasBody { session_id: string; info_cas: InfoCas; confirm_viewers?: true }
export interface CasResult { status: "ok" | "landed" | "conflict" | "invalid"; reason?: "forbidden" | "wiki_published" | "wiki_busy" | "new_viewers"; value: UnitWire; token: string }

export interface ProjectCodec {
  toWire(info: Pick<NoteInfo, "projectValue" | "projectEtc">): ProjectWire;
  fromWire(value: ProjectWire): Pick<NoteInfo, "projectValue" | "projectEtc">;
}

interface UnitSpec {
  fields: InfoField[];
  text: InfoField | null;
  toWire(info: NoteInfo, codec: ProjectCodec): UnitWire;
  fromWire(value: UnitWire, codec: ProjectCodec): Partial<NoteInfo>;
}

const textUnit = (f: "title" | "venue" | "agenda"): UnitSpec => ({
  fields: [f], text: f, toWire: (i) => i[f].trim(), fromWire: (v) => ({ [f]: v as string }),
});
const choiceUnit = (f: "meetingPurpose" | "authorModel"): UnitSpec => ({
  fields: [f], text: null, toWire: (i) => i[f], fromWire: (v) => ({ [f]: v as string }),
});
const UNITS: Record<InfoUnit, UnitSpec> = {
  title: textUnit("title"),
  venue: textUnit("venue"),
  agenda: textUnit("agenda"),
  meeting_purpose: choiceUnit("meetingPurpose"),
  author_model: choiceUnit("authorModel"),
  speech_language: {
    fields: ["speechLanguage"],
    text: null,
    toWire: (i) => i.speechLanguage ?? "",
    fromWire: (value) => typeof value === "string" ? { speechLanguage: value } : {},
  },
  participants: {
    fields: ["participantsText", "participantsStatus"],
    text: "participantsText",
    toWire: (i) => ({ text: i.participantsText.trim(), status: i.participantsStatus }),
    fromWire: (v) => ({ participantsText: (v as ParticipantsWire).text, participantsStatus: (v as ParticipantsWire).status }),
  },
  project: {
    fields: ["projectValue", "projectEtc"],
    text: "projectEtc",
    toWire: (i, codec) => codec.toWire(i),
    fromWire: (v, codec) => codec.fromWire(v as ProjectWire),
  },
};
export const INFO_UNITS = Object.keys(UNITS) as InfoUnit[];
const UNIT_OF = Object.fromEntries(INFO_UNITS.flatMap((u) => UNITS[u].fields.map((f) => [f, u]))) as Record<InfoField, InfoUnit>;
export const unitOf = (field: InfoField): InfoUnit => UNIT_OF[field];

interface Outgoing {
  value: UnitWire;
  fields: Partial<NoteInfo>;
  prov: number[];
}

interface Sending extends Outgoing {
  id: string;
  base: string;
}

export interface FieldSync {
  confirmed: Partial<NoteInfo>;
  token: string;
  accepted?: Partial<NoteInfo>;
  sending: Sending | null;
  sentByCarry: UnitWire[];
  prov: number[];
  held: UnitRead | null;
  results: number;
  refused: boolean;
}

export interface ReadTicket { readonly results: Readonly<Record<InfoUnit, number>> }

export interface InfoSync {
  sid: string;
  prefix: string;
  writes: number;
  codec: ProjectCodec;
  screen: NoteInfo;
  units: Record<InfoUnit, FieldSync>;
  composing: InfoField | null;
  focus: InfoField | null;
  rev: string;
  reading: ReadTicket | null;
  readAgain: boolean;
  readAfterSend: boolean;
  signalled: string | null;
}

export type InfoEvent =
  | { t: "input"; field: InfoField; value: string; selection?: readonly [number, number]; caret?: number; splices?: readonly Splice[] }
  | { t: "compose"; field: InfoField; on: boolean }
  | { t: "blur" }
  | { t: "due" }
  | { t: "written"; body: InfoCasBody; results: Partial<Record<InfoUnit, CasResult>>; rev: string; revBefore: string }
  | { t: "writeFailed"; body: InfoCasBody; status?: number }
  | { t: "writeDropped"; body: InfoCasBody }
  | { t: "signal"; rev: string }
  | { t: "hello" }
  | { t: "read"; ticket: ReadTicket; info: InfoRead; rev: string }
  | { t: "readFailed"; ticket: ReadTicket };

export interface InfoEffects {
  screen: Partial<NoteInfo>;
  retain: Partial<NoteInfo>;
  send: InfoCasBody | null;
  retry: InfoCasBody | null;
  read: ReadTicket | null;
  idle: "restart" | "arm" | null;
  refused: { unit: InfoUnit; reason: "invalid" | NonNullable<CasResult["reason"]> | number }[];
}

const noEffects = (): InfoEffects => ({ screen: {}, retain: {}, send: null, retry: null, read: null, idle: null, refused: [] });

function pick(info: Partial<NoteInfo>, u: InfoUnit): Partial<NoteInfo> {
  return Object.fromEntries(UNITS[u].fields.map((f) => [f, info[f]]));
}

function wireOf(s: InfoSync, u: InfoUnit, info: Partial<NoteInfo>): UnitWire {
  return UNITS[u].toWire({ ...s.screen, ...info }, s.codec);
}

function sameWire(a: UnitWire, b: UnitWire): boolean {
  if (typeof a === "string" || typeof b === "string") return a === b;
  const ka = Object.keys(a).sort();
  return ka.length === Object.keys(b).length && ka.every((k) => (a as unknown as Record<string, string>)[k] === (b as unknown as Record<string, string>)[k]);
}

const sameUnit = (s: InfoSync, u: InfoUnit, a: Partial<NoteInfo>, b: Partial<NoteInfo>) => sameWire(wireOf(s, u, a), wireOf(s, u, b));

function decodeKeepingMyForm(s: InfoSync, u: InfoUnit, wire: UnitWire, mine?: Partial<NoteInfo>): Partial<NoteInfo> {
  const plain = UNITS[u].fromWire(wire, s.codec);
  return mine && !sameWire(wireOf(s, u, plain), wire) && sameWire(wireOf(s, u, mine), wire) ? pick(mine, u) : plain;
}
const textOf = (info: Partial<NoteInfo>, u: InfoUnit) => (UNITS[u].text ? String(info[UNITS[u].text!] ?? "") : "");

function unsent(s: InfoSync, u: InfoUnit): boolean {
  const local = pick(s.screen, u), f = s.units[u];
  return !sameUnit(s, u, local, f.confirmed) && !(f.accepted && sameUnit(s, u, local, f.accepted));
}

function flushable(s: InfoSync, u: InfoUnit): boolean {
  const f = s.units[u];
  return (u !== "speech_language" || !!f.token) && !f.sending && !f.refused && !(s.composing && UNIT_OF[s.composing] === u) && unsent(s, u);
}

export function openInfoSync(opts: { sid: string; prefix: string; codec: ProjectCodec; info: InfoRead; rev: string }): InfoSync {
  const s: InfoSync = {
    sid: opts.sid, prefix: opts.prefix, writes: 0, codec: opts.codec, screen: {} as NoteInfo,
    units: {} as Record<InfoUnit, FieldSync>, composing: null, focus: null, rev: opts.rev,
    reading: null, readAgain: false, readAfterSend: false, signalled: null,
  };
  for (const u of INFO_UNITS) {
    const unit = opts.info[u];
    const confirmed = unit ? UNITS[u].fromWire(unit.value, opts.codec) : {};
    const token = unit?.token ?? "";
    Object.assign(s.screen, confirmed);
    s.units[u] = { confirmed, token, sending: null, sentByCarry: [], prov: ident(textOf(s.screen, u).length), held: null, results: 0, refused: false };
  }
  return s;
}

function show(s: InfoSync, fields: Partial<NoteInfo>, fx: InfoEffects): void {
  for (const [k, v] of Object.entries(fields) as [InfoField, string][]) {
    if (s.screen[k] === v) continue;
    s.screen[k] = v;
    fx.screen[k] = v;
  }
}

function takeCarried(f: FieldSync, value: UnitWire): boolean {
  const i = f.sentByCarry.findIndex((v) => sameWire(v, value));
  if (i >= 0) f.sentByCarry.splice(i, 1);
  return i >= 0;
}

function adopt(s: InfoSync, u: InfoUnit, read: UnitRead, fx: InfoEffects): boolean {
  const f = s.units[u];
  if (s.composing && UNIT_OF[s.composing] === u) { f.held = read; return false; }
  const spec = UNITS[u];
  const local = pick(s.screen, u);
  if (takeCarried(f, read.value) && !sameWire(wireOf(s, u, f.confirmed), read.value)) {
    f.confirmed = decodeKeepingMyForm(s, u, read.value, local);
    f.prov = greedy(textOf(local, u), textOf(f.confirmed, u));
    f.accepted = undefined;
  }
  const base = f.confirmed, theirs = decodeKeepingMyForm(s, u, read.value, local);
  const untouched = sameUnit(s, u, local, base) || (!!f.accepted && sameUnit(s, u, local, f.accepted));
  f.confirmed = theirs;
  f.token = read.token;
  f.accepted = undefined;
  if (untouched) {
    show(s, theirs, fx);
    f.prov = ident(textOf(theirs, u).length);
    return true;
  }
  if (sameUnit(s, u, local, theirs)) {
    f.prov = greedy(textOf(local, u), textOf(theirs, u));
    return true;
  }
  const out: Partial<NoteInfo> = {};
  for (const c of spec.fields) if (c !== spec.text) out[c] = local[c] !== base[c] ? local[c] : theirs[c];
  if (!spec.text) { show(s, out, fx); return true; }
  const tf = spec.text, lt = textOf(local, u), bt = textOf(base, u), tt = textOf(theirs, u);
  if (lt === bt) { out[tf] = tt; f.prov = ident(tt.length); }
  else if (tt === bt) out[tf] = lt;
  else {
    const merged = mergeText(bt, lt, f.prov, tt);
    if (merged) { out[tf] = merged.text; f.prov = merged.prov; }
    else {
      Object.assign(fx.retain, local);
      out[tf] = tt;
      f.prov = ident(tt.length);
    }
  }
  show(s, out, fx);
  return true;
}

function leaveField(s: InfoSync, field: InfoField, fx: InfoEffects): void {
  const u = UNIT_OF[field], f = s.units[u];
  if (!f.accepted || !sameUnit(s, u, pick(s.screen, u), f.accepted)) return;
  const fields = f.confirmed;
  show(s, fields, fx);
  f.accepted = undefined;
  f.prov = ident(textOf(fields, u).length);
}

function startRead(s: InfoSync, fx: InfoEffects): void {
  if (s.reading) { s.readAgain = true; return; }
  s.reading = { results: Object.fromEntries(INFO_UNITS.map((u) => [u, s.units[u].results])) as Record<InfoUnit, number> };
  fx.read = s.reading;
}

function outgoing(s: InfoSync, u: InfoUnit): Outgoing {
  const spec = UNITS[u], fields = pick(s.screen, u);
  let prov: number[] = [];
  if (spec.text) {
    const raw = String(fields[spec.text]);
    const trimmed = raw.trim(), lead = raw.length - raw.trimStart().length;
    fields[spec.text] = trimmed;
    prov = Array.from({ length: raw.length }, (_, i) => (i >= lead && i < lead + trimmed.length ? i - lead : TYPED));
  }
  return { value: wireOf(s, u, fields), fields, prov };
}

function startSending(s: InfoSync, u: InfoUnit): CasEntry {
  const f = s.units[u];
  f.sending = { ...outgoing(s, u), id: `${s.prefix}-${++s.writes}`, base: f.token };
  return { value: f.sending.value, base: f.sending.base, write: f.sending.id };
}

function flush(s: InfoSync, fx: InfoEffects): void {
  const cas: InfoCas = {};
  for (const u of INFO_UNITS) if (flushable(s, u)) cas[u] = startSending(s, u);
  if (Object.keys(cas).length) fx.send = { session_id: s.sid, info_cas: cas };
}

function settle(s: InfoSync, fx: InfoEffects): void {
  const idle = INFO_UNITS.every((u) => !s.units[u].sending);
  if (idle && s.signalled !== null) {
    if (s.signalled !== s.rev) startRead(s, fx);
    s.signalled = null;
  }
  if (s.readAfterSend && idle) {
    s.readAfterSend = false;
    startRead(s, fx);
  }
  if (!fx.idle && INFO_UNITS.some((u) => flushable(s, u))) fx.idle = "arm";
}

function written(s: InfoSync, u: InfoUnit, entry: CasEntry, res: CasResult, fx: InfoEffects): boolean {
  const f = s.units[u], sent = f.sending;
  if (!sent || sent.id !== entry.write) return false;
  f.sending = null;
  f.held = null;
  f.results += 1;
  const spec = UNITS[u];
  if (spec.text && (res.status === "ok" || res.status === "landed")) {
    const st = textOf(sent.fields, u), rt = textOf(decodeKeepingMyForm(s, u, res.value, sent.fields), u);
    f.prov = res.status === "landed" || st === rt ? sent.prov : compose(sent.prov, greedy(st, rt));
  }
  if (res.status === "ok") {
    f.confirmed = decodeKeepingMyForm(s, u, res.value, sent.fields);
    f.token = res.token;
    f.accepted = undefined;
    if (sameWire(res.value, sent.value)) return true;
    f.accepted = sent.fields;
    const typing = !!s.focus && UNIT_OF[s.focus] === u;
    if (!typing && sameUnit(s, u, pick(s.screen, u), sent.fields)) leaveField(s, spec.fields[0], fx);
    return true;
  }
  if (res.status === "landed") f.confirmed = sent.fields;
  const applied = adopt(s, u, { value: res.value, token: res.token }, fx);
  if (res.status === "invalid") {
    f.refused = true;
    fx.refused.push({ unit: u, reason: res.reason ?? "invalid" });
  }
  return applied;
}

function endCompose(s: InfoSync, fx: InfoEffects): void {
  const u = UNIT_OF[s.composing!], f = s.units[u], held = f.held;
  s.composing = null;
  f.held = null;
  if (held) adopt(s, u, held, fx);
}

export function stepInfo(s: InfoSync, ev: InfoEvent): InfoEffects {
  const fx = noEffects();
  switch (ev.t) {
    case "input": {
      const u = UNIT_OF[ev.field], f = s.units[u];
      if (UNITS[u].text === ev.field) {
        if (s.focus && s.focus !== ev.field) leaveField(s, s.focus, fx);
        s.focus = ev.field;
        const before = s.screen[ev.field] ?? "";
        let splices = ev.splices && ev.splices.reduce(applySplice, before) === ev.value ? ev.splices : null;
        splices ??= [editOf(before, ev.value, ev.selection, ev.caret)];
        for (const sp of splices) {
          spliceProv(f.prov, sp);
          if (f.sending) spliceProv(f.sending.prov, sp);
        }
      }
      s.screen[ev.field] = ev.value;
      f.refused = false;
      fx.idle = "restart";
      return fx;
    }
    case "compose": {
      if (ev.on) { s.composing = ev.field; return fx; }
      if (s.composing !== ev.field) return fx;
      endCompose(s, fx);
      settle(s, fx);
      return fx;
    }
    case "blur":
      if (s.composing) endCompose(s, fx);
      if (s.focus) leaveField(s, s.focus, fx);
      s.focus = null;
      flush(s, fx);
      return fx;
    case "due":
      flush(s, fx);
      return fx;
    case "written": {
      let all = true;
      for (const [u, entry] of Object.entries(ev.body.info_cas) as [InfoUnit, CasEntry][]) {
        const res = ev.results[u];
        if (!res || !written(s, u, entry, res, fx)) all = false;
      }
      if (all && ev.revBefore === s.rev) s.rev = ev.rev;
      settle(s, fx);
      return fx;
    }
    case "writeFailed": {
      const again: InfoCas = {};
      for (const [u, entry] of Object.entries(ev.body.info_cas) as [InfoUnit, CasEntry][]) {
        const f = s.units[u];
        if (f.sending?.id !== entry.write) continue;
        if (ev.status === undefined || ev.status >= 500) { again[u] = entry; continue; }
        f.sending = null;
        f.refused = true;
        fx.refused.push({ unit: u, reason: ev.status });
      }
      if (Object.keys(again).length) fx.retry = { session_id: s.sid, info_cas: again };
      settle(s, fx);
      return fx;
    }
    case "writeDropped":
      for (const [u, entry] of Object.entries(ev.body.info_cas) as [InfoUnit, CasEntry][]) {
        const f = s.units[u];
        if (f.sending?.id !== entry.write) continue;
        f.sending = null;
        f.refused = true;
      }
      settle(s, fx);
      return fx;
    case "signal":
      if (ev.rev === s.rev) return fx;
      if (INFO_UNITS.some((u) => s.units[u].sending)) s.signalled = ev.rev;
      else startRead(s, fx);
      return fx;
    case "hello":
      startRead(s, fx);
      return fx;
    case "read": {
      if (ev.ticket !== s.reading) return fx;
      s.reading = null;
      let whole = true;
      for (const u of INFO_UNITS) {
        const f = s.units[u];
        if (f.sending) { s.readAfterSend = true; whole = false; continue; }
        if (f.results !== ev.ticket.results[u]) { s.readAgain = true; whole = false; continue; }
        const unit = ev.info[u];
        if (unit && unit.token !== f.token) adopt(s, u, unit, fx);
      }
      if (whole) s.rev = ev.rev;
      if (s.readAgain) { s.readAgain = false; startRead(s, fx); }
      settle(s, fx);
      return fx;
    }
    case "readFailed":
      if (ev.ticket !== s.reading) return fx;
      s.reading = null;
      s.readAgain = false;
      startRead(s, fx);
      return fx;
  }
}

function otherValueInFlight(s: InfoSync, u: InfoUnit): boolean {
  const sending = s.units[u].sending;
  return !!sending && !sameWire(sending.value, wireOf(s, u, pick(s.screen, u)));
}

export function leaveInfo(s: InfoSync): { retain: Partial<NoteInfo>; keepalive: InfoCasBody | null } {
  const cas: InfoCas = {};
  for (const u of INFO_UNITS) {
    const f = s.units[u];
    if (f.refused || otherValueInFlight(s, u) || (!f.sending && !unsent(s, u))) continue;
    cas[u] = f.sending ? { value: f.sending.value, base: f.sending.base, write: f.sending.id } : startSending(s, u);
  }
  return { retain: unsavedInfo(s), keepalive: Object.keys(cas).length ? { session_id: s.sid, info_cas: cas } : null };
}

export function rememberCarried(s: InfoSync, notStored: readonly InfoField[] = []): void {
  const out = unsavedInfo(s, false);
  for (const u of INFO_UNITS) {
    const f = s.units[u], value = outgoing(s, u).value, fields = UNITS[u].fields;
    if (fields.some((k) => notStored.includes(k)) || !fields.some((k) => k in out)) continue;
    if (!f.sentByCarry.some((v) => sameWire(v, value))) f.sentByCarry.push(value);
  }
}

export function unsavedInfo(s: InfoSync, withRefused = true): Partial<NoteInfo> {
  const out: Partial<NoteInfo> = {};
  for (const u of INFO_UNITS) {
    const f = s.units[u];
    if ((f.refused && !withRefused) || (!f.sending && !unsent(s, u))) continue;
    const local = pick(s.screen, u);
    for (const k of UNITS[u].fields) if (local[k] !== f.confirmed[k]) Object.assign(out, { [k]: local[k] });
  }
  return out;
}

export function unitPending(s: InfoSync, u: InfoUnit): boolean {
  const f = s.units[u];
  return !f.refused && (!!f.sending || unsent(s, u));
}

export const readPending = (s: InfoSync): boolean => !!s.reading || s.signalled !== null || s.readAfterSend;

export function confirmedInfo(s: InfoSync): NoteInfo {
  return Object.assign({}, ...INFO_UNITS.map((u) => s.units[u].confirmed)) as NoteInfo;
}

export function promoteCas(read: InfoRead, now: NoteInfo, sent: NoteInfo, codec: ProjectCodec, prefix: string): { cas: InfoCas; conflicts: Partial<NoteInfo> } {
  const cas: InfoCas = {};
  const conflicts: Partial<NoteInfo> = {};
  let n = 0;
  for (const u of INFO_UNITS) {
    const unit = read[u];
    if (!unit) continue;
    const mine = UNITS[u].toWire(now, codec), server = unit.value;
    if (sameWire(mine, UNITS[u].toWire(sent, codec)) || sameWire(mine, server)) continue;
    if (sameWire(server, UNITS[u].toWire(sent, codec))) cas[u] = { value: mine, base: unit.token, write: `${prefix}-${++n}` };
    else Object.assign(conflicts, pick(now, u));
  }
  return { cas, conflicts };
}

export function caretAfter(before: string, after: string, start: number, end: number): [number, number] {
  const { index, remove, insert } = diffSplice(before, after);
  const move = (at: number) => (at <= index ? at : Math.max(index + insert.length, at + insert.length - remove));
  return [move(start), move(end)];
}
