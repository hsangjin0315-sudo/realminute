import { ApiError, errMsg, getJSON, isGoneError, isNoteRevisionError, postJSON } from "../../lib/api.ts";
import { onLive } from "../../lib/live.ts";
import { confirmNewViewers } from "../../lib/new-viewers.ts";
import {
  INFO_UNITS, caretAfter, leaveInfo, openInfoSync, stepInfo, unsavedInfo,
  type CasEntry, type CasResult, type InfoCasBody, type InfoEffects, type InfoEvent, type InfoField, type InfoRead,
  type InfoSync, type InfoUnit, type ProjectCodec, type ReadTicket,
} from "./info-sync.ts";
import type { NoteInfo } from "./note-store.ts";
import { wikiPrivateRefused } from "../workspace/wiki-private.ts";

const SAVE_MS = 300;
const RETRY_MS = 3000;
const READ_RETRY_MS = 3000;
const SETTLE_ROUNDS = 3;

export interface InfoReadData { info: InfoRead; rev: string }

export interface NoteInfoHost {
  sid: string;
  revision: string;
  codec: ProjectCodec;
  writable(): boolean;
  shown(): boolean;
  show(info: NoteInfo): void;
  retain(changes: Partial<NoteInfo>, info: NoteInfo): void;
  status(msg: { kind: "saving" } | { kind: "saved" } | { kind: "failed"; reason: string }): void;
  writeStart(): () => void;
  gone(restored: boolean): void;
  refused?(): void;
  changed(): void;
}

export interface NoteInfoLink {
  readonly host: NoteInfoHost;
  readonly sync: InfoSync;
  closed: boolean;
  idle: number | null;
  retries: Map<number, InfoCasBody>;
  inflight: Set<Promise<void>>;
  failed: boolean;
  ignoresIncoming?: boolean;
  off(): void;
}

const isUnitRead = (v: unknown): boolean => {
  if (!v || typeof v !== "object") return false;
  const { value, token } = v as { value?: unknown; token?: unknown };
  return typeof token === "string" && (typeof value === "string" || (!!value && typeof value === "object"));
};

export function parseInfoRead(data: { info?: unknown; info_rev?: unknown } | null | undefined): InfoReadData | null {
  const info = data?.info as Record<string, unknown> | undefined;
  if (!info || typeof data?.info_rev !== "string") return null;
  if (!INFO_UNITS.every((u) => (u === "speech_language" && info[u] === undefined) || isUnitRead(info[u]))) return null;
  return { info: info as unknown as InfoRead, rev: data.info_rev };
}

const selectionBefore = new WeakMap<object, { value: string; range: [number, number] }>();
if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
  document.addEventListener("beforeinput", (ev) => {
    const el = ev.target as HTMLInputElement | HTMLTextAreaElement | null;
    if (!el?.dataset?.infoField || el.selectionStart == null || el.selectionEnd == null) return;
    selectionBefore.set(el, { value: el.value, range: [el.selectionStart, el.selectionEnd] });
  }, true);
}

function moveCaret({ screen, retain }: InfoEffects): void {
  if (typeof document === "undefined") return;
  const el = document.activeElement as HTMLInputElement | HTMLTextAreaElement | null;
  const field = el?.dataset?.infoField as InfoField | undefined;
  if (!el || !field || !(field in screen) || typeof el.setSelectionRange !== "function") return;
  const next = screen[field]!;
  if (el.value === next) return;
  const [start, end] = field in retain ? [next.length, next.length]
    : caretAfter(el.value, next, el.selectionStart ?? el.value.length, el.selectionEnd ?? el.value.length);
  el.value = next;
  el.setSelectionRange(start, end);
}

export interface InfoWatch { rev: string | null; hello: boolean; off(): void }

export function watchInfo(sid: string): InfoWatch {
  const watch: InfoWatch = { rev: null, hello: false, off: () => {} };
  watch.off = onLive((msg) => {
    if (msg.t === "hello") watch.hello = true;
    else if (msg.t === "session" && msg.session?.session_id === sid && typeof msg.session.info_rev === "string") watch.rev = msg.session.info_rev;
  });
  return watch;
}

export function openNoteInfo(host: NoteInfoHost, read: InfoReadData, early?: InfoWatch): NoteInfoLink {
  const prefix = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;
  const link: NoteInfoLink = {
    host, sync: openInfoSync({ sid: host.sid, prefix, codec: host.codec, info: read.info, rev: read.rev }),
    closed: false, idle: null, retries: new Map(), inflight: new Set(), failed: false, off: () => {},
  };
  link.off = onLive((msg) => {
    if (msg.t === "hello") step(link, { t: "hello" });
    else if (msg.t === "session" && msg.session?.session_id === host.sid && typeof msg.session.info_rev === "string") {
      step(link, { t: "signal", rev: msg.session.info_rev });
    }
  });
  if (early) {
    if (early.hello) step(link, { t: "hello" });
    else if (early.rev !== null) step(link, { t: "signal", rev: early.rev });
  }
  return link;
}

