import { otherEditorNames } from "../../lib/live-core.ts";
// 회의록 직접 편집·백필. 원문(Markdown)을 고치고 미리보기로 확인한 뒤 "백필"을 누르면 서버가 새 판본을
// 쌓고 목록 제목을 맞춘다. HWPX는 내려받기에서 따로 만든다(저장 때 같이 기다리지 않는다).
// 위키 재등재는 기존 위키 반영 버튼과 같은 경로(확인 대화상자 포함)로
// 이어서 요청한다. 고치는 중인 내용은 브라우저에 보관해 창을 닫아도 다음 편집에서 되살린다.
import * as Y from "yjs";
import { createStore } from "../../lib/store.ts";
import { liveStore, onLive, sendLive } from "../../lib/live.ts";
import { TEXT_KEY, SeqTracker, applyLocalText, keepSelection, openShared, toB64, fromB64 } from "./coedit-core.ts";
import { ApiError, errMsg, getJSON, postJSON, q } from "../../lib/api.ts";
import { toast } from "../../lib/toast.ts";
import { askConfirm, confirmPending } from "../../lib/confirm.ts";
import { WIKI_FEATURES } from "../../lib/config.ts";
import { noteAccount } from "../../lib/offline-shell.ts";
import { reg } from "../../registry.ts";
import { pastStore, patchSession, recheckAccessAfterRefusal } from "../past/past-store.ts";
import { HWPX_TEMPLATES, fetchSession, wsOp, wsStore } from "./workspace-store.ts";
import { reflectWiki } from "./reflect-wiki.ts";
import { buildChangedInfoPayload, buildInfoPayload, infoDirty, infoDraftFrom, savedInfoDraft, type InfoDraft } from "./info-adapter.ts";
import { joinMinutesHeader, minutesOffset, splitMinutesHeader } from "./minutes-split.ts";
import { projectOptions } from "../note/options.ts";
import { noteStore, refreshNoteInfo } from "../note/note-store.ts";
import { backfillSummary, draftKey as accountDraftKey, editStorageKey, findStaleDraft, needsWikiRefresh,
  parseDraftKey as parseAccountDraftKey, type BackfillResult } from "./backfill.ts";

const PREVIEW_DELAY_MS = 400;
const draftKey = (sid: string, base: number) => accountDraftKey(sid, base, noteAccount());
const parseDraftKey = (key: string) => parseAccountDraftKey(key, noteAccount());

/** 미리보기 요청이 실패했을 때 미리보기 칸 대신 보이는 문구 앞부분. */
export const PREVIEW_FAILED_PREFIX = "미리보기를 만들지 못했습니다";

/** 미리보기 실패 안내인지. 미리보기 HTML이 비었을 때 로딩 중과 실패를 가른다. */
export const isPreviewFailedMsg = (msg: string): boolean => msg.startsWith(PREVIEW_FAILED_PREFIX);

export const PERSONAL_CANCEL_NOTE = "편집을 취소했습니다.";

type VersionsOrUnknown = number[] | null;

export interface EditState {
  archiveReview: { key: string; text: string; applied: boolean } | null;
  open: boolean;
  generation: number;
  sid: string | null;
  base: number | null;
  /** Saved version whose canonical header/info have been read (a peer save may advance base first). */
  canonicalBase: number | null;
  text: string;
  original: string;
  previewHtml: string;
  /** 미리보기 요청의 실패 사유. 저장·협업 안내(msg)와 별개로 두어 저장 시도가 지우지 않는다. */
  previewError: string;
  /** 형식 검사에서 걸린 곳. 비어 있어야 백필할 수 있다. */
  errors: string[];
  pane: "source" | "preview";
  busy: boolean;
  /** A retired room stays fenced until current minutes have been read and admitted again. */
  resetPending: boolean;
  /** 편집 중 안내(되살림·충돌·실패). */
  msg: string;
  /** 백필 결과 안내. 같은 회의를 보는 동안만 보인다. */
  note: string[];
  noteFor: string | null;
  /** 함께 편집(상시 연결이 있을 때). 고친 내용이 서버에 바로 쌓이고 같이 연 사람에게 보인다. */
  shared: boolean;
  /** 같은 회의록을 지금 편집 중인 사람 이름(나 포함). */
  coeditors: string[];
  /** 새 기준 원문과 보관 초안을 함께 확인할 때의 이전 기준 판본. */
  rebasedFrom: number | null;
  origins: VersionsOrUnknown;
  /** Browser recovery key, kept stable when shared save events advance base. */
  recoveryBase: number | null;
  /** Exact owned key, including a separate copy when another draft occupies the version key. */
  recoveryKey: string | null;
  /** Last durable copy we own; a failed write must not adopt a newer independent draft. */
  recoveryText: string | null;
  recoveryInfo: string | null;
  /** Set-aside shared copies; selecting one opens the existing private comparison editor. */
  sharedDrafts: { key: string; base: number; temporary?: boolean }[];
  /** 편집 모드의 정보 줄 값(고치는 중)과, 편집을 열 때의 값(바뀌었는지 비교용). 저장은 본문과 함께 한 요청으로 보낸다. */
  info: InfoDraft | null;
  infoBase: InfoDraft | null;
  /** Retained field edits are reviewed separately; only an explicit action applies them. */
  recoveredInfo: Partial<InfoDraft> | null;
  infoRecoveryKey: string | null;
  infoRecoveryText: string | null;
  infoRecoveryInfo: string | null;
}

const initial = (): EditState => ({
  open: false, generation: 0, sid: null, base: null, canonicalBase: null, text: "", original: "", previewHtml: "", previewError: "", errors: [],
  pane: "source", busy: false, resetPending: false, msg: "", note: [], noteFor: null, shared: false, coeditors: [], rebasedFrom: null, origins: [], recoveryBase: null, recoveryKey: null, recoveryText: null,
  info: null, infoBase: null, recoveredInfo: null, infoRecoveryKey: null, infoRecoveryText: null, infoRecoveryInfo: null,
  recoveryInfo: null, sharedDrafts: [], archiveReview: null,
});

/** 편집을 열 때 정보 줄 값을 잡는다(고르는 회의의 서버 저장본). */
function openInfo(): Pick<EditState, "info" | "infoBase"> {
  const d = infoDraftFrom(pastStore.get().selected, noteStore.get().info);
  const minutesAttendees = savedInfoDraft(wsStore().get().savedMeetingInfo)?.participantsText;
  d.participantsText ||= minutesAttendees ?? "";
  return { info: { ...d }, infoBase: { ...d } };
}

function currentInfo(data: Record<string, any>): Pick<EditState, "info" | "infoBase"> {
  const info = savedInfoDraft(data.info);
  return { info, infoBase: info ? { ...info } : null };
}

function infoPatch(st: EditState): Partial<InfoDraft> | null {
  const patch: Partial<InfoDraft> = { ...st.recoveredInfo };
  if (st.info && st.infoBase) {
    for (const key of Object.keys(st.info) as (keyof InfoDraft)[]) {
      if (st.info[key].trim() !== st.infoBase[key].trim()) patch[key] = st.info[key];
    }
  }
  return Object.keys(patch).length ? patch : null;
}

function readInfoCopy(key: string, raw = readDraftByKey(`${key}:info`)): Partial<InfoDraft> | null {
  try {
    const value = JSON.parse(raw ?? "null");
    const fields = ["title", "date", "timeStart", "timeEnd", "venue", "participantsText", "agenda", "projectValue", "projectEtc"];
    if (!value || typeof value !== "object" || Array.isArray(value)
      || Object.entries(value).some(([k, v]) => !fields.includes(k) || typeof v !== "string")) return null;
    return value;
  } catch { return null; }
}

/** Every editing path owns only the body; hidden fields always come from the saved version. */
function canonicalText(original: string, text: string): string {
  return joinMinutesHeader(splitMinutesHeader(original).parts, splitMinutesHeader(text).body);
}

function inputText(st: EditState): string {
  const el = document.getElementById("mtg-edit-source-past") as HTMLTextAreaElement | null;
  return el ? joinMinutesHeader(splitMinutesHeader(st.original).parts, el.value) : canonicalText(st.original, st.text);
}

function focusSoon(get: () => unknown, retries = 0): void {
  const attempt = (left: number) => {
    let el: { focus?: () => void; disabled?: boolean } | null | undefined;
    try {
      el = get() as typeof el;
      if (el && !el.disabled) el.focus?.();
    } catch {}
    if (left > 0 && typeof window !== "undefined" && (!el || el.disabled)) window.setTimeout(() => attempt(left - 1), 50);
  };
  attempt(retries);
}

let sourceFocusOwed = false;

