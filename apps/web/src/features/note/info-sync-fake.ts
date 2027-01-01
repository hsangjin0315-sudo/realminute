import { createHash } from "node:crypto";
import {
  INFO_UNITS, leaveInfo, openInfoSync, stepInfo,
  type CasResult, type InfoCasBody, type InfoEffects, type InfoEvent, type InfoRead, type InfoSync, type InfoUnit,
  type ParticipantsWire, type ProjectCodec, type ProjectWire, type ReadTicket, type UnitWire,
} from "./info-sync.ts";
import type { NoteInfo } from "./note-store.ts";

export const PROJECT_ETC = "__etc__";
export const PROJECTS = [{ id: "p1", label: "사업 하나" }, { id: "p2", label: "사업 둘" }];
export const PURPOSES = ["auto", "cooperation", "research", "advisory", "progress", "deliberation"];
export const MINUTES_TITLE = "회의록 제목";

export const projectCodec = (options: () => { id: string; label: string }[]): ProjectCodec => ({
  toWire(info) {
    if (info.projectValue === PROJECT_ETC) {
      const text = info.projectEtc.trim();
      if (text === "" || text === PROJECT_ETC) return { project: "", project_source: "", project_id: "" };
      return { project: text, project_source: "etc", project_id: "" };
    }
    if (info.projectValue) {
      const label = options().find((p) => p.id === info.projectValue)?.label ?? info.projectValue;
      return { project: label, project_source: "fixed", project_id: info.projectValue };
    }
    return { project: "", project_source: "", project_id: "" };
  },
  fromWire(v) {
    const stored = v.project.trim();
    const project = stored === PROJECT_ETC ? "" : stored;
    const fixed = v.project_source === "fixed" && !!v.project_id && options().some((p) => p.id === v.project_id);
    const byLabel = !fixed && project ? options().find((p) => p.label === project) : undefined;
    return { projectValue: fixed ? v.project_id : byLabel ? byLabel.id : project ? PROJECT_ETC : "", projectEtc: fixed || byLabel ? "" : project };
  },
});
export const testCodec = projectCodec(() => PROJECTS);

export type InfoValues = Record<Exclude<InfoUnit, "speech_language">, UnitWire> & Partial<Record<"speech_language", UnitWire>>;

function canonical(v: unknown): string {
  if (v && typeof v === "object") {
    const o = v as Record<string, unknown>;
    return `{${Object.keys(o).sort().map((k) => `${JSON.stringify(k)}:${canonical(o[k])}`).join(",")}}`;
  }
  return JSON.stringify(v ?? null);
}
export const tokenOf = (v: unknown) => createHash("sha256").update(canonical(v)).digest("hex").slice(0, 16);

export interface ServerOptions {
  minutesTitle?: string | null;
  participantLines?: boolean;
  ignoreWriteIds?: boolean;
}

const str = (v: unknown, max: number): string | null => (typeof v === "string" && v.length <= max ? v.trim() : null);
const keysAre = (v: unknown, keys: string[]) => !!v && typeof v === "object" && Object.keys(v).sort().join() === keys.toSorted().join();

export function cleanUnit(u: InfoUnit, v: unknown, opts: ServerOptions = {}): UnitWire | null {
  switch (u) {
    case "title": case "venue": return v == null ? "" : str(v, 200);
    case "speech_language": return str(v, 100);
    case "agenda": return v == null ? "" : typeof v === "string" && v.includes("\x00") ? null : str(v, 4000);
    case "meeting_purpose": {
      if (v == null || v === "") return "auto";
      const p = typeof v === "string" ? v.trim() : null;
      return p !== null && PURPOSES.includes(p) ? p : null;
    }
    case "author_model": {
      if (v == null || v === "") return "spark";
      const m = typeof v === "string" ? v.trim().toLowerCase() : null;
      return m === "spark" || m === "opus" ? m : null;
    }
    case "participants": {
      if (!keysAre(v, ["text", "status"])) return null;
      const { text, status } = v as ParticipantsWire;
      let t = text === "" ? "" : str(text, 2000);
      if (t === null || (status !== "" && status !== "planned")) return null;
      if (opts.participantLines) t = t.split(/\r?\n/).map((l) => l.trim()).filter(Boolean).join("\n");
      return { text: t, status };
    }
    case "project": {
      if (!keysAre(v, ["project", "project_source", "project_id"])) return null;
      const p = v as ProjectWire;
      const project = p.project === "" ? "" : str(p.project, 200);
      const source = p.project_source === "" ? "" : typeof p.project_source === "string" && ["fixed", "etc"].includes(p.project_source.trim()) ? p.project_source.trim() : null;
      const id = p.project_id === "" ? "" : str(p.project_id, 200);
      return project === null || source === null || id === null ? null : { project, project_source: source, project_id: id };
    }
  }
}