export function closeNoteInfo(link: NoteInfoLink): void {
  link.closed = true;
  link.off();
  if (link.idle !== null) window.clearTimeout(link.idle);
  link.idle = null;
  for (const id of link.retries.keys()) window.clearTimeout(id);
  link.retries.clear();
}

function step(link: NoteInfoLink, ev: InfoEvent, readDelay = 0): void {
  if (link.closed && ev.t !== "written" && ev.t !== "writeFailed" && ev.t !== "writeDropped") return;
  if (link.ignoresIncoming && (ev.t === "hello" || ev.t === "signal" || ev.t === "read" || ev.t === "readFailed")) return;
  if ((ev.t === "due" || ev.t === "blur") && !link.host.writable()) return;
  run(link, stepInfo(link.sync, ev), readDelay);
}

function refusalText(reasons: InfoEffects["refused"][number]["reason"][]): string {
  if (reasons.includes("forbidden")) return "이 회의의 프로젝트를 바꿀 권한이 없어 저장하지 않았습니다.";
  if (reasons.includes("wiki_published")) return "이 회의록은 위키에 올라가 있어 그냥 비공개로 바꿀 수 없습니다. 아직 비공개가 아닙니다.";
  if (reasons.includes("wiki_busy")) return "위키에 올리는 중입니다. 아직 비공개가 아닙니다. 끝난 뒤 다시 눌러 주세요.";
  if (reasons.includes("new_viewers")) return "프로젝트를 바꾸지 않았습니다. 바꾸려면 다시 고른 뒤 확인해 주세요.";
  return "회의 정보 형식이 올바르지 않아 저장하지 못했습니다. 고친 뒤 다시 입력하세요.";
}

function run(link: NoteInfoLink, fx: InfoEffects, readDelay = 0): void {
  const { host, sync } = link;
  if (host.shown() && Object.keys(fx.screen).length) {
    moveCaret(fx);
    host.show({ ...sync.screen });
  }
  if (Object.keys(fx.retain).length) host.retain(fx.retain, { ...sync.screen });
  if (fx.refused.length && host.shown()) {
    if (fx.refused.some((r) => r.reason === "wiki_published")) wikiPrivateRefused(host.sid);
    host.status({ kind: "failed", reason: refusalText(fx.refused.map((r) => r.reason)) });
  }
  if (fx.send) send(link, fx.send);
  if (fx.retry) retryLater(link, fx.retry);
  if (fx.read) {
    const ticket = fx.read;
    if (readDelay) window.setTimeout(() => read(link, ticket), readDelay);
    else read(link, ticket);
  }
  if (!link.closed && fx.idle) {
    if (fx.idle === "restart" && link.idle !== null) { window.clearTimeout(link.idle); link.idle = null; }
    link.idle ??= window.setTimeout(() => { link.idle = null; step(link, { t: "due" }); }, SAVE_MS);
  }
  host.changed();
}

function retryLater(link: NoteInfoLink, body: InfoCasBody): void {
  if (link.closed) return;
  const id = window.setTimeout(() => { link.retries.delete(id); send(link, body); }, RETRY_MS);
  link.retries.set(id, body);
}

export function keepaliveWithRetry(link: NoteInfoLink): { retain: Partial<NoteInfo>; keepalive: InfoCasBody | null } {
  const left = leaveInfo(link.sync);
  if (left.keepalive) retryLater(link, left.keepalive);
  return left;
}

interface CasResponse { info_results?: Partial<Record<InfoUnit, CasResult>>; info_rev?: string; info_rev_before?: string }