function typingElsewhere(): boolean {
  const el = document.activeElement as HTMLElement | null | undefined;
  return !!el && el.id !== "mtg-edit-source-past" && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
}

function focusEditSource(left = 20): void {
  if (!sourceFocusOwed || typeof document === "undefined") return;
  if (typingElsewhere()) {
    sourceFocusOwed = false;
    return;
  }
  const el = document.getElementById("mtg-edit-source-past") as { focus?: () => void; disabled?: boolean } | null;
  if (el && !el.disabled) {
    el.focus?.();
    sourceFocusOwed = false;
  } else if (left > 0 && typeof window !== "undefined") {
    window.setTimeout(() => focusEditSource(left - 1), 50);
  }
}

function oweSourceFocus(): void {
  sourceFocusOwed = true;
  focusEditSource();
}

function focusEditButton(): void {
  sourceFocusOwed = false;
  focusSoon(() => document.querySelector<HTMLElement>('button[aria-label="편집"]'), 20);
}

function retainInfo(st = store.get()): boolean {
  const patch = infoPatch(st);
  return !st.open || !st.sid || st.base == null || !patch
    || keepSharedCopy(st.sid, st.base, inputText(st), currentOrigins(st), undefined, patch);
}

const store = createStore<EditState>(initial());
export const editStore = () => store;

let timer: number | null = null;
let editSeq = 0;
// A failed browser write must not destroy the only live copy. These tab-local keys use the same
// review/ownership paths as durable drafts; they are explicitly labelled and never claim reload safety.
const memoryDrafts = new Map<string, string>();

function readDraft(sid: string, base: number): string | null {
  return readDraftByKey(draftKey(sid, base));
}
function writeDraft(key: string, text: string | null, ownedText: string | null): boolean {
  if (memoryDrafts.has(key)) {
    const stored = memoryDrafts.get(key)!;
    if (stored !== text && stored !== ownedText) return false;
    if (text == null) memoryDrafts.delete(key);
    else memoryDrafts.set(key, text);
    return true; // Never mutate an independent localStorage entry at a tab-local key.
  }
  try {
    const stored = localStorage.getItem(key);
    if (stored !== null && stored !== text && stored !== ownedText) return false;
    if (stored === text) return true;
    if (text == null) localStorage.removeItem(key);
    else localStorage.setItem(key, text);
    return true;
  } catch { return false; /* 보관 실패는 편집을 막지 않는다 */ }
}
type DraftCopy = { base: number; key: string; text: string | null; info: string | null };

function joinOrigins(...parts: VersionsOrUnknown[]): VersionsOrUnknown {
  const all = new Set<number>();
  for (const part of parts) {
    if (part === null) return null;
    for (const version of part) all.add(version);
  }
  return [...all].sort((a, b) => a - b);
}

function currentOrigins(st: EditState): VersionsOrUnknown {
  return joinOrigins(st.origins, st.base == null ? [] : [st.base]);
}

function draftOrigins(key: string): VersionsOrUnknown {
  const base = parseDraftKey(key)?.base;
  if (base === undefined) return null;
  const raw = readDraftByKey(`${key}:from`);
  if (raw === null) return [base];
  try {
    const from: unknown = JSON.parse(raw);
    return Array.isArray(from) && from.every((version): version is number => Number.isInteger(version))
      ? joinOrigins(from, [base]) : null;
  } catch { return null; }
}

function recordOrigins(key: string, origins: VersionsOrUnknown): boolean {
  const kept = JSON.stringify(draftOrigins(key));
  const next = JSON.stringify(joinOrigins(draftOrigins(key), origins));
  if (next === kept) return true;
  if (memoryDrafts.has(key)) {
    memoryDrafts.set(`${key}:from`, next);
    return true;
  }
  return writeDraft(`${key}:from`, next, readDraftByKey(`${key}:from`));
}

function dropOrigins(key: string): void {
  writeDraft(`${key}:from`, null, readDraftByKey(`${key}:from`));
}

function writeBody(key: string, text: string, ownedText: string | null, origins: VersionsOrUnknown): boolean {
  // Metadata copies are immutable: a body edit gets its own slot instead of changing the pair.
  if (readDraftByKey(`${key}:info`) !== null) return false;
  const stored = readDraftByKey(key);
  if (stored !== null && stored !== text && stored !== ownedText) return false;
  if (recordOrigins(key, origins) && writeDraft(key, text, ownedText)) return true;
  if (stored === null) dropOrigins(key);
  return false;
}

function editToken(): string {
  return Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) => n.toString(36)).join("-");
}

/** Move only into an empty or owned slot; keep an occupied destination and our fallback separately. */
function storeDraft(sid: string, base: number, text: string, previous: DraftCopy, origins: VersionsOrUnknown): DraftCopy {
  const key = draftKey(sid, base);
  if (writeBody(key, text, key === previous.key ? previous.text : null, origins)) {
    if (key !== previous.key && previous.info === null) consumeDraft(previous.key, previous.text);
    return { base, key, text, info: null };
  }
  if (key !== previous.key && previous.info === null && writeBody(previous.key, text, previous.text, origins)) return { ...previous, text };
  const other = readDraftByKey(previous.key);
  if (previous.info !== null || readDraftByKey(`${previous.key}:info`) !== previous.info
    || (other != null && other !== previous.text && other !== text)) {
    // Even the fallback was replaced independently. A separate copy remains discoverable on reopen.
    const token = editToken();
    const copyKey = `${draftKey(sid, previous.base)}:copy:${token}`;
    if (writeBody(copyKey, text, null, origins)) return { base: previous.base, key: copyKey, text, info: null };
  }
  return previous; // A storage failure never changes ownership of the last durable copy.
}
function keepDraft(text: string): void {
  const st = store.get();
  if (text === st.original && st.recoveryInfo !== null) return;
  const base = st.recoveryBase ?? (st.shared ? null : st.base);
  if (!st.sid || base == null) return;
  const previous = { base, key: st.recoveryKey ?? draftKey(st.sid, base), text: st.recoveryText, info: st.recoveryInfo };
  const copy = text !== st.original ? storeDraft(st.sid, base, text, previous, currentOrigins(st))
    : consumeDraft(previous.key, previous.text, previous.info) ? { ...previous, text: null, info: null } : previous;
  store.set({ recoveryBase: copy.base, recoveryKey: copy.key, recoveryText: copy.text, recoveryInfo: copy.info });
}
function consumeDraft(key: string, text: string | null, info: string | null = null): boolean {
  if (readDraftByKey(`${key}:raw`) !== null) return false;
  if (text == null) return true;
  // Compare the captured pair before deleting either side, including an info-only replacement.
  if (readDraftByKey(`${key}:info`) !== info) return false;
  if (!writeDraft(key, null, text)) return false;
  if (info != null) writeDraft(`${key}:info`, null, info);
  dropOrigins(key);
  return true;
}
/** 브라우저에 남은 모든 보관 열쇠. 낡은 기준 판본의 초안을 찾을 때 쓴다. */
function allDraftKeys(): string[] {
  const out: string[] = [];
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k) out.push(k);
    }
  } catch { /* 보관 읽기 실패는 되살리기를 건너뛴다 */ }
  return [...new Set([...out, ...memoryDrafts.keys()])];
}
function readDraftByKey(key: string): string | null {
  if (memoryDrafts.has(key)) return memoryDrafts.get(key)!;
  try { return localStorage.getItem(key); } catch { return null; }
}

export function isStaleRecoveryDraft(base: number, current: number | null): boolean {
  return current != null && base < current;
}

function dismissedKey(sid: string): string {
  return editStorageKey(`dismissed:${sid}`, noteAccount());
}

function dismissedArchivesKey(sid: string): string {
  return editStorageKey(`dismissed-archives:${sid}`, noteAccount());
}

function archiveRefsKey(sid: string): string {
  return editStorageKey(`archive-refs:${sid}`, noteAccount());
}

function readStringSet(key: string): Set<string> {
  try {
    const raw = readDraftByKey(key);
    if (!raw) return new Set();
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    return new Set(parsed.filter((entry): entry is string => typeof entry === "string"));
  } catch { return new Set(); }
}

function readDismissed(sid: string): Set<string> {
  return readStringSet(dismissedKey(sid));
}

function readDismissedArchives(sid: string): Set<string> {
  return readStringSet(dismissedArchivesKey(sid));
}

function readArchiveRefs(sid: string): Record<string, string> {
  try {
    const raw = readDraftByKey(archiveRefsKey(sid));
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const refs: Record<string, string> = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof value === "string") refs[key] = value;
    }
    return refs;
  } catch { return {}; }
}

