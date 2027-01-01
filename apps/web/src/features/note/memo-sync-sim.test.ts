import assert from "node:assert/strict";
import { describe, it, test } from "node:test";
import { diffSplice } from "../workspace/coedit-core.ts";
import { MARK, Rng, createBench, createMemoWorld, markersOf, type Bench, type BenchScreen, type Composing, type MemoWorld } from "./memo-sync-fake.ts";
import type { MemoOp } from "./memo-sync.ts";
import type { Splice } from "./text-merge.ts";

const FULL = process.env.MEMO_SIM_FULL === "1";
const REPORT = process.env.MEMO_SIM_REPORT === "1" || FULL;
const TRACE = process.env.MEMO_SIM_TRACE;

const FILLER = ["예산", "검토", "일정", "합의", "자료", "보고", "다음", "회의", "결정", "확인", "담당", "수정"];
const TEXT_KINDS = ["append", "mid", "front", "delChar", "delWord", "delRange", "replaceRange", "pasteMulti", "pasteOver",
  "cutMove", "replaceAll", "clearAll", "whitespace", "trailing", "emoji", "repeat", "korean"];
const INSERT_KINDS = ["append", "mid", "front", "pasteMulti", "whitespace", "trailing", "emoji", "repeat", "korean"];
const REMOVE_KINDS = ["delChar", "delWord", "delRange", "replaceRange", "pasteOver", "cutMove", "replaceAll", "clearAll"];

function boundaries(text: string): number[] {
  const inside = new Set<number>();
  for (const m of text.matchAll(MARK)) for (let i = m.index! + 1; i < m.index! + m[0].length; i++) inside.add(i);
  const out: number[] = [];
  for (let i = 0; i <= text.length; i++) {
    if (inside.has(i)) continue;
    const c = text.charCodeAt(i);
    if (i > 0 && i < text.length && c >= 0xdc00 && c <= 0xdfff) continue;
    out.push(i);
  }
  return out;
}
function inMarker(text: string, i: number) {
  for (const m of text.matchAll(MARK)) if (i > m.index! && i < m.index! + m[0].length) return true;
  return false;
}
interface TextEdit { kind: string; steps: string[]; inserted: string[]; removed: string[]; compose?: boolean }

function makeEdit(rng: Rng, text: string, kind: string, mint: () => string, perKey: boolean): TextEdit {
  const bs = boundaries(text);
  const pos = () => rng.pick(bs);
  const range = (): [number, number] => { const a = pos(), b = pos(); return a <= b ? [a, b] : [b, a]; };
  const word = () => rng.pick(FILLER);
  const typed = (at: number, ins: string, removeTo = at): TextEdit => {
    const head = text.slice(0, at), tail = text.slice(removeTo);
    const removed = markersOf(text.slice(at, removeTo));
    const m = markersOf(ins);
    const steps: string[] = [];
    if (removeTo > at) steps.push(head + tail);
    if (perKey) {
      let acc = "";
      for (const p of ins.split(/(\[[A-Z]\d{3}\])/).filter(Boolean)) {
        if (/^\[[A-Z]\d{3}\]$/.test(p)) { acc += p; steps.push(head + acc + tail); continue; }
        for (const ch of Array.from(p)) { acc += ch; steps.push(head + acc + tail); }
      }
    } else steps.push(head + ins + tail);
    return { kind, steps: steps.length ? steps : [text], inserted: m, removed };
  };
  switch (kind) {
    case "append": return typed(text.length, ` ${word()}${mint()}`);
    case "mid": return typed(pos(), `${word()}${mint()}`);
    case "front": return typed(0, `${word()}${mint()} `);
    case "korean": { const e = typed(pos(), `${word()}${mint()}`); e.compose = true; return e; }
    case "emoji": return typed(pos(), `👍${mint()}`);
    case "repeat": return typed(pos(), `${rng.pick(["ㅋㅋㅋ", "---", "001]", "[[", "회의 회의"])}${mint()}`);
    case "pasteMulti": return typed(pos(), `${word()}${mint()}\n${word()} ${word()}${mint()}\n${word()}`);
    case "whitespace": return typed(pos(), rng.pick(["\n\n", "  ", "\n"]));
    case "trailing": return typed(text.length, rng.pick(["   ", " \n", "\t"]));
    case "delChar": {
      const inMark = new Set<number>();
      for (const m of text.matchAll(MARK)) for (let i = m.index!; i < m.index! + m[0].length; i++) inMark.add(i);
      const cand: number[] = [];
      for (let i = 0; i < text.length; i++) {
        const c = text.charCodeAt(i);
        if (!inMark.has(i) && !(c >= 0xdc00 && c <= 0xdfff) && !(c >= 0xd800 && c <= 0xdbff)) cand.push(i);
      }
      if (!cand.length) return typed(text.length, "");
      const i = rng.chance(0.5) ? cand[cand.length - 1] : rng.pick(cand);
      return { kind, steps: [text.slice(0, i) + text.slice(i + 1)], inserted: [], removed: [] };
    }
    case "delWord": {
      const words = [...text.matchAll(/[가-힣ㅋ-]+/g)].filter((m) => !inMarker(text, m.index!));
      if (!words.length) return typed(text.length, "");
      const m = rng.pick(words);
      return { kind, steps: [text.slice(0, m.index!) + text.slice(m.index! + m[0].length)], inserted: [], removed: [] };
    }
    case "delRange": { const [a, b] = range(); return { kind, steps: [text.slice(0, a) + text.slice(b)], inserted: [], removed: markersOf(text.slice(a, b)) }; }
    case "replaceRange": { const [a, b] = range(); return typed(a, `${word()}${mint()}`, b); }
    case "pasteOver": { const [a, b] = range(); const e = typed(a, `${word()}${mint()}\n${word()}${mint()}`, b); e.steps = [e.steps.at(-1)!]; return e; }
    case "cutMove": {
      const [a, b] = range();
      const cut = text.slice(a, b), rest = text.slice(0, a) + text.slice(b);
      const at2 = rng.pick(boundaries(rest));
      return { kind, steps: [rest, rest.slice(0, at2) + cut + rest.slice(at2)], inserted: [], removed: [] };
    }
    case "replaceAll": return typed(0, `${word()} ${word()}${mint()}`, text.length);
    case "clearAll": return { kind, steps: [""], inserted: [], removed: markersOf(text) };
  }
  throw new Error("unknown kind " + kind);
}
const minter = (prefix: string) => { let n = 0; return () => `[${prefix}${String(++n).padStart(3, "0")}]`; };

