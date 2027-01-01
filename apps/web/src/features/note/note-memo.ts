import { ApiError, errMsg, getJSON, isGoneError, isNoteRevisionError, postJSON } from "../../lib/api.ts";
import { onLive } from "../../lib/live.ts";
import { caretAfter } from "./info-sync.ts";
import { newBlockId } from "./memo-ops.ts";
import {
  memoSettled, openMemoSync, screenLines, stepMemo, unsavedMemo,
  type Kept, type LineValue, type MemoEffects, type MemoInput, type MemoSync, type Meta, type Notice, type Post, type Remote,
  type ScreenLine, type SnapLine, type Snapshot, type WriteAnswer,
} from "./memo-sync.ts";
import { editOf } from "./text-merge.ts";

const SETTLE_POLL_MS = 100;

export interface NoteMemoHost {
  sid: string;
  revision: string;
  stamp(now: number): Meta;
  writable(): boolean;
  shown(): boolean;
  show(lines: ScreenLine[]): void;
  focus(id: string): void;
  status(msg: { kind: "saving" } | { kind: "saved" } | { kind: "failed"; reason: string; offline?: boolean }): void;
  notice(n: Notice): void;
  retain(kept: Kept[]): void;
  forget(ids: string[]): void;
  writeStart(): () => void;
  gone(restored: boolean): void;
  refused?(): void;
  changed(): void;
}

export interface NoteMemoLink {
  readonly host: NoteMemoHost;
  readonly sync: MemoSync;
  closed: boolean;
  wake: number | null;
  timers: Set<number>;
  inflight: Set<Promise<void>>;
  ignoresIncoming?: boolean;
  off(): void;
}

const isValue = (v: unknown): v is LineValue => {
  if (!v || typeof v !== "object") return false;
  const o = v as Record<string, unknown>;
  return typeof o.text === "string" && (o.clock_ts === null || typeof o.clock_ts === "string")
    && (o.audio_sec === null || typeof o.audio_sec === "number") && typeof o.source === "string";
};

export function parseMemoRead(data: { memo_rev?: unknown; memo_lines?: unknown } | null | undefined): Snapshot | null {
  if (typeof data?.memo_rev !== "number" || !Array.isArray(data.memo_lines)) return null;
  const lines: SnapLine[] = [];
  for (const raw of data.memo_lines as Record<string, unknown>[]) {
    if (!raw || typeof raw.id !== "string" || typeof raw.token !== "string" || typeof raw.rev !== "number" || !isValue(raw.value)) return null;
    lines.push({ id: raw.id, value: raw.value, token: raw.token, rev: raw.rev });
  }
  return { memo_rev: data.memo_rev, memo_lines: lines };
}

function parseRemote(msg: Record<string, unknown>): Remote | null {
  if (typeof msg.id !== "string" || typeof msg.rev !== "number") return null;
  if (msg.line !== null && !isValue(msg.line)) return null;
  if (msg.line !== null && typeof msg.token !== "string") return null;
  const after = typeof msg.after === "string" ? msg.after : null;
  return { id: msg.id, line: msg.line as LineValue | null, token: (msg.token as string | null) ?? null, after, rev: msg.rev };
}

export async function readMemo(sid: string): Promise<Snapshot> {
  const snap = parseMemoRead(await getJSON(`/api/meetings/inputs?session_id=${encodeURIComponent(sid)}&part=memo`));
  if (!snap) throw new Error("메모를 읽지 못했습니다.");
  return snap;
}

export interface MemoWatch { hello: boolean; lines: Remote[]; off(): void }

export function watchMemo(sid: string): MemoWatch {
  const watch: MemoWatch = { hello: false, lines: [], off: () => {} };
  watch.off = onLive((msg) => {
    if (msg.t === "hello") watch.hello = true;
    else if (msg.t === "memo.line" && msg.sid === sid) { const r = parseRemote(msg); if (r) watch.lines.push(r); }
  });
  return watch;
}

const selectionBefore = new WeakMap<object, { value: string; range: [number, number] }>();
if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
  document.addEventListener("beforeinput", (ev) => {
    const el = ev.target as HTMLTextAreaElement | null;
    if (!el?.dataset?.block || el.selectionStart == null || el.selectionEnd == null) return;
    selectionBefore.set(el, { value: el.value, range: [el.selectionStart, el.selectionEnd] });
  }, true);
}

