import assert from "node:assert/strict";
import { test } from "node:test";
import { INFO_UNITS, unitOf, type InfoField, type InfoUnit } from "./info-sync.ts";
import type { Splice } from "./text-merge.ts";
import { MINUTES_TITLE, PROJECT_ETC, createWorld, testCodec, type InfoValues, type Screen, type World } from "./info-sync-fake.ts";
import type { NoteInfo } from "./note-store.ts";

const num = (k: string, d: number) => Number(process.env[k] ?? d);
const RUNS = num("INFO_SIM_RUNS", 120);
const START = num("INFO_SIM_START", 1);
const PAIRS_PER = num("INFO_SIM_PAIRS_PER", 1);
const LAGGED = num("INFO_SIM_LAGGED", 120);
const LAGGED_START = num("INFO_SIM_LAGGED_START", 1);
const ONEFIELD = num("INFO_SIM_ONEFIELD", 60);
const HIDDEN = num("INFO_SIM_HIDDEN", 120);
const NORM = process.env.INFO_SIM_NORM !== "0";
const REPORT = process.env.INFO_SIM_REPORT === "1";

type TextField = "title" | "venue" | "agenda" | "participantsText" | "projectEtc";
const TEXT: TextField[] = ["title", "venue", "agenda", "participantsText", "projectEtc"];
const CHOICES: Partial<Record<InfoField, string[]>> = {
  meetingPurpose: ["auto", "cooperation", "research", "advisory", "progress", "deliberation"],
  authorModel: ["spark", "opus"],
  participantsStatus: ["", "planned"],
};
const LIMIT: Record<TextField, number> = { title: 200, venue: 200, agenda: 4000, participantsText: 2000, projectEtc: 200 };
const OPS = ["insStart", "insMid", "insEnd", "delChar", "delWord", "delRange", "repRange", "paste", "pasteSel", "cutMove", "selectAll", "clear", "ws", "trail", "emoji", "repeat", "imeStart"];

const INITIAL: InfoValues = {
  title: "[I001]주간 회의", venue: "3층 [I002]회의실", agenda: "예산 검토[I003] 예산 검토",
  meeting_purpose: "auto", author_model: "spark",
  participants: { text: "Example Org: Kim[I004]\nExample Org: Lee[I005]", status: "" },
  project: { project: "사업A[I006]", project_source: "etc", project_id: "" },
};
const INITIAL_TOKENS: [string, TextField][] = [["[I001]", "title"], ["[I002]", "venue"], ["[I003]", "agenda"], ["[I004]", "participantsText"], ["[I005]", "participantsText"], ["[I006]", "projectEtc"]];

type Ev = { k: string; s?: string; f?: string; op?: string; n?: number; m?: number; v?: string; up?: boolean };
interface Tok { f: TextField; by: string; removedBy?: string; rolled?: boolean }
interface Sim {
  w: World;
  tokens: Map<string, Tok>;
  tokN: Record<string, number>;
  outN: number;
  flicker: number;
  imeBroken: number;
  rollbacks: number;
  provDrift: number;
  livelock: boolean;
  trace?: InfoUnit;
  kept: number;
  deleteHeld: number;
  seen: Map<string, Set<string>>;
  gone: Map<string, Set<string>>;
}

