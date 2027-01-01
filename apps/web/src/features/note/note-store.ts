import { errMsg, getJSON, isGoneError, isNoteRevisionError, postJSON } from "../../lib/api.ts";
import { liveNoteRevision, rememberLiveNote } from "../../lib/live.ts";
import { reg } from "../../registry.ts";
import { createStore } from "../../lib/store.ts";
import { optionsStore } from "./options.ts";
import type { MemoBlock, Session } from "../../types.ts";
import { startMsOf, stampAt, stopBlocks, toWire, type StampClock, type WireBlock } from "./memo-core.ts";
import { emptyBlock, makeMemoOps, type MemoOps } from "./memo-ops.ts";
import {
  clipMemo, closeNoteMemo, composeMemo, enterMemo, keepaliveMemo, memoUnsettled, openNoteMemo, pasteMemo, readMemo, removeMemo, rereadMemo, restoreMemo,
  settleMemoWithin, typeMemo, watchMemo, type MemoWatch, type NoteMemoHost, type NoteMemoLink,
} from "./note-memo.ts";
import { lineBusy, textsSent, unsavedMemo, type Kept, type Notice, type ScreenLine, type Snapshot } from "./memo-sync.ts";
import {
  blurInfo, closeNoteInfo, composeInfo, keepaliveWithRetry, openNoteInfo, parseInfoRead, putInfo, rereadInfo, sendPendingInfo, settleInfo, settleInfoWithin, typeInfo, watchInfo,
  type InfoReadData, type InfoWatch, type NoteInfoLink,
} from "./note-info.ts";
import { confirmedInfo, readPending, rememberCarried, unitOf, unitPending, unsavedInfo, type InfoField, type InfoUnit, type ProjectCodec, type ProjectWire } from "./info-sync.ts";
import { clearLocalNote, leaveEarlierRecordingNote, numberStoredNote, reconcileStoredNote, keepLocalNote, readLocalNote, refreshBlankLocalNote, reopenRecordingNote, separateInterruptedNote, writeLocalNote, type LocalNote, type WaitingRecording } from "./local-note.ts";
import { forgetKept, migrateAndReadKeptLines, keepLines } from "./memo-kept.ts";
import { emailNoteAccount, noteAccount } from "../../lib/offline-shell.ts";

/** 노트에서 고치는 회의 정보. 사업은 화면 선택값(목록 id·기타·없음)과 기타 글자로 둔다. */
export interface NoteInfo {
  title: string;
  projectValue: string;
  projectEtc: string;
  venue: string;
  agenda: string;
  meetingPurpose: string;
  speechLanguage?: string;
  authorModel: string;
  participantsText: string;
  participantsStatus: string;
}

export interface NoteState {
  sid: string | null;
  mode: "meeting" | "local";
  info: NoteInfo;
  /** 저장된 회의 정보와 참석자를 다 읽었다(그 전에는 입력을 막는다). */
  loaded: boolean;
  /** inputs 조회 실패: 빈 노트로 보이지 않게 하고 「다시 불러오기」를 보인다. */
  inputsError: string;
  infoMsg: string;
  blocks: MemoBlock[];
  memoMsg: string;
  /** 같이 고치는 사람이 입력 중이던 줄을 지웠다는 한 줄 알림. 다음에 직접 고치면 사라진다. */
  remoteDeleteMsg: string;
}

export const PROJECT_ETC = "__etc__";

export function isEmptyProjectText(text: string): boolean {
  const trimmed = text.trim();
  return trimmed === "" || trimmed === PROJECT_ETC;
}

const EMPTY_INFO: NoteInfo = { title: "", projectValue: "", projectEtc: "", venue: "", agenda: "", meetingPurpose: "auto", authorModel: "spark", participantsText: "", participantsStatus: "" };

export const noteStore = createStore<NoteState>({
  sid: null, mode: "meeting", info: EMPTY_INFO, loaded: false, inputsError: "", infoMsg: "", blocks: [], memoMsg: "", remoteDeleteMsg: "",
});

let session: Session | null = null;
/** The opened copy's revision, never upgraded by a same-note detail refresh/retry. */
let noteRevision = "";
let projectOptions: { id: string; label: string }[] = [];
let infoLink: NoteInfoLink | null = null;
let shownInfo: NoteInfoLink | null = null;
const infoDepartures = new Map<string, Promise<void>>();
let pendingInfoChecks = 0;
const leftInfo = new Map<string, { info: NoteInfo; changes: Partial<NoteInfo> }>();
const leftMemo = new Map<string, WireBlock[]>();
let memoLink: NoteMemoLink | null = null;
let unreachableSince: string | null = null;
let binding = 0;
let targetSid: string | null = null;
const current = (generation: number, sid: string) => binding === generation && noteStore.get().sid === sid && !saveBlocked(sid);

/** 휴지통으로 옮겨진 회의의 노트: 저장·재시도를 멈춘다(화면 글은 그대로 둔다). 복원·수락 전까지 유지. */
const frozenSids = new Set<string>();
const reloadAfterRestore = new Set<string>();
const departures = new Set<number>();
export type RetainedNote = {
  blocks: MemoBlock[];
  info: NoteInfo;
  changes: Partial<NoteInfo>;
} & ({ kind: "info" | "memo"; storage: "draft" | "memory" } | { kind?: never; storage?: never });
const retained = new Map<string, RetainedNote[]>();
export const DEVICE_DRAFT_KEY = "ax-meetings-draft";
let retainedInfoLoaded = false;

function loadRetainedInfo(): void {
  if (retainedInfoLoaded) return;
  try {
    const draft = JSON.parse(localStorage.getItem(DEVICE_DRAFT_KEY) ?? "{}");
    restoreRetainedInfo(draft.infoRecovery);
    restoreRetainedMemo(draft.memoRecovery);
  } catch {}
}

const othersEntry = (entry: unknown): boolean => {
  const account = (entry as { account?: unknown } | null)?.account;
  const own = noteAccount();
  if (account && account === emailNoteAccount()) return false;
  return own ? account !== own : typeof account === "string" && account !== "";
};

function restoreRetainedMemo(value: unknown): void {
  if (!Array.isArray(value)) return;
  for (const entry of value.filter((e) => !othersEntry(e))) {
    if (!entry || typeof entry.sid !== "string" || !Array.isArray(entry.lines)) continue;
    putMemoDraft(entry.sid, entry.lines.filter((k: Kept) => k && typeof k.id === "string" && typeof k.text === "string"), "draft");
  }
}

function retainedMemoDrafts(): { sid: string; lines: Kept[] }[] {
  return [...retained].flatMap(([sid, drafts]) => drafts.filter((draft) => draft.kind === "memo")
    .map((draft) => ({ sid, lines: draft.blocks.map((b) => ({ id: b.id, text: b.text })) })));
}

const keptBlock = (k: Kept): MemoBlock => ({ id: k.id, text: k.text, clockTs: null, audioSec: null, source: null, updatedTs: null });

function putMemoDraft(sid: string, lines: readonly Kept[], storage: "draft" | "memory" = "memory"): boolean {
  const drafts = retained.get(sid) ?? [];
  const known = new Set(drafts.flatMap((d) => (d.kind === "info" ? [] : d.blocks.map((b) => b.text.trim()))));
  const add = lines.filter((k) => k.text.trim() && !known.has(k.text.trim()));
  if (!add.length) return false;
  let draft = drafts.find((d) => d.kind === "memo");
  if (!draft) {
    draft = { kind: "memo", storage, blocks: [], info: { ...noteStore.get().info }, changes: {} };
    drafts.push(draft);
  }
  for (const k of add) {
    const at = draft.blocks.findIndex((b) => b.id === k.id);
    if (at >= 0) draft.blocks[at] = keptBlock(k);
    else draft.blocks.push(keptBlock(k));
  }
  retained.set(sid, drafts);
  return true;
}

function retainedInfoDrafts(): { sid: string; info: NoteInfo; changes: Partial<NoteInfo> }[] {
  loadRetainedInfo();
  return [...retained].flatMap(([sid, drafts]) => drafts.filter((draft) => draft.kind === "info")
    .map(({ info, changes }) => ({ sid, info, changes })));
}