function mapPos(from: string, to: string, i: number, right = false): number {
  if (from === to) return i;
  const { index, remove, insert } = diffSplice(from, to);
  if (i < index || (i === index && !right)) return i;
  if (i >= index + remove) return i - remove + insert.length;
  return index + insert.length;
}
function snapOut(text: string, i: number, toEnd: boolean): number {
  for (const m of text.matchAll(MARK)) { const a = m.index!, b = a + m[0].length; if (i > a && i < b) return toEnd ? b : a; }
  const c = text.charCodeAt(i);
  if (i > 0 && i < text.length && c >= 0xdc00 && c <= 0xdfff) return toEnd ? i + 1 : i - 1;
  return i;
}
const stepsToSplices = (start: string, steps: string[]) => {
  const out: Splice[] = [];
  let prev = start;
  for (const s of steps) { out.push(diffSplice(prev, s)); prev = s; }
  return out;
};

type Structure = "none" | "data" | "ui";
interface Cfg { name: string; peers: string[]; realistic: boolean; lose: number; duration: number; lines?: number; incidents: string[]; startOffline?: boolean; lat: number; lock: boolean; structure: Structure }

export interface RunResult {
  seed: number; typed: number; lost: string[]; lostOld: string[]; lostStrict: string[]; intentBack: number; retainedOnly: number; dup: number; resurrected: number; converged: boolean; conv: Record<string, boolean>;
  notices: string[]; bursts: number; sameLine: number; sameLineNotice: number; otherNotice: number; lineEntries: number; blocked: number;
  keys: number; errors: string[]; moveEnds: Record<string, number>; server: string; trace: string[];
}