function send(link: NoteInfoLink, body: InfoCasBody): void {
  const { host } = link;
  if (!host.writable()) { step(link, { t: "writeDropped", body }); return; }
  const task = (async () => {
    const done = host.writeStart();
    if (host.shown()) host.status({ kind: "saving" });
    try {
      const data = await postJSON<CasResponse>("/api/meetings/memo", body, { headers: { "X-Meeting-Revision": host.revision } });
      const results = data.info_results ?? {};
      const project = body.info_cas.project;
      if (project && results.project?.reason === "new_viewers" && host.shown() && await confirmNewViewers("move")) {
        const again = await postJSON<CasResponse>("/api/meetings/memo",
          { session_id: body.session_id, info_cas: { project }, confirm_viewers: true },
          { headers: { "X-Meeting-Revision": host.revision } });
        results.project = again.info_results?.project;
        if (again.info_rev_before !== data.info_rev) data.info_rev_before = "";
        data.info_rev = again.info_rev;
      }
      const answered = Object.entries(body.info_cas).filter(([u]) => results[u as InfoUnit]);
      const missing = Object.entries(body.info_cas).filter(([u]) => !results[u as InfoUnit]);
      if (answered.length) {
        step(link, {
          t: "written", body: { ...body, info_cas: Object.fromEntries(answered) as Record<InfoUnit, CasEntry> },
          results, rev: String(data.info_rev ?? ""), revBefore: String(data.info_rev_before ?? ""),
        });
      }
      if (missing.length) step(link, { t: "writeFailed", body: { ...body, info_cas: Object.fromEntries(missing) } });
      link.failed = !!missing.length;
      if (host.shown() && !Object.keys(unsavedInfo(link.sync, false)).length) host.status({ kind: "saved" });
    } catch (err) {
      link.failed = true;
      if (isGoneError(err) || isNoteRevisionError(err)) {
        host.gone(isNoteRevisionError(err));
        step(link, { t: "writeDropped", body });
        return;
      }
      step(link, { t: "writeFailed", body, status: err instanceof ApiError && err.status ? err.status : undefined });
      if (host.shown()) host.status({ kind: "failed", reason: errMsg(err) || "연결 오류" });
      if (err instanceof ApiError && err.status === 403) host.refused?.();
    } finally {
      done();
    }
  })();
  link.inflight.add(task);
  void task.finally(() => link.inflight.delete(task));
}

function read(link: NoteInfoLink, ticket: ReadTicket): void {
  if (link.closed) return;
  const { host } = link;
  void (async () => {
    try {
      const data = await getJSON<{ info?: unknown; info_rev?: unknown }>(`/api/meetings/inputs?session_id=${encodeURIComponent(host.sid)}&part=info`);
      const got = parseInfoRead(data);
      if (!got) throw new Error("회의 정보를 읽지 못했습니다.");
      step(link, { t: "read", ticket, info: got.info, rev: got.rev });
    } catch (err) {
      if (link.closed) return;
      if (isGoneError(err) || isNoteRevisionError(err)) {
        host.gone(isNoteRevisionError(err));
        return;
      }
      step(link, { t: "readFailed", ticket }, READ_RETRY_MS);
    }
  })();
}

export function typeInfo(link: NoteInfoLink, field: InfoField, el: { value: string; selectionEnd?: number | null }): void {
  const before = selectionBefore.get(el);
  const selection = before && before.value === link.sync.screen[field] ? before.range : undefined;
  selectionBefore.delete(el);
  step(link, { t: "input", field, value: el.value, selection, caret: el.selectionEnd ?? undefined });
  link.host.show({ ...link.sync.screen });
}

export function putInfo(link: NoteInfoLink, patch: Partial<NoteInfo>): void {
  for (const [field, value] of Object.entries(patch) as [InfoField, string][]) {
    if (link.sync.screen[field] !== value) step(link, { t: "input", field, value });
  }
  link.host.show({ ...link.sync.screen });
}

export const composeInfo = (link: NoteInfoLink, field: InfoField, on: boolean) => step(link, { t: "compose", field, on });
export const blurInfo = (link: NoteInfoLink) => step(link, { t: "blur" });
export const rereadInfo = (link: NoteInfoLink) => step(link, { t: "hello" });

export function sendPendingInfo(link: NoteInfoLink): void {
  if (!link.host.writable()) return;
  if (link.idle !== null) { window.clearTimeout(link.idle); link.idle = null; }
  for (const [id, body] of link.retries) { window.clearTimeout(id); send(link, body); }
  link.retries.clear();
  run(link, stepInfo(link.sync, { t: "due" }));
}

export async function settleInfo(link: NoteInfoLink): Promise<void> {
  for (let round = 0; round < SETTLE_ROUNDS && link.host.writable(); round++) {
    sendPendingInfo(link);
    if (!link.inflight.size) return;
    link.failed = false;
    while (link.inflight.size) await Promise.all([...link.inflight]);
    if (link.failed || !Object.keys(unsavedInfo(link.sync, false)).length) return;
  }
}

export async function settleInfoWithin(link: NoteInfoLink, ms: number): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  await Promise.race([settleInfo(link), new Promise<void>((resolve) => { timer = setTimeout(resolve, ms); })]);
  clearTimeout(timer);
}