function writeFallbackBacked(key: string, raw: string): void {
  try {
    localStorage.setItem(key, raw);
    memoryDrafts.delete(key);
  } catch { memoryDrafts.set(key, raw); }
}

function addDismissed(sid: string, id: string): void {
  const next = readDismissed(sid);
  if (next.has(id)) return;
  next.add(id);
  writeFallbackBacked(dismissedKey(sid), JSON.stringify([...next]));
}

function addDismissedArchive(sid: string, ref: string): void {
  const next = readDismissedArchives(sid);
  if (next.has(ref)) return;
  next.add(ref);
  writeFallbackBacked(dismissedArchivesKey(sid), JSON.stringify([...next]));
}

function recordArchiveRef(sid: string, key: string, ref: string): void {
  const refs = readArchiveRefs(sid);
  if (refs[key] === ref) return;
  refs[key] = ref;
  writeFallbackBacked(archiveRefsKey(sid), JSON.stringify(refs));
}

function noteHandledArchive(sid: string, key: string): void {
  const ref = readArchiveRefs(sid)[key];
  if (ref) addDismissedArchive(sid, ref);
}

function sharedDrafts(sid: string): EditState["sharedDrafts"] {
  const dismissed = readDismissed(sid);
  return allDraftKeys().filter((key) => parseDraftKey(key)?.sid === sid
    && (key.includes(":copy:shared-") || readInfoCopy(key) !== null)
    && !dismissed.has(key))
    .map((key) => ({ key, base: parseDraftKey(key)!.base, temporary: memoryDrafts.has(key) }));
}

function keepSharedCopy(sid: string, base: number, text: string, origins: VersionsOrUnknown, id: string = editToken(), info: Partial<InfoDraft> | null = null, onKey?: (key: string) => void): boolean {
  const rawInfo = JSON.stringify(info);
  const existing = allDraftKeys().find((key) => parseDraftKey(key)?.sid === sid && readDraftByKey(key) === text
    && JSON.stringify(readInfoCopy(key)) === rawInfo);
  if (existing && !memoryDrafts.has(existing) && recordOrigins(existing, origins)) {
    onKey?.(existing);
    return true;
  }
  // Immutable shared copies never take ownership of an independently edited private draft.
  const key = `${draftKey(sid, base)}:copy:shared-${id}`;
  if (writeBody(key, text, null, origins)) {
    if (!info || writeDraft(`${key}:info`, rawInfo, null)) {
      onKey?.(key);
      return true;
    }
    consumeDraft(key, text); // Remove only the just-written, still unchanged partial pair.
  }
  const temporaryKey = `${draftKey(sid, base)}:copy:shared-memory-${editToken()}`;
  memoryDrafts.set(temporaryKey, text);
  recordOrigins(temporaryKey, origins);
  if (info) memoryDrafts.set(`${temporaryKey}:info`, rawInfo);
  onKey?.(temporaryKey);
  return false;
}

function keepArchiveCopy(sid: string, base: number, text: string, id: string): string {
  const prefix = `${draftKey(sid, base)}:copy:shared-${id}`;
  const dupe = allDraftKeys().find(key => key.startsWith(prefix) && parseDraftKey(key)?.sid === sid
    && readDraftByKey(key) === text && readDraftByKey(`${key}:raw`) === text && !readInfoCopy(key));
  if (dupe) return dupe;
  let key = prefix;
  if (readDraftByKey(key) !== null || readDraftByKey(`${key}:raw`) !== null || readDraftByKey(`${key}:info`) !== null)
    key = `${prefix}-${editToken()}`;
  if (writeDraft(`${key}:raw`, text, null)) {
    if (writeDraft(key, text, null)) return key;
    writeDraft(`${key}:raw`, null, text);
  }
  const temporaryKey = `${prefix}-memory-${editToken()}`;
  memoryDrafts.set(temporaryKey, text);
  memoryDrafts.set(`${temporaryKey}:raw`, text);
  return temporaryKey;
}

export function keepEditOnDevice(): boolean {
  return !store.get().open || retainShared();
}

/** Preserve the textarea and also the peer bytes held during composition, before any detach. */
function retainShared(): boolean {
  const st = store.get();
  let durable = retainInfo(st);
  if (!st.open || !st.sid || st.base == null) return durable;
  if (!st.shared) {
    const input = inputText(st);
    keepDraft(input);
    durable = !memoryDrafts.has(store.get().recoveryKey ?? "") && durable;
    if (input !== st.original && store.get().recoveryText !== input)
      durable = keepSharedCopy(st.sid, st.base, input, currentOrigins(st)) && durable;
    return durable;
  }
  if (st.recoveryBase != null) keepDraft(st.text);
  const input = inputText(st);
  if (input !== st.original) durable = keepSharedCopy(st.sid, st.base, input, currentOrigins(st)) && durable;
  if (st.text !== st.original) durable = keepSharedCopy(st.sid, st.base, st.text, currentOrigins(st)) && durable;
  if (!sharedDoc) return durable;
  const copy = new Y.Doc();
  try {
    Y.applyUpdate(copy, Y.encodeStateAsUpdate(sharedDoc), "remote");
    applyLocalText(copy, canonicalText(copy.getText(TEXT_KEY).toString(), input));
    for (const { u } of held) Y.applyUpdate(copy, u, "remote");
    for (const event of beforeState) {
      if (event.t === "edit.update" && typeof event.u === "string"
        && (!roomId || event.room === roomId)) Y.applyUpdate(copy, fromB64(event.u), "remote");
    }
    const text = canonicalText(st.original, copy.getText(TEXT_KEY).toString());
    if (text !== st.original) durable = keepSharedCopy(st.sid, st.base, text, currentOrigins(st)) && durable;
  } finally { copy.destroy(); }
  return durable;
}

const templateLabel = (id: string) => HWPX_TEMPLATES.find((t) => t.value === id)?.label ?? id;

/** 함께 편집 중인 공유 문서(하나)와 그 문서가 속한 회의. 회의가 바뀌면 문서를 다시 연다(#338). */
let sharedDoc: Y.Doc | null = null;
let sharedSid: string | null = null;

function closeShared(preserve = true, leave = true): boolean {
  const durable = !preserve || retainShared();
  const leavingJoin = joinId ?? undefined;
  invalidateJoin();
  joinId = null;
  roomId = null;
  held = [];
  composing = false;
  compositionGeneration = null;
  const st = store.get();
  if (leave && st.shared && st.sid) sendLive({ t: "edit.leave", sid: st.sid, join: leavingJoin });
  sharedDoc?.destroy();
  sharedDoc = null;
  sharedSid = null;
  return durable;
}

/** 한글 조합 중(ㄱ→가→각)이면 남의 변경을 바로 넣지 않고 모아 둔다. 조합 중인 입력란 값을 바꾸면
 *  브라우저가 조합을 깨거나 글자를 잃는다. 조합 중에는 공유 문서도 그대로 두어야, 조합 중 입력을
 *  문서와 비교할 때 남의 글을 지운 것으로 읽지 않는다. */
let composing = false;
// Scoped UI input retires with its editor generation; unscoped callers own a continuous composition.
let compositionGeneration: number | null = null;
let held: { seq: number | null; u: Uint8Array }[] = [];
/** 서버 기록 중 문서에 빠짐없이 들어간 연속 앞부분의 끝. 스냅샷은 compact가 가리킨 경계까지 다 넣은 뒤에만 보낸다. */
const seqs = new SeqTracker();
let pendingCompact: number | null = null;
let joined = false;
let pendingUpdates = 0;
let joinId: string | null = null;
let roomId: string | null = null;
let beforeState: Record<string, any>[] = [];
/** Bounded rejoins when the room keeps serving a retired base (#707). */
const MAX_STALE_ROOM_REJOINS = 3;
let staleRoomRejoins = 0;
/** Budget exhausted: stay fenced until an explicit retry/start; auto hello recovery must not rejoin. */
let staleRoomExhausted = false;

function fenceStaleRoom(roomBase: number, currentBase: number): void {
  const st = store.get();
  if (!st.open || !st.sid) return;
  const sid = st.sid;
  staleRoomExhausted = true;
  closeShared(true, true);
  store.set({ busy: false, resetPending: true, shared: true, previewHtml: "", previewError: "", errors: [],
    sharedDrafts: sharedDrafts(sid),
    msg: `함께 편집 방(v${roomBase})과 새 판본(v${currentBase})이 달라 함께 편집을 열 수 없습니다. 새 판본 다시 열기를 눌러 다시 시도하세요.` });
}