function markRetainedInfoStorage(saved: boolean): void {
  for (const drafts of retained.values()) for (const draft of drafts) {
    if (draft.kind) draft.storage = saved ? "draft" : "memory";
  }
}

function persistRetainedInfo(): void {
  try {
    const raw = JSON.parse(localStorage.getItem(DEVICE_DRAFT_KEY) ?? "{}");
    const draft = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
    const account = noteAccount() || undefined;
    const merged = (stored: unknown, own: object[]) =>
      [...(Array.isArray(stored) ? stored.filter(othersEntry) : []), ...own.map((entry) => ({ ...entry, account }))];
    const infoRecovery = merged(draft.infoRecovery, retainedInfoDrafts());
    const memoRecovery = merged(draft.memoRecovery, retainedMemoDrafts());
    localStorage.setItem(DEVICE_DRAFT_KEY, JSON.stringify({ ...draft, infoRecovery, memoRecovery }));
    markRetainedInfoStorage(true);
  } catch { markRetainedInfoStorage(false); }
}

export function restoreRetainedInfo(value: unknown): void {

  retainedInfoLoaded = true;
  if (!Array.isArray(value)) return;
  for (const entry of value.filter((e) => !othersEntry(e))) {
    if (!entry || typeof entry.sid !== "string" || !entry.info || !entry.changes) continue;
    const info = { ...EMPTY_INFO };
    const changes: Partial<NoteInfo> = {};
    const fields = Object.keys(info) as (keyof NoteInfo)[];
    if (!fields.every((field) => field === "participantsStatus" || typeof entry.info[field] === "string")) continue;
    for (const field of fields) {
      info[field] = entry.info[field] ?? info[field];
      if (typeof entry.changes[field] === "string") changes[field] = entry.changes[field];
    }
    if (typeof entry.info.speechLanguage === "string") info.speechLanguage = entry.info.speechLanguage;
    if (typeof entry.changes.speechLanguage === "string") changes.speechLanguage = entry.changes.speechLanguage;
    if (Object.keys(changes).length) putInfoDraft(entry.sid, { kind: "info", storage: "draft", info, changes, blocks: [] });
  }
}

function putInfoDraft(sid: string, draft: RetainedNote): void {
  const units = new Set(Object.keys(draft.changes).map((k) => unitOf(k as InfoField)));
  const kept = (retained.get(sid) ?? []).flatMap((old): RetainedNote[] => {
    if (old.kind !== "info") return [old];
    const changes: Partial<NoteInfo> = Object.fromEntries(Object.entries(old.changes).filter(([k]) => !units.has(unitOf(k as InfoField))));
    if (Object.keys(changes).length === Object.keys(old.changes).length) return [old];
    return Object.keys(changes).length ? [{ ...old, changes }] : [];
  });
  retained.set(sid, [...kept, draft]);
}

function retainedInfoNotice(sid?: string): string {
  loadRetainedInfo();
  const copies = (sid ? retained.get(sid) ?? [] : [...retained.values()].flat()).filter((draft) => draft.kind === "info");
  if (!copies.length) return "";
  const warning = copies.some((draft) => draft.storage !== "draft")
    ? "창을 닫으면 보관한 회의 정보가 사라질 수 있습니다. " : "";
  return `${warning}이 기기에 보관한 회의 정보가 있습니다. 회의 목록에서 해당 회의를 열어 확인하고 다시 넣을 수 있습니다.`;
}

export function retainNoteInfo(sid: string, info: NoteInfo, changes: Partial<NoteInfo>): boolean {
  loadRetainedInfo();
  return !Object.keys(changes).length || retainInfoDraft(sid, info, changes) !== null;
}

function retainInfoDraft(sid: string, info: NoteInfo, changes: Partial<NoteInfo>): RetainedNote | null {
  if (!Object.keys(changes).length) return null;
  try {
    const draft: RetainedNote = { kind: "info", storage: "memory", info: { ...info, ...changes }, changes: { ...changes }, blocks: [] };
    putInfoDraft(sid, draft);
    persistRetainedInfo();
    return draft;
  } catch { return null; }
}

function dropSettledInfoDrafts(sid: string, info: NoteInfo): void {
  const drafts = retained.get(sid);
  if (!drafts) return;
  const left = drafts.filter((draft) => draft.kind !== "info"
    || Object.entries(draft.changes).some(([key, value]) => value.trim() !== info[key as keyof NoteInfo]?.trim()));
  if (left.length === drafts.length) return;
  if (left.length) retained.set(sid, left);
  else retained.delete(sid);
  persistRetainedInfo();
}
const deletionEpochs = new Map<string, number>();
interface PendingNoteSave {
  readonly sid: string;
  readonly epoch: number;
  readonly revision: string;
  draft: RetainedNote;
  pending: number;
}
let activeSave: PendingNoteSave | null = null;
const pendingSaves = new Set<PendingNoteSave>();

export function noteDeletionEpoch(sid: string): number {
  return deletionEpochs.get(sid) ?? 0;
}

/** Every deletion observation fences older reads, even while the banner stays up. */
export function observeNoteDeletion(sid: string): void {
  const epoch = noteDeletionEpoch(sid);
  freezeNoteSaves(sid);
  if (noteDeletionEpoch(sid) === epoch) deletionEpochs.set(sid, epoch + 1);
}

function snapshotNote(): RetainedNote {
  const st = noteStore.get();
  const link = shownInfo?.host.sid === st.sid ? shownInfo : null;
  const changes = st.loaded && link ? unsavedInfo(link.sync) : {};
  return { blocks: st.blocks.map((b) => ({ ...b })), info: { ...st.info }, changes };
}

function beginNoteSave(sid: string): PendingNoteSave {
  const epoch = noteDeletionEpoch(sid);
  const draft = snapshotNote();
  if (!activeSave || activeSave.sid !== sid || activeSave.epoch !== epoch) {
    activeSave = { sid, epoch, revision: noteRevision, draft, pending: 0 };
  }
  activeSave.draft = draft;
  activeSave.pending++;
  pendingSaves.add(activeSave);
  return activeSave;
}

/** Capture the latest outgoing text, including edits made after POST began. */
function preservePendingNote(): void {
  if (activeSave && activeSave.sid === noteStore.get().sid && activeSave.epoch === noteDeletionEpoch(activeSave.sid)) {
    activeSave.draft = snapshotNote();
  }
}

/** Device writers share the same pre-response retention and deletion fences. */
function trackNoteSave(sid: string, epoch: number, revision: string, draft: RetainedNote): PendingNoteSave {
  const save = { sid, epoch, revision, draft, pending: 1 };
  pendingSaves.add(save);
  return save;
}

function finishNoteSave(save: PendingNoteSave): void {
  if (--save.pending === 0) pendingSaves.delete(save);
}


/** A fresh active read can discover a peer restore without any deletion notice.
 * Keep obsolete outgoing copies before opening the new one, without freezing it. */
function retainOlderNoteSaves(sid: string, revision: string): void {
  const epoch = noteDeletionEpoch(sid);
  const snapshots = [...pendingSaves].filter((save) => save.sid === sid && save.epoch === epoch && save.revision !== revision).map((save) => save.draft);
  if (!snapshots.length) return;
  const drafts = retained.get(sid) ?? [];
  drafts.push(...new Map(snapshots.map((draft) => [JSON.stringify(draft), draft] as const)).values());
  retained.set(sid, drafts);
  deletionEpochs.set(sid, epoch + 1);
}

/** 방 메시지와 회의 이동에 영향받지 않는 휴지통 시절의 글. */
export function retainedNote(sid: string): RetainedNote | undefined {
  loadRetainedInfo();
  const found = retained.get(sid)?.at(-1);
  return found;
}

/** 같은 회의의 보관본 전체(오래된 순). 제안은 소비하지 않고 이 목록만 읽는다. */
export function retainedNotes(sid: string): RetainedNote[] {
  loadRetainedInfo();
  return [...(retained.get(sid) ?? [])];
}

export function retainedNoteCount(sid: string): number {
  return retained.get(sid)?.length ?? 0;
}