function runSeed(seed: number, cfg: Cfg): RunResult {
  const rng = new Rng(seed);
  const mint: Record<string, () => string> = { A: minter("A"), B: minter("B"), C: minter("C"), I: minter("I") };
  const nLines = cfg.lines ?? 6;
  const initLines: [string, string][] = Array.from({ length: nLines }, (_, i) => [`L${i}`, `초기 ${i}번 줄 ${mint.I()} 내용 ${mint.I()}`]);
  const world: MemoWorld = createMemoWorld(rng, { lat: cfg.lat, lose: cfg.lose, initLines, startOffline: cfg.startOffline, lock: cfg.lock });
  const W = world.clock;
  for (const [, t] of initLines) world.ledger.addSaved(markersOf(t));
  const st = { bursts: 0, sameLine: 0, sameLineNotice: 0, otherNotice: 0, keys: 0, blocked: 0, lineEntries: 0, entries: [] as { cid: string; lineId: string; t: number; same: boolean }[] };
  const lastTouch = new Map<string, { by: string; t: number }>();
  const activeBurst = new Map<string, string>();
  const curLine = new Map<string, string>();
  const otherId = (cid: string) => (cid === "A" ? "B" : "A");
  const later = (ms: number, fn: () => void) => W.at(W.now + ms, fn);

  function waitForLock(cid: string, line: string | null, cb: (waited: boolean) => void) {
    if (line === null) return cb(false);
    const entered = curLine.get(cid) !== line;
    curLine.set(cid, line);
    if (entered) st.lineEntries++;
    const t0 = W.now;
    const begin = () => {
      if (cfg.lock && entered && world.lockedFor(cid, line) && W.now - t0 < 20000) return later(100, begin);
      const waited = W.now > t0;
      if (waited) st.blocked++;
      cb(waited);
    };
    begin();
  }

  function doBurst(cid: string, endAt: number, realistic: boolean, done: () => void) {
    const c = world.client(cid);
    if (!c.online()) return done();
    const lines = c.lines();
    if (!lines.length) return done();
    const other = [...activeBurst.entries()].find(([k]) => k !== cid)?.[1]
      ?? [...lastTouch.entries()].filter(([, v]) => v.by !== cid).sort((a, b) => b[1].t - a[1].t)[0]?.[0];
    let lineId: string;
    if (realistic) {
      if (other && lines.some((l) => l.id === other) && rng.chance(0.15)) lineId = other;
      else {
        const mine = curLine.get(cid);
        const free = lines.filter((l) => { const lt = lastTouch.get(l.id); return l.id !== other && !(lt && lt.by !== cid && W.now - lt.t < 3000) && activeBurst.get(otherId(cid)) !== l.id; });
        lineId = mine && free.some((l) => l.id === mine) && rng.chance(0.6) ? mine : (free.length ? rng.pick(free).id : rng.pick(lines).id);
      }
    } else lineId = rng.chance(0.3) && other && lines.some((l) => l.id === other) ? other : rng.pick(lines).id;
    if (!realistic && rng.chance(cfg.structure === "none" ? 0 : 0.18)) return structural(cid, lineId, done);
    waitForLock(cid, lineId, () => type(cid, lineId, endAt, realistic, done));
  }

  function type(cid: string, lineId: string, _endAt: number, realistic: boolean, done: () => void) {
    const c = world.client(cid);
    const lt = lastTouch.get(lineId);
    const same = [...activeBurst.entries()].some(([k, v]) => k !== cid && v === lineId) || (!!lt && lt.by !== cid && W.now - lt.t < 3000);
    st.entries.push({ cid, lineId, t: W.now, same });
    st.bursts++;
    if (same) st.sameLine++;
    const text0 = c.online() ? c.lines().find((l) => l.id === lineId)?.text : undefined;
    if (text0 === undefined) return done();
    const kind = realistic ? (rng.chance(0.7) ? rng.pick(INSERT_KINDS) : rng.pick(REMOVE_KINDS)) : rng.pick(TEXT_KINDS);
    const e = makeEdit(rng, text0, kind, mint[cid], realistic);
    let planned = text0;
    const splices = stepsToSplices(text0, e.steps);
    activeBurst.set(cid, lineId);
    const gap = realistic ? () => 120 + rng.f() * 100 : () => 30 + rng.f() * 150;
    const finish = () => { activeBurst.delete(cid); done(); };
    let k = 0;
    const key = () => {
      if (k >= splices.length || !c.online()) return finish();
      const cur = c.lines().find((l) => l.id === lineId)?.text;
      if (cur === undefined) return finish();
      const sp = splices[k];
      const a = snapOut(cur, mapPos(planned, cur, sp.index), false);
      let b = snapOut(cur, mapPos(planned, cur, sp.index + sp.remove, true), true);
      if (b < a || sp.remove === 0) b = a;
      world.ledger.addDeleted(markersOf(cur.slice(a, b)));
      world.ledger.addTyped(cid, markersOf(sp.insert).filter((m) => e.inserted.includes(m)));
      const next = cur.slice(0, a) + sp.insert + cur.slice(b);
      const exact = { index: a, remove: b - a, insert: sp.insert };
      if (e.compose && splices.length === 1) { c.setText(lineId, cur, "begin", { index: a, remove: 0, insert: "" }); c.setText(lineId, next, "end", exact); }
      else c.setText(lineId, next, e.compose ? ((k === 0 ? "begin" : k === splices.length - 1 ? "end" : "mid") as Composing) : undefined, exact);
      st.keys++;
      planned = e.steps[k];
      k++;
      lastTouch.set(lineId, { by: cid, t: W.now });
      later(gap(), key);
    };
    key();
  }

  function structural(cid: string, lineId: string, done: () => void) {
    const c = world.client(cid);
    const lines = c.lines();
    const i = lines.findIndex((l) => l.id === lineId);
    const ui = cfg.structure === "ui";
    const op = rng.pick(["enter", "enter", "removeEmpty", "split", "mergeUp", "blockDelete", "reorder", ...(ui ? [] : ["meta"])]);
    lastTouch.set(lineId, { by: cid, t: W.now });
    const textOf = (id: string): string | undefined => c.lines().find((l) => l.id === id)?.text;
    type Step = [string | null | (() => string | null), (waited: boolean) => void];
    const seq = (steps: Step[], end = done) => {
      const go = (j: number) => {
        if (j >= steps.length || !c.online()) return end();
        const [tg, fn] = steps[j];
        waitForLock(cid, typeof tg === "function" ? tg() : tg, (waited) => {
          if (!c.online()) return end();
          fn(waited);
          later(150 + rng.f() * 100, () => go(j + 1));
        });
      };
      go(0);
    };
    const once = (line: string, fn: () => void) => waitForLock(cid, line, () => { if (c.online()) fn(); done(); });
    if (op === "enter") {
      let nid: string | null = null;
      return seq([[lineId, () => { nid = c.enter(lineId); }], [() => nid, () => { if (!nid) return; const ins = `새 줄 ${mint[cid]()}`; world.ledger.addTyped(cid, markersOf(ins)); c.setText(nid, ins); lastTouch.set(nid, { by: cid, t: W.now }); }]]);
    }
    if (op === "removeEmpty") { const empty = lines.find((l) => !l.text.trim()); if (!empty) return done(); return once(empty.id, () => c.removeEmpty(empty.id)); }
    if (!ui) {
      return once(lineId, () => {
        const now = c.lines(), j = now.findIndex((l) => l.id === lineId);
        if (j < 0) return;
        if (op === "split") {
          const t = now[j].text, at = snapOut(t, rng.pick(boundaries(t)), false), tail = t.slice(at);
          c.clip("cut", lineId, tail);
          c.setText(lineId, t.slice(0, at), undefined, { index: at, remove: t.length - at, insert: "" });
          const nid = c.enter(lineId);
          if (!nid) return;
          c.setText(nid, tail);
          c.pasted(nid, tail);
          return;
        }
        rng.int(0, Math.max(0, lines.length - 1));
        if (op === "blockDelete") {
          for (const l of now.slice(j, j + 2)) { world.ledger.addDeleted(markersOf(l.text)); c.setText(l.id, ""); c.removeEmpty(l.id); }
          return;
        }
        if (op === "mergeUp" && j > 0) {
          const prev = now[j - 1], moved = now[j].text;
          c.clip("cut", lineId, moved);
          c.setText(lineId, "");
          c.setText(prev.id, prev.text + moved, undefined, { index: prev.text.length, remove: 0, insert: moved });
          c.pasted(prev.id, moved);
          c.removeEmpty(lineId);
        }
      });
    }
    const t = lines[i].text;
    if (op === "mergeUp" && i > 0) {
      const prev = lines[i - 1];
      let moved: string | undefined;
      return seq([
        [prev.id, () => { moved = textOf(lineId); if (moved !== undefined) { c.clip("copy", lineId, moved); c.setText(prev.id, (textOf(prev.id) ?? "") + " " + moved); c.pasted(prev.id, moved); } }],
        [lineId, (waited) => {
          if (moved === undefined) return;
          const cur = textOf(lineId);
          if (cur === undefined) return;
          const mv = markersOf(moved);
          if (!waited) { world.ledger.addIntent(markersOf(cur), mv); return c.setText(lineId, ""); }
          if (cur.includes(moved)) { world.ledger.addIntent(mv, mv); c.setText(lineId, cur.replace(moved, "")); }
        }],
        [lineId, () => { if (moved !== undefined) c.removeEmpty(lineId); }],
      ]);
    }
    if (op === "split" || op === "reorder") {
      const cutAt = op === "split" ? snapOut(t, rng.pick(boundaries(t)), false) : 0;
      let nid: string | null = null, tail: string | undefined, pasted = false;
      const end = () => {
        if (tail !== undefined && !pasted) world.ledger.addIntent(markersOf(tail));
        done();
      };
      return seq([
        [lineId, () => { const cur = textOf(lineId); if (cur === undefined) return; const a = cur === t ? cutAt : snapOut(cur, mapPos(t, cur, cutAt), false); tail = cur.slice(a); c.clip("cut", lineId, tail); c.setText(lineId, cur.slice(0, a)); }],
        [() => (op === "reorder" ? rng.pick(c.lines()).id : lineId), () => { if (tail === undefined) return; nid = c.enter(op === "reorder" ? curLine.get(cid)! : lineId); }],
        [() => nid, () => { if (nid && tail !== undefined) { c.setText(nid, tail); c.pasted(nid, tail); pasted = true; } }],
        [op === "reorder" ? lineId : null, () => { if (op === "reorder" && tail !== undefined) c.removeEmpty(lineId); }],
      ], end);
    }
    if (op === "blockDelete") {
      const steps: Step[] = [];
      for (const l of lines.slice(i, i + 2)) steps.push([l.id, () => { const cur = c.lines().find((x) => x.id === l.id); if (cur) { world.ledger.addDeleted(markersOf(cur.text)); c.setText(l.id, ""); } }], [l.id, () => c.removeEmpty(l.id)]);
      return seq(steps);
    }
    done();
  }

  function typist(cid: string, until: number, realistic: boolean) {
    const next = () => { if (W.now >= until) return; doBurst(cid, until, realistic, after); };
    const after = () => later(realistic ? rng.logn(2100) : rng.logn(500), next);
    later(rng.f() * 800, next);
  }

  function scheduleIncident(name: string, T: number) {
    const t = 1000 + rng.f() * (T - 4000);
    const who = "A";
    if (name === "offline") { W.at(t, () => world.disconnect(who)); W.at(t + 1500 + rng.f() * 5000, () => world.connect(who)); }
    else if (name === "offlineFromStart") W.at(1500 + rng.f() * 6000, () => world.connect(who));
    else if (name === "restart") W.at(t, () => world.restartServer(500 + rng.f() * 2500));
    else if (name === "restore") W.at(t, () => world.trashAndRestore(800 + rng.f() * 2500));
    else if (name === "pagehide") { W.at(t, () => world.closeSubject()); W.at(t + 1000 + rng.f() * 4000, () => world.reopenSubject()); }
    else if (name === "staleDraft") {
      W.at(t, () => { world.disconnect(who); world.setHttp(who, false); });
      W.at(t + 1500 + rng.f() * 1500, () => world.closeSubject());
      W.at(t + 4000 + rng.f() * 3000, () => world.reopenSubject());
    } else if (name === "joinWindow") { W.at(t, () => world.closeSubject()); W.at(t + 300, () => world.reopenSubject()); }
  }

  const ids = ["A", ...cfg.peers];
  const T = cfg.duration;
  world.start(cfg.peers);
  W.run(W.now + 1);
  for (const id of ids) typist(id, T, cfg.realistic);
  for (const inc of cfg.incidents) scheduleIncident(inc, T);
  W.run(T + 3000);
  W.run(W.now + 500);
  for (const id of ids) { world.setHttp(id, true); const p = world.pages.get(id); if (p && !p.closed && !p.sockUp) world.connect(id); }
  if (world.pages.get("A")?.closed) world.reopenSubject();
  W.run(W.now + 30000);

  const server = world.serverWire();
  const verdict = world.ledger.judge(server.map((b) => b.text).join("\n"));
  const conv: Record<string, boolean> = {};
  for (const id of ids) conv[id] = JSON.stringify(world.clientWire(id).map((b) => [b.id, b.text])) === JSON.stringify(server.map((b) => [b.id, b.text]));
  for (const e of st.entries) {
    const n = world.ledger.notices.find((x) => x.who === e.cid && x.t >= e.t && x.t <= e.t + 6000 && (x.line === undefined || x.line === e.lineId));
    if (n) { if (e.same) st.sameLineNotice++; else st.otherNotice++; }
  }
  return {
    seed, typed: verdict.typed, lost: verdict.lost, lostOld: verdict.lostOld, lostStrict: verdict.lostStrict, intentBack: verdict.intentBack.length, retainedOnly: verdict.retainedOnly.length, dup: verdict.dup.length, resurrected: verdict.resurrected.length,
    converged: Object.values(conv).every(Boolean), conv, notices: world.ledger.notices.map((n) => n.kind),
    bursts: st.bursts, sameLine: st.sameLine, sameLineNotice: st.sameLineNotice, otherNotice: st.otherNotice, lineEntries: st.lineEntries, blocked: st.blocked,
    keys: st.keys, errors: W.errors.slice(0, 3), moveEnds: world.stats.moveEnds, server: JSON.stringify(server), trace: world.trace,
  };
}