export function createInfoServer(init: InfoValues, opts: ServerOptions, onChange: (rev: string) => void) {
  const units: InfoValues = structuredClone(init);
  const writes = Object.fromEntries(INFO_UNITS.map((u) => [u, [] as { write: string; token: string }[]])) as Record<InfoUnit, { write: string; token: string }[]>;
  const rev = () => tokenOf(units);
  const store = (u: InfoUnit, v: UnitWire) => {
    units[u] = v;
    if (u === "title" && opts.minutesTitle && (v === "" || v === "회의")) units.title = opts.minutesTitle;
  };
  return {
    units,
    rev,
    read(): { info: InfoRead; info_rev: string } {
      const info = Object.fromEntries(INFO_UNITS.flatMap((u) => {
        const value = units[u];
        return value === undefined ? [] : [[u, { value: structuredClone(value), token: tokenOf(value) }]];
      })) as InfoRead;
      return { info, info_rev: rev() };
    },
    cas(body: InfoCasBody): { status: number; data: { info_results: Partial<Record<InfoUnit, CasResult>>; info_rev: string; info_rev_before: string } } {
      const results: Partial<Record<InfoUnit, CasResult>> = {};
      const before = rev();
      let changed = false;
      for (const u of INFO_UNITS) {
        const entry = body.info_cas[u];
        if (!entry) continue;
        const cleaned = cleanUnit(u, entry.value, opts);
        const current = tokenOf(units[u] ?? "");
        const recorded = opts.ignoreWriteIds ? undefined : writes[u].find((x) => x.write === entry.write);
        let status: CasResult["status"];
        if (cleaned === null) status = "invalid";
        else if (recorded) status = recorded.token === current ? "ok" : "landed";
        else if (tokenOf(cleaned) === current) { status = "ok"; writes[u].push({ write: entry.write, token: current }); }
        else if (entry.base !== current) status = "conflict";
        else {
          store(u, cleaned);
          changed = true;
          status = "ok";
          writes[u].push({ write: entry.write, token: tokenOf(units[u]) });
        }
        writes[u] = writes[u].slice(-32);
        const value = units[u] ?? "";
        results[u] = { status, value: structuredClone(value), token: tokenOf(value) };
      }
      if (changed) onChange(rev());
      return { status: 200, data: { info_results: results, info_rev: rev(), info_rev_before: before } };
    },
    outside(u: InfoUnit, v: UnitWire | undefined) {
      if (v === undefined) return;
      store(u, v);
      onChange(rev());
    },
  };
}
export type InfoServer = ReturnType<typeof createInfoServer>;

export interface Req {
  kind: "open" | "read" | "write" | "keepalive";
  sync: InfoSync | null;
  body?: InfoCasBody;
  ticket?: ReadTicket;
  arrived: boolean;
  response?: { status: number; data: unknown };
}
export interface Timer { kind: "idle" | "retry"; sync: InfoSync; fire(): void }
export interface Retained { kind: "overlap" | "leave"; changes: Partial<NoteInfo> }
export interface Screen {
  id: string;
  sync: InfoSync | null;
  opens: number;
  opening: boolean;
  up: boolean;
  http: Req[];
  inbox: string[];
  timers: Timer[];
  retained: Retained[];
  refused: InfoEffects["refused"];
}