export function discardRetainedNote(sid: string): void {
  const drafts = retained.get(sid) ?? [];
  retained.delete(sid);
  if (drafts.some((draft) => draft.kind)) persistRetainedInfo();
}

/** 지금 제안한 글만 선택을 끝낸다. 이전에 보관한 글은 다음 제안까지 남긴다. */
export function consumeRetainedNote(sid: string): void {
  const drafts = retained.get(sid);
  const draft = drafts?.pop();
  if (!drafts?.length) retained.delete(sid);
  if (draft?.kind) persistRetainedInfo();
}

export function consumeRetainedEntry(sid: string, entry: RetainedNote): boolean {
  const drafts = retained.get(sid);
  const at = drafts ? drafts.indexOf(entry) : -1;
  if (!drafts || at < 0) return false;
  const [removed] = drafts.splice(at, 1);
  if (!drafts.length) retained.delete(sid);
  if (removed.kind) persistRetainedInfo();
  return true;
}

function dropMemoDrafts(sid: string, reached: (b: MemoBlock) => boolean): void {
  const drafts = retained.get(sid);
  const draft = drafts?.find((d) => d.kind === "memo");
  if (!drafts || !draft) return;
  const left = draft.blocks.filter((b) => !reached(b));
  if (left.length === draft.blocks.length) return;
  draft.blocks = left;
  if (!left.length) drafts.splice(drafts.indexOf(draft), 1);
  if (!drafts.length) retained.delete(sid);
  persistRetainedInfo();
  if (noteStore.get().sid === sid && noteStore.get().loaded) onLoaded?.(sid);
}

const shownIn = (lines: readonly { text: string }[]) => (b: MemoBlock) => lines.some((l) => l.text.includes(b.text.trim()));

function leaveMemo(link: NoteMemoLink): void {
  const unsaved = new Set(unsavedMemo(link.sync).map((line) => line.id));
  if (!unsaved.size) return;
  leftMemo.set(link.host.sid, stopBlocks(noteStore.get().blocks.filter((b) => unsaved.has(b.id)), (id) => textsSent(link.sync, id)));
}

/** Stop this note's writers and retain pending departure drafts independently of the visible note. */
export function freezeNoteSaves(sid: string): void {
  const mine = noteStore.get().sid === sid;
  if (mine && memoLink && memoLink.host.sid === sid) keepLines(sid, unsavedMemo(memoLink.sync));
  if (mine) preservePendingNote();
  const pending = [...pendingSaves].filter((save) => save.sid === sid && save.epoch === noteDeletionEpoch(sid));
  if (!mine && !pending.length) return;
  const firstNotice = !frozenSids.has(sid);
  // A gone response while flushing A must retain A without cancelling the
  // pending binding of B. The frozen check still rejects A's old callbacks.
  if (mine && firstNotice && !departures.has(binding)) ++binding;
  frozenSids.add(sid);
  reloadAfterRestore.add(sid);
  if (firstNotice) {
    const snapshots = pending.map((save) => save.draft);
    if (mine && (!activeSave || !pending.includes(activeSave))) snapshots.push(snapshotNote());
    const drafts = retained.get(sid) ?? [];
    drafts.push(...new Map(snapshots.map((draft) => [JSON.stringify(draft), draft] as const)).values());
    retained.set(sid, drafts);
    // The trash view and explicit restore can be our first deletion observation.
    // Retain old requests before fencing them, even without a live notice.
    deletionEpochs.set(sid, noteDeletionEpoch(sid) + 1);
  }
  if (mine && memoLink) { leaveMemo(memoLink); closeNoteMemo(memoLink); memoLink = null; }
}

const withdrawnSids = new Set<string>();

export function withdrawNote(sid: string): void {
  withdrawnSids.add(sid);
  freezeNoteSaves(sid);
}

export function noteWithdrawn(sid: string): boolean {
  return withdrawnSids.has(sid);
}

/** 복원 뒤 다시 저장할 수 있게 푼다. */
export function unfreezeNoteSaves(sid: string): void {
  frozenSids.delete(sid);
  withdrawnSids.delete(sid);
}

/** 시험용: 저장·재시도가 멈춘 상태인지. */
export function isNoteFrozen(sid: string): boolean {
  return frozenSids.has(sid);
}

function saveBlocked(sid: string | null): boolean {
  return !!sid && frozenSids.has(sid);
}

const hhmm = () => new Date().toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit" });

type ProjectFields = Pick<NoteInfo, "projectValue" | "projectEtc">;

function projectFields(v: ProjectWire, projects: { id: string; label: string }[]): ProjectFields {
  const stored = (v.project ?? "").trim();
  const project = isEmptyProjectText(stored) ? "" : stored;
  const fixed = v.project_source === "fixed" && v.project_id && projects.some((p) => p.id === v.project_id);
  const byLabel = !fixed && project ? projects.find((p) => p.label === project) : undefined;
  const { access, projectLoadError } = optionsStore.get();
  if (!fixed && !byLabel && (access || projectLoadError || !projects.length) && v.project_source === "fixed" && v.project_id) {
    return { projectValue: v.project_id, projectEtc: project };
  }
  return { projectValue: fixed ? String(v.project_id) : byLabel ? byLabel.id : project ? PROJECT_ETC : "", projectEtc: fixed || byLabel ? "" : project };
}

export function infoOf(s: Session, participantsText: string, projects = projectOptions): NoteInfo {
  return {
    title: s.title ?? "",
    ...projectFields({ project: s.project ?? "", project_source: s.project_source ?? "", project_id: s.project_id ?? "" }, projects),
    venue: s.venue ?? "",
    agenda: s.agenda ?? "",
    meetingPurpose: s.meeting_purpose ?? "auto",
    authorModel: s.author_model || "spark",
    participantsText,
    participantsStatus: s.participants_status ?? "",
  };
}

function project(info: ProjectFields, projects = projectOptions): ProjectWire {
  if (info.projectValue === PROJECT_ETC) {
    const text = info.projectEtc.trim();
    if (isEmptyProjectText(text)) return { project: "", project_source: "", project_id: "" };
    return { project: text, project_source: "etc", project_id: "" };
  }
  if (info.projectValue) {
    const label = projects.find((p) => p.id === info.projectValue)?.label ?? (info.projectEtc || info.projectValue);
    return { project: label, project_source: "fixed", project_id: info.projectValue };
  }
  return { project: "", project_source: "", project_id: "" };
}

export function projectCodec(projects: () => { id: string; label: string }[] = () => projectOptions): ProjectCodec {
  return { toWire: (info) => project(info, projects()), fromWire: (v) => projectFields(v, projects()) };
}

/** 이 회의가 녹음 중이면 메모 시각을 녹음 시작 기준으로, 준비 중이면 「회의 전」, 아니면 「회의 후」로 찍는다. */
function stamp(block: MemoBlock, atMs: number): MemoBlock {
  return stampAt(block, atMs, reg.flow?.clock?.() ?? sessionClock());
}

function sessionClock(): StampClock {
  const status = session?.status;
  return {
    source: status === "recording" ? "recording" : status === "preparing" ? "pre" : "post",
    startMs: startMsOf(session?.recording_started_at as string | undefined),
  };
}

const withTail = (blocks: MemoBlock[]) => (blocks.length ? blocks : [emptyBlock()]);

const localMemo = makeMemoOps({
  get: () => noteStore.get().blocks,
  set(blocks, composing) {
    noteStore.set({ blocks, remoteDeleteMsg: "" });
    if (noteStore.get().mode === "local" && !composing) schedulePersistLocal();
  },
  stamp,
});

const linkedMemo = (): NoteMemoLink | null => {
  const st = noteStore.get();
  return st.mode === "meeting" && memoLink && !memoLink.closed && memoLink.host.sid === st.sid ? memoLink : null;
};

let ownMemoStep = false;
function own<T>(fn: () => T): T {
  ownMemoStep = true;
  try { return fn(); } finally { ownMemoStep = false; }
}