const BASE: Record<string, Omit<Cfg, "name" | "lat" | "lock" | "structure">> = {
  realistic: { peers: ["B"], realistic: true, lose: 0, duration: 120000, lines: 12, incidents: [] },
  random: { peers: ["B", "C"], realistic: false, lose: 0.05, duration: 20000, incidents: ["offline", "restart"] },
};
const INCIDENTS = ["joinWindow", "offline", "offlineFromStart", "pagehide", "restart", "restore", "staleDraft"];
const incident = (name: string): Omit<Cfg, "name" | "lat" | "lock" | "structure"> => ({ peers: ["B"], realistic: false, lose: 0, duration: 15000, incidents: [name], startOffline: name === "offlineFromStart" });

interface Suite { cfg: Cfg; seeds: number[] }
const seeds = (from: number, n: number) => Array.from({ length: n }, (_, i) => from + i);
const suite = (name: string, base: Omit<Cfg, "name" | "lat" | "lock" | "structure">, lat: number, structure: Structure, s: number[], lock = true): Suite =>
  ({ cfg: { ...base, name: `${name}${lock ? "" : " lock-off"} ${structure} ${lat}ms`, lat, lock, structure }, seeds: s });

function defaultSuites(): Suite[] {
  const out: Suite[] = [];
  for (const lat of [100, 200]) out.push(suite("realistic", BASE.realistic, lat, "none", seeds(1, 10)));
  for (const lat of [100, 200]) out.push(suite("random", BASE.random, lat, "ui", seeds(1, 20)));
  for (const lat of [100, 200]) for (const name of INCIDENTS) out.push(suite(`incident ${name}`, incident(name), lat, "ui", seeds(1, 2)));
  return out;
}