function fenceStaleRoomGeneration(): void {
  const st = store.get();
  if (!st.open || !st.sid) return;
  const sid = st.sid;
  staleRoomExhausted = true;
  closeShared(true, true);
  store.set({ busy: false, resetPending: true, shared: true, previewHtml: "", previewError: "", errors: [],
    sharedDrafts: sharedDrafts(sid),
    msg: "함께 편집 방이 바뀌어 멈췄습니다. 새 판본 다시 열기를 눌러 다시 시도하세요." });
}

function invalidateJoin(): void {
  joined = false;
  pendingUpdates = 0;
  beforeState = [];
  pendingCompact = null;
  seqs.reset(0, 0);
  // Preserve unapplied bytes and local input, but never reuse numbers from an old join.
  for (const update of held) update.seq = null;
}

function joinLive(sid: string): boolean {
  invalidateJoin();
  joinId = editToken();
  return sendLive({ t: "edit.join", sid, join: joinId });
}

function roomFields(): Record<string, string> {
  return roomId && joinId ? { join: joinId, room: roomId } : {};
}

function sendSharedUpdate(sid: string, u: string): void {
  pendingUpdates += 1;
  sendLive({ t: "edit.update", sid, u, ...roomFields() });
}

function schedulePreview(): void {
  if (timer !== null) window.clearTimeout(timer);
  const generation = editSeq;
  timer = window.setTimeout(() => {
    if (generation === editSeq) void editOp().refreshPreview();
  }, PREVIEW_DELAY_MS);
}

/** Fetch the winning saved version before seeding; no old document enters a new room. */
async function rejoinCurrent(): Promise<void> {
  const st = store.get();
  if (!st.open || !st.sid) return;
  const generation = ++editSeq;
  if (timer !== null) window.clearTimeout(timer);
  const durable = closeShared(true, false);
  store.set({ generation, busy: true, resetPending: true, shared: true, previewHtml: "", previewError: "", errors: [],
    sharedDrafts: sharedDrafts(st.sid) });
  try {
    const data = await getJSON(`/api/meetings/minutes?${q({ session_id: st.sid!, version: "current" })}`);
    if (generation !== editSeq || !store.get().open || store.get().sid !== st.sid) return;
    if (typeof data.minutes !== "string" || !Number.isInteger(Number(data.version)) || Number(data.version) <= 0)
      throw new Error("새 판본을 읽지 못했습니다. 다시 열기를 누르세요.");
    store.set({ base: Number(data.version), canonicalBase: Number(data.version), original: data.minutes, text: data.minutes,
      ...currentInfo(data), recoveredInfo: null, infoRecoveryKey: null, infoRecoveryText: null, infoRecoveryInfo: null,
      recoveryBase: null, recoveryKey: null, recoveryText: null, recoveryInfo: null, rebasedFrom: null, origins: [],
      sharedDrafts: sharedDrafts(st.sid!), msg: durable
        ? "새 판본을 열었습니다. 보관한 공유 초안은 검토 후 따로 저장할 수 있습니다."
        : "새 판본을 열었습니다. 보관에 실패한 초안은 이 창에 남겼습니다. 창을 닫기 전에 검토해 저장하세요." });
    if (!joinLive(st.sid!)) store.set({ busy: false, msg: "연결되면 새 판본을 다시 열어 주세요. 초안은 검토 목록에 남아 있습니다." });
  } catch (err) {
    if (generation === editSeq) store.set({ busy: false, msg: errMsg(err) });
  }
}

/** A shared save keeps Yjs/body edits, but its saved header is authoritative. */
async function refreshCanonicalHeader(): Promise<boolean> {
  const before = store.get(), generation = editSeq, join = joinId, room = roomId;
  const current = () => generation === editSeq && store.get().open && store.get().sid === before.sid
    && store.get().base === before.base && joinId === join && roomId === room;
  try {
    const data = await getJSON(`/api/meetings/minutes?${q({ session_id: before.sid!, version: "current" })}`);
    if (!current()) return false;
    if (typeof data.minutes !== "string" || Number(data.version) !== before.base) {
      store.set({ msg: "새 저장본을 확인한 뒤 다시 저장해 주세요." });
      return false;
    }
    const st = store.get(), saved = currentInfo(data);
    const localPatch = infoPatch({ ...st, recoveredInfo: null }) ?? {};
    const text = canonicalText(data.minutes, inputText(st));
    let nextBase = saved.infoBase;
    if (saved.info && nextBase && st.infoBase) {
      nextBase = { ...nextBase };
      for (const key of Object.keys(localPatch) as (keyof InfoDraft)[]) nextBase[key] = st.infoBase[key];
    }
    store.set({ original: data.minutes, text, canonicalBase: before.base,
      ...(saved.info ? { infoBase: nextBase, info: { ...saved.info, ...localPatch } } : {}) });
    keepDraft(text);
    schedulePreview();
    return true;
  } catch (err) {
    if (current()) store.set({ msg: errMsg(err) });
    return false;
  }
}

function tryCompact(): void {
  if (!joined || pendingCompact == null || !sharedDoc) return;
  if (composing || held.length) return;
  if (seqs.applied < pendingCompact - 1) return; // 아직 못 받은(못 넣은) 변경이 있다: 그것까지 온 뒤에 보낸다
  const n = pendingCompact;
  pendingCompact = null;
  sendLive({ t: "edit.snapshot", sid: store.get().sid, u: toB64(Y.encodeStateAsUpdate(sharedDoc)), n, ...roomFields() });
}

export function setComposing(on: boolean, generation?: number): void {
  if ((generation !== undefined && generation !== editSeq) || store.get().resetPending) return;
  composing = on;
  compositionGeneration = on ? generation ?? null : null;
  if (on || (!held.length && pendingCompact == null)) return;
  const doc = sharedDoc;
  const callbackGeneration = editSeq;
  // 조합을 끝낸 마지막 입력(onChange)이 먼저 처리되도록 한 박자 뒤에 넣는다.
  window.setTimeout(() => {
    if (callbackGeneration !== editSeq || composing || !doc || sharedDoc !== doc) return;
    const updates = held.splice(0);
    if (updates.length) applyRemote((d) => { for (const { u } of updates) Y.applyUpdate(d, u, "remote"); });
    for (const { seq } of updates) if (seq !== null) seqs.add(seq);
    tryCompact();
  }, 0);
}

/** 다른 사람의 변경을 넣으면서 입력란 커서를 같은 글자 자리에 둔다. */
function applyRemote(apply: (doc: Y.Doc) => void): void {
  const doc = sharedDoc;
  if (!doc) return;
  const el = document.getElementById("mtg-edit-source-past") as HTMLTextAreaElement | null;
  const before = doc.getText(TEXT_KEY).toString();
  const sel = keepSelection(doc, {
    start: minutesOffset(before, el?.selectionStart ?? 0, true),
    end: minutesOffset(before, el?.selectionEnd ?? 0, true),
  }, () => apply(doc));
  const raw = doc.getText(TEXT_KEY).toString();
  const text = canonicalText(store.get().original, raw);
  const body = splitMinutesHeader(text).body;
  // 입력란에 바로 넣고 같은 순간에 커서를 되돌린다. 화면을 다시 그릴 때까지 기다리면 그 사이 친 글자가
  // 맨 끝(값이 바뀌면 커서가 가는 곳)에 붙는다. 저장소 값도 같게 맞춰 React가 다시 덮어쓰지 않게 한다.
  if (el && el.value !== body) {
    const focused = document.activeElement === el;
    el.value = body;
    if (focused) el.setSelectionRange(minutesOffset(raw, sel.start, false), minutesOffset(raw, sel.end, false));
  }
  store.set({ text });
  keepDraft(text);
}

export interface EditOps {
  restoreSaved(): Promise<void>;
  applyArchive(): void;
  start(): Promise<void>;
  retryReset(generation?: number): Promise<void>;
  cancel(): void;
  recoverDraft(key: string): Promise<void>;
  discardDraft(key: string): void;
  setText(text: string, generation?: number): void;
  setPane(pane: "source" | "preview"): void;
  setInfo(patch: Partial<InfoDraft>, generation?: number): void;
  restoreInfo(generation?: number): void;
  refreshPreview(): Promise<void>;
  backfill(): Promise<void>;
  dismissNote(): void;
}

let opsCache: EditOps | null = null;