export const noteMemo: MemoOps = {
  updateText(id, rawText, el) {
    const link = linkedMemo();
    if (!link) { if (noteStore.get().mode === "local") localMemo.updateText(id, rawText); return; }
    if (noteStore.get().remoteDeleteMsg) noteStore.set({ remoteDeleteMsg: "" });
    own(() => typeMemo(link, id, el ?? { value: rawText }));
  },
  beginComposition(id) {
    const link = linkedMemo();
    if (link) composeMemo(link, id, true);
    else localMemo.beginComposition(id);
  },
  endComposition(id, rawText) {
    const link = linkedMemo();
    if (link) own(() => composeMemo(link, id, false, { value: rawText }));
    else if (noteStore.get().mode === "local") localMemo.endComposition(id, rawText);
  },
  split(id) {
    const link = linkedMemo();
    return link ? own(() => enterMemo(link, id)) : noteStore.get().mode === "local" ? localMemo.split(id) : null;
  },
  remove(id) {
    const link = linkedMemo();
    return link ? own(() => removeMemo(link, id)) : noteStore.get().mode === "local" ? localMemo.remove(id) : null;
  },
  restore() {
    const link = linkedMemo();
    return link ? own(() => restoreMemo(link)) : noteStore.get().mode === "local" ? localMemo.restore() : null;
  },
  clip(kind, id, text) {
    const link = linkedMemo();
    if (link) clipMemo(link, kind, id, text);
  },
  paste(id, text) {
    const link = linkedMemo();
    if (link) pasteMemo(link, id, text);
  },
  newBlock: emptyBlock,
  clearUndo: () => localMemo.clearUndo(),
};

export const memoLineBusy = (sid: string, id: string): boolean => {
  const link = memoLink && !memoLink.closed && memoLink.host.sid === sid ? memoLink : null;
  return !!link && lineBusy(link.sync, id);
};

const blockOfLine = (l: ScreenLine): MemoBlock => ({
  id: l.id, text: l.text, clockTs: l.meta.clock_ts, audioSec: l.meta.audio_sec, source: l.meta.source as MemoBlock["source"], updatedTs: l.meta.clock_ts,
});

function focusedMemoLine(): string | null {
  if (typeof document === "undefined") return null;
  const el = document.activeElement as HTMLTextAreaElement | null;
  return el?.dataset?.block && el.closest?.('[data-memo-scope="past"]') ? el.dataset.block : null;
}

function focusMemoLine(id: string | null): void {
  window.setTimeout(() => {
    if (typeof document?.querySelector !== "function") return;
    const target = (id && document.querySelector(`[data-memo-scope="past"] textarea[data-block="${id}"]`))
      || document.querySelector('[data-memo-scope="past"] textarea');
    if (target instanceof HTMLTextAreaElement) target.focus();
  }, 0);
}

function showMemo(lines: ScreenLine[]): void {
  const before = noteStore.get().blocks;
  const focused = ownMemoStep ? null : focusedMemoLine();
  const blocks = withTail(lines.map(blockOfLine));
  noteStore.set({ blocks });
  if (!focused || lines.some((l) => l.id === focused)) return;
  const at = before.findIndex((b) => b.id === focused);
  noteStore.set({ remoteDeleteMsg: "같이 고치는 사람이 이 줄을 지웠습니다" });
  focusMemoLine(blocks[Math.max(0, at - 1)]?.id ?? null);
}

const MEMO_NOTICE: Record<Notice["kind"], string> = {
  overlap: "같은 줄을 다른 사람이 먼저 고쳐 그 글을 보여 줍니다. 내가 쓴 글은 이 기기에 보관했습니다.",
  "move-refused": "옮기던 글이 있는 줄을 다른 사람이 먼저 고쳐 옮기지 않았습니다. 옮기던 글은 이 기기에 보관했습니다.",
  "kept-on-close": "창을 닫기 전에 저장하지 못한 메모를 이 기기에 보관했습니다.",
  "delete-refused": "다른 사람이 고친 줄이라 지우지 않았습니다.",
  "deleted-kept": "같이 고치는 사람이 지운 줄에 쓰던 글은 새 줄로 남겼습니다.",
};

function memoNotice(sid: string, n: Notice, shown: boolean): void {
  loadRetainedInfo();
  const kept = n.kind === "overlap" || n.kind === "move-refused" || n.kind === "kept-on-close";
  if (kept && putMemoDraft(sid, [{ id: n.lineId, text: n.text }])) persistRetainedInfo();
  if (!shown) return;
  if (n.kind === "deleted-kept") noteStore.set({ remoteDeleteMsg: MEMO_NOTICE[n.kind] });
  else noteStore.set({ memoMsg: MEMO_NOTICE[n.kind] });
  if (kept && noteStore.get().loaded) onLoaded?.(sid);
}

export async function settleNoteMemo(sid: string, ms: number): Promise<void> {
  const link = linkedMemo();
  if (link?.host.sid === sid) await settleMemoWithin(link, ms);
}

export function rereadNoteMemo(sid: string): void {
  const link = linkedMemo();
  if (link?.host.sid === sid) rereadMemo(link);
}

export function retainMemoLines(sid: string, lines: readonly Kept[]): void {
  loadRetainedInfo();
  if (!putMemoDraft(sid, lines)) return;
  persistRetainedInfo();
  if (noteStore.get().sid === sid && noteStore.get().loaded) onLoaded?.(sid);
}

function memoHost(sid: string, generation: number, revision: string): NoteMemoHost {
  const epoch = noteDeletionEpoch(sid);
  const shown = () => current(generation, sid) && noteDeletionEpoch(sid) === epoch;
  const writable = () => !saveBlocked(sid) && noteDeletionEpoch(sid) === epoch;
  return {
    sid, revision, writable, shown,
    stamp(now) {
      const b = stamp(emptyBlock(), now);
      return { clock_ts: b.clockTs, audio_sec: b.audioSec, source: b.source ?? "none" };
    },
    show(lines) {
      if (shown()) showMemo(lines);
      dropMemoDrafts(sid, shownIn(lines));
    },
    focus: focusMemoLine,
    status(msg) {
      if (!shown()) return;
      if (msg.kind === "saving") { noteStore.set({ memoMsg: "저장 중…" }); return; }
      if (msg.kind === "saved") { unreachableSince = null; noteStore.set({ memoMsg: `저장됨 ${hhmm()}` }); return; }
      unreachableSince = msg.offline ? unreachableSince ?? hhmm() : null;
      noteStore.set({ memoMsg: msg.offline
        ? `저장하지 못했습니다: 서버에 연결되지 않습니다(${unreachableSince}부터) · 연결되면 자동으로 다시 저장합니다.`
        : `저장하지 못했습니다: ${msg.reason}` });
    },
    notice(n) { memoNotice(sid, n, shown()); },
    retain(kept) { keepLines(sid, kept); },
    forget(ids) { forgetKept(sid, ids); },
    writeStart() {
      const save = noteStore.get().sid === sid && noteDeletionEpoch(sid) === epoch ? beginNoteSave(sid)
        : trackNoteSave(sid, epoch, revision, { blocks: noteStore.get().blocks.map((b) => ({ ...b })), info: { ...noteStore.get().info }, changes: {} });
      return () => finishNoteSave(save);
    },
    gone(restored) {
      if (noteDeletionEpoch(sid) !== epoch) return;
      if (shown()) noteStore.set({ memoMsg: "저장하지 못했습니다." });
      notifyGone(sid, restored);
    },
    refused() { onRefused?.(sid); },
    changed() {
      for (const fn of infoActivity) fn();
    },
  };
}

function openMemo(sid: string, generation: number, snap: Snapshot, early: MemoWatch | null): void {
  if (memoLink) closeNoteMemo(memoLink);
  leftMemo.delete(sid);
  memoLink = openNoteMemo(memoHost(sid, generation, noteRevision), snap, early, migrateAndReadKeptLines(sid));
  dropMemoDrafts(sid, shownIn(snap.memo_lines.map((l) => l.value)));
}