function fullSuites(): Suite[] {
  const out: Suite[] = [];
  for (const lock of [true, false]) for (const lat of [100, 200]) {
    out.push(suite("realistic", BASE.realistic, lat, "none", seeds(1, 60), lock));
    for (const structure of ["data", "ui"] as const) out.push(suite("random", BASE.random, lat, structure, seeds(1, lock ? 300 : 30), lock));
    for (const name of INCIDENTS) for (const structure of ["none", "data", "ui"] as const) out.push(suite(`incident ${name}`, incident(name), lat, structure, seeds(1, lock ? 100 : 12), lock));
  }
  return out;
}

interface Tally { runs: number; typed: number; lostRuns: number; lost: number; lostOld: number; lostStrict: number; strictSeeds: number[]; intentBack: number; nonConverged: number; errorRuns: number; notices: Record<string, number>; sameLine: number; sameLineNotice: number; lineEntries: number; blocked: number; moveEnds: Record<string, number>; failures: { seed: number; lost: string[]; conv: Record<string, boolean>; errors: string[]; trace: string[] }[] }

function tally(sw: Suite): Tally {
  const t: Tally = { runs: 0, typed: 0, lostRuns: 0, lost: 0, lostOld: 0, lostStrict: 0, strictSeeds: [], intentBack: 0, nonConverged: 0, errorRuns: 0, notices: {}, sameLine: 0, sameLineNotice: 0, lineEntries: 0, blocked: 0, moveEnds: {}, failures: [] };
  for (const seed of sw.seeds) {
    const r = runSeed(seed, sw.cfg);
    t.runs++;
    t.typed += r.typed;
    t.lost += r.lost.length;
    if (r.lost.length) t.lostRuns++;
    t.lostOld += r.lostOld.length;
    t.lostStrict += r.lostStrict.length;
    if (r.lostStrict.length) t.strictSeeds.push(seed);
    t.intentBack += r.intentBack;
    if (!r.converged) t.nonConverged++;
    if (r.errors.length) t.errorRuns++;
    for (const k of r.notices) t.notices[k] = (t.notices[k] ?? 0) + 1;
    for (const [k, v] of Object.entries(r.moveEnds)) t.moveEnds[k] = (t.moveEnds[k] ?? 0) + v;
    t.sameLine += r.sameLine;
    t.sameLineNotice += r.sameLineNotice;
    t.lineEntries += r.lineEntries;
    t.blocked += r.blocked;
    if (r.lost.length || !r.converged || r.errors.length) {
      const marks = r.lost.slice(0, 3);
      t.failures.push({ seed, lost: r.lost, conv: r.conv, errors: r.errors.map((e) => e.slice(0, 300)), trace: r.trace.filter((x) => marks.some((m) => x.includes(m)) || /NOTICE|move |GET|disconnect/.test(x)).slice(-25) });
    }
  }
  if (REPORT) {
    const { failures, ...rest } = t;
    console.log(`SIM ${sw.cfg.name}: ${JSON.stringify(rest)}`);
    for (const f of failures) console.log(`  FAIL seed ${f.seed} lost=${JSON.stringify(f.lost)} conv=${JSON.stringify(f.conv)} errors=${JSON.stringify(f.errors)}\n    ${f.trace.join("\n    ")}`);
  }
  return t;
}