export function createWorld(init: InfoValues, ids: string[], opts: ServerOptions = {}) {
  const screens: Screen[] = ids.map((id) => ({ id, sync: null, opens: 0, opening: false, up: true, http: [], inbox: [], timers: [], retained: [], refused: [] }));
  const srv = createInfoServer(init, opts, (rev) => { for (const s of screens) if (s.up) s.inbox.push(rev); });
  const stats = { reads: 0, writes: 0 };
  const screen = (id: string) => screens.find((s) => s.id === id)!;

  function effects(s: Screen, fx: InfoEffects): void {
    const sync = s.sync!;
    if (Object.keys(fx.retain).length) s.retained.push({ kind: "overlap", changes: fx.retain });
    s.refused.push(...fx.refused);
    if (fx.send) { stats.writes++; s.http.push({ kind: "write", sync, body: fx.send, arrived: false }); }
    if (fx.retry) {
      const body = fx.retry;
      s.timers.push({ kind: "retry", sync, fire: () => s.http.push({ kind: "write", sync, body, arrived: false }) });
    }
    if (fx.read) { stats.reads++; s.http.push({ kind: "read", sync, ticket: fx.read, arrived: false }); }
    if (fx.idle === "restart") s.timers = s.timers.filter((t) => t.kind !== "idle");
    if (fx.idle && !s.timers.some((t) => t.kind === "idle")) s.timers.push({ kind: "idle", sync, fire: () => step(s, { t: "due" }) });
  }
  function step(s: Screen, ev: InfoEvent): InfoEffects {
    const fx = stepInfo(s.sync!, ev);
    effects(s, fx);
    return fx;
  }
  function respond(s: Screen, req: Req): void {
    if (req.kind === "open") {
      if (s.sync) return;
      const data = req.response!.data as { info: InfoRead; info_rev: string };
      s.opens += 1;
      s.opening = false;
      s.sync = openInfoSync({ sid: "sid-demo", prefix: `${s.id}${s.opens}`, codec: testCodec, info: data.info, rev: data.info_rev });
      return;
    }
    if (req.kind === "keepalive" || req.sync !== s.sync) return;
    if (req.kind === "read") {
      const data = req.response!.data as { info: InfoRead; info_rev: string };
      step(s, { t: "read", ticket: req.ticket!, info: data.info, rev: data.info_rev });
      return;
    }
    const { status, data } = req.response!;
    if (status >= 400) { step(s, { t: "writeFailed", body: req.body!, status }); return; }
    const d = data as { info_results: Partial<Record<InfoUnit, CasResult>>; info_rev: string; info_rev_before: string };
    step(s, { t: "written", body: req.body!, results: d.info_results, rev: d.info_rev, revBefore: d.info_rev_before });
  }
  return {
    srv, screens, screen, step, stats,
    open(s: Screen, up = true): boolean {
      if (s.sync || s.opening) return false;
      s.opening = true;
      s.up = up;
      if (!up) s.inbox = [];
      s.http.push({ kind: "open", sync: null, arrived: false });
      return true;
    },
    arrive(s: Screen, n = 0): boolean {
      const open = s.http.filter((r) => !r.arrived);
      if (!open.length) return false;
      const req = open[n % open.length];
      req.arrived = true;
      req.response = req.kind === "write" || req.kind === "keepalive" ? srv.cas(req.body!) : { status: 200, data: srv.read() };
      return true;
    },
    answer(s: Screen, n = 0): boolean {
      const ready = s.http.filter((r) => r.arrived);
      if (!ready.length) return false;
      const req = ready[n % ready.length];
      s.http.splice(s.http.indexOf(req), 1);
      respond(s, req);
      return true;
    },
    lose(s: Screen, n = 0): boolean {
      const ready = s.http.filter((r) => r.arrived && (r.kind === "write" || r.kind === "read") && r.sync === s.sync);
      if (!ready.length) return false;
      const req = ready[n % ready.length];
      s.http.splice(s.http.indexOf(req), 1);
      if (req.kind === "write") step(s, { t: "writeFailed", body: req.body! });
      else step(s, { t: "readFailed", ticket: req.ticket! });
      return true;
    },
    fail(s: Screen, n = 0, status = 503): boolean {
      const open = s.http.filter((r) => !r.arrived && r.kind === "write" && r.sync === s.sync);
      if (!open.length) return false;
      const req = open[n % open.length];
      s.http.splice(s.http.indexOf(req), 1);
      step(s, { t: "writeFailed", body: req.body!, status });
      return true;
    },
    fire(s: Screen, n = 0): boolean {
      if (!s.timers.length) return false;
      const t = s.timers[n % s.timers.length];
      s.timers.splice(s.timers.indexOf(t), 1);
      if (t.sync === s.sync) t.fire();
      return true;
    },
    deliver(s: Screen): boolean {
      if (!s.sync || !s.inbox.length) return false;
      step(s, { t: "signal", rev: s.inbox.shift()! });
      return true;
    },
    drop(s: Screen): boolean {
      if (!s.sync || !s.up) return false;
      s.up = false;
      s.inbox = [];
      return true;
    },
    hello(s: Screen): boolean {
      if (!s.sync || s.up) return false;
      s.up = true;
      s.inbox = [];
      step(s, { t: "hello" });
      return true;
    },
    hide(s: Screen): boolean {
      if (!s.sync || s.sync.composing) return false;
      const sync = s.sync;
      const { retain, keepalive } = leaveInfo(sync);
      if (Object.keys(retain).length) s.retained.push({ kind: "leave", changes: retain });
      if (!keepalive) return true;
      s.http.push({ kind: "keepalive", sync: null, body: keepalive, arrived: false });
      s.timers.push({ kind: "retry", sync, fire: () => s.http.push({ kind: "write", sync, body: keepalive, arrived: false }) });
      return true;
    },
    leave(s: Screen): boolean {
      if (!s.sync || s.sync.composing) return false;
      const { retain, keepalive } = leaveInfo(s.sync);
      if (Object.keys(retain).length) s.retained.push({ kind: "leave", changes: retain });
      if (keepalive) s.http.push({ kind: "keepalive", sync: null, body: keepalive, arrived: false });
      s.sync = null;
      s.timers = [];
      return true;
    },
    settle(): void {
      for (let i = 0; i < 1000; i++) {
        let moved = false;
        for (const s of screens) {
          moved = this.deliver(s) || this.arrive(s) || this.answer(s) || this.fire(s) || moved;
        }
        if (!moved) return;
      }
      throw new Error("settle: no fixed point");
    },
  };
}
export type World = ReturnType<typeof createWorld>;