/** A page restored from the back/forward cache comes back after pagehide closed its memo. */
async function resumeMemo(): Promise<void> {
  const st = noteStore.get();
  const sid = st.sid;
  if (!sid || st.mode !== "meeting" || !st.loaded || saveBlocked(sid) || !memoLink?.closed || memoLink.host.sid !== sid) return;
  const generation = binding;
  const early = watchMemo(sid);
  try {
    const snap = await readMemo(sid);
    if (current(generation, sid) && memoLink?.closed) openMemo(sid, generation, snap, early);
  } catch (err) {
    if (current(generation, sid)) noteStore.set({ memoMsg: `메모를 다시 불러오지 못했습니다: ${errMsg(err)} 다시 열어 주세요.` });
  } finally { early.off(); }
}

export function putBackMemo(blocks: MemoBlock[]): void {
  const link = linkedMemo();
  if (!link) return;
  own(() => {
    let last: string | null = null;
    for (const b of blocks) {
      const text = b.text.replace(/\u00a0/g, " ");
      if (!text.trim()) continue;
      const shown = noteStore.get().blocks;
      if (shown.some((x) => x.text.includes(text.trim()))) continue;
      const same = shown.find((x) => x.id === b.id);
      if (same && text.includes(same.text.trim())) { typeMemo(link, same.id, { value: text }); last = same.id; continue; }
      const after: string | undefined = same?.id ?? last ?? shown.at(-1)?.id;
      const id: string | null = after ? enterMemo(link, after) : null;
      if (!id) continue;
      typeMemo(link, id, { value: text });
      last = id;
    }
  });
}

async function readInputs(sid: string): Promise<{ info: InfoReadData | null; early: InfoWatch; memo: Snapshot; memoEarly: MemoWatch }> {
  const early = watchInfo(sid);
  const memoEarly = watchMemo(sid);
  try {
    const [data, memo] = await Promise.all([
      getJSON<{ info?: unknown; info_rev?: unknown }>(`/api/meetings/inputs?session_id=${encodeURIComponent(sid)}`),
      readMemo(sid),
    ]);
    return { info: parseInfoRead(data), early, memo, memoEarly };
  } finally {
    early.off();
    memoEarly.off();
  }
}

export async function applyCheckedInfo(check: Promise<boolean>, apply: () => void): Promise<void> {
  const generation = binding;
  const { sid } = noteStore.get();
  pendingInfoChecks++;
  try {
    if (await check && generation === binding && noteStore.get().sid === sid && !saveBlocked(sid)) apply();
  } finally {
    pendingInfoChecks--;
  }
}

export function setNoteInfo(patch: Partial<NoteInfo>): void {
  if (noteStore.get().mode === "local" || !infoLink) {
    noteStore.set({ info: { ...noteStore.get().info, ...patch } });
    if (noteStore.get().mode === "local") schedulePersistLocal();
    return;
  }
  putInfo(infoLink, patch);
}

export function typeNoteInfo(field: InfoField, el: HTMLInputElement | HTMLTextAreaElement): void {
  if (noteStore.get().mode === "local" || !infoLink) setNoteInfo({ [field]: el.value });
  else typeInfo(infoLink, field, el);
}

export function noteInfoComposing(field: InfoField, on: boolean): void {
  if (infoLink) composeInfo(infoLink, field, on);
}

export function canEditNoteSpeechLanguage(sid: string): boolean {
  const note = noteStore.get();
  return note.sid === sid && note.loaded && infoLink?.host.sid === sid
    && !infoLink.closed && infoLink.host.writable() && !!infoLink.sync.units.speech_language.token;
}

/** 칸을 떠날 때 기다리지 않고 저장한다. */
export function flushNoteInfo(): void {
  if (infoLink) blurInfo(infoLink);
}

export function refreshNoteInfo(sid: string): void {
  if (infoLink && noteStore.get().sid === sid) rereadInfo(infoLink);
}

export async function saveRetainedInfo(sid: string, changes: Partial<NoteInfo>): Promise<boolean> {
  const generation = binding;
  const link = infoLink;
  if (noteStore.get().sid !== sid || saveBlocked(sid) || !link) return false;
  putInfo(link, changes);
  await settleInfo(link);
  if (!current(generation, sid)) return false;
  const confirmed = confirmedInfo(link.sync);
  const unsaved = unsavedInfo(link.sync);
  const saved = Object.entries(changes).every(([key, value]) => !(key in unsaved) && confirmed[key as keyof NoteInfo]?.trim() === value.trim());
  if (!saved) noteStore.set({ infoMsg: `${noteStore.get().infoMsg} ${retainedInfoNotice(sid)}`.trim() });
  return saved;
}

function infoHost(sid: string, generation: number, revision: string, link: () => NoteInfoLink): Parameters<typeof openNoteInfo>[0] {
  const epoch = noteDeletionEpoch(sid);
  const shown = () => current(generation, sid) && noteDeletionEpoch(sid) === epoch;
  const writable = () => !saveBlocked(sid) && noteDeletionEpoch(sid) === epoch;
  return {
    sid, revision, codec: projectCodec(),
    writable,
    shown,
    show(info) { if (shown()) noteStore.set({ info }); },
    retain(changes, info) {
      if (!writable()) return;
      retainNoteInfo(sid, info, changes);
      if (!shown()) return;
      noteStore.set({ infoMsg: retainedInfoNotice(sid) });
      onLoaded?.(sid);
    },
    status(msg) {
      if (!shown()) return;
      if (msg.kind === "saving") { noteStore.set({ infoMsg: "저장 중…" }); return; }
      if (msg.kind === "failed") { noteStore.set({ infoMsg: `저장하지 못했습니다: ${msg.reason}` }); return; }
      dropSettledInfoDrafts(sid, confirmedInfo(link().sync));
      noteStore.set({ infoMsg: retainedInfoNotice(sid) || `저장됨 ${hhmm()}` });
      if (session) {
        const v = confirmedInfo(link().sync);
        const saved = {
          session_id: sid, title: v.title, venue: v.venue, author_model: v.authorModel, agenda: v.agenda,
          meeting_purpose: v.meetingPurpose, participants_status: v.participantsStatus, ...project(v),
          ...(v.speechLanguage === undefined ? {} : { speech_language: v.speechLanguage }),
        };
        session = { ...session, ...saved };
        onSaved?.(session, saved);
      }
    },
    writeStart() {
      const { sync } = link();
      const save = noteStore.get().sid === sid && noteDeletionEpoch(sid) === epoch ? beginNoteSave(sid)
        : trackNoteSave(sid, epoch, revision, { kind: "info", storage: "memory", blocks: [], info: { ...sync.screen }, changes: unsavedInfo(sync) });
      return () => finishNoteSave(save);
    },
    gone(restored) {
      if (noteDeletionEpoch(sid) !== epoch) return;
      if (shown()) noteStore.set({ infoMsg: "저장하지 못했습니다." });
      notifyGone(sid, restored);
    },
    refused() { onRefused?.(sid); },
    changed() {
      for (const fn of infoActivity) fn();
    },
  };
}

const infoActivity = new Set<() => void>();
export function onInfoActivity(fn: () => void): () => void {
  infoActivity.add(fn);
  return () => infoActivity.delete(fn);
}
const openLink = (sid: string) => (infoLink && !infoLink.closed && infoLink.host.sid === sid ? infoLink : null);
export const infoUnitBusy = (sid: string, unit: InfoUnit): boolean => { const link = openLink(sid); return !!link && unitPending(link.sync, unit); };
export const infoReading = (sid: string): boolean => { const link = openLink(sid); return !!link && readPending(link.sync); };

function openInfo(sid: string, generation: number, read: InfoReadData, early: InfoWatch): void {
  if (infoLink) closeNoteInfo(infoLink);
  let link: NoteInfoLink | null = null;
  link = openNoteInfo(infoHost(sid, generation, noteRevision, () => link!), read, early);
  infoLink = shownInfo = link;
  leftInfo.delete(sid);
  dropSettledInfoDrafts(sid, infoLink.sync.screen);
}

async function departInfo(link: NoteInfoLink, sid: string): Promise<void> {
  await settleInfo(link);
  closeNoteInfo(link);
  const changes = unsavedInfo(link.sync);
  if (!Object.keys(changes).length || !link.host.writable()) return;
  retainNoteInfo(sid, { ...link.sync.screen }, changes);
  leftInfo.set(sid, { info: { ...link.sync.screen }, changes: unsavedInfo(link.sync, false) });
}