function check(sw: Suite, t: Tally) {
  assert.deepEqual(t.failures.map((f) => ({ seed: f.seed, lost: f.lost, conv: f.conv, errors: f.errors })), [], `${sw.cfg.name}: loss, divergence or errors`);
}

if (TRACE) {
  test(`trace ${TRACE}`, () => {
    const [name, seed] = TRACE.split("#");
    const sw = [...defaultSuites(), ...fullSuites()].find((s) => s.cfg.name === name)!;
    const r = runSeed(Number(seed), sw.cfg);
    console.log(r.trace.join("\n"));
    console.log(JSON.stringify({ lost: r.lost, lostStrict: r.lostStrict, intentBack: r.intentBack, conv: r.conv, errors: r.errors }));
  });
}

test("same seed twice gives the same outcome", () => {
  for (const sw of [suite("random", BASE.random, 200, "ui", [3]), suite("incident restore", incident("restore"), 100, "ui", [5])]) {
    const a = runSeed(sw.seeds[0], sw.cfg), b = runSeed(sw.seeds[0], sw.cfg);
    assert.deepEqual({ ...a, trace: [] }, { ...b, trace: [] });
    assert.deepEqual(a.trace, b.trace);
  }
});

for (const sw of FULL ? fullSuites() : defaultSuites()) {
  test(`${sw.cfg.name}, ${sw.seeds.length} seeds`, () => check(sw, tally(sw)));
}

const input = (b: Bench, s: BenchScreen, id: string, text: string) => b.step(s, { t: "input", id, text });
const enter = (b: Bench, s: BenchScreen, after: string) => b.step(s, { t: "enter", after }).focus!;
const remove = (b: Bench, s: BenchScreen, id: string) => b.step(s, { t: "remove", id });
const clip = (b: Bench, s: BenchScreen, kind: "cut" | "copy", id: string, text: string) => b.step(s, { t: "clip", kind, id, text });
const paste = (b: Bench, s: BenchScreen, id: string, text: string) => b.step(s, { t: "paste", id, text });
const kinds = (s: BenchScreen) => s.notices.map((n) => n.kind);
const opsOf = (s: BenchScreen): MemoOp[] => s.outbox.flatMap((p) => p.body.memo_lines);
function converged(b: Bench) {
  for (const s of b.screens) if (!s.sync.closed) assert.deepEqual(b.texts(s), b.serverTexts(), `${s.id} matches the server`);
}