function moveCaret(lines: ScreenLine[]): void {
  if (typeof document === "undefined") return;
  const el = document.activeElement as HTMLTextAreaElement | null;
  const id = el?.dataset?.block;
  if (!el || !id || typeof el.setSelectionRange !== "function") return;
  const next = lines.find((l) => l.id === id)?.text;
  if (next === undefined || el.value === next) return;
  const [start, end] = caretAfter(el.value, next, el.selectionStart ?? el.value.length, el.selectionEnd ?? el.value.length);
  el.value = next;
  el.setSelectionRange(start, end);
}

export function openNoteMemo(host: NoteMemoHost, snap: Snapshot, early: MemoWatch | null, kept: Kept[]): NoteMemoLink {
  const prefix = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;
  const link: NoteMemoLink = {
    host, sync: openMemoSync({ sid: host.sid, prefix, newLineId: newBlockId, stamp: host.stamp, kept }),
    closed: false, wake: null, timers: new Set(), inflight: new Set(), off: () => {},
  };
  link.off = onLive((msg) => {
    if (msg.t === "hello") step(link, { t: "hello" });
    else if (msg.t === "memo.line" && msg.sid === host.sid) { const r = parseRemote(msg); if (r) step(link, { t: "remote", msg: r }); }
  });
  step(link, { t: "loaded", snap });
  for (const r of early?.lines ?? []) step(link, { t: "remote", msg: r });
  if (early?.hello) step(link, { t: "hello" });
  return link;
}

export function closeNoteMemo(link: NoteMemoLink): void {
  link.closed = true;
  link.off();
  if (link.wake !== null) window.clearTimeout(link.wake);
  link.wake = null;
  for (const id of link.timers) window.clearTimeout(id);
  link.timers.clear();
}

function later(link: NoteMemoLink, ms: number, fn: () => void): void {
  if (link.closed) return;
  const id = window.setTimeout(() => { link.timers.delete(id); fn(); }, ms);
  link.timers.add(id);
}

function step(link: NoteMemoLink, input: MemoInput, now = Date.now()): MemoEffects | null {
  if (link.closed && input.t !== "written" && input.t !== "writeFailed") return null;
  if (link.ignoresIncoming && (input.t === "hello" || input.t === "loaded" || input.t === "readFailed" || input.t === "remote")) return null;
  const fx = stepMemo(link.sync, { ...input, now } as Parameters<typeof stepMemo>[1]);
  run(link, fx);
  return fx;
}

function run(link: NoteMemoLink, fx: MemoEffects): void {
  const { host, sync } = link;
  if (fx.screen && host.shown()) {
    const lines = screenLines(sync);
    moveCaret(lines);
    host.show(lines);
  }
  if (fx.retain.length) host.retain(fx.retain);
  if (fx.forget.length) host.forget(fx.forget);
  for (const n of fx.notices) host.notice(n);
  if (fx.focus && host.shown()) host.focus(fx.focus);
  for (const post of fx.send) send(link, post);
  for (const { post, delay } of fx.retry) later(link, delay, () => send(link, post));
  if (fx.read !== null) later(link, fx.read, () => read(link));
  if (link.wake !== null) window.clearTimeout(link.wake);
  link.wake = null;
  const at = fx.timer;
  if (at !== null && !link.closed) {
    // A timer may fire a little before its time; the wake is for that time.
    link.wake = window.setTimeout(() => { link.wake = null; step(link, { t: "tick" }, Math.max(Date.now(), at)); }, Math.max(0, at - Date.now()));
  }
  host.changed();
}