const EMPTY_UNITS: InfoValues = {
  title: "", venue: "", agenda: "", meeting_purpose: "auto", author_model: "spark",
  participants: { text: "", status: "" }, project: { project: "", project_source: "", project_id: "" },
};

export function unitsOf(s: { title?: string; venue?: string; agenda?: string; meeting_purpose?: string; author_model?: string; participants_status?: string; project?: string; project_source?: string; project_id?: string } = {}, participants = ""): InfoValues {
  return {
    title: s.title ?? "", venue: s.venue ?? "", agenda: s.agenda ?? "",
    meeting_purpose: s.meeting_purpose || "auto", author_model: s.author_model || "spark",
    participants: { text: participants, status: s.participants_status ?? "" },
    project: { project: s.project ?? "", project_source: s.project_source ?? "", project_id: s.project_id ?? "" },
  };
}

export function noteInfoServers(seed: (sid: string) => InfoValues = () => EMPTY_UNITS) {
  const servers = new Map<string, InfoServer>();
  const posts: InfoCasBody[] = [];
  const of = (sid: string): InfoServer => {
    let srv = servers.get(sid);
    if (!srv) { srv = createInfoServer(structuredClone(seed(sid)), {}, () => {}); servers.set(sid, srv); }
    return srv;
  };
  return {
    of,
    posts,
    inputs(sid: string): { info: InfoRead; info_rev: string } {
      return of(sid).read();
    },
    memo(body: unknown): Record<string, unknown> | null {
      const b = body as Partial<InfoCasBody> | null;
      if (!b?.info_cas || typeof b.session_id !== "string") return null;
      posts.push(b as InfoCasBody);
      return { ok: true, session_id: b.session_id, ...of(b.session_id).cas(b as InfoCasBody).data };
    },
  };
}