describe("memo move regressions", () => {
  it("closing between cut and paste sends the cut line as a deletion and keeps no cut text", () => {
    const b = createBench([["L0", "head [I001] tail [I002]"]]);
    const a = b.open("A");
    clip(b, a, "cut", "L0", " tail [I002]");
    input(b, a, "L0", "head [I001]");
    b.step(a, { t: "leave" });
    assert.deepEqual(opsOf(a).map((o) => [o.op, o.id, o.group ?? null]), [["put", "L0", null]]);
    assert.ok(a.outbox.every((p) => p.keepalive));
    assert.ok(![...a.kept.keys()].some((k) => k.endsWith(":moved")), "the cut text is not kept on the device");
    b.answer(b.arrive(a));
    const again = b.open("A", a.kept);
    assert.deepEqual(kinds(again), [], "reopening is silent");
    assert.equal(again.kept.size, 0);
    assert.deepEqual(b.serverTexts(), [["L0", "head [I001]"]]);
  });

  it("a group whose source was changed inside the cut range is refused whole and undone", () => {
    const b = createBench([["L0", "alpha [I001] beta [I002]"]]);
    const a = b.open("A"), o = b.open("B");
    input(b, o, "L0", "alpha [I001] BETA [B001] [I002]");
    b.flush(o);
    b.answer(b.arrive(o));
    clip(b, a, "cut", "L0", " beta [I002]");
    input(b, a, "L0", "alpha [I001]");
    const n = enter(b, a, "L0");
    input(b, a, n, " beta [I002]");
    paste(b, a, n, " beta [I002]");
    b.flush(a);
    assert.equal(new Set(opsOf(a).map((x) => x.group)).size, 1, "one group");
    b.answer(b.arrive(a));
    assert.ok(kinds(a).includes("move-refused"));
    assert.ok(a.notices.some((x) => x.text.includes("[I002]")), "the moved text goes to the notice");
    assert.equal(a.sync.lines.has(n), false, "the unsaved destination leaves the screen");
    b.settle();
    converged(b);
    assert.deepEqual(b.serverTexts(), [["L0", "alpha [I001] BETA [B001] [I002]"]]);
  });

  it("a pasted line cut again before it was saved goes with the first move in one group", () => {
    const b = createBench([["L0", "one [I001] two [I002]"]]);
    const a = b.open("A");
    clip(b, a, "cut", "L0", " two [I002]");
    input(b, a, "L0", "one [I001]");
    const n1 = enter(b, a, "L0");
    input(b, a, n1, " two [I002]");
    paste(b, a, n1, " two [I002]");
    clip(b, a, "cut", n1, " two [I002]");
    input(b, a, n1, "");
    const n2 = enter(b, a, n1);
    input(b, a, n2, " two [I002]");
    paste(b, a, n2, " two [I002]");
    b.flush(a);
    assert.equal(a.outbox.length, 1);
    const ops = opsOf(a);
    assert.deepEqual(ops.map((o) => o.id).sort(), ["L0", n2].sort());
    assert.equal(new Set(ops.map((o) => o.group)).size, 1);
    b.settle();
    converged(b);
    assert.deepEqual(b.serverTexts(), [["L0", "one [I001]"], [n2, " two [I002]"]]);
    assert.deepEqual(kinds(a), []);
  });

  it("a move canceled while its source write is in flight brings the source back after the answer", () => {
    const b = createBench([["L0", "zero [I001] z"], ["L1", "keep [I003]"]]);
    const a = b.open("A"), o = b.open("B");
    input(b, a, "L1", "keep [I003] more");
    b.flush(a);
    const inFlight = b.arrive(a);
    clip(b, a, "cut", "L1", "keep [I003] more");
    input(b, a, "L1", "");
    remove(b, a, "L1");
    input(b, a, "L0", "zero [I001] zkeep [I003] more");
    paste(b, a, "L0", "keep [I003] more");
    input(b, o, "L0", "zero [I001] y [B001]");
    b.flush(o);
    b.answer(b.arrive(o));
    b.deliver(a);
    assert.ok(kinds(a).includes("move-refused"));
    b.answer(inFlight);
    assert.equal(b.text(a, "L1"), "keep [I003] more", "the source line is back");
    b.settle();
    converged(b);
    assert.deepEqual(b.serverTexts(), [["L0", "zero [I001] y [B001]"], ["L1", "keep [I003] more"]]);
  });

  it("clearing a copied line holding someone's newer text is a plain edit", () => {
    const b = createBench([["L0", "src [I001]"], ["L1", "dst"]]);
    const a = b.open("A"), o = b.open("B");
    clip(b, a, "copy", "L0", "src [I001]");
    input(b, a, "L1", "dst src [I001]");
    paste(b, a, "L1", "src [I001]");
    b.settle();
    input(b, o, "L0", "src [I001] seen [B001]");
    b.flush(o);
    b.answer(b.arrive(o));
    b.deliver(a);
    input(b, a, "L0", "");
    input(b, o, "L0", "src [I001] seen [B001] unseen [B002]");
    b.flush(o);
    b.answer(b.arrive(o));
    b.settle();
    converged(b);
    assert.deepEqual(b.serverTexts().find(([id]) => id === "L0"), ["L0", "src [I001] seen [B001] unseen [B002]"], "text A had not seen stays");
    assert.deepEqual(kinds(a), ["overlap"], "A's clear is put aside like any overlapping edit, not reverted by a move rule");
  });

  it("clearing a copied line whose text A saw saves the clear", () => {
    const b = createBench([["L0", "src [I001]"], ["L1", "dst"]]);
    const a = b.open("A"), o = b.open("B");
    clip(b, a, "copy", "L0", "src [I001]");
    input(b, a, "L1", "dst src [I001]");
    paste(b, a, "L1", "src [I001]");
    b.settle();
    input(b, o, "L0", "src [I001] seen [B001]");
    b.flush(o);
    b.answer(b.arrive(o));
    b.deliver(a);
    input(b, a, "L0", "");
    b.settle();
    converged(b);
    assert.deepEqual(b.serverTexts(), [["L1", "dst src [I001]"]]);
    assert.deepEqual(kinds(a), []);
  });

  for (const how of ["timeout", "clipboard replaced", "page closed"] as const) {
    it(`an unpasted cut is saved as a deletion (${how}), merged with an edit outside the cut`, () => {
      const b = createBench([["L0", "aa [I001] bb [I002]"], ["L1", "other [I003]"]]);
      const a = b.open("A"), o = b.open("B");
      clip(b, a, "cut", "L0", " bb [I002]");
      input(b, a, "L0", "aa [I001]");
      b.flush(a);
      assert.equal(a.outbox.length, 0, "the cut line waits for its paste");
      input(b, o, "L0", "X [B001] aa [I001] bb [I002]");
      b.flush(o);
      b.answer(b.arrive(o));
      b.deliver(a);
      if (how === "timeout") { b.wait(15_000); b.flush(a); }
      if (how === "clipboard replaced") { clip(b, a, "copy", "L1", "other"); b.flush(a); }
      if (how === "page closed") b.step(a, { t: "leave" });
      assert.deepEqual(opsOf(a).map((x) => [x.op, x.id, x.group ?? null]), [["put", "L0", null]]);
      b.answer(b.arrive(a));
      if (how !== "page closed") { b.settle(); converged(b); }
      assert.deepEqual(b.serverTexts()[0], ["L0", "X [B001] aa [I001]"]);
      assert.deepEqual(kinds(a), []);
    });

    it(`an unpasted cut saved as a deletion (${how}) keeps text someone wrote inside the cut range`, () => {
      const b = createBench([["L0", "aa [I001] bb [I002]"], ["L1", "other [I003]"]]);
      const a = b.open("A"), o = b.open("B");
      clip(b, a, "cut", "L0", " bb [I002]");
      input(b, a, "L0", "aa [I001]");
      input(b, o, "L0", "aa [I001] bb [B001] [I002]");
      b.flush(o);
      b.answer(b.arrive(o));
      if (how === "timeout") { b.wait(15_000); b.flush(a); }
      if (how === "clipboard replaced") { clip(b, a, "copy", "L1", "other"); b.flush(a); }
      if (how === "page closed") b.step(a, { t: "leave" });
      b.answer(b.arrive(a));
      if (how !== "page closed") { b.settle(); converged(b); }
      assert.ok(b.serverTexts()[0][1].includes("[B001]"), "B's text in the cut range stays on the server");
      if (how !== "page closed") assert.deepEqual(kinds(a), ["overlap"]);
    });
  }

  it("a group resent after its answer was lost is answered op by op when a line was deleted meanwhile", () => {
    const b = createBench([["L0", "head [I001] tail [I002]"], ["L1", "x"]]);
    const a = b.open("A"), o = b.open("B");
    clip(b, a, "cut", "L0", " tail [I002]");
    input(b, a, "L0", "head [I001]");
    const n = enter(b, a, "L0");
    input(b, a, n, " tail [I002]");
    paste(b, a, n, " tail [I002]");
    b.flush(a);
    const first = b.arrive(a);
    assert.equal(first.out.status, 200);
    b.lose(first);
    b.deliver(o);
    input(b, o, "L0", "");
    remove(b, o, "L0");
    b.flush(o);
    b.answer(b.arrive(o));
    a.outbox.push(...a.retries.splice(0).map((r) => r.post));
    const again = b.arrive(a);
    assert.deepEqual((again.out.data as { results: { id: string; status: string; group_failed?: boolean }[] }).results.map((r) => [r.id, r.status, !!r.group_failed]).sort(), [["L0", "gone", false], [n, "ok", false]].sort());
    b.answer(again);
    assert.ok(a.sync.lines.has(n), "the moved line stays on A's screen");
    b.settle();
    converged(b);
    assert.ok(b.serverTexts().some(([id, text]) => id === n && text.includes("[I002]")));
  });
});