/** 창을 닫을 때 남은 저장을 떠나보낸다(#281). 유지 연결이라 닫히는 동안에도 가지만,
 *  응답을 확인할 수 없으므로 남은 줄은 이 기기에도 둔다. 다음에 열 때 서버 글과 견줘
 *  서버에 있으면 조용히 지우고, 없으면 보관본으로 알린다. */
export function flushNoteOnHide(): void {
  const { sid } = noteStore.get();
  if (!sid) return;
  if (saveBlocked(sid)) return;
  if (infoLink) {
    const { retain, keepalive } = keepaliveWithRetry(infoLink);
    if (Object.keys(retain).length) retainNoteInfo(sid, { ...infoLink.sync.screen }, retain);
    if (keepalive) void postJSON("/api/meetings/memo", keepalive, { headers: { "X-Meeting-Revision": noteRevision }, keepalive: true }).catch(() => {});
  }
  const link = linkedMemo();
  if (link) keepaliveMemo(link);
}

export function keepNoteOnDevice(): boolean {
  flushLocalNote();
  let kept = true;
  const memo = linkedMemo();
  if (memo && !saveBlocked(memo.host.sid)) {
    const lines = unsavedMemo(memo.sync);
    if (lines.length) kept = keepLines(memo.host.sid, lines);
  }
  if (infoLink && !infoLink.closed && !saveBlocked(infoLink.host.sid)) {
    retainNoteInfo(infoLink.host.sid, { ...infoLink.sync.screen }, unsavedInfo(infoLink.sync));
  }
  const memoryOnly = [...retained.values()].some((drafts) => drafts.some((draft) => draft.kind && draft.storage === "memory"));
  return keepLocalNote() && kept && !memoryOnly && infoDepartures.size === 0;
}

export function keepAccountDrafts(): void {
  let draft: { infoRecovery?: unknown; memoRecovery?: unknown } | null = null;
  try { draft = JSON.parse(localStorage.getItem(DEVICE_DRAFT_KEY) ?? "null"); } catch {}
  const owned = (entries: unknown) => Array.isArray(entries) ? entries.filter((entry) => entry?.account) : [];
  const infoRecovery = owned(draft?.infoRecovery);
  const memoRecovery = owned(draft?.memoRecovery);
  if (infoRecovery.length || memoRecovery.length) localStorage.setItem(DEVICE_DRAFT_KEY, JSON.stringify({ infoRecovery, memoRecovery }));
  else localStorage.removeItem(DEVICE_DRAFT_KEY);
}

export function noteUnsaved(): { info: boolean; memo: boolean } {
  const link = infoLink;
  const memoryOnly = [...retained.values()].some((drafts) => drafts.some((draft) => draft.kind && draft.storage === "memory"));
  const info = pendingInfoChecks > 0 || memoryOnly || infoDepartures.size > 0
    || (!!link && (link.inflight.size > 0 || link.retries.size > 0 || Object.keys(unsavedInfo(link.sync)).length > 0));
  const memo = !!memoLink && !memoLink.closed && memoUnsettled(memoLink);
  return { info, memo };
}

export function noteHoldsSignOut(serverUp: boolean): boolean {
  const { info, memo } = noteUnsaved();
  const link = infoLink;
  const stranded = !!link && saveBlocked(link.host.sid) && Object.keys(unsavedInfo(link.sync)).length > 0;
  return ((info || memo) && (serverUp || stranded)) || !keepNoteOnDevice();
}

/** 저장한 회의 정보를 목록 행·상세 머리글에 바로 반영하는 길(past-store가 꽂는다). */
type NoteSaved = (session: Session, saved: Session) => void;
let onSaved: NoteSaved | null = null;
export function onNoteSaved(fn: NoteSaved): void {
  onSaved = fn;
}

let onRefused: ((sid: string) => void) | null = null;
export function onNoteRefused(fn: (sid: string) => void): void {
  onRefused = fn;
}

export function ignoreIncomingNoteChanges(sid: string): void {
  if (infoLink?.host.sid === sid) infoLink.ignoresIncoming = true;
  if (memoLink?.host.sid === sid) memoLink.ignoresIncoming = true;
}

let onLoaded: ((sid: string) => void) | null = null;
export function onNoteLoaded(fn: (sid: string) => void): void {
  onLoaded = fn;
}

/** 열린 회의가 휴지통에 있어 저장이 거절됐을 때 past-store가 노트를 읽기 전용으로 묶는 길. */
const goneListeners = new Set<(sid: string, restored?: boolean) => void>();
export function onNoteGone(fn: (sid: string, restored?: boolean) => void): () => void {
  goneListeners.add(fn);
  return () => { goneListeners.delete(fn); };
}

function notifyGone(sid: string, restored = false): void {
  for (const fn of [...goneListeners]) {
    try {
      fn(sid, restored);
    } catch {}
  }
}

const leaving = new Map<string, Promise<void>>();

export async function noteSettled(sid: string): Promise<void> {
  await leaving.get(sid);
  await infoDepartures.get(sid);
}

function release(): Promise<void> {
  const sid = noteStore.get().sid;
  const done = releaseNow();
  if (!sid) return done;
  const tracked = done.finally(() => { if (leaving.get(sid) === tracked) leaving.delete(sid); });
  leaving.set(sid, tracked);
  return tracked;
}

/** 다른 회의를 열거나 노트를 닫는다. 고친 것은 먼저 보낸다. */
async function releaseNow(): Promise<void> {
  const generation = binding;
  const sid = noteStore.get().sid;
  preservePendingNote();
  const link = infoLink;
  const memo = memoLink;
  if (memo) leaveMemo(memo);
  infoLink = null;
  memoLink = null;
  departures.add(generation);
  try {
    if (saveBlocked(sid)) {
      if (link) closeNoteInfo(link);
      if (memo) closeNoteMemo(memo);
      return;
    }
    if (link && sid) {
      const departing: Promise<void> = departInfo(link, sid).finally(() => { if (infoDepartures.get(sid) === departing) infoDepartures.delete(sid); });
      infoDepartures.set(sid, departing);
    }
    if (memo) keepaliveMemo(memo);
  } finally {
    departures.delete(generation);
  }
}

/**
 * 고른 회의를 노트에 묶는다. 같은 회의면 서버가 바꾼 칸 중 내가 안 고친 것만 받는다(다른 사람이 고친 제목 등).
 * projects: 사업 선택지(이 기기 노트와 같은 목록).
 */
export async function bindNote(s: Session | null, projects: { id: string; label: string }[]): Promise<void> {
  flushLocalNote();
  projectOptions = projects;
  const st = noteStore.get();
  if (s && st.sid === s.session_id && targetSid === s.session_id) {
    if ((s.note_revision ?? "") !== noteRevision) {
      notifyGone(s.session_id, true);
      return;
    }
    if (reloadAfterRestore.has(s.session_id) && !saveBlocked(s.session_id)) {
      await forceReloadNoteAfterRestore(s, projects);
      return;
    }
    session = { ...session, ...s };
    return;
  }
  const generation = ++binding;
  targetSid = s?.session_id ?? null;
  if (s) leftInfo.delete(s.session_id);
  await release();
  if (generation !== binding) return;
  preservePendingNote();
  activeSave = null;
  session = s;
  noteRevision = s?.note_revision ?? "";
  // A new binding can reopen a peer-restored copy after fully leaving it.
  // Retired requests keep their own captured revision and deletion epoch.
  if (s) rememberLiveNote(s.session_id, noteRevision, true);
  noteMemo.clearUndo();
  noteStore.set({ sid: s?.session_id ?? null, mode: "meeting", info: s ? infoOf(s, "") : EMPTY_INFO, loaded: false, inputsError: "", infoMsg: "", blocks: [], memoMsg: "", remoteDeleteMsg: "" });
  if (!s) {
    retrySession = null;
    return;
  }
  retrySession = s;
  await loadNoteInputs(s, generation, noteDeletionEpoch(s.session_id));
}