function send(link: NoteMemoLink, post: Post): void {
  const { host } = link;
  if (!post.keepalive && !host.writable()) return;
  const task = (async () => {
    const done = host.writeStart();
    if (host.shown() && !post.keepalive) host.status({ kind: "saving" });
    try {
      const answer = await postJSON<WriteAnswer>("/api/meetings/memo", post.body, { headers: { "X-Meeting-Revision": host.revision }, keepalive: post.keepalive });
      if (!Array.isArray(answer.results)) throw new Error("메모 저장 응답을 읽지 못했습니다.");
      step(link, { t: "written", post, answer });
      if (!host.shown()) return;
      if (answer.results.some((r) => r.status === "invalid")) {
        host.status({ kind: "failed", reason: "메모 한 줄의 형식이 올바르지 않아 그 줄은 저장하지 못했습니다. 고친 뒤 다시 입력하세요." });
      } else if (memoSettled(link.sync)) host.status({ kind: "saved" });
    } catch (err) {
      const status = err instanceof ApiError && err.status ? err.status : undefined;
      if (isGoneError(err) || isNoteRevisionError(err)) {
        step(link, { t: "writeFailed", post, status });
        host.gone(isNoteRevisionError(err));
        return;
      }
      if (status !== undefined && status < 500) {
        step(link, { t: "writeFailed", post, status });
        if (host.shown()) host.status({ kind: "failed", reason: errMsg(err) });
        if (status === 403) host.refused?.();
        return;
      }
      step(link, { t: "writeFailed", post });
      if (host.shown() && !post.keepalive) host.status({ kind: "failed", reason: errMsg(err) || "연결 오류", offline: status === undefined });
    } finally {
      done();
    }
  })();
  link.inflight.add(task);
  void task.finally(() => link.inflight.delete(task));
}

function read(link: NoteMemoLink): void {
  if (link.closed) return;
  void (async () => {
    try {
      const snap = await readMemo(link.host.sid);
      step(link, { t: "loaded", snap });
    } catch (err) {
      if (link.closed) return;
      const status = err instanceof ApiError && err.status ? err.status : undefined;
      step(link, { t: "readFailed", status });
      if (isGoneError(err) || isNoteRevisionError(err)) link.host.gone(isNoteRevisionError(err));
    }
  })();
}

function textOf(el: { value: string }): string {
  return el.value.replace(/ /g, " ");
}

export function typeMemo(link: NoteMemoLink, id: string, el: { value: string; selectionEnd?: number | null }): void {
  const before = selectionBefore.get(el);
  selectionBefore.delete(el);
  const line = link.sync.lines.get(id);
  const text = textOf(el);
  const splice = line && before && before.value === line.text ? editOf(line.text, text, before.range, el.selectionEnd ?? undefined) : undefined;
  step(link, { t: "input", id, text, splice });
}

export function composeMemo(link: NoteMemoLink, id: string, on: boolean, el?: { value: string }): void {
  if (!on && el && link.sync.lines.get(id)?.text !== textOf(el)) step(link, { t: "input", id, text: textOf(el) });
  step(link, { t: "compose", id, on });
}

export const enterMemo = (link: NoteMemoLink, after: string): string | null => step(link, { t: "enter", after })?.focus ?? null;
export const removeMemo = (link: NoteMemoLink, id: string): string | null => step(link, { t: "remove", id })?.focus ?? null;
export const restoreMemo = (link: NoteMemoLink): string | null => step(link, { t: "restore" })?.focus ?? null;
export const clipMemo = (link: NoteMemoLink, kind: "cut" | "copy", id: string, text: string) => { step(link, { t: "clip", kind, id, text }); };
export const pasteMemo = (link: NoteMemoLink, id: string, text: string) => { step(link, { t: "paste", id, text }); };
export const rereadMemo = (link: NoteMemoLink) => { step(link, { t: "hello" }); };

export function keepaliveMemo(link: NoteMemoLink): void {
  step(link, { t: "leave" });
  closeNoteMemo(link);
}

const inFlight = (link: NoteMemoLink) => link.inflight.size > 0 || !memoSettled(link.sync);

export function memoUnsettled(link: NoteMemoLink): boolean {
  return inFlight(link) || unsavedMemo(link.sync).length > 0;
}

export async function settleMemo(link: NoteMemoLink, until: number): Promise<void> {
  while (!link.closed && link.host.writable() && Date.now() < until && inFlight(link)) {
    if (link.sync.due !== null) step(link, { t: "tick" }, Math.max(Date.now(), link.sync.due));
    if (link.inflight.size) await Promise.race([Promise.all([...link.inflight]), new Promise((r) => setTimeout(r, Math.max(0, until - Date.now())))]);
    else await new Promise((r) => setTimeout(r, SETTLE_POLL_MS));
  }
}

export async function settleMemoWithin(link: NoteMemoLink, ms: number): Promise<void> {
  await settleMemo(link, Date.now() + ms);
}