export function editOp(): EditOps {
  const cached = opsCache;
  if (cached) return cached;
  const ws = wsStore();
  let boundSid = ws.get().sid;
  // 회의를 떠나는 순간 요청의 소유권도 끝난다. A→B→A로 돌아와도 옛 응답을 쓰지 않는다.
  ws.subscribe(() => {
    if (ws.get().sid === boundSid) return;
    boundSid = ws.get().sid;
    editSeq += 1;
    staleRoomRejoins = 0;
    staleRoomExhausted = false;
    if (timer !== null) window.clearTimeout(timer);
    timer = null;
    closeShared();
    const st = store.get();
    store.set({ ...initial(), note: st.note, noteFor: st.noteFor });
  });

  const ops: EditOps = {
    async restoreSaved() {
      const st = store.get();
      if (!st.open || !st.shared || !st.sid || st.busy || st.resetPending || !joined || !roomId || !joinId) return;
      if (composing || held.length || beforeState.length || pendingUpdates) {
        store.set({ msg: "편집 내용이 모두 반영된 뒤 다시 눌러 주세요." });
        return;
      }
      if (!retainShared()) {
        store.set({ sharedDrafts: sharedDrafts(st.sid), msg: "이 창의 초안을 보관하지 못해 되돌리기를 멈췄습니다. 창을 닫기 전에 초안을 따로 저장해 주세요." });
        return;
      }
      const generation = editSeq;
      const admission = Object.freeze({ ...roomFields(), screen: liveStore.get().me?.screen });
      const current = () => generation === editSeq && store.get().sid === st.sid && store.get().open;
      store.set({ busy: true, msg: "되돌릴 저장 판본을 확인하고 있습니다." });
      try {
        const review = await postJSON<{ expected: Readonly<{ version: number }> }>("/api/meetings/minutes/restore-shared", {
          session_id: st.sid, admission, review: true, next_seq: seqs.applied + 1,
        });
        if (!current()) return;
        const expected = Object.freeze(review.expected);
        const agreed = await askConfirm({ title: `저장된 판본 v${expected.version}으로 되돌릴까요?`, confirmLabel: "되돌리기", danger: true, description: `모든 편집자의 공유 본문이 함께 바뀝니다. 서버에 반영된 현재 본문은 먼저 보관하며 자동 삭제하지 않습니다. 보관 원문은 따로 검토할 수 있습니다.\n이 창의 회의 정보 수정은 별도 초안으로 남습니다. 다른 창의 미전송 입력은 그 창에서 확인해 주세요.` });
        if (!current()) return;
        if (!agreed) {
          store.set({ busy: false, msg: "되돌리기를 취소했습니다." });
          return;
        }
        if (!retainShared()) {
          store.set({ busy: false, sharedDrafts: sharedDrafts(st.sid), msg: "이 창의 초안을 보관하지 못해 되돌리기를 멈췄습니다. 초안을 따로 저장해 주세요." });
          return;
        }
        await postJSON("/api/meetings/minutes/restore-shared", { session_id: st.sid, admission, expected });
        if (current()) await rejoinCurrent();
      } catch (err) {
        if (current()) store.set({ busy: false, msg: errMsg(err) });
      }
    },
    applyArchive() {
      const st = store.get();
      if (!st.archiveReview || st.shared || st.busy || st.resetPending) return;
      const text = canonicalText(st.original, st.archiveReview.text);
      store.set({ text, archiveReview: { ...st.archiveReview, applied: true } });
      keepDraft(text);
      schedulePreview();
    },
    async retryReset(generation = editSeq) {
      const st = store.get();
      if (!(generation === editSeq && st.open && st.resetPending && !st.busy)) return;
      // 처음 열 때 원문을 읽지 못했다면(원문이 비어 있다) 공유 다시열기가 아니라
      // 판본 읽기부터 다시 시도한다. 공유 다시열기는 상시 연결 전용이라 연결이
      // 없으면 잠긴 채로 남는다.
      if (!st.original) { await ops.start(); return; }
      staleRoomRejoins = 0;
      staleRoomExhausted = false;
      await rejoinCurrent();
    },
    async start() {
      const st = ws.get();
      const base = st.currentVersion;
      if (!st.sid || base == null) return;
      const mySeq = ++editSeq;
      const stale = () => mySeq !== editSeq || ws.get().sid !== st.sid || ws.get().currentVersion !== base;
      let original = st.currentMinutesRaw, info: unknown;
      if (!original) {
        try {
          const data = await getJSON(`/api/meetings/minutes?${q({ session_id: st.sid, version: String(base) })}`);
          original = typeof data.minutes === "string" ? data.minutes : "";
          info = data.info;
        } catch (err) {
          if (stale()) return;
          // 편집 안내(msg)는 MinutesEditor가 열린 때만 화면에 나온다. 닫은 채로
          // msg만 남기면 실패가 보이지 않고 편집 단추가 먹통으로 보인다. 원문을
          // 읽을 때까지 잠그고(resetPending) 열어 실패 사유와 다시 열기를 보인다.
          store.set({ open: true, generation: mySeq, sid: st.sid, base, original: "", text: "",
            resetPending: true, busy: false, shared: false,
            msg: `원문을 불러오지 못했습니다: ${errMsg(err)}` });
          return;
        }
      }
      if (stale()) return;
      if (info !== undefined) wsStore().set({ savedMeetingInfo: info });
      staleRoomRejoins = 0;
      staleRoomExhausted = false;
      if (timer !== null) window.clearTimeout(timer);
      closeShared();
      // Another editor may already have committed these copies. They must not resurface
      // after a later correction, even if several older keys contain the same text.
      for (const key of allDraftKeys()) {
        const parsed = parseDraftKey(key);
        if (parsed?.sid === st.sid && parsed.base <= base && readDraftByKey(key) === original && !readInfoCopy(key)) {
          consumeDraft(key, original);
        }
      }
      const currentKey = draftKey(st.sid, base);
      const kept = readDraft(st.sid, base);
      const staleKey = kept == null || kept === original
        ? findStaleDraft(allDraftKeys().filter((key) => key !== currentKey && !key.includes(":copy:shared-")),
          st.sid, base, true, noteAccount()) : null;
      const draft = staleKey ? readDraftByKey(staleKey) : kept;
      const staleBase = staleKey ? parseDraftKey(staleKey)?.base : null;
      const restored = draft != null && draft !== original;
      // 보관 초안은 혼자 검토한 뒤 저장한다. 다른 사람이 쓰는 공유 문서를 초안으로 덮지 않는다.
      if (!restored && liveStore.get().link === "up" && joinLive(st.sid)) {
        // 함께 편집: 서버가 쌓아 둔 변경(edit.state)을 받으면 문서를 연다. 그 전에는 입력을 막는다.
        invalidateJoin();
        store.set({
          ...initial(), open: true, generation: mySeq, sid: st.sid, base, canonicalBase: base, original, text: original, shared: true, busy: true,
          sharedDrafts: sharedDrafts(st.sid),
          msg: "함께 편집하는 문서를 여는 중입니다.", ...openInfo(),
        });
        ws.set({ view: "doc", viewTouched: true });
        oweSourceFocus();
        return;
      }
      const previous = { base: staleBase ?? base, key: staleKey ?? currentKey, text: draft,
        info: readDraftByKey(`${staleKey ?? currentKey}:info`) };
      const text = restored ? canonicalText(original, draft) : original;
      const origins = restored ? draftOrigins(previous.key) : [];
      const copy = restored && staleKey ? storeDraft(st.sid, base, text, previous, origins) : previous;
      const recoveredInfo = restored ? readInfoCopy(previous.key, previous.info) : null;
      store.set({
        ...initial(), open: true, generation: mySeq, sid: st.sid, base, canonicalBase: base, original, text, ...openInfo(),
        recoveredInfo, infoRecoveryKey: recoveredInfo ? previous.key : null,
        infoRecoveryText: recoveredInfo ? previous.text : null, infoRecoveryInfo: recoveredInfo ? previous.info : null,
        rebasedFrom: restored ? staleBase ?? base : null, origins,
        recoveryBase: restored ? copy.base : null, recoveryKey: restored ? copy.key : null,
        recoveryText: restored ? copy.text : null, recoveryInfo: restored ? copy.info : null, sharedDrafts: sharedDrafts(st.sid),
        msg: restored ? (staleBase != null
          ? `v${staleBase}에서 고치던 내용을 가져왔습니다. 새 기준 원문과 비교한 뒤 저장하세요.`
          : "저장하지 않은 고친 내용을 되살렸습니다. 처음 원문으로 돌아가려면 취소 후 다시 편집하세요.") : "",
      });
      ws.set({ view: "doc", viewTouched: true });
      oweSourceFocus();
      void ops.refreshPreview();
    },

    async recoverDraft(key) {
      const st = store.get();
      const parsed = parseDraftKey(key);
      const text = readDraftByKey(key);
      const rawInfo = readDraftByKey(`${key}:info`);
      const recoveredInfo = readInfoCopy(key, rawInfo);
      const archiveRaw = readDraftByKey(`${key}:raw`);
      if (!st.open || (st.busy && !st.resetPending) || !st.sid || parsed?.sid !== st.sid || text == null) return;
      const generation = ++editSeq;
      if (!st.shared) keepDraft(st.text);
      closeShared();
      store.set({ generation, shared: false, busy: true });
      try {
        const data = await getJSON(`/api/meetings/minutes?${q({ session_id: st.sid, version: "current" })}`);
        if (generation !== editSeq || store.get().sid !== st.sid || !store.get().open) return;
        const recoveredText = archiveRaw === null ? canonicalText(data.minutes, text) : data.minutes;
        const origins = draftOrigins(key);
        const copy = recoveredInfo ? { base: parsed.base, key, text, info: rawInfo }
          : storeDraft(st.sid, Number(data.version), recoveredText, { base: parsed.base,
            key: archiveRaw === null ? key : `${draftKey(st.sid, Number(data.version))}:copy:${editToken()}`,
            text: archiveRaw === null ? text : null, info: rawInfo }, origins);
        if (!recoveredInfo) {
          addDismissed(st.sid, key);
          noteHandledArchive(st.sid, key);
        }
        store.set({ text: recoveredText, original: data.minutes, base: Number(data.version), canonicalBase: Number(data.version), shared: false, busy: false, resetPending: false,
          archiveReview: archiveRaw === null ? null : { key, text: archiveRaw, applied: false },
          ...currentInfo(data), recoveredInfo, infoRecoveryKey: recoveredInfo ? key : null,
          infoRecoveryText: recoveredInfo ? text : null, infoRecoveryInfo: recoveredInfo ? rawInfo : null,
          rebasedFrom: parsed.base, origins, recoveryBase: copy.base, recoveryKey: copy.key, recoveryText: copy.text, recoveryInfo: copy.info,
          sharedDrafts: sharedDrafts(st.sid), previewHtml: "", previewError: "", errors: [],
          msg: "보관한 초안입니다. 새 기준 원문과 비교한 뒤 저장하세요." });
        void ops.refreshPreview();
        oweSourceFocus();
      } catch (err) {
        if (generation === editSeq) store.set({ busy: false, msg: errMsg(err) });
      }
    },

    discardDraft(key: string) {
      const st = store.get();
      const parsed = parseDraftKey(key);
      if (!st.open || !st.sid || parsed?.sid !== st.sid) return;
      const text = readDraftByKey(key);
      if (text == null) return;
      const info = readDraftByKey(`${key}:info`);
      if (!consumeDraft(key, text, info)) {
        if (readDraftByKey(key) !== null && readDraftByKey(key) !== text) return;
        if (readDraftByKey(`${key}:info`) !== info) return;
      }
      addDismissed(st.sid, key);
      noteHandledArchive(st.sid, key);
      for (const suffix of ["", ":raw", ":info", ":from"]) {
        try { localStorage.removeItem(`${key}${suffix}`); } catch {}
        memoryDrafts.delete(`${key}${suffix}`);
      }
      store.set({ sharedDrafts: sharedDrafts(st.sid) });
    },

    cancel() {
      const st = store.get();
      if (st.sid && pastStore.get().accessLost?.sid === st.sid) return;
      staleRoomRejoins = 0;
      staleRoomExhausted = false;
      if (st.shared) {
        closeShared();
        editSeq += 1;
        if (timer !== null) window.clearTimeout(timer);
        store.set({ ...initial(), note: [...st.note, "공유 편집을 닫았습니다. 고친 본문은 공유 문서에 남아 있으며, 다시 편집하면 이어서 볼 수 있습니다. 회의 정보 수정은 이 창의 보관 초안에서 따로 검토하세요."], noteFor: st.sid });
        focusEditButton();
        return;
      }
      const close = () => {
        if (st.sid && st.base != null) consumeDraft(st.recoveryKey ?? draftKey(st.sid, st.recoveryBase ?? st.base), st.recoveryText, st.recoveryInfo);
        if (st.infoRecoveryKey) consumeDraft(st.infoRecoveryKey, st.infoRecoveryText, st.infoRecoveryInfo);
        editSeq += 1;
        if (timer !== null) window.clearTimeout(timer);
        store.set({ ...initial(), note: [...st.note.filter((line) => line !== PERSONAL_CANCEL_NOTE), PERSONAL_CANCEL_NOTE], noteFor: st.sid ?? st.noteFor });
        toast(PERSONAL_CANCEL_NOTE);
        focusEditButton();
      };
      if (!(st.text !== st.original || infoDirty(st.info, st.infoBase) || st.recoveredInfo)) { close(); return; }
      if (confirmPending()) return;
      const asked = editSeq;
      void askConfirm({ title: "편집을 닫을까요?", description: "고친 내용을 버리고 편집을 닫을까요? 버리면 되살릴 수 없습니다.", confirmLabel: "버리고 닫기", danger: true })
        .then((ok) => { if (ok && editSeq === asked && store.get().open) close(); });
    },

    setText(text, generation = editSeq) {
      const st = store.get();
      if (!st.open || st.resetPending || generation !== editSeq) return;
      text = canonicalText(st.original, text);
      store.set({ text });
      if (st.shared) {
        const doc = sharedDoc;
        // The Yjs splice changes only the body; a saved-header refresh must not delete peer body anchors.
        if (doc) applyLocalText(doc, canonicalText(doc.getText(TEXT_KEY).toString(), text));
      }
      keepDraft(text);
      schedulePreview();
    },

    setPane(pane) {
      store.set({ pane });
    },

    setInfo(patch, generation = editSeq) {
      const st = store.get();
      if (!st.open || !st.info || st.busy || st.resetPending || generation !== editSeq) return;
      store.set({ info: { ...st.info, ...patch } });
    },

    restoreInfo(generation = editSeq) {
      const st = store.get();
      if (!st.open || st.busy || st.resetPending || generation !== editSeq || !st.info || !st.recoveredInfo) return;
      store.set({ info: { ...st.info, ...st.recoveredInfo }, recoveredInfo: null });
    },

    async refreshPreview() {
      const st = store.get();
      if (!st.open || !st.sid) return;
      const mySeq = editSeq;
      const text = st.text;
      try {
        const data = await postJSON<{ html?: string | null; errors?: string[] }>(
          "/api/meetings/minutes/preview", { session_id: st.sid, minutes: text });
        if (mySeq !== editSeq || ws.get().sid !== st.sid || !store.get().open
          || store.get().sid !== st.sid || store.get().text !== text) return;
        const failedMsg = store.get().msg;
        store.set({ previewHtml: data.html ?? "", errors: Array.isArray(data.errors) ? data.errors : [], previewError: "",
          ...(isPreviewFailedMsg(failedMsg) ? { msg: "" } : {}) });
      } catch (err) {
        // 미리보기 실패는 편집을 막지 않는다. 낡은 미리보기를 그대로 두면 최신인 듯 보이고,
        // 처음 미리보기면 로딩 문구가 끝나지 않으므로 실패 사유를 남기고 미리보기를 비운다.
        // 형식 검사는 백필 때 서버가 다시 한다. 실패 상태는 미리보기 칸 전용(previewError)으로
        // 두어 저장 시도의 안내(msg)가 덮어도 미리보기 칸이 다시 로딩 중으로 돌아가지 않는다.
        if (mySeq !== editSeq || !store.get().open
          || store.get().sid !== st.sid || store.get().text !== text) return;
        const cause = `${PREVIEW_FAILED_PREFIX}: ${errMsg(err)}`;
        store.set({ previewHtml: "", previewError: cause, msg: cause });
      }
    },

    async backfill() {
      let st = store.get();
      if (!st.open || !st.sid || st.base == null || st.busy || st.resetPending) return;
      if (st.archiveReview && !st.archiveReview.applied) return;
      const mySeq = editSeq;
      if (st.canonicalBase !== st.base) {
        if (!await refreshCanonicalHeader()) return;
        st = store.get();
        if (mySeq !== editSeq || !st.open || !st.sid || st.base == null || st.busy) return;
      }
      const stale = () => mySeq !== editSeq || ws.get().sid !== st.sid;
      const infoChanged = infoDirty(st.info, st.infoBase);
      const changedInfo = infoChanged && st.info && st.infoBase
        ? buildChangedInfoPayload(st.info, st.infoBase, projectOptions()) : null;
      store.set({ busy: true, msg: "저장하는 중입니다." });
      let data: BackfillResult & { unchanged?: boolean };
      try {
        data = await postJSON("/api/meetings/minutes/edit", {
          session_id: st.sid, base_version: st.base,
          origin_versions: currentOrigins(st)?.filter((version) => version !== st.base) ?? null, minutes: canonicalText(st.original, st.text), hwpx_template: ws.get().hwpxTemplate,
          shared_edit: st.shared, screen_id: liveStore.get().me?.screen,
          ...(st.shared ? { admission: { ...roomFields(), screen: liveStore.get().me?.screen } } : {}),
          // 정보 줄을 고쳤으면 같은 요청에 실어 본문과 함께 새 판본 하나로 저장한다(info-adapter.ts 참고).
          ...(changedInfo && st.infoBase
            ? { info: changedInfo,
              info_base: buildInfoPayload(st.infoBase, projectOptions()) } : {}),
        });
      } catch (err) {
        if (stale()) return;
        const e = err as ApiError;
        const current = e?.data?.current_version;
        if (e?.status === 409 && typeof current === "number" && current > 0
          && (current !== st.base || infoChanged) && typeof e.data?.current_minutes === "string") {
          const currentText = e.data.current_minutes;
          const draft = store.get();
          retainInfo(draft);
          const oldDraftBase = draft.recoveryBase ?? st.base;
          const text = canonicalText(currentText, draft.text);
          const origins = currentOrigins(draft);
          const copy = storeDraft(st.sid, current, text, {
            base: oldDraftBase, key: draft.recoveryKey ?? draftKey(st.sid, oldDraftBase), text: draft.recoveryText, info: draft.recoveryInfo,
          }, origins);
          const errors = Array.isArray(e?.data?.errors) ? (e.data.errors as string[]) : store.get().errors;
          store.set({
            busy: false, base: current, canonicalBase: current, original: currentText, text, errors, rebasedFrom: current !== st.base ? st.base : null, origins,
            recoveryBase: copy.base, recoveryKey: copy.key, recoveryText: copy.text, recoveryInfo: copy.info,
            ...(e.data.current_info ? { ...currentInfo({ info: e.data.current_info }), recoveredInfo: infoPatch(draft) } : {}),
            sharedDrafts: sharedDrafts(st.sid),
            msg: e.data.block === "info-changed"
              ? `${errMsg(err)} 보관한 내용을 확인하고 ‘이 정보를 편집에 적용’을 누른 뒤 저장하세요.`
              : `그 사이 새 판본 v${current}이 생겼습니다. 고친 내용은 그대로 두었습니다. 새 판본을 확인한 뒤 다시 저장을 누르세요.`,
          });
          void wsOp().refreshDoc("current", "main");
          return;
        }
        const errors = Array.isArray(e?.data?.errors) ? (e.data.errors as string[]) : store.get().errors;
        store.set({ busy: false, errors, msg: errMsg(err) || "저장하지 못했습니다." });
        return;
      }
      // 완료된 A의 보관본만 치운다. 새 편집에서 바뀐 초안이나 B의 공유 문서는 건드리지 않는다.
      const draftBase = st.recoveryBase ?? st.base;
      const key = st.recoveryKey ?? draftKey(st.sid, draftBase);
      if (st.recoveryInfo === null || (!stale() && !st.recoveredInfo)) consumeDraft(key, st.recoveryText, st.recoveryInfo);
      if (stale()) return;
      if (st.infoRecoveryKey && !st.recoveredInfo) consumeDraft(st.infoRecoveryKey, st.infoRecoveryText, st.infoRecoveryInfo);
      if (st.shared) closeShared(store.get().text !== st.text);
      const infoNotice: string[] = [];
      if (changedInfo) {
        const canonical = savedInfoDraft(data.info);
        if (canonical) refreshNoteInfo(st.sid);
        else infoNotice.push("저장은 완료됐지만 회의 정보 표시를 갱신하지 못했습니다. 회의를 다시 열어 확인해 주세요.");
      }
      if (data.unchanged) {
        store.set({ ...initial(), note: ["고친 곳이 없어 새 판본을 만들지 않았습니다.", ...infoNotice], noteFor: st.sid });
        if (!stale()) focusEditButton();
        return;
      }
      // 정보 줄이 바뀌었으면 머리글·정보 줄이 새 값을 읽도록 회의를 다시 읽는다.
      const refreshSession = async () => {
        const session = await fetchSession(st.sid!);
        if (stale()) return;
        if (session) patchSession(session);
        void reg.past?.refreshSessions();
      };
      store.set({ ...initial(), note: [...backfillSummary(data, !WIKI_FEATURES, templateLabel), ...infoNotice], noteFor: st.sid });
      if (!stale()) focusEditButton();
      const op = wsOp();
      await op.refreshDoc("current", "main");
      if (stale()) return;
      // refreshDoc이 새 판본의 HWPX 상태도 읽는다. 저장과 만들기는 별개다.
      window.requestAnimationFrame(() => {
        if (stale()) return;
        document.getElementById("mtg-edit-note-past")?.scrollIntoView({ block: "start", behavior: "smooth" });
      });
      void op.refreshChat();
      if (data.title_changed || infoChanged) {
        // 머리글만 갱신한다. 상세를 다시 여는 비동기 탐색으로 옛 회의에 돌아가지 않는다.
        await refreshSession();
      }
      if (needsWikiRefresh(data, !WIKI_FEATURES)) void reflectWiki();
    },

    dismissNote() {
      store.set({ note: [], noteFor: null });
    },
  };
  if (typeof window !== "undefined") window.addEventListener("pagehide", () => {
    const st = store.get();
    if (st.open) {
      retainShared();
      if (st.sid) store.set({ sharedDrafts: sharedDrafts(st.sid) });
    }
  });
  onLive((msg) => onSharedMessage(msg));
  opsCache = ops;
  return ops;
}