/** 이 회의의 마지막 확인된 inputs: 다시 읽기가 실패하면 빈 노트 대신 이 사본을 보여준다. */
const confirmedInputs = new Map<string, { info: NoteInfo; blocks: MemoBlock[] }>();
/** inputs 다시 읽기(retryNoteLoad)가 여는 회의. 같은 회의 묶음(bindNote)은 서버를 다시 읽지 않는다. */
let retrySession: Session | null = null;

/** inputs를 읽어 노트를 연다. 실패는 빈 노트로 위장하지 않는다: 404/412는 휴지통·복원 흐름에
 *  맡기고, 그 밖의 실패는 마지막 확인본과 되살릴 글을 유지한 채 오류와 다시 읽기를 보인다. */
async function loadNoteInputs(s: Session, generation: number, epoch: number): Promise<void> {
  const sid = s.session_id;
  let saved: Awaited<ReturnType<typeof readInputs>>;
  let read: InfoReadData;
  try {
    saved = await readInputs(sid);
    if (!saved.info) throw new Error("회의 정보를 읽지 못했습니다.");
    read = saved.info;
  } catch (err) {
    if (!current(generation, sid) || noteDeletionEpoch(sid) !== epoch) return;
    if (isGoneError(err) || isNoteRevisionError(err)) {
      if (noteDeletionEpoch(sid) === epoch) notifyGone(sid, isNoteRevisionError(err));
      return;
    }
    const cached = confirmedInputs.get(sid);
    noteStore.set({
      info: cached ? { ...cached.info } : infoOf(s, ""), loaded: false, blocks: withTail(cached?.blocks ?? []),
      inputsError: `메모를 불러오지 못했습니다. ${errMsg(err)} 다시 불러오세요.`,
    });
    return;
  }
  if (!current(generation, sid) || noteDeletionEpoch(sid) !== epoch) return;
  retainOlderNoteSaves(sid, noteRevision);
  reloadAfterRestore.delete(sid);
  openInfo(sid, generation, read, saved.early);
  openMemo(sid, generation, saved.memo, saved.memoEarly);
  const info = { ...infoLink!.sync.screen };
  confirmedInputs.set(sid, { info, blocks: noteStore.get().blocks.map((b) => ({ ...b })) });
  noteStore.set({ info, loaded: true, inputsError: "" });
  onLoaded?.(sid);
}

/** 묶인 회의의 inputs 다시 읽기. 같은 회의 묶음은 서버를 다시 읽지 않으므로 이 길을 쓴다. */
export async function retryNoteLoad(): Promise<void> {
  const sid = targetSid ?? noteStore.get().sid;
  const s = retrySession;
  if (!sid || !s || s.session_id !== sid || saveBlocked(sid)) return;
  if (noteStore.get().sid === sid && !noteStore.get().inputsError) return;
  const generation = ++binding;
  targetSid = sid;
  await loadNoteInputs(s, generation, noteDeletionEpoch(sid));
}

/**
 * 복원 뒤 노트를 서버 저장본으로 다시 읽고 방을 새로 연다. 같은 회의 묶음(bindNote)은
 * 아무 일도 하지 않아 낡은 방(gone)이 남으므로, 복원은 이 길을 쓴다. 현재 화면의 소유권을
 * 비동기 경계마다 확인한다. 휴지통 목록에서 다시 연, 아직 묶이지 않은 노트도 지원한다.
 */
export async function forceReloadNoteAfterRestore(
  s: Session, projects?: { id: string; label: string }[], current: () => boolean = () => noteStore.get().sid === s.session_id,
): Promise<boolean> {
  if (projects) projectOptions = projects;
  const sid = s.session_id;
  const epoch = noteDeletionEpoch(sid);
  if (!current()) return false;
  // The restored detail already identifies the new copy while inputs are pending.
  rememberLiveNote(sid, s.note_revision ?? "", true);
  const turn = ++binding;
  targetSid = sid;
  await release();
  if (binding !== turn || !current() || noteDeletionEpoch(sid) !== epoch) return false;
  // 조회 실패를 빈 저장본으로 오인하지 않는다. 성공한 저장본만 편집 가능한 노트로 연다.
  const saved = await readInputs(sid);
  if (binding !== turn || !current() || noteDeletionEpoch(sid) !== epoch) return false;
  if (!saved.info) throw new Error("회의 정보를 읽지 못했습니다.");
  preservePendingNote();
  activeSave = null;
  session = s;
  noteRevision = s.note_revision ?? "";
  noteMemo.clearUndo();
  unfreezeNoteSaves(sid);
  reloadAfterRestore.delete(sid);
  noteStore.set({ sid, mode: "meeting", loaded: false, inputsError: "", infoMsg: "", memoMsg: "", remoteDeleteMsg: "" });
  openInfo(sid, turn, saved.info, saved.early);
  openMemo(sid, turn, saved.memo, saved.memoEarly);
  const info = { ...infoLink!.sync.screen };
  confirmedInputs.set(sid, { info, blocks: noteStore.get().blocks.map((b) => ({ ...b })) });
  noteStore.set({ info, loaded: true });
  onLoaded?.(sid);
  return true;
}


function writeLocalSnapshot(info: NoteInfo, blocks: MemoBlock[]): void {
  const kept = readLocalNote();
  const stored = writeLocalNote({ info, blocks, sent: kept?.sent ?? null, owner: kept?.owner });
  localLastWrite = Date.now();
  noteStore.set({ memoMsg: stored ? `이 기기에 저장됨 ${hhmm()}` : LOCAL_UNSTORED });
}

function persistLocalNow(): void {
  const { info, blocks } = noteStore.get();
  writeLocalSnapshot(info, blocks);
}

export const LOCAL_DEBOUNCE_MS = 300;
export const LOCAL_SYNC_LIMIT = 5000;
let localTimer: ReturnType<typeof setTimeout> | null = null;
let localPending: { info: NoteInfo; blocks: MemoBlock[] } | null = null;
let localLastWrite = 0;

function localTextSize(): number {
  const { info, blocks } = noteStore.get();
  let size = 0;
  for (const value of Object.values(info)) size += value.length;
  for (const block of blocks) size += block.text.length;
  return size;
}

function localSnapshot(): { info: NoteInfo; blocks: MemoBlock[] } {
  const { info, blocks } = noteStore.get();
  return { info: { ...info }, blocks: blocks.map((b) => ({ ...b })) };
}

function schedulePersistLocal(): void {
  if (localTextSize() <= LOCAL_SYNC_LIMIT) {
    if (localTimer) {
      clearTimeout(localTimer);
      localTimer = null;
    }
    localPending = null;
    persistLocalNow();
    return;
  }
  if (localTimer) {
    localPending = localSnapshot();
    return;
  }
  if (Date.now() - localLastWrite >= LOCAL_DEBOUNCE_MS) {
    persistLocalNow();
    return;
  }
  localPending = localSnapshot();
  localTimer = setTimeout(() => {
    localTimer = null;
    const next = localPending;
    localPending = null;
    if (!next) return;
    writeLocalSnapshot(next.info, next.blocks);
  }, LOCAL_DEBOUNCE_MS);
}

export function flushLocalNote(): void {
  if (localTimer) {
    clearTimeout(localTimer);
    localTimer = null;
  }
  const next = localPending;
  localPending = null;
  if (!next) return;
  writeLocalSnapshot(next.info, next.blocks);
}

export const LOCAL_UNSTORED = "이 기기에 저장하지 못했습니다. 창을 닫으면 적은 내용이 사라질 수 있습니다.";

export async function bindLocal(): Promise<void> {
  flushLocalNote();
  const st = noteStore.get();
  if (st.mode === "local" && targetSid === null && st.loaded) return;
  const generation = ++binding;
  targetSid = null;
  await release();
  if (generation !== binding) return;
  activeSave = null;
  session = null;
  noteRevision = "";
  retrySession = null;
  noteMemo.clearUndo();
  refreshBlankLocalNote();
  noteStore.set({ sid: null, mode: "local", ...storedLocalInputs(), loaded: true, inputsError: "", infoMsg: "", memoMsg: "", remoteDeleteMsg: "" });
}