describe("memo snapshot and broadcast regressions", () => {
  it("a stale snapshot neither revives a deleted line nor drops a newer line", () => {
    const b = createBench([["L0", "zero [I001]"], ["L1", ""]]);
    const a = b.open("A"), o = b.open("B");
    const stale = b.server.read("rev0").data as { memo_rev: number; memo_lines: never[] };
    remove(b, o, "L1");
    b.flush(o);
    b.answer(b.arrive(o));
    const n = enter(b, a, "L0");
    input(b, a, n, "new [A001]");
    b.flush(a);
    b.answer(b.arrive(a));
    b.deliver(a);
    b.step(a, { t: "loaded", snap: stale });
    assert.equal(a.sync.lines.has("L1"), false, "the deleted line stays deleted");
    assert.equal(b.text(a, n), "new [A001]", "my newer line stays");
    b.settle();
    converged(b);
  });

  it("a broadcast that arrives before the first snapshot is applied after it", () => {
    const b = createBench([["L0", "zero [I001]"]]);
    const o = b.open("B");
    const a = b.open("A", new Map(), false);
    const snap = b.server.read("rev0").data as { memo_rev: number; memo_lines: never[] };
    input(b, o, "L0", "zero [I001] more [B001]");
    b.flush(o);
    b.answer(b.arrive(o));
    b.deliver(a);
    b.step(a, { t: "loaded", snap });
    assert.equal(b.text(a, "L0"), "zero [I001] more [B001]");
  });

  it("the same broadcast twice keeps the server order", () => {
    const b = createBench([["L0", "zero [I001]"], ["L1", "one [I002]"]]);
    const a = b.open("A"), o = b.open("B");
    const n = enter(b, o, "L0");
    input(b, o, n, "mid [B001]");
    b.flush(o);
    b.answer(b.arrive(o));
    const twice = a.inbox[0];
    input(b, o, "L0", "");
    remove(b, o, "L0");
    b.flush(o);
    b.answer(b.arrive(o));
    b.deliver(a);
    b.step(a, { t: "remote", msg: twice });
    assert.deepEqual(b.texts(a), b.serverTexts());
    assert.deepEqual(a.sync.order, b.server.srv.order);
  });

  it("deleting a new line during its first write deletes the version that write made", () => {
    const b = createBench([["L0", "zero [I001]"]]);
    const a = b.open("A");
    const n = enter(b, a, "L0");
    input(b, a, n, "new [A001]");
    b.flush(a);
    const first = b.arrive(a);
    input(b, a, n, "");
    remove(b, a, n);
    b.answer(first);
    b.settle();
    assert.deepEqual(b.serverTexts(), [["L0", "zero [I001]"]]);
    converged(b);
  });

  it("a line deleted on the server while my write is in flight keeps my text as a new line", () => {
    const b = createBench([["L0", "zero [I001]"], ["L1", "one [I002]"]]);
    const a = b.open("A"), o = b.open("B");
    input(b, a, "L1", "one [I002] mine [A001]");
    b.flush(a);
    input(b, o, "L1", "");
    remove(b, o, "L1");
    b.flush(o);
    b.answer(b.arrive(o));
    b.load(a);
    b.answer(b.arrive(a));
    assert.ok(kinds(a).includes("deleted-kept"));
    b.settle();
    converged(b);
    assert.ok(b.serverTexts().some(([, text]) => text.includes("[A001]")));
  });
});