/** 상시 연결로 온 공동 편집 메시지를 이 탭의 편집에 반영한다. */
function onSharedMessage(msg: Record<string, any>): void {
  const st = store.get();
  if (!st.open || !st.shared || !st.sid) return;
  if (sharedDoc && pastStore.get().accessLost?.sid === st.sid) {
    if (msg.t === "closed") retainShared();
    return;
  }
  if (msg.t === "closed") {
    const exhausted = staleRoomExhausted;
    retainShared();
    const input = inputText(st);
    editSeq += 1;
    store.set({ generation: editSeq });
    invalidateJoin();
    joinId = null;
    // A scoped composition cannot end after its UI generation retires. Reconcile its pending
    // input and any already-ended drain; continuous unscoped input still holds new relays.
    if (!composing || compositionGeneration !== null) {
      if (sharedDoc) {
        applyLocalText(sharedDoc, canonicalText(sharedDoc.getText(TEXT_KEY).toString(), input), "remote");
        for (const { u } of held) Y.applyUpdate(sharedDoc, u, "remote");
      }
      held = [];
      composing = false;
      compositionGeneration = null;
    }
    store.set({ ...(sharedDoc ? { text: canonicalText(st.original, sharedDoc.getText(TEXT_KEY).toString()) } : {}),
      busy: exhausted ? false : !st.resetPending, sharedDrafts: sharedDrafts(st.sid),
      msg: exhausted ? st.msg : "연결이 끊겨 함께 편집이 잠시 멈췄습니다. 다시 연결되면 이어서 고칠 수 있습니다." });
    return;
  }
  if (msg.t === "hello") {
    if (staleRoomExhausted) return;
    if (st.resetPending) {
      if (!st.busy) void rejoinCurrent();
      return;
    }
    joinLive(st.sid); // 다시 붙었으면 방에 다시 들어간다
    return;
  }
  if (msg.t === "presence") {
    store.set({ coeditors: otherEditorNames(msg.presence ?? { editing: {}, online: [] }, st.sid, liveStore.get().me?.screen) });
    return;
  }
  if (msg.sid !== st.sid) return;
  // 같은 회의의 메모 방(doc: "memo") 메시지는 회의록 편집과 상관없다(#231). doc이 없으면 회의록이다.
  if (msg.doc && msg.doc !== "minutes") return;
  if (typeof msg.join === "string" && msg.join !== joinId) return;
  if (roomId && msg.join !== joinId) return;
  if (msg.t === "error" && msg.block === "restore-uncertain" && (!roomId || msg.room === roomId)) {
    closeShared();
    store.set({ busy: false, resetPending: true, sharedDrafts: sharedDrafts(st.sid), msg: msg.error });
    return;
  }
  if (msg.t === "error" && !joined) {
    const refusedSid = st.sid;
    const close = () => {
      closeShared();
      editSeq += 1;
      store.set({ ...initial(), note: [msg.error], noteFor: refusedSid });
      focusEditButton();
    };
    if (!sharedDoc) {
      close();
      return;
    }
    const refusedJoin = joinId;
    void recheckAccessAfterRefusal().then((answered) => {
      if (answered && joinId === refusedJoin && !joined && pastStore.get().accessLost?.sid !== refusedSid) close();
    });
    return;
  }
  if (msg.t === "edit.reset") {
    if (roomId && msg.room !== roomId) return;
    staleRoomRejoins = 0;
    staleRoomExhausted = false;
    void rejoinCurrent();
    return;
  }
  // Room membership is visible before the server sends its captured state. Replay any
  // current-join events only after that state has established the sequence prefix.
  if (!joined && (msg.t === "edit.update" || msg.t === "edit.ack" || msg.t === "edit.compact")) {
    beforeState.push(msg);
    return;
  }
  if (roomId && msg.t !== "edit.state" && msg.room !== roomId) return;
  if (msg.t === "edit.state") {
    if (sharedDoc && typeof msg.room === "string" && roomId && msg.room !== roomId) {
      staleRoomRejoins += 1;
      if (staleRoomRejoins > MAX_STALE_ROOM_REJOINS) fenceStaleRoomGeneration();
      else void rejoinCurrent();
      return;
    }
    if (typeof msg.base === "number" && msg.base !== st.base && (!sharedDoc || msg.seed)) {
      staleRoomRejoins += 1;
      if (staleRoomRejoins > MAX_STALE_ROOM_REJOINS) fenceStaleRoom(msg.base, st.base ?? msg.base);
      else void rejoinCurrent();
      return;
    }
    roomId = typeof msg.room === "string" ? msg.room : null;
    const sid = st.sid;
    const dismissed = readDismissed(st.sid);
    const dismissedArchives = readDismissedArchives(st.sid);
    for (const archive of Array.isArray(msg.recoveries) ? msg.recoveries : []) {
      if (typeof archive.id !== "string" || !/^edit-[0-9a-f-]+$/.test(archive.id)
        || !Number.isInteger(archive.base) || !Array.isArray(archive.updates)) continue;
      const ref = `${archive.base}:${archive.id}`;
      if (dismissed.has(`${draftKey(st.sid, archive.base)}:copy:shared-${archive.id}`) || dismissedArchives.has(ref)) continue;
      try {
        const copy = openShared(archive.updates, false, "").doc;
        try {
          const text = copy.getText(TEXT_KEY).toString();
          if (typeof archive.saved_text === "string") {
            const raw = archive.updates.length ? text : archive.saved_text;
            recordArchiveRef(st.sid, keepArchiveCopy(st.sid, archive.base, raw, archive.id), ref);
          } else if (text !== st.original) keepSharedCopy(st.sid, archive.base, text, [archive.base], archive.id, null,
            (key) => recordArchiveRef(sid, key, ref));
        } finally { copy.destroy(); }
      } catch { /* An unreadable archive remains on the server; do not merge it into current text. */ }
    }
    store.set({ sharedDrafts: sharedDrafts(st.sid) });
    const updates: string[] = Array.isArray(msg.updates) ? msg.updates : [];
    const seq0 = typeof msg.seq === "number" ? msg.seq : 0;
    pendingCompact = null; // 방을 다시 읽었으니 이전 compact 경계는 버린다
    let doc = sharedDoc;
    if (doc && sharedSid !== st.sid) {
      // 다른 회의의 문서다: 새 회의에 합치지 않고 버린 뒤 새로 연다. 그대로 쓰면 빈 방에 옛 글이
      // 들어가거나, 글이 있는 방에서 두 문서가 섞인 채 새 방으로 보내진다(#338).
      closeShared();
      doc = null;
    }
    if (doc) {
      // 끊겼다 다시 들어왔다: 서버 쪽 변경을 합치고, 끊긴 동안 내가 고친 것도 다시 보낸다(겹쳐도 한 번만 반영된다).
      applyRemote((d) => { for (const u of updates) Y.applyUpdate(d, fromB64(u), "remote"); });
      sendSharedUpdate(st.sid, toB64(Y.encodeStateAsUpdate(doc)));
    } else {
      const opened = openShared(updates, !!msg.seed, st.original);
      doc = opened.doc;
      sharedDoc = doc;
      sharedSid = st.sid;
      const sid = st.sid;
      doc.on("update", (u: Uint8Array, origin: unknown) => {
        if (origin !== "remote" && sharedDoc === doc && joined)
          sendSharedUpdate(sid, toB64(u));
      });
      if (opened.seedUpdate) sendSharedUpdate(st.sid, opened.seedUpdate);
    }
    seqs.reset(seq0, updates.length);
    const raw = doc.getText(TEXT_KEY).toString();
    const text = canonicalText(st.original, raw);
    const waiting = !raw && !!st.original && !msg.seed;
    store.set({
      text, origins: currentOrigins(st), base: typeof msg.base === "number" && msg.base > 0 ? msg.base : st.base, busy: waiting, resetPending: false,
      canonicalBase: st.canonicalBase ?? st.base,
      msg: waiting ? "다른 사람이 문서를 여는 중입니다. 곧 내용이 보입니다." : "",
    });
    joined = true;
    staleRoomRejoins = 0;
    staleRoomExhausted = false;
    if (store.get().canonicalBase !== store.get().base) void refreshCanonicalHeader();
    if (!store.get().busy && !store.get().resetPending) focusEditSource();
    const queued = beforeState;
    beforeState = [];
    for (const event of queued) onSharedMessage(event);
    void editOp().refreshPreview();
    return;
  }
  if (msg.t === "edit.update" && typeof msg.u === "string") {
    const seq = typeof msg.seq === "number" ? msg.seq : seqs.applied + 1;
    if (composing) {
      held.push({ seq, u: fromB64(msg.u) });
      return;
    }
    applyRemote((d) => Y.applyUpdate(d, fromB64(msg.u), "remote"));
    seqs.add(seq);
    tryCompact();
    if (store.get().busy) {
      store.set({ busy: false, msg: "" });
      focusEditSource();
    }
    schedulePreview();
    return;
  }
  if (msg.t === "edit.ack") {
    pendingUpdates = Math.max(0, pendingUpdates - 1);
    if (typeof msg.seq === "number") seqs.add(msg.seq);
    tryCompact();
    return;
  }
  if (msg.t === "edit.compact" && sharedDoc) {
    if (typeof msg.n !== "number") {
      sendLive({ t: "edit.snapshot", sid: st.sid, u: toB64(Y.encodeStateAsUpdate(sharedDoc)), ...roomFields() });
      return;
    }
    pendingCompact = pendingCompact == null ? msg.n : Math.max(pendingCompact, msg.n);
    tryCompact();
    return;
  }
  if (msg.t === "edit.saved") {
    const me = liveStore.get().me;
    const byOther = typeof msg.by_screen === "string"
      ? !msg.by_screen || msg.by_screen !== me?.screen : msg.by !== me?.name;
    const version = Number(msg.version) || st.base;
    if (version != null && st.base != null && version < st.base) return;
    store.set({
      base: version, origins: currentOrigins(st),
      msg: (msg.by || msg.by_screen) && byOther ? `${msg.by || "다른 화면"}님이 판본 v${msg.version}으로 저장했습니다. 이어서 고치면 그 판본 위에 저장됩니다.` : st.msg,
    });
    if (store.get().canonicalBase !== version) void refreshCanonicalHeader();
  }
}