function storedLocalInputs() {
  const kept = readLocalNote();
  return { info: kept ? { ...kept.info } : EMPTY_INFO, blocks: withTail(kept?.blocks ?? []) };
}

export function numberLocalNote(waiting: readonly WaitingRecording[]): boolean {
  flushLocalNote();
  if (!numberStoredNote(waiting)) return false;
  if (noteStore.get().mode === "local") noteStore.set(storedLocalInputs());
  return true;
}

export function leaveEarlierNote(next?: string, interrupted: ReadonlySet<string> = new Set()): boolean {
  flushLocalNote();
  const separated = separateInterruptedNote(interrupted);
  if (!leaveEarlierRecordingNote(next) && !separated) return false;
  if (noteStore.get().mode === "local") noteStore.set(storedLocalInputs());
  return true;
}

export function reloadLocalNote(): boolean {
  const left = leaveEarlierNote();
  if (!reconcileStoredNote()) return left;
  if (noteStore.get().mode === "local") noteStore.set(storedLocalInputs());
  return true;
}

export function reopenLocalRecordingNote(key: string, signedIn: boolean): void {
  flushLocalNote();
  reopenRecordingNote(key, signedIn);
  if (noteStore.get().mode === "local") noteStore.set(storedLocalInputs());
}

export function takeLocalNote(sid: string | null): LocalNote | null {
  flushLocalNote();
  const kept = readLocalNote();
  const st = noteStore.get();
  const bound = st.mode === "local";
  const note = bound ? { info: { ...st.info }, blocks: st.blocks.map((b) => ({ ...b })), sent: kept?.sent ?? null } : kept;
  clearLocalNote();
  if (bound) {
    binding += 1;
    targetSid = null;
    noteStore.set({ sid: null, mode: "meeting", info: EMPTY_INFO, loaded: false, inputsError: "", infoMsg: "", blocks: [], memoMsg: "", remoteDeleteMsg: "" });
  }
  if (sid && reg.past?.showsLocal()) void reg.past.openDetail(sid);
  return note;
}

export function keepUntilCarried(sid: string, info: NoteInfo, changes: Partial<NoteInfo>, blocks: MemoBlock[] | null): () => void {
  loadRetainedInfo();
  const draft = retainInfoDraft(sid, info, changes);
  const lines = (blocks ?? []).filter((b) => b.text.trim()).map((b) => ({ id: b.id, text: b.text }));
  if (lines.length) keepLines(sid, lines);
  return () => {
    if (draft) consumeRetainedEntry(sid, draft);
    if (lines.length) forgetKept(sid, lines.map((k) => k.id));
  };
}

export interface NoteHandoff {
  bound: boolean;
  info: Record<string, string>;
  changed: (keyof NoteInfo)[];
  memo: Record<string, unknown>;
  leftMemo: WireBlock[];
  full: { info: NoteInfo; blocks: MemoBlock[] };
}

const SERVER_FIELDS: Record<Exclude<keyof NoteInfo, "speechLanguage">, string[]> = {
  title: ["title"], venue: ["venue"], agenda: ["agenda"], meetingPurpose: ["meeting_purpose"],
  authorModel: ["author_model"], participantsText: ["participants_text"], participantsStatus: ["participants_status"],
  projectValue: ["project", "project_source", "project_id"], projectEtc: ["project", "project_source", "project_id"],
};

export function infoBody(fields: (keyof NoteInfo)[], v: NoteInfo): Record<string, string> {
  const body: Record<string, string> = {};
  for (const f of fields) {
    if (f === "title") body.title = v.title.trim();
    else if (f === "venue") body.venue = v.venue.trim();
    else if (f === "agenda") body.agenda = v.agenda.trim();
    else if (f === "meetingPurpose") body.meeting_purpose = v.meetingPurpose;
    else if (f === "participantsText") body.participants_text = v.participantsText.trim();
    else if (f === "participantsStatus") body.participants_status = v.participantsStatus;
    else if (f === "authorModel") body.author_model = v.authorModel;
    else if (f === "projectValue" || f === "projectEtc") Object.assign(body, project(v));
  }
  return body;
}

export function noteBody(info: NoteInfo, blocks: MemoBlock[]): Record<string, unknown> {
  return { ...infoBody(Object.keys(SERVER_FIELDS) as (keyof NoteInfo)[], info), memo_blocks: toWire(blocks) };
}

const HANDOFF_INFO_MS = 5000;

export async function handOffNote(sid: string, settle = true): Promise<NoteHandoff> {
  const empty = (): NoteHandoff => ({ bound: false, info: {}, changed: [], memo: {}, leftMemo: leftMemo.get(sid) ?? [], full: { info: { ...noteStore.get().info }, blocks: noteStore.get().blocks.map((b) => ({ ...b })) } });
  if (noteStore.get().sid !== sid || targetSid !== sid || noteStore.get().mode !== "meeting") {
    await noteSettled(sid);
    const left = leftInfo.get(sid);
    const info = left ? infoBody(Object.keys(left.changes) as (keyof NoteInfo)[], left.info) : {};
    return { ...empty(), info };
  }
  const memoNow = linkedMemo();
  await Promise.all([
    infoLink && settle ? settleInfoWithin(infoLink, HANDOFF_INFO_MS) : infoLink && sendPendingInfo(infoLink),
    memoNow && settle ? settleMemoWithin(memoNow, HANDOFF_INFO_MS) : null,
  ]);
  if (noteStore.get().sid !== sid) return empty();
  const st = noteStore.get();
  const appendOnlyMemoFallback: Record<string, unknown> = memoNow && memoUnsettled(memoNow) ? { memo_blocks: stopBlocks(st.blocks, (id) => textsSent(memoNow.sync, id)) } : {};
  const pending = infoLink ? unsavedInfo(infoLink.sync, false) : {};
  const changed = (Object.keys(pending) as (keyof NoteInfo)[]).filter((key) => key !== "projectEtc" || st.info.projectValue === PROJECT_ETC);
  const info = changed.length ? infoBody(changed, st.info) : {};
  return {
    bound: true, info, memo: appendOnlyMemoFallback, leftMemo: leftMemo.get(sid) ?? [], changed,
    full: { info: { ...st.info }, blocks: st.blocks.map((b) => ({ ...b })) },
  };
}

export function trackCarriedInfo(sid: string, notStored: readonly InfoField[]): void {
  if (infoLink && noteStore.get().sid === sid) rememberCarried(infoLink.sync, notStored);
}

export function noteCarried(sid: string, info: Partial<NoteInfo>): void {
  leftInfo.delete(sid);
  if (noteStore.get().sid !== sid || noteStore.get().mode !== "meeting") return;
  if (Object.keys(info).length) refreshNoteInfo(sid);
}

export function retainRefusedInfo(sid: string, submitted: Record<string, string>, info: NoteInfo): void {
  const changes: Partial<NoteInfo> = {};
  for (const key of Object.keys(submitted)) {
    for (const [field, names] of Object.entries(SERVER_FIELDS) as [keyof NoteInfo, string[]][]) {
      if (names.includes(key)) changes[field] = info[field];
    }
  }
  if (!Object.keys(changes).length) return;
  const last = retainedNote(sid);
  if (last?.kind === "info" && JSON.stringify(last.changes) === JSON.stringify(changes)) return;
  if (retainNoteInfo(sid, info, changes) && noteStore.get().sid === sid) noteStore.set({ infoMsg: retainedInfoNotice(sid) });
}

export function noteRevisionFor(sid: string): string {
  return noteStore.get().sid === sid ? noteRevision : liveNoteRevision(sid) ?? "";
}

if (typeof window !== "undefined") {
  // 창을 닫을 때 남은 저장을 보낸다(가능한 만큼).
  // 방에서는 나가지 않는다(휴대폰은 앱을 바꿀 때도 이 신호가 오고, 화면은 그대로 돌아온다).
  window.addEventListener("pagehide", () => { flushLocalNote(); flushNoteOnHide(); });
  window.addEventListener("pageshow", (ev) => { if (ev.persisted) void resumeMemo(); });
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") flushLocalNote();
    });
  }
}