function makeRng(seed: number) {
  let st = seed >>> 0 || 1;
  return () => {
    st = (st + 0x6d2b79f5) >>> 0;
    let t = st;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
const pick = <T,>(r: () => number, xs: readonly T[]) => xs[Math.floor(r() * xs.length)];

const serverText = (units: InfoValues, f: TextField): string =>
  f === "participantsText" ? (units.participants as { text: string }).text
    : f === "projectEtc" ? (units.project as { project: string }).project
      : units[f] as string;

function wireOf(info: NoteInfo, u: InfoUnit): unknown {
  switch (u) {
    case "title": case "venue": case "agenda": return info[u].trim();
    case "meeting_purpose": return info.meetingPurpose;
    case "author_model": return info.authorModel;
    case "participants": return { text: info.participantsText.trim(), status: info.participantsStatus };
    case "project": return testCodec.toWire(info);
  }
}

const TOKRE = /\[[ABCOI]\d{3}\]/g;
const tokensIn = (str: string) => [...str.matchAll(TOKRE)].map((m) => ({ tok: m[0], at: m.index!, end: m.index! + m[0].length }));
const isLow = (c: number) => c >= 0xdc00 && c <= 0xdfff;
function safeSpots(cur: string): number[] {
  const inside = new Set<number>();
  for (const t of tokensIn(cur)) for (let i = t.at + 1; i < t.end; i++) inside.add(i);
  return Array.from({ length: cur.length + 1 }, (_, i) => i).filter((i) => !inside.has(i) && !(i < cur.length && isLow(cur.charCodeAt(i))));
}
const spot = (cur: string, n: number) => { const s = safeSpots(cur); return s[n % s.length]; };
const cpStart = (cur: string, i: number) => (i > 0 && i < cur.length && isLow(cur.charCodeAt(i)) ? i - 1 : i);
const cpEnd = (cur: string, i: number) => (i > 0 && i < cur.length && isLow(cur.charCodeAt(i)) ? i + 1 : i);
const countTok = (hay: string, tok: string) => hay.split(tok).length - 1;

function markRemoved(sim: Sim, s: Screen, cur: string, a: number, b: number, keepWhole = false) {
  for (const t of tokensIn(cur)) {
    if (!(t.at < b && t.end > a)) continue;
    if (keepWhole && t.at >= a && t.end <= b) continue;
    const r = sim.tokens.get(t.tok);
    if (r && !r.removedBy) r.removedBy = s.id;
  }
}
function newTok(sim: Sim, s: Screen, f: TextField) {
  const tok = `[${s.id}${String(++sim.tokN[s.id]).padStart(3, "0")}]`;
  sim.tokens.set(tok, { f, by: s.id });
  return tok;
}

function wideOp(sim: Sim, s: Screen, ev: Ev): { next: string; splices: Splice[] } | null {
  const f = ev.f as TextField, cur = s.sync!.screen[f], n = ev.n ?? 0, m = ev.m ?? 0;
  const tok = () => newTok(sim, s, f);
  const range = () => { const sp = safeSpots(cur); const ai = n % Math.max(1, sp.length - 1); return [sp[ai], sp[Math.min(sp.length - 1, ai + 1 + (m % 12))]]; };
  const sp: Splice[] = [];
  const at = (p: number, ins: string) => { sp.push({ index: p, remove: 0, insert: ins }); return cur.slice(0, p) + ins + cur.slice(p); };
  const cut = (a: number, b: number, ins: string) => { sp.push({ index: a, remove: b - a, insert: ins }); return cur.slice(0, a) + ins + cur.slice(b); };
  let out: string;
  switch (ev.op) {
    case "insStart": out = at(0, tok()); break;
    case "insMid": out = at(spot(cur, n), tok()); break;
    case "insEnd": out = at(cur.length, tok()); break;
    case "delChar": { if (!cur) return null; const a = cpStart(cur, n % cur.length), b = cpEnd(cur, a + 1); markRemoved(sim, s, cur, a, b); out = cut(a, b, ""); break; }
    case "delWord": { if (!cur) return null; const sps = safeSpots(cur); const a = sps[n % Math.max(1, sps.length - 1)]; let b = cur.indexOf(" ", a + 1); if (b < 0) b = cur.length; b = sps.find((x) => x >= b) ?? cur.length; markRemoved(sim, s, cur, a, b); out = cut(a, b, ""); break; }
    case "delRange": { if (!cur) return null; const [a, b] = range(); markRemoved(sim, s, cur, a, b); out = cut(a, b, ""); break; }
    case "repRange": { if (!cur) return null; const [a, b] = range(); markRemoved(sim, s, cur, a, b); out = cut(a, b, `교체${tok()}`); break; }
    case "paste": out = at(spot(cur, n), `\n항목 ${tok()}\n항목 ${tok()}`); break;
    case "pasteSel": { if (!cur) return null; const [a, b] = range(); markRemoved(sim, s, cur, a, b); out = cut(a, b, `\n항목 ${tok()}\n항목 ${tok()}\n`); break; }
    case "cutMove": {
      if (cur.length < 2) return null;
      const sps = safeSpots(cur); const ai = n % (sps.length - 1); const a = sps[ai], b = sps[Math.min(sps.length - 1, ai + 1 + (m % 6))];
      markRemoved(sim, s, cur, a, b, true);
      const piece = cur.slice(a, b), rest = cur.slice(0, a) + cur.slice(b);
      const c = spot(rest, m * 7);
      sp.push({ index: a, remove: b - a, insert: "" }, { index: c, remove: 0, insert: piece });
      out = rest.slice(0, c) + piece + rest.slice(c);
      break;
    }
    case "selectAll": markRemoved(sim, s, cur, 0, cur.length); out = cut(0, cur.length, `전체${tok()}`); break;
    case "clear": markRemoved(sim, s, cur, 0, cur.length); out = cut(0, cur.length, ""); break;
    case "ws": out = at(spot(cur, n), ["  ", "\n\n", " ", "\t"][m % 4]); break;
    case "trail": out = at(cur.length, " "); break;
    case "emoji": out = at(spot(cur, n), `👍${tok()}`); break;
    case "repeat": { const plain = cur.replace(TOKRE, "").replace(/[[\]A-Z0-9]/g, ""); const k = plain.length ? n % plain.length : 0; const word = plain.slice(k, k + 3) || "ㅋㅋㅋ"; out = at(spot(cur, n), `${word}${tok()}${word}`); break; }
    case "imeStart": out = at(spot(cur, n), "ㆁ"); break;
    default: return null;
  }
  return { next: out, splices: sp };
}

function typeInto(sim: Sim, s: Screen, f: TextField, next: string, splices: Splice[]) {
  if (f === "projectEtc" && s.sync!.screen.projectValue !== PROJECT_ETC) sim.w.step(s, { t: "input", field: "projectValue", value: PROJECT_ETC });
  sim.w.step(s, { t: "input", field: f, value: next, splices });
}

function exec(sim: Sim, ev: Ev): boolean {
  const w = sim.w;
  const s = ev.s ? w.screen(ev.s) : null;
  const canEdit = !!s?.sync && !s.sync.composing;
  switch (ev.k) {
    case "open": return w.open(s!, ev.up !== false);
    case "edit": {
      if (!s?.sync) return false;
      if (ev.op === "imeEnd") {
        const f = s.sync.composing as TextField | null;
        if (!f) return false;
        const cur = s.sync.screen[f];
        if (cur.split("ㆁ").length - 1 !== 1) { sim.imeBroken++; w.step(s, { t: "compose", field: f, on: false }); return true; }
        const ins = `가${newTok(sim, s, f)}`;
        const at = cur.indexOf("ㆁ");
        typeInto(sim, s, f, cur.replace("ㆁ", ins), [{ index: at, remove: 1, insert: ins }]);
        w.step(s, { t: "compose", field: f, on: false });
        return true;
      }
      if (!canEdit || !ev.f) return false;
      const out = wideOp(sim, s, ev);
      if (!out || out.next.length > LIMIT[ev.f as TextField] - 40) return false;
      if (ev.op === "imeStart") w.step(s, { t: "compose", field: ev.f as InfoField, on: true });
      typeInto(sim, s, ev.f as TextField, out.next, out.splices);
      return true;
    }
    case "choose":
      if (!canEdit || !ev.f || s.sync!.screen[ev.f as InfoField] === ev.v) return false;
      w.step(s, { t: "input", field: ev.f as InfoField, value: ev.v! });
      return true;
    case "nl": {
      if (!canEdit) return false;
      const cur = s.sync!.screen.participantsText;
      const ins = `\n\n ${newTok(sim, s, "participantsText")} `;
      typeInto(sim, s, "participantsText", cur + ins, [{ index: cur.length, remove: 0, insert: ins }]);
      return true;
    }
    case "clear": {
      if (!canEdit || !ev.f) return false;
      const cur = s.sync!.screen[ev.f as TextField];
      markRemoved(sim, s, cur, 0, cur.length);
      typeInto(sim, s, ev.f as TextField, "", [{ index: 0, remove: cur.length, insert: "" }]);
      return true;
    }
    case "blur":
      if (!s?.sync || s.sync.composing || (!s.sync.focus && !s.timers.some((t) => t.kind === "idle"))) return false;
      w.step(s, { t: "blur" });
      return true;
    case "s2c": return !!s && w.deliver(s);
    case "arrive": return !!s && w.arrive(s, ev.n);
    case "answer": return !!s && w.answer(s, ev.n);
    case "lose": return !!s && w.lose(s, ev.n);
    case "fail": return !!s && w.fail(s, ev.n);
    case "timer": return !!s && w.fire(s, ev.n);
    case "drop": return !!s && w.drop(s);
    case "hello": return !!s && w.hello(s);
    case "leave": return !!s && w.leave(s);
    case "hide": return !!s && w.hide(s);
    case "outside": {
      const f = ev.f as TextField;
      const tok = `[O${String(++sim.outN).padStart(3, "0")}]`;
      sim.tokens.set(tok, { f, by: "O" });
      const next = `${serverText(w.srv.units, f)} ${tok}`.trim();
      const u = unitOf(f);
      if (f === "participantsText") w.srv.outside(u, { ...(w.srv.units.participants as object), text: next } as InfoValues["participants"]);
      else if (f === "projectEtc") w.srv.outside(u, { project: next, project_source: "etc", project_id: "" });
      else w.srv.outside(u, next);
      return true;
    }
    case "settle": drain(sim, (ev.n ?? 0) + 1); return true;
    default: return false;
  }
}

function checkRoll(sim: Sim) {
  for (const s of sim.w.screens) {
    if (!s.sync) continue;
    const seen = sim.seen.get(s.id)!, gone = sim.gone.get(s.id)!;
    const kept = (tok: string) => s.retained.some((r) => Object.values(r.changes).join("").includes(tok));
    for (const [tok, t] of sim.tokens) {
      if (countTok(s.sync.screen[t.f], tok) > 0) {
        if (gone.has(tok)) { gone.delete(tok); sim.flicker++; }
        seen.add(tok);
      } else if (seen.has(tok) && !t.removedBy && !kept(tok)) gone.add(tok);
    }
    for (const u of INFO_UNITS) {
      const f = s.sync.units[u];
      const tf = u === "participants" ? "participantsText" : u === "project" ? "projectEtc" : u === "title" || u === "venue" || u === "agenda" ? u : null;
      if (!tf) continue;
      const len = s.sync.screen[tf].length;
      if (f.prov.length !== len || (f.sending && f.sending.prov.length !== len)) sim.provDrift++;
    }
  }
  for (const [tok, t] of sim.tokens) {
    if (t.by === "O" || t.removedBy || t.rolled) continue;
    const s = sim.w.screen(t.by);
    if (!s?.sync || countTok(s.sync.screen[t.f], tok) > 0) continue;
    if (s.retained.some((r) => Object.values(r.changes).join("").includes(tok))) continue;
    t.rolled = true;
    sim.rollbacks++;
  }
}

function drain(sim: Sim, seed: number) {
  const r = makeRng(seed ^ 0x5eed);
  for (let i = 0; i < 4000; i++) {
    const moves: Ev[] = [];
    for (const s of sim.w.screens) {
      if (s.sync?.composing) moves.push({ k: "edit", op: "imeEnd", s: s.id });
      if (s.sync?.focus) moves.push({ k: "blur", s: s.id });
      if (s.sync && !s.up) moves.push({ k: "hello", s: s.id });
      if (s.sync && s.inbox.length) moves.push({ k: "s2c", s: s.id });
      if (s.http.some((h) => !h.arrived)) moves.push({ k: "arrive", s: s.id, n: Math.floor(r() * 8) });
      if (s.http.some((h) => h.arrived)) moves.push({ k: "answer", s: s.id, n: Math.floor(r() * 8) });
      if (s.timers.length) moves.push({ k: "timer", s: s.id, n: Math.floor(r() * 8) });
    }
    if (!moves.length) return;
    const ev = pick(r, moves);
    exec(sim, ev);
    checkRoll(sim);
    if (sim.trace) traceLine(sim, "drain", ev, sim.trace);
  }
  sim.livelock = true;
}

function traceLine(sim: Sim, tag: string, ev: Ev, u: InfoUnit) {
  const show = (s: Screen) => {
    if (!s.sync) return `${s.id}:closed`;
    const f = s.sync.units[u];
    return `${s.id}${s.up ? "" : "(off)"}=${JSON.stringify(wireOf(s.sync.screen, u))} tok=${f.token.slice(0, 4)} rev=${s.sync.rev.slice(0, 4)}${f.sending ? ` sending=${f.sending.id}` : ""}${s.sync.reading ? " reading" : ""} http=${s.http.map((h) => `${h.kind[0]}${h.arrived ? "*" : ""}`).join("")} in=${s.inbox.length} t=${s.timers.map((t) => t.kind[0]).join("")}`;
  };
  console.log(tag, JSON.stringify(ev), "srv", JSON.stringify(sim.w.srv.units[u]), sim.w.srv.rev().slice(0, 4), "|", sim.w.screens.map(show).join(" | "));
}

interface Fail { inv: string; field: string; detail: string }
function judge(sim: Sim): Fail[] {
  const fails: Fail[] = [];
  const add = (inv: string, field: string, detail: string) => fails.push({ inv, field, detail });
  const units = sim.w.srv.units;
  for (const s of sim.w.screens) {
    if (!s.sync) continue;
    for (const u of INFO_UNITS) {
      if (JSON.stringify(wireOf(s.sync.screen, u)) !== JSON.stringify(units[u])) add("a-screen-diverged", u, `${s.id}=${JSON.stringify(wireOf(s.sync.screen, u))} server=${JSON.stringify(units[u])}`);
      if (s.sync.units[u].sending) add("f-stuck-sending", u, s.id);
    }
    if (s.timers.length) add("f-stuck-timer", "-", s.id);
    if (s.sync.reading) add("f-stuck-reading", "-", s.id);
    if (s.sync.composing) add("i-ime-stuck", "-", s.id);
  }
  const retained = new Set<string>();
  for (const s of sim.w.screens) for (const r of s.retained) for (const v of Object.values(r.changes)) for (const m of String(v).matchAll(TOKRE)) retained.add(m[0]);
  for (const [tok, t] of sim.tokens) {
    const n = countTok(serverText(units, t.f), tok);
    if (t.removedBy) {
      if (n > 0) {
        const rem = sim.w.screen(t.removedBy);
        if (rem?.retained.some((r) => t.f in r.changes)) { sim.deleteHeld++; continue; }
        add("c-deleted-came-back", t.f, `${tok} removed by ${t.removedBy}: ${JSON.stringify(serverText(units, t.f))}`);
      }
      continue;
    }
    if (n > 1) add("b-duplicated", t.f, `${tok} x${n}: ${JSON.stringify(serverText(units, t.f))}`);
    if (n === 0) {
      if (retained.has(tok)) sim.kept++;
      else add(t.by === "O" ? "b-lost-outside" : "b-lost", t.f, `${tok}: ${JSON.stringify(serverText(units, t.f))}`);
    }
  }
  if (sim.rollbacks) add("g-visible-rollback", "-", String(sim.rollbacks));
  if (sim.flicker) add("h-text-flicker", "-", String(sim.flicker));
  if (sim.imeBroken) add("i-ime-broken", "-", String(sim.imeBroken));
  if (sim.provDrift) add("k-provenance-drift", "-", String(sim.provDrift));
  if (sim.livelock) add("f-livelock", "-", "no fixed point within the cap");
  return fails;
}

interface Scenario { seed: number; ids: string[]; events: Ev[]; trace?: InfoUnit }
interface Outcome { fails: Fail[]; notices: number; leaves: number; refused: number; sim: Sim }

function runScenario(sc: Scenario): Outcome {
  const w = createWorld(INITIAL, sc.ids, { minutesTitle: NORM ? MINUTES_TITLE : null, participantLines: process.env.INFO_SIM_LINES === "1" });
  const sim: Sim = {
    w, tokens: new Map(INITIAL_TOKENS.map(([tok, f]) => [tok, { f, by: "I" }])), tokN: Object.fromEntries(sc.ids.map((id) => [id, 0])),
    trace: sc.trace, outN: 0, flicker: 0, imeBroken: 0, rollbacks: 0, provDrift: 0, livelock: false, kept: 0, deleteHeld: 0,
    seen: new Map(sc.ids.map((id) => [id, new Set<string>()])), gone: new Map(sc.ids.map((id) => [id, new Set<string>()])),
  };
  try {
    for (const ev of sc.events) {
      const ok = exec(sim, ev);
      checkRoll(sim);
      if (ok && sc.trace) traceLine(sim, "run", ev, sc.trace);
    }
    drain(sim, sc.seed);
    const fails = judge(sim);
    const notices = w.screens.reduce((n, s) => n + s.retained.filter((r) => r.kind === "overlap").length, 0);
    const leaves = w.screens.reduce((n, s) => n + s.retained.filter((r) => r.kind === "leave").length, 0);
    const refused = w.screens.reduce((n, s) => n + s.refused.length, 0);
    return { fails, notices, leaves, refused, sim };
  } catch (err) {
    return { fails: [{ inv: "exception", field: "-", detail: String((err as Error)?.stack ?? err) }], notices: 0, leaves: 0, refused: 0, sim };
  }
}

function genRandom(seed: number, oneField: boolean, hide = false): Scenario {
  const r = makeRng(seed * 7 + 13);
  const ids = r() < 0.5 ? ["A", "B"] : ["A", "B", "C"];
  const steps = 25 + Math.floor(r() * 70);
  const events: Ev[] = [];
  const openAt = new Map(ids.map((id) => [id, r() < 0.6 ? 0 : Math.floor(r() * steps * 0.4)]));
  const field = () => (oneField ? "title" : pick(r, TEXT));
  for (let i = 0; i < steps; i++) {
    for (const [id, at] of openAt) if (at === i) events.push({ k: "open", s: id, up: r() < 0.9 });
    if (NORM && r() < 0.08) events.push(r() < 0.5 ? { k: "nl", s: pick(r, ids) } : { k: "clear", s: pick(r, ids), f: pick(r, ["title", "participantsText"]) });
    if (r() < 0.08) events.push({ k: "lose", s: pick(r, ids), n: Math.floor(r() * 8) });
    const s = pick(r, ids);
    const x = r() * 44;
    if (x < 8) {
      const op = pick(r, OPS);
      events.push({ k: "edit", op, s, f: field(), n: Math.floor(r() * 97), m: Math.floor(r() * 97) });
      if (op === "imeStart" && r() < 0.7) events.push({ k: "edit", op: "imeEnd", s });
    } else if (x < 10) { const f = pick(r, Object.keys(CHOICES)); events.push({ k: "choose", s, f, v: pick(r, CHOICES[f as InfoField]!) }); }
    else if (x < 11) events.push({ k: "blur", s });
    else if (x < 19) events.push({ k: "s2c", s });
    else if (x < 24) events.push({ k: "arrive", s, n: Math.floor(r() * 8) });
    else if (x < 29) events.push({ k: "answer", s, n: Math.floor(r() * 8) });
    else if (x < 34) events.push({ k: "timer", s, n: Math.floor(r() * 8) });
    else if (x < 35) events.push({ k: "drop", s });
    else if (x < 36) events.push({ k: "hello", s });
    else if (x < 36.6) events.push({ k: "fail", s, n: Math.floor(r() * 8) });
    else if (x < 37.2) { events.push({ k: hide ? "hide" : "leave", s }); if (r() < 0.7) events.push({ k: "open", s, up: true }); }
    else if (x < 40) { events.push({ k: "drop", s }); events.push({ k: "hello", s }); }
    else if (r() < 0.6) events.push({ k: "outside", f: field() });
    else events.push({ k: "s2c", s });
  }
  return { seed, ids, events };
}

function genLagged(seed: number): Scenario {
  const r = makeRng(seed * 7 + 13);
  const ids = ["A", "B"];
  const events: Ev[] = [];
  const rounds = 4 + Math.floor(r() * 8);
  const opened = new Set<string>();
  const slow = () => { for (let i = 0, n = 2 + Math.floor(r() * 6); i < n; i++) events.push({ k: pick(r, ["s2c", "arrive", "answer", "timer"]), s: pick(r, ids), n: Math.floor(r() * 8) }); };
  for (let i = 0; i < rounds; i++) {
    const s = pick(r, ids);
    if (!opened.has(s)) { events.push({ k: "open", s, up: true }); opened.add(s); slow(); }
    for (let e = 0, n = 1 + Math.floor(r() * 3); e < n; e++) events.push({ k: "edit", op: pick(r, OPS.filter((o) => o !== "imeStart")), s, f: pick(r, TEXT), n: Math.floor(r() * 97), m: Math.floor(r() * 97) });
    events.push({ k: "timer", s });
    slow();
    if (r() < 0.25) { const o = ids.find((x) => x !== s)!; if (!opened.has(o)) { events.push({ k: "open", s: o, up: true }); opened.add(o); slow(); } }
    if (r() < 0.75) events.push({ k: "settle", n: i });
    if (r() < 0.15) { events.push({ k: "outside", f: pick(r, TEXT) }); if (r() < 0.5) events.push({ k: "settle", n: i + 100 }); }
  }
  return { seed, ids, events };
}

const PAIR_OPS = [...OPS.filter((o) => o !== "imeStart"), "ime"];
function genPair(a: string, b: string, k: number): Scenario {
  const seed = 100000 + PAIR_OPS.indexOf(a) * 1000 + PAIR_OPS.indexOf(b) * 40 + k;
  const r = makeRng(seed);
  const f = ["agenda", "participantsText", "title", "venue"][k % 4];
  const ed = (s: string, op: string): Ev => ({ k: "edit", op: op === "ime" ? "imeStart" : op, s, f, n: Math.floor(r() * 97), m: Math.floor(r() * 97) });
  const mid = () => Array.from({ length: Math.floor(r() * 5) }, (): Ev => ({ k: pick(r, ["s2c", "arrive", "answer", "timer"]), s: pick(r, ["A", "B"]), n: Math.floor(r() * 8) }));
  const lagged = k % 3 === 2;
  return { seed, ids: ["A", "B"], events: [{ k: "open", s: "A" }, { k: "open", s: "B" }, { k: "settle" }, ed("A", a), ...mid(), ...(lagged ? [{ k: "settle" }] : []), ed("B", b), ...mid()] };
}

interface Tally { reads: number; writes: number; runs: number; clean: number; notices: number; noticeRuns: number; leaves: number; refused: number; kept: number; deleteHeld: number; bySig: Record<string, number>; first: Record<string, { seed: number; detail: string }> }
function tally(name: string, scenarios: Iterable<Scenario>): Tally {
  const t: Tally = { reads: 0, writes: 0, runs: 0, clean: 0, notices: 0, noticeRuns: 0, leaves: 0, refused: 0, kept: 0, deleteHeld: 0, bySig: {}, first: {} };
  for (const sc of scenarios) {
    const res = runScenario(sc);
    t.runs++;
    t.reads += res.sim.w.stats.reads;
    t.writes += res.sim.w.stats.writes;
    t.notices += res.notices;
    t.noticeRuns += res.notices ? 1 : 0;
    t.leaves += res.leaves;
    t.refused += res.refused;
    t.kept += res.sim.kept;
    t.deleteHeld += res.sim.deleteHeld;
    if (!res.fails.length) { t.clean++; continue; }
    for (const sig of new Set(res.fails.map((f) => f.inv))) {
      t.bySig[sig] = (t.bySig[sig] ?? 0) + 1;
      t.first[sig] ??= { seed: sc.seed, detail: res.fails.find((f) => f.inv === sig)!.detail.slice(0, 300) };
    }
  }
  if (REPORT) console.log(`${name}: clean ${t.clean}/${t.runs} notices ${t.notices} (runs ${t.noticeRuns}) leaves ${t.leaves} keptOnlyInRetained ${t.kept} deleteHeld ${t.deleteHeld} refused ${t.refused} reads ${t.reads} writes ${t.writes} ${JSON.stringify(t.bySig)}${Object.keys(t.first).length ? ` first ${JSON.stringify(t.first)}` : ""}`);
  return t;
}
function* range<T>(from: number, n: number, make: (seed: number) => T) { for (let i = from; i < from + n; i++) yield make(i); }

const TRACE = process.env.INFO_SIM_TRACE;
if (TRACE) {
  test(`trace ${TRACE}`, () => {
    const [kind, seed, unit] = TRACE.split(":");
    const sc = kind === "lagged" ? genLagged(Number(seed)) : genRandom(Number(seed), kind === "onefield", kind === "hidden");
    const res = runScenario({ ...sc, trace: unit as InfoUnit });
    console.log(JSON.stringify(res.fails, null, 1));
  });
}

const clean = (t: Tally) => assert.deepEqual(t.bySig, {}, `failures ${JSON.stringify(t.first, null, 1)}`);

test("same seed twice gives the same outcome", () => {
  for (const seed of [3, 7, 21]) {
    const a = runScenario(genRandom(seed, false)), b = runScenario(genRandom(seed, false));
    assert.deepEqual(a.sim.w.srv.units, b.sim.w.srv.units, `seed ${seed}`);
    assert.deepEqual(a.fails, b.fails, `seed ${seed}`);
  }
});

test(`random interleavings, ${RUNS} runs from ${START}`, () => clean(tally("random", range(START, RUNS, (seed) => genRandom(seed, false)))));

test(`hidden and returned pages, ${HIDDEN} runs from ${START}`, () => clean(tally("hidden", range(START, HIDDEN, (seed) => genRandom(seed, false, true)))));

test(`one field, ${ONEFIELD} runs`, () => clean(tally("onefield", range(START, ONEFIELD, (seed) => genRandom(seed, true)))));

test(`lagged edits of each other's text, ${LAGGED} runs from ${LAGGED_START}`, () => clean(tally("lagged", range(LAGGED_START, LAGGED, genLagged))));

test(`pairs of edit shapes, ${PAIR_OPS.length}x${PAIR_OPS.length}x${PAIRS_PER}`, () => {
  const all = function* () { for (const a of PAIR_OPS) for (const b of PAIR_OPS) for (let k = 0; k < PAIRS_PER; k++) yield genPair(a, b, k); };
  const t = tally("pairs", all());
  clean(t);
  assert.ok(t.noticeRuns > 0, "some pairs overlap and go to the retention notice");
});