export function watchEscapeCancel(): () => void {
  const on = (ev: KeyboardEvent) => {
    const st = store.get();
    if (ev.key !== "Escape" || ev.isComposing || ev.keyCode === 229 || ev.defaultPrevented || composing) return;
    if (!st.open || (st.busy && !st.resetPending)) return;
    ev.preventDefault();
    editOp().cancel();
  };
  document.addEventListener("keydown", on);
  return () => document.removeEventListener("keydown", on);
}

/** 시험용 갈고리: 공유 문서가 속한 회의·현재 글자와 받은 메시지 직접 넣기. */
export const __editTest = {
  sid: (): string | null => sharedSid,
  admission: (): Record<string, string | null> => ({ join: joinId, room: roomId }),
  text: (): string | null => sharedDoc?.getText(TEXT_KEY).toString() ?? null,
  reset: (): void => {
    editSeq += 1;
    staleRoomRejoins = 0;
    staleRoomExhausted = false;
    invalidateJoin();
    held = [];
    composing = false;
    compositionGeneration = null;
    sharedDoc?.destroy();
    sharedDoc = null;
    sharedSid = null;
    joinId = null;
    roomId = null;
    memoryDrafts.clear();
    store.set(initial());
  },
  handle: (msg: Record<string, any>): void => onSharedMessage(msg),
};
