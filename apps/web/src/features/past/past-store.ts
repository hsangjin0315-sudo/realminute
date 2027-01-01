import { authorPress, askToSendExcerpts, mustAskExcerpts, shownAuthorModel, withPress } from "../note/press.ts";
import { postTranscribe, ShortRecordingCancelled } from "../../lib/attachment-submission.ts";
import { ReferenceConsentCancelled } from "../../lib/reference-consent.ts";
import { refocusIfLost } from "../../lib/focus.ts";
// 회의 목록·필터·상세·삭제 동작. 옛 화면의 §8(삭제·복원)·§9(검색·필터·목록·상세)·해시 복구·모바일
// 목록↔상세 전환을 저장소 상태로 옮겼다. 화면은 MeetingList.tsx 일행이 그린다.
// 모듈 최상위에서 reg.past·reg.dialogs를 등록한다.
import { WORKING_STAGES, bucketOf, viewOnly, workInfo } from "../../lib/policy.ts";
import { createStore } from "../../lib/store.ts";
import { ApiError, errMsg, getJSON, postJSON } from "../../lib/api.ts";
import { config } from "../../lib/config.ts";
import { pageAccountBlocked } from "../../lib/csrf.ts";
import { FILTER_KEY, VIEW_KEY, forgetMeetingHistory, invalidateHistory, meetingHistory, scopeHistory } from "../../lib/meeting-history.ts";
import { askConfirm } from "../../lib/confirm.ts";
import { gapPlacesText, rangeSeqs } from "../../lib/recording-gaps.ts";
import { listCacheKey, loadList, saveList, type StorageLike } from "../../lib/swr-cache.ts";
import { reg } from "../../registry.ts";
import { liveNoteRevision, liveStore, onLive, rememberLiveNote } from "../../lib/live.ts";
import { clearStallAlert, notifyStall } from "../../lib/completion-alerts.ts";
import { detailCache, detailReadCurrent, markDetailSaved, savedDetailEpoch } from "./prefetch.ts";
import type { MemoBlock, RebuildOperation, Session } from "../../types.ts";
import type { Bucket } from "../../types.ts";
import { PROJECT_ETC, consumeRetainedEntry, forceReloadNoteAfterRestore, freezeNoteSaves, ignoreIncomingNoteChanges, withdrawNote, isNoteFrozen, noteDeletionEpoch, observeNoteDeletion, noteStore, onNoteGone, onNoteLoaded, onNoteRefused, putBackMemo, retainedNoteCount, retainedNotes, saveRetainedInfo, setNoteInfo, flushNoteInfo, type NoteInfo, type RetainedNote } from "../note/note-store.ts";
import { accessStore } from "../access/access-store.ts";
import { flowStore } from "../new/flow-store.ts";
import { recordingFinishReady } from "../new/recording-finish.ts";
import { discardUntouchedPrepared } from "../new/prepared.ts";
import { announceNote, noteOpenedText, oweNoteFocus } from "./note-announce.ts";

export { FILTER_KEY };
const LAST_KEY = "ax-meetings-last-session";
const PAGE_SIZE = 30;
let detailGeneration = 0;
let retryGeneration = 0;
const rebuildJobs = new Map<string, { jobId: string; current: () => boolean }>();
const detailMergeReads = new Map<string, symbol>();
/** 진행 중인 회의(남이 녹음하거나 작성 중인 것 포함)의 상태를 다시 읽는 간격과 한 번에 읽는 수. */
const LIVE_POLL_MS = 5000;
const LIVE_POLL_MAX = 10;

export interface PastFilters {
  q: string;
  kind: string;
  project: string;
  participant: string;
  sinceDays: string;
  sort: string;
  status: string;
  wiki: string;
}

export const NO_RESULT_STATUS = "검색 결과가 없습니다. 조건을 바꿔 다시 시도하세요.";
export const EMPTY_LIST_STATUS = "회의가 없습니다.";

const narrowed = (f: PastFilters): boolean =>
  !!(f.q.trim() || f.status !== "all" || sinceDate(f.sinceDays) || f.kind !== "all" || f.project || f.participant || (f.wiki && f.wiki !== "all"));

/** 옛 화면의 필터 초기화(#mtg-search-reset) 기본값. */
export const DEFAULT_FILTERS: PastFilters = {
  q: "",
  kind: "all",
  project: "",
  participant: "",
  sinceDays: "",
  sort: "date_desc",
  status: "all",
  wiki: "all",
};
const FILTER_KEYS = ["q", "kind", "project", "participant", "sinceDays", "sort", "status", "wiki"] as const;

export interface FacetItem {
  value: string;
  label: string;
}

interface DeleteState {
  open: boolean;
  sid: string;
  title: string;
  input: string;
  error: string;
  busy: boolean;
  onDeleted?: () => void;
}

export type DetailRetryKind = "stop" | "finalize" | "restore" | "retry" | "load";

export interface DetailRetry {
  kind: DetailRetryKind;
  sid: string;
  opts?: TranscribeOptions;
}

interface PastState {
  filters: PastFilters;
  projectFacets: FacetItem[];
  participantFacets: FacetItem[];
  facetError: string;
  sessions: Session[];
  total: number;
  loading: boolean;
  listStatus: string;
  /** 지금 보이는 목록이 저장해 둔 것(새로 읽는 중)이면 true. */
  listStale: boolean;
  viewSid: string | null;
  selected: Session | null;
  detailError: string;
  detailRetry: DetailRetry | null;
  retrying: boolean;
  /** 보고 있던 회의가 휴지통으로 옮겨져 읽기 전용이 됐을 때 그 회의 id. 목록·다른 화면도 같은 띠를 본다. */
  trashedSid: string | null;
  accessLost: { sid: string; left: "view" | "none" } | null;
  /** 복원 뒤 한 번만 되넣기를 제안하는 휴지통 시절 정보·메모(자동으로 합치지 않는다). */
  restoreOffer: { sid: string; entry: RetainedNote; blocks: MemoBlock[]; info?: Partial<NoteInfo>; memoChanged?: boolean; remaining?: number; infoOnly?: boolean; memoOnly?: boolean; storage?: "draft" | "memory" } | null;
  mobileView: "list" | "detail";
  localView: boolean;
  deleteDlg: DeleteState;
}

function loadSavedFilters(): PastFilters {
  scopeHistory(config.userEmail);
  try {
    const raw = sessionStorage.getItem(FILTER_KEY);
    if (raw) return { ...DEFAULT_FILTERS, ...(JSON.parse(raw) as Partial<PastFilters>) };
  } catch { /* 저장 없으면 기본값 */ }
  return { ...DEFAULT_FILTERS };
}

export const pastStore = createStore<PastState>({
  filters: loadSavedFilters(),
  projectFacets: [],
  participantFacets: [],
  facetError: "",
  sessions: [],
  total: 0,
  loading: false,
  listStatus: "목록을 불러오는 중입니다.",
  listStale: false,
  viewSid: null,
  selected: null,
  detailError: "",
  detailRetry: null,
  retrying: false,
  trashedSid: null,
  accessLost: null,
  restoreOffer: null,
  mobileView: "list",
  localView: false,
  deleteDlg: { open: false, sid: "", title: "", input: "", error: "", busy: false },
});

meetingHistory.subscribe(() => {
  if (meetingHistory.get().signedOut) {
    pastStore.set({ sessions: [], total: 0, listStale: false, filters: DEFAULT_FILTERS, projectFacets: [], participantFacets: [] });
  }
});

function isListHash(hash: string): boolean {
  return hash === "#past" || hash.startsWith("#past?");
}

function writePastHash(hash: string, mode: "push" | "replace"): void {
  try {
    if (location.hash === hash) return;
    if (mode === "push") history.pushState(null, "", hash);
    else history.replaceState(null, "", hash);
  } catch {}
}

function listHash(filters: PastFilters): string {
  const params = new URLSearchParams();
  for (const key of FILTER_KEYS) {
    if (filters[key] !== DEFAULT_FILTERS[key]) params.set(key, filters[key]);
  }
  const query = params.toString();
  return query ? `#past?${query}` : "#past";
}

function setPastFilters(filters: PastFilters, updateHash = true): void {
  pastStore.set({ filters });
  try {
    sessionStorage.setItem(FILTER_KEY, JSON.stringify(filters));
  } catch {}
  if (updateHash && typeof location !== "undefined" && isListHash(location.hash)) writePastHash(listHash(filters), "replace");
}

function detailSidFromHash(hash: string): string | null {
  if (!hash.startsWith("#past-")) return null;
  let sid = hash.slice("#past-".length);
  try {
    sid = decodeURIComponent(sid);
  } catch {}
  return /^[^\s#?&/]{1,128}$/.test(sid) ? sid : null;
}

function filtersFromHash(hash: string): PastFilters {
  const params = new URLSearchParams(hash.slice("#past?".length));
  const filters = { ...DEFAULT_FILTERS };
  for (const key of FILTER_KEYS) {
    const value = params.get(key);
    if (value) filters[key] = value;
  }
  return filters;
}

/** 기간 선택(30·180·전체)을 오늘 기준 ISO 날짜로 바꾼다(옛 화면의 sinceDate). */
export function sinceDate(days: string): string {
  if (!days) return "";
  const d = new Date();
  d.setDate(d.getDate() - Number(days));
  return d.toISOString().slice(0, 10);
}

let searchTimer: number | null = null;

/** 검색어 입력: 상태는 바로 바꾸고 조회는 300ms 디바운스한다. */
export function setQuery(q: string): void {
  pastStore.set({ filters: { ...pastStore.get().filters, q } });
  if (searchTimer !== null) window.clearTimeout(searchTimer);
  searchTimer = window.setTimeout(() => {
    searchTimer = null;
    setPastFilters(pastStore.get().filters);
    void refreshSessions(true);
  }, 300);
}

export function setFilter<K extends keyof PastFilters>(key: K, value: PastFilters[K]): void {
  if (key === "q") {
    setQuery(value);
    return;
  }
  setPastFilters({ ...pastStore.get().filters, [key]: value });
  void refreshSessions(true);
}

export function resetFilters(): void {
  if (searchTimer !== null) window.clearTimeout(searchTimer);
  searchTimer = null;
  setPastFilters({ ...DEFAULT_FILTERS });
  void refreshSessions(true);
}

export function setMobileView(view: "list" | "detail"): void {
  const state = pastStore.get();
  if (view === "list" && state.mobileView === "detail" && state.viewSid) {
    writePastHash(listHash(state.filters), "push");
  }
  pastStore.set({ mobileView: view });
}

export async function refreshFacets(): Promise<void> {
  let data: {
    projects?: { key: string; label: string; count: number }[];
    participants?: { org: string; count: number }[];
  } | null = null;
  let facetError = "";
  try {
    data = await getJSON("/api/meetings/facets");
  } catch (err) {
    facetError = `사업·참석자 목록을 불러오지 못했습니다: ${errMsg(err)}`;
  }
  pastStore.set(
    facetError
      ? { facetError }
      : {
          projectFacets: (data?.projects ?? []).filter((p) => p.key !== PROJECT_ETC).map((p) => ({ value: p.key, label: `${p.label} (${p.count})` })),
          participantFacets: (data?.participants ?? []).map((p) => ({ value: p.org, label: `${p.org} (${p.count})` })),
          facetError: "",
        },
  );
}

function listStorage(): StorageLike | null {
  try {
    return localStorage;
  } catch {
    return null;
  }
}

/** 저장해 둔 첫 쪽 목록은 로그인한 사용자와 필터 조합별로 따로 둔다. 검색어가 있는 조회는 저장하지 않는다. */
function listKey(f: PastFilters): string | null {
  return f.q.trim() ? null : listCacheKey(config.userEmail, { ...f });
}

export const isListLoadFailure = (status: string): boolean =>
  status.includes("불러오지 못");

/** 목록 페이지 조회(옛 화면의 refreshSessions, PAGE_SIZE 30·offset 누적). */
export async function refreshSessions(reset = true, quiet = false): Promise<void> {
  const user = config.userEmail;
  if (meetingHistory.get().user !== user) scopeHistory(user);
  const history = meetingHistory.get();
  if (history.signedOut) return;
  if (pastStore.get().loading) {
    // ponytail: coalesce into one trailing refresh; latest args win except a
    // pending reset always resets.
    queuedRefresh = queuedRefresh
      ? { reset: queuedRefresh.reset || reset, quiet: queuedRefresh.quiet && quiet }
      : { reset, quiet };
    return;
  }
  pastStore.set({ loading: true });
  try {
    const f = pastStore.get().filters;
    const key = reset ? listKey(f) : null;
    // 저장해 둔 첫 쪽을 먼저 보이고 아래에서 새로 읽어 바꾼다. 같은 사용자·같은 필터의 것만 쓴다.
    const cached = key ? loadList<Session>(listStorage(), key, Date.now()) : null;
    // quiet: 보이는 목록을 그대로 두고 새 결과로만 바꾼다(뒤에서 하는 새로 읽기가 목록을 깜빡이지 않게).
    if (reset && !quiet) {
      pastStore.set(cached
        ? {
            sessions: cached.rows,
            total: cached.total,
            listStale: true,
            listStatus: "저장해 둔 목록을 먼저 보여 주고 있습니다.",
          }
        : { sessions: [], listStale: false });
    }
    const offset = reset ? 0 : pastStore.get().sessions.length;
    const params = new URLSearchParams({
      q: f.q.trim(),
      status: f.status,
      kind: f.kind,
      sort: f.sort,
      wiki: f.wiki ?? "all",
      limit: String(PAGE_SIZE),
      offset: String(offset),
    });
    if (f.project) params.set("project", f.project);
    if (f.participant) params.set("participant", f.participant);
    const since = sinceDate(f.sinceDays);
    if (since) params.set("since", since);
    const data = await getJSON<{ sessions?: Session[]; total?: number }>(
      `/api/meetings/sessions?${params.toString()}`,
    );
    if (history !== meetingHistory.get() || user !== config.userEmail || pageAccountBlocked()) return;
    const sessions = data?.sessions ?? [];
    const total = data?.total ?? sessions.length;
    const next = reset ? sessions : [...pastStore.get().sessions, ...sessions];
    if (reset) invalidateHistory();
    if (key) saveList(listStorage(), key, sessions, total, Date.now());
    pastStore.set({
      sessions: next,
      total,
      listStale: false,
      listStatus:
        reset && sessions.length === 0
          ? narrowed(f)
            ? NO_RESULT_STATUS
            : EMPTY_LIST_STATUS
          : `총 ${total}건 중 ${offset + sessions.length}건 표시`,
    });
    ensureLivePoll();
  } catch (err) {
    const stale = pastStore.get().listStale;
    pastStore.set({
      listStale: false,
      listStatus: stale
        ? `최신 목록을 불러오지 못해 저장해 둔 목록을 보여 주고 있습니다: ${errMsg(err)}`
        : `목록을 불러오지 못했습니다: ${errMsg(err)}`,
    });
  } finally {
    pastStore.set({ loading: false });
    if (pendingRestoreRefresh && liveReload === null) {
      pendingRestoreRefresh = false;
      // A restore always needs a full reset; keep a queued non-quiet refresh visible.
      queuedRefresh = queuedRefresh
        ? { reset: true, quiet: queuedRefresh.quiet }
        : { reset: true, quiet: true };
    }
    if (queuedRefresh) {
      const next = queuedRefresh;
      queuedRefresh = null;
      void refreshSessions(next.reset, next.quiet);
    }
  }
}

/** 상세 한 건을 서버에서 읽고 메모리 캐시에 넣는다. 읽기가 취소되면 null, 실패하면 던진다. */
async function fetchDetail(sid: string): Promise<Session | null> {
  const current = detailReadCurrent(sid);
  const epoch = noteDeletionEpoch(sid);
  const savedEpoch = savedDetailEpoch(sid);
  try {
    const data = await getJSON<{ session?: Session }>(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
    if (noteDeletionEpoch(sid) !== epoch) return null;
    if (savedDetailEpoch(sid) !== savedEpoch) return detailCache.get(sid) ?? null;
    if (!current()) return null;
    const s = data?.session ?? null;
    if (s) detailCache.set(sid, s);
    else detailCache.delete(sid);
    return s;
  } catch (err) {
    if (!current()) return null;
    detailCache.delete(sid);
    throw err;
  }
}

/** 상세를 못 읽으면 그 회의 자리에 오류를 남긴다. 다른 회의 상세를 그 자리에 두지 않게
 *  낡은 선택은 거둔다(같은 회의 다시 읽기 실패는 들고 있던 상대를 둔다). 목록은 그 회의에 둔다. */
function failDetail(sid: string, message: string): void {
  const prev = pastStore.get().selected;
  pastStore.set({
    selected: prev?.session_id === sid ? prev : null,
    detailError: message,
    detailRetry: { kind: "load", sid },
  });
  if (prev?.session_id !== sid) reg.wsPast.hide();
}

export function detailViewCurrent(): () => boolean {
  const turn = detailGeneration;
  const { viewSid, localView } = pastStore.get();
  return () => detailGeneration === turn && pastStore.get().viewSid === viewSid && pastStore.get().localView === localView;
}

function setView(view: { sid: string } | "local" | "none", extra: Partial<PastState> = {}): void {
  pastStore.set({
    viewSid: typeof view === "object" ? view.sid : null,
    localView: view === "local",
    retrying: false,
    ...(typeof view === "object" ? {} : { selected: null, detailError: "", detailRetry: null, trashedSid: null, accessLost: null }),
    ...extra,
  });
}

export async function openLocal(): Promise<void> {
  ++detailGeneration;
  setView("local", { mobileView: "detail" });
  reg.wsPast?.hide();
  announceNote(noteOpenedText(""));
  oweNoteFocus("local");
  try { history.replaceState(null, "", location.pathname + location.search); } catch {}
}

export function openLanding(): void {
  ++detailGeneration;
  setView("none");
  reg.wsPast?.hide();
  try { history.replaceState(null, "", location.pathname + location.search); } catch {}
}

function announceNoteOpened(sid: string, title: string, current: () => boolean): void {
  if (!current()) return;
  announceNote(noteOpenedText(title));
  oweNoteFocus(sid, current);
}

let saveAnsweredGoneSid: string | null = null;

export async function openDetail(sid: string, navigation: "push" | "replace" | "restore" = "replace"): Promise<void> {
  const state = pastStore.get();
  if (navigation === "push" && state.mobileView === "list") {
    writePastHash(listHash(state.filters), "replace");
  }
  if (navigation !== "restore") {
    const push = navigation === "push" && typeof location !== "undefined" &&
      (isListHash(location.hash) || detailSidFromHash(location.hash) !== null);
    writePastHash(`#past-${encodeURIComponent(sid)}`, push ? "push" : "replace");
  }
  if (state.viewSid === sid && state.accessLost?.sid === sid) {
    pastStore.set({ mobileView: "detail" });
    return;
  }
  saveAnsweredGoneSid = null;
  const turn = ++detailGeneration;
  const epoch = noteDeletionEpoch(sid);
  if (!flowStore.get().isRecording) {
    void discardUntouchedPrepared(sid).then((trashed) => { if (trashed) void refreshSessions(true, true); });
  }
  setView({ sid }, {
    mobileView: "detail",
    detailError: "",
    detailRetry: null,
    // 다른 회의를 열면 예전 휴지통 띠는 거둔다(같은 회의면 둔다).
    ...(pastStore.get().trashedSid && pastStore.get().trashedSid !== sid ? { trashedSid: null } : {}),
    accessLost: null,
  });
  try {
    sessionStorage.setItem(VIEW_KEY, sid);
  } catch { /* 무시 */ }
  const current = () => detailGeneration === turn && noteDeletionEpoch(sid) === epoch && pastStore.get().viewSid === sid;
  const listedDeleted = pastStore.get().sessions.some((r) => r.session_id === sid && bucketOf(r) === "deleted");
  // A cached active row cannot prove that the trashed meeting was restored.
  let s: Session | null = needsRestoredNote(sid) || listedDeleted ? null : detailCache.get(sid) ?? null;
  if (s) {
    // 미리 읽어 둔 상세로 먼저 열고, 바로 새로 읽어 바로잡는다.
    void readMergedDetail(sid, turn);
  } else {
    try {
      s = await fetchDetail(sid);
    } catch (err) {
      if (!current()) return;
      // 휴지통 행의 404는 아래 deletedRow로 연다. 그 밖은 오류로 둔다.
      // 방금 지운 열린 회의는 목록에서 빠지고 trashedSid만 남는다: 404가 와도 실패가 아니다.
      const deletedRow = pastStore.get().sessions.find((r) => r.session_id === sid && bucketOf(r) === "deleted");
      const trashedOpen = pastStore.get().trashedSid === sid;
      if (!deletedRow && !trashedOpen) {
        failDetail(sid, `회의를 불러오지 못했습니다: ${errMsg(err)}`);
        return;
      }
      s = null;
    }
  }
  if (!current()) return;
  if (s && needsRestoredNote(sid) && bucketOf(s) !== "deleted" && s.status !== "deleted") {
    try {
      if (!await showRestoredSession(s, current)) return;
      announceNoteOpened(sid, s.title ?? "", current);
    } catch (err) {
      if (current()) pastStore.set({ detailError: `복원된 회의를 불러오지 못했습니다: ${errMsg(err)}`, detailRetry: { kind: "load", sid } });
      return;
    }
  } else {
    // 휴지통의 회의는 상세 조회가 404다. 목록 행의 정보로 상세를 열어 "복원"에 닿게 한다
    // (옛 화면은 여기서 멈춰 복원 버튼이 보이지 않았다).
    // 방금 지운 열린 회의는 목록 행이 없지만 trashedSid가 띠를 보여준다: 실패 없이 둔다.
    const deletedRow = s ? null : pastStore.get().sessions.find((r) => r.session_id === sid && bucketOf(r) === "deleted");
    const trashedOpen = s ? false : pastStore.get().trashedSid === sid;
    if (!s && !deletedRow && !trashedOpen) {
      if (current()) failDetail(sid, "회의를 불러오지 못했습니다");
      return;
    }
    if (!s && trashedOpen && !deletedRow) {
      if (current()) pastStore.set({ detailError: "", detailRetry: null });
      reg.wsPast.hide();
      announceNoteOpened(sid, "", current);
      return;
    }
    pastStore.set({ selected: s ? lockedAs(s) : deletedRow ?? null });
    if (!s) {
      reg.wsPast.hide();
      return;
    }
    reg.wsPast.bind(sid);
    if (hasWork(s)) reg.wsPast.reveal();
    else reg.wsPast.hide();
  }
  announceNoteOpened(sid, s?.title ?? "", current);
  ensureLivePoll();
}

/* ---------------- 진행 중인 회의 상태 따라가기 ----------------
   목록과 상세 머리글은 한 번 읽고 끝나서, 남의 녹음·작성이 끝나도 "녹음 중"·"진행 중"으로 굳어 있었다.
   진행 중인 행과 고른 회의만 몇 초마다 다시 읽어 제자리에서 바꾼다(목록을 비우고 다시 읽지 않아 깜빡이지 않는다). */

/** 상세 아래 작업공간을 펼칠지. 녹음 중에는 회의록도 대화도 없고, 마침 전이라 복구 안내가
 *  "이전 형식의 마침" 운영 안내로 잘못 보였다(남의 녹음을 열었을 때). 녹음이 끝나면 펼친다. */
export function hasWork(s: Session): boolean {
  if ((s.status === "recording" || s.status === "preparing") && !s.minutes_current_version) return false;
  // 마친 직후 전사 중에는 단계가 아직 없다. 이 기기가 마친 회의는 그 노트로 열리므로 진행 카드가 보여야 한다.
  return !!(s.minutes_current_version || s.review_stage || s.transcribe_status === "transcribing"
    || (s.queue?.phase === "minutes" && WORKING_STAGES.has(s.queue.stage ?? "")));
}

/** 녹음 중이거나 회의록 작업이 도는 중, 또는 줄을 서서 기다리는 중. 끝난 녹음(결과 없음)은
 *  바뀔 일이 없어 다시 읽지 않는다. 대기 중인 작업은 세션 단계가 그대로(예: 녹음 완료)라
 *  단계만 보면 놓치므로 순번도 함께 본다(#187: 순번이 바뀌면 화면도 따라간다). */
export function isLive(s: Session): boolean {
  if ((s.queue?.position ?? 0) > 0) return true;
  if (s.queue?.stage && WORKING_STAGES.has(s.queue.stage)) return true;
  return s.status === "recording" || !!s.recording_finish_pending || (s.backup_sources ?? []).some((source) => source.finish_pending)
    || s.transcribe_status === "transcribing" || WORKING_STAGES.has(s.review_stage ?? "");
}

let liveTimer: number | null = null;

function ensureLivePoll(): void {
  if (typeof window === "undefined") return;
  if (liveTimer !== null) return;
  const st = pastStore.get();
  if (!st.sessions.some(isLive) && !(st.selected && isLive(st.selected))) return;
  liveTimer = window.setTimeout(() => {
    void refreshLive().finally(() => {
      liveTimer = null;
      ensureLivePoll();
    });
  }, LIVE_POLL_MS);
}

const lockedAs = (s: Session): Session => (pastStore.get().accessLost?.sid === s.session_id ? { ...s, can_edit: false } : s);

/** 서버가 준 회의 하나를 목록 행과 상세에 반영한다. 목록 행에만 있는 값(위키 배지 등)은 남긴다. */
function mergeSession(s: Session): void {
  detailCache.set(s.session_id, s);
  const st = pastStore.get();
  const prev = st.selected?.session_id === s.session_id ? st.selected : null;
  if (prev?.can_edit && s.can_edit === false) loseAccess(s.session_id, "view");
  pastStore.set({
    sessions: st.sessions.map((r) => (r.session_id === s.session_id ? { ...r, ...s } : r)),
    selected: prev ? lockedAs({ ...prev, ...s }) : st.selected,
  });
  // 대기 순번이 새로 생겼으면 주기 조회가 따라간다(줄 서 있는 동안 순번이 바뀌므로).
  ensureLivePoll();
  // 고른 회의에 작업공간을 펼칠 때가 되면 연다(남의 녹음이 끝났거나 작성이 시작된 경우).
  // 녹음 중에 읽어 둔 문서·복구 안내는 낡았으므로 다시 읽는다.
  if (prev && st.viewSid === s.session_id && !hasWork(prev) && hasWork(s)) {
    reg.wsPast.reveal();
    void reg.wsPast.refreshDoc();
  }
}

function needsRestoredNote(sid: string): boolean {
  const { accessLost, trashedSid } = pastStore.get();
  return accessLost?.sid !== sid && (isNoteFrozen(sid) || trashedSid === sid);
}

/** Only reads begun after the trash notice may reopen a restored saved copy. */
async function mergeFetchedSession(s: Session, turn: number, currentRead: () => boolean): Promise<void> {
  if (detailGeneration !== turn || !currentRead()) return;
  const current = () => detailGeneration === turn && currentRead() && pastStore.get().viewSid === s.session_id;
  if (needsRestoredNote(s.session_id) && bucketOf(s) !== "deleted" && s.status !== "deleted") {
    if (current()) {
      // This guarded authoritative read may advance the opened incarnation.
      // The reload must own that new identity rather than its retired read token.
      rememberLiveNote(s.session_id, s.note_revision ?? "", true);
      const restoredRead = detailReadCurrent(s.session_id);
      await showRestoredSession(s, () => detailGeneration === turn && restoredRead() && pastStore.get().viewSid === s.session_id);
    }
    return;
  }
  mergeSession(s);
}

/** 노트에서 고쳐 저장한 회의 정보를 목록 행과 머리글에 바로 반영한다(상시 연결 알림을 기다리지 않게). */
export function patchSession(s: Session, infoSaved = false): void {
  const sid = s.session_id;
  markDetailSaved(sid);
  const { selected, viewSid } = pastStore.get();
  if (!infoSaved) {
    mergeSession(s);
    return;
  }
  const previous = selected?.session_id === sid ? selected : detailCache.get(sid);
  if (previous) mergeSession({ ...previous, ...s });
  if (viewSid === sid && previous?.rebuild_recommendations && !needsRestoredNote(sid)) void readMergedDetail(sid);
}

async function readMergedDetail(sid: string, turn = detailGeneration): Promise<void> {
  const read = Symbol();
  detailMergeReads.set(sid, read);
  const stillOwned = detailReadCurrent(sid);
  const current = () => stillOwned() && detailMergeReads.get(sid) === read;
  try {
    const data = await getJSON<{ session?: Session }>(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
    if (data?.session?.session_id === sid) await mergeFetchedSession(data.session, turn, current);
  } catch {
    return;
  } finally {
    if (detailMergeReads.get(sid) === read) detailMergeReads.delete(sid);
  }
}

export function refreshRecoveryDetail(sid: string): Promise<void> | undefined {
  if (pastStore.get().viewSid !== sid) return;
  markDetailSaved(sid);
  return readMergedDetail(sid);
}

export function currentRebuildJob(sid: string, jobId: string): boolean {
  const tracked = rebuildJobs.get(sid);
  return !tracked || (tracked.jobId === jobId && tracked.current());
}

export async function finishRebuild(sid: string, jobId: string, operation: RebuildOperation | undefined, stage: string, error: string): Promise<void> {
  if (!currentRebuildJob(sid, jobId)) return;
  rebuildJobs.delete(sid);
  const { viewSid, selected } = pastStore.get();
  if (viewSid !== sid || selected?.session_id !== sid || needsRestoredNote(sid)) {
    detailCache.delete(sid);
    return;
  }
  if (!operation && !selected.rebuild_recommendations) return;
  markDetailSaved(sid);
  if (operation && (stage === "failed" || stage === "unclear_retry_needed")) {
    pastStore.set({
      detailError: `${operation === "transcript_only" ? "녹취록 다시 전사를" : "회의록 다시 작성을"} 마치지 못했습니다.${error ? ` ${error}` : ""}`,
      detailRetry: { kind: "retry", sid, opts: { operation } },
    });
  }
  await readMergedDetail(sid);
}

/** 작업 조회가 준 대기 위치를 목록 행과 고른 회의 머리글에 바로 반영한다 (#187).
 *  줄 서 있는 동안에는 세션 단계가 그대로라 상세 조회를 다시 읽어도 순번만
 *  바뀌므로, 작업 따라가기가 이 값으로 행·머리글을 살린다. */
export function applyJobQueue(
  sessionId: string | null | undefined,
  queue: Session["queue"],
  clearLane?: string,
): void {
  if (!sessionId) return;
  const st = pastStore.get();
  if (!st.sessions.some((r) => r.session_id === sessionId) && st.selected?.session_id !== sessionId) return;
  // A completed publish clears its own queue, preserving any minutes job that
  // has since started waiting for the same session.
  const mergeQueue = (session: Session): Session =>
    !queue && clearLane && session.queue?.lane !== clearLane
      ? session : { ...session, queue: queue ?? null };
  pastStore.set({
    sessions: st.sessions.map((r) => (r.session_id === sessionId ? mergeQueue(r) : r)),
    selected: st.selected?.session_id === sessionId ? mergeQueue(st.selected) : st.selected,
  });
  // 순번이 생겼으면 주기 조회가 따라가 바뀐 순번을 읽는다.
  if ((queue?.position ?? 0) > 0) ensureLivePoll();
}

async function refreshLive(): Promise<void> {
  if (typeof document === "undefined" || document.visibilityState === "hidden") return;
  const st = pastStore.get();
  const turn = detailGeneration;
  const sids = st.sessions.filter(isLive).map((s) => s.session_id).slice(0, LIVE_POLL_MAX);
  if (st.selected && isLive(st.selected) && !sids.includes(st.selected.session_id)) sids.push(st.selected.session_id);
  const withdrawnSid = st.accessLost?.left === "none" ? st.accessLost.sid : null;
  await Promise.all(sids.filter((sid) => sid !== withdrawnSid).map((sid) => readMergedDetail(sid, turn)));
}

let liveReload: number | null = null;
/** 복원 알림이 진행 중인 목록 조회를 만나 되돌리기를 잃지 않게 미뤄 둔다. */
let pendingRestoreRefresh = false;
/** 로딩 중 들어온 목록 조회(필터 변경 등)를 마지막 것만 새로 읽기로 미뤄 둔다. */
let queuedRefresh: { reset: boolean; quiet: boolean } | null = null;

/** 미뤄 둔 목록 되돌리기를 지금 한다. 진행 중인 조회가 있으면 그 finally가 끝난 뒤 새로 읽는다. */
function fireScheduledListRefresh(): void {
  liveReload = null;
  if (pastStore.get().loading) {
    // ponytail: fold the lost live refresh into the trailing slot; a queued
    // visible refresh stays visible, a restore folds to the same single retry.
    queuedRefresh = queuedRefresh
      ? { reset: true, quiet: queuedRefresh.quiet }
      : { reset: true, quiet: true };
    pendingRestoreRefresh = false;
    return;
  }
  pendingRestoreRefresh = false;
  void refreshSessions(true, true);
}

/** 상시 연결이 알린 회의 상태 변화를 목록·상세에 반영한다. 목록에 없던 진행 중 회의가 생기면 목록을 다시 읽는다. */
function onLiveSession(sid: string, live: boolean, restored = false): void {
  const st = pastStore.get();
  const turn = detailGeneration;
  detailCache.delete(sid);
  const shown = st.sessions.some((r) => r.session_id === sid) || st.selected?.session_id === sid;
  if (restored) {
    // 복원된 완성 회의는 live도 preparing도 아니라 아래 분기로 목록에 돌아오지 않는다.
    // 상시 연결이 서 있으면 30초 주기 조회도 건너뛰므로 여기서 목록을 되돌린다.
    // 진행 중인 목록 조회와 겹치면 되돌리기를 잃지 않게 미뤄 둔다(아래 타이머·finally가 함께 본다).
    pendingRestoreRefresh = true;
  }
  if (restored && liveReload === null) {
    liveReload = window.setTimeout(fireScheduledListRefresh, 800);
  }
  if (shown) {
    void readMergedDetail(sid, turn);
    return;
  }
  if (live && liveReload === null) {
    liveReload = window.setTimeout(fireScheduledListRefresh, 800);
  }
}

/* 목록은 늘 보이므로 예전처럼 「지난 회의」 탭으로 넘어갈 때 새로 읽는 계기가 없다. 상시 연결이 서 있으면
   그 알림이 목록을 바꾸고, 연결이 없으면(주기 조회 상태·연결 전·끊김) 첫 쪽만 가끔, 그리고 창이 다시 보일 때 새로 읽는다.
   더 보기로 늘린 목록이나 검색 중에는 건드리지 않는다(읽던 자리를 잃지 않게). */
const LIST_FALLBACK_MS = 30000;

function refreshListQuietly(): void {
  if (liveStore.get().link === "up") return;
  if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
  const st = pastStore.get();
  if (st.loading || st.sessions.length > PAGE_SIZE || st.filters.q.trim()) return;
  void refreshSessions(true, true);
}

if (typeof window !== "undefined" && typeof document !== "undefined") {
  window.setInterval(refreshListQuietly, LIST_FALLBACK_MS);
  document.addEventListener("visibilitychange", refreshListQuietly);
}

/** 이 화면에서 지운 회의. 상시 연결 알림이 뒤늦게 와도 같은 읽기 전용 상태를 덮어쓴다. */
const deletedHere = new Set<string>();

/** 삭제 소식을 본 회의. 삭제 아님 소식이 오면 복원으로 알고 목록행을 되돌린다. */
const trashedKnown = new Set<string>();

/** 열린 회의가 휴지통으로 옮겨졌다(상시 연결 알림·저장 거절·직접 삭제 공통).
 *  목록에서는 빼고 수(총 N건)를 맞춘다. 노트 띠·읽기 전용·작업공간은 그 회의가 열려 있을 때만
 *  건드린다(다른 행의 삭제가 보고 있던 노트를 덮지 않게). 화면에 둔 글은 지우지 않는다
 *  (노트 저장소가 들고 있어 복사할 수 있고, 저장·재시도는 얼린다). */
export function markTrashed(sid: string): void {
  detailCache.delete(sid);
  trashedKnown.add(sid);
  if (saveAnsweredGoneSid === sid) saveAnsweredGoneSid = null;
  const st = pastStore.get();
  const sessions = st.sessions.filter((r) => r.session_id !== sid);
  const removed = sessions.length !== st.sessions.length;
  const open = st.viewSid === sid || st.selected?.session_id === sid;
  if (st.viewSid === sid && st.trashedSid !== sid) ++detailGeneration;
  // Departure saves still own the outgoing note after another row is selected.
  // Retaining that note must not change the new row's banner or workspace.
  observeNoteDeletion(sid);
  if (!removed && !open) return;
  const total = removed ? Math.max(0, st.total - 1) : st.total;
  const listStatus = sessions.length === 0
    ? narrowed(st.filters) ? NO_RESULT_STATUS : EMPTY_LIST_STATUS
    : removed && st.listStatus.startsWith("총 ")
      ? `총 ${total}건 중 ${sessions.length}건 표시`
      : st.listStatus;
  if (!open) {
    pastStore.set({ sessions, total, listStatus });
    return;
  }
  const selected = st.selected?.session_id === sid && st.selected
    ? { ...st.selected, status: "deleted", status_bucket: "deleted" as Bucket }
    : st.selected;
  pastStore.set({ sessions, total, listStatus, selected, trashedSid: sid, accessLost: null, detailError: "", detailRetry: null });
  try {
    reg.wsPast?.hide();
  } catch { /* 작업공간이 아직 없으면 다음 바인딩 때 정리된다 */ }
}

/** 다른 화면이 회의를 지웠다(휴지통). 목록에서 빼고, 보고 있던 회의면 그 사실을 알린다. */
function onLiveRemoved(sid: string): void {
  deletedHere.delete(sid);
  markTrashed(sid);
}

function loseAccess(sid: string, left: "view" | "none"): void {
  detailCache.delete(sid);
  if (saveAnsweredGoneSid === sid) saveAnsweredGoneSid = null;
  if (left === "none") withdrawNote(sid);
  else ignoreIncomingNoteChanges(sid);
  const { selected } = pastStore.get();
  pastStore.set({
    accessLost: { sid, left },
    selected: selected?.session_id === sid ? { ...selected, can_edit: false } : selected,
  });
}

let accessCheck: Promise<boolean> | null = null;

export function recheckAccess(): Promise<boolean> {
  accessCheck ??= verdictKnown().finally(() => { accessCheck = null; });
  return accessCheck;
}

async function verdictKnown(): Promise<boolean> {
  const { selected, viewSid, accessLost } = pastStore.get();
  if (accessStore.get().mode === "off" || selected?.can_edit === undefined || selected.session_id !== viewSid
    || bucketOf(selected) === "deleted" || accessLost?.left === "none") return true;
  const sid = selected.session_id;
  const current = detailViewCurrent();
  try {
    const { session } = await getJSON<{ session?: Session }>(`/api/meetings/session?id=${encodeURIComponent(sid)}&part=access`);
    const now = pastStore.get().selected;
    if (current() && now?.session_id === sid && !viewOnly(now) && (session?.can_edit === false || saveAnsweredGoneSid === sid)) loseAccess(sid, "view");
    return true;
  } catch (err) {
    if (!(err instanceof ApiError) || (err.status !== 404 && err.status !== 410)) return false;
    if (!current()) return true;
    if (err.status === 410) markTrashed(sid);
    else loseAccess(sid, "none");
    return true;
  }
}

export function recheckAccessAfterRefusal(): Promise<boolean> {
  return accessCheck ? accessCheck.then(recheckAccess) : recheckAccess();
}

const ACCESS_POLL_MS = 5000;

export function watchAccess(): () => void {
  const check = () => { if (document.visibilityState !== "hidden") void recheckAccess(); };
  const timer = window.setInterval(check, ACCESS_POLL_MS);
  document.addEventListener("visibilitychange", check);
  return () => {
    window.clearInterval(timer);
    document.removeEventListener("visibilitychange", check);
  };
}

onNoteRefused((sid) => { if (pastStore.get().viewSid === sid) void recheckAccessAfterRefusal(); });

onNoteGone((sid, restored) => {
  const { selected, viewSid } = pastStore.get();
  if (!restored && accessStore.get().mode !== "off" && viewSid === sid && selected?.session_id === sid && selected.can_edit !== undefined) {
    saveAnsweredGoneSid = sid;
    void recheckAccessAfterRefusal();
    return;
  }
  markTrashed(sid);
  // A revision rejection proves that the old incarnation is gone. Reopen the
  // authoritative saved copy and offer the retained draft, without retrying it.
  if (restored && pastStore.get().viewSid === sid) void openDetail(sid);
});

onLive((msg) => {
  if (msg.t === "signed-out") forgetMeetingHistory();
  if (msg.t === "session-open" && meetingHistory.get().signedOut) scopeHistory(config.userEmail);
  if (msg.t === "hello" || (msg.t === "error" && msg.sid === pastStore.get().viewSid)) void recheckAccess();
  if (msg.t === "minutes.accepted" && typeof msg.session_id === "string") {
    onLiveSession(msg.session_id, true);
    return;
  }
  if (msg.t !== "session" || !msg.session?.session_id) return;
  const sid = String(msg.session.session_id);
  // 끊긴 녹음(#626): 목록·상세는 아래 onLiveSession이 다시 읽어 「끊김」으로 바꾸고,
  // 여기에 작업 알림 한 번을 붙인다(대화는 녹음 중에는 가려져 보이지 않는다).
  // 회복·종료·삭제는 latch를 풀어 다음 끊김에 다시 알린다.
  if (msg.session.status === "recording" && msg.session.recording_stalled && !msg.session.recording_finish_requested) {
    notifyStall(sid, () => void openDetail(sid));
  } else {
    clearStallAlert(sid);
  }
  if (msg.session.status === "deleted") { onLiveRemoved(sid); return; }
  // 삭제 소식을 본 회의의 삭제 아님 소식은 복원이다(삭제와 같은 알림 갈래).
  const restored = trashedKnown.delete(sid);
  // 「+ 새 회의」로 막 만든 준비 중 회의(#228 C)도 처음 보는 회의면 목록에 넣는다.
  onLiveSession(sid, isLive(msg.session) || msg.session.status === "preparing", restored);
});

/** 끊긴 녹음을 녹음한 사람이 아니어도 끝낸다. 서버가 끊김을 다시 확인하고, 음성이 들어오는 중이면 거절한다. */
export async function stopStalled(sid: string): Promise<void> {
  const turn = detailGeneration;
  const currentRead = detailReadCurrent(sid);
  detailCache.delete(sid);
  pastStore.set({ detailError: "", detailRetry: null });
  try {
    const data = await postJSON<{ session?: Session }>("/api/meetings/stop-stalled", { session_id: sid });
    if (data?.session) await mergeFetchedSession(data.session, turn, currentRead);
    if (detailGeneration === turn && currentRead()) pastStore.set({ detailRetry: null });
  } catch (err) {
    const latest = (err as { data?: { session?: Session } }).data?.session;
    if (latest) await mergeFetchedSession(latest, turn, currentRead);
    if (detailGeneration === turn && currentRead()) pastStore.set({ detailError: `녹음을 끝내지 못했습니다: ${errMsg(err)}`, detailRetry: { kind: "stop", sid } });
  }
  ensureLivePoll();
}

export async function finishMeetingRecordings(sid: string, admission: string, targets: readonly string[]): Promise<void> {
  const turn = detailGeneration;
  const currentRead = detailReadCurrent(sid);
  if (pastStore.get().viewSid !== sid || liveStore.get().link !== "up") {
    const error = "회의를 다시 열어 종료 대상을 확인해 주세요.";
    throw new ApiError(error, 409, { error });
  }
  const data = await postJSON<{ session?: Session }>("/api/meetings/stop-stalled", {
    session_id: sid, intent: "finish_all", admission, expected_sources: targets,
  });
  if (data?.session?.session_id === sid) await mergeFetchedSession(data.session, turn, currentRead);
  ensureLivePoll();
}

async function postFinalizeReceived(sid: string): Promise<{ session?: Session } | null> {
  const path = "/api/meetings/finalize-received";
  try {
    return await postJSON<{ session?: Session }>(path, { session_id: sid });
  } catch (err) {
    const data = err instanceof ApiError ? err.data : undefined;
    const damaged = rangeSeqs(data?.damaged_ranges);
    if (data?.block !== "damaged-parts" || damaged === "malformed" || !damaged.length) throw err;
    if (!await askConfirm({
      title: "빠진 구간을 두고 녹음을 마칠까요?",
      description: `서버가 받은 녹음 일부가 손상됐습니다. 빠진 구간은 ${gapPlacesText(data.gap_times, damaged)}입니다. `
        + "녹음한 기기에 원본이 남아 있으면 마치지 말고 그 기기에서 이 회의를 열어 다시 보내세요. "
        + "마치면 이 구간은 회의록에 들어가지 않고, 회의에 빠진 구간이 표시됩니다. 받은 녹음은 지우지 않습니다.",
      confirmLabel: "남은 녹음으로 마치기", cancelLabel: "마치지 않기",
    })) return null;
    return await postJSON<{ session?: Session }>(path, { session_id: sid, confirmed_damaged_ranges: data.damaged_ranges });
  }
}

/** 끊겨 끝난 녹음을 녹음 기기 없이 받은 음성으로 확정하고, 이어서 회의록 만들기를 시작한다. */
export async function finalizeReceived(sid: string): Promise<void> {
  const turn = detailGeneration;
  const currentRead = detailReadCurrent(sid);
  const currentFocus = minutesRequestCurrent();
  detailCache.delete(sid);
  pastStore.set({ detailError: "", detailRetry: null });
  const press = transcribePress(sid, {});
  try {
    const data = await postFinalizeReceived(sid);
    if (!data) return;
    if (data.session) await mergeFetchedSession(data.session, turn, currentRead);
  } catch (err) {
    const latest = (err as { data?: { session?: Session } }).data?.session;
    if (latest) await mergeFetchedSession(latest, turn, currentRead);
    if (detailGeneration === turn && currentRead()) pastStore.set({ detailError: `받은 음성으로 마무리하지 못했습니다: ${errMsg(err)}`, detailRetry: { kind: "finalize", sid } });
    return;
  }
  try {
    await requestTranscribe(sid, {}, currentFocus, press);
    if (detailGeneration === turn && currentRead()) pastStore.set({ detailRetry: null });
  } catch (err) {
    if (detailGeneration === turn && currentRead()) {
      pastStore.set({ detailError: `마무리는 됐지만 회의록 만들기를 시작하지 못했습니다. 「다시 작성」을 눌러 주세요: ${errMsg(err)}`, detailRetry: { kind: "retry", sid } });
    }
  }
  ensureLivePoll();
}

export interface TranscribeOptions {
  operation?: RebuildOperation;
  /** 대화 언어를 바꿔 전사부터 다시 한다(예: "ko-uz-ru"). */
  speechLanguage?: string;
  /** 기존 전사를 버리고 다시 전사한다. */
  retranscribe?: boolean;
  /** 분량 미달 전사를 그대로 써서 작성한다. */
  acceptLow?: boolean;
  /** 소리 없는 녹음: 전사 없이 메모·참석자·참고 자료만으로 쓴다. */
  memoOnly?: boolean;
}

export function meetingAuthorModel(sid: string): string {
  const { selected, sessions } = pastStore.get();
  const row = selected?.session_id === sid ? selected : sessions.find((s) => s.session_id === sid);
  return shownAuthorModel(sid, row?.author_model);
}

const transcribePress = (sid: string, opts: TranscribeOptions) => authorPress(meetingAuthorModel(sid),
  { write: opts.operation !== "transcript_only", voice: opts.operation !== "author_only" && !opts.memoOnly && !opts.acceptLow });

/** 회의록 작업 접수 뒤 새 회의 흐름으로 넘긴다. 실패하면 오류를 던진다. */
export async function requestTranscribe(sid: string, opts: TranscribeOptions = {}, current: () => boolean = minutesRequestCurrent(), press = transcribePress(sid, opts)): Promise<void> {
  if (opts.operation !== "transcript_only" && mustAskExcerpts(press)) press = await askToSendExcerpts(press);
  detailCache.delete(sid);
  if (opts.operation) {
    const epoch = noteDeletionEpoch(sid);
    const revision = liveNoteRevision(sid);
    const ownsJob = () => noteDeletionEpoch(sid) === epoch && (!revision || liveNoteRevision(sid) === revision);
    const selected = pastStore.get().selected;
    const finishAt = selected?.session_id === sid ? selected.recording_finish_requested?.at : undefined;
    const accepted = await postTranscribe<{ job_id?: string }>(withPress({
      session_id: sid, dry_run: false, operation: opts.operation, ...(finishAt ? { recording_finish_at: finishAt } : {}),
    }, press), current);
    if (!accepted.job_id) throw new Error("작업 번호를 받지 못했습니다");
    if (!ownsJob()) return;
    const jobId = accepted.job_id;
    rebuildJobs.set(sid, { jobId, current: ownsJob });
    const ws = reg.wsPast;
    if (current() && ws?.sid() === sid) {
      ws.reveal();
      ws.onStageChange("queued", workInfo({ request: { operation: opts.operation } }, undefined, Date.now()));
    }
    const release = () => { if (rebuildJobs.get(sid)?.jobId === jobId) rebuildJobs.delete(sid); };
    void reg.flow?.pollJob(jobId, true).then(release, release);
    return;
  }
  const data = await getJSON<{ session?: Session }>(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
  const s = data?.session;
  if (s && !recordingFinishReady(s)) {
    const error = "아직 기기별 음성 보관을 확인하고 있습니다. 확인이 끝나면 다시 눌러 주세요.";
    throw new ApiError(error, 409, { error });
  }
  const payload: Record<string, unknown> = {
    session_id: sid,
    dry_run: false,
    reuse_transcript: !opts.retranscribe,
    meeting_date: s?.meeting_date,
  };
  if (s?.audience) payload.audience = s.audience;
  else payload.profile = s?.doc_profile;
  if (s?.recording_finish_requested) {
    if (!current()) return;
    payload.recording_finish_at = s.recording_finish_requested.at;
  }
  if (opts.speechLanguage) payload.speech_language = opts.speechLanguage;
  if (opts.acceptLow) payload.accept_low_transcript = true;
  if (opts.memoOnly) payload.memo_only = true;
  const accepted = await postTranscribe<{ job_id?: string }>(withPress(payload, press), current);
  if (!accepted.job_id) throw new Error("작업 번호를 받지 못했습니다");
  try {
    localStorage.setItem(LAST_KEY, sid);
  } catch { /* 무시 */ }
  // 녹음 중이 아니면 도크가 작업을 넘겨받는다. 진행은 어느 쪽이든 이 회의 노트에서 보인다.
  reg.flow?.adoptJob(sid, accepted.job_id);
  reg.wsPast.reveal();
  if (current()) oweMinutesProgressFocus(sid, current);
}

/** 상세 "다시 작성"·"다시 전사": 접수 뒤 새 회의 흐름으로 넘긴다(옛 화면의 retryDetail). */
export async function retryDetail(opts: TranscribeOptions = {}): Promise<void> {
  const { viewSid: sid, retrying } = pastStore.get();
  if (!sid || (opts.operation && retrying) || rebuildJobs.has(sid)) return;
  const current = minutesRequestCurrent();
  detailCache.delete(sid);
  pastStore.set({ retrying: true, detailError: "", detailRetry: null });
  try {
    await requestTranscribe(sid, opts, current);
    if (current()) pastStore.set({ detailRetry: null });
  } catch (err) {
    if (!current()) return;
    const refused = err instanceof ApiError && err.status === 409;
    const cancelledShort = err instanceof ShortRecordingCancelled || err instanceof ReferenceConsentCancelled;
    pastStore.set({ detailError: cancelledShort ? err.message
      : `${opts.operation === "transcript_only" ? "녹취록 다시 전사를" : "다시 작성을"} 시작하지 못했습니다: ${errMsg(err)}${refused ? "" : " 잠시 뒤 다시 눌러 보세요."}`,
      detailRetry: cancelledShort ? null : { kind: "retry", sid, ...(Object.keys(opts).length ? { opts: { ...opts } } : {}) } });
    if (cancelledShort) {
      let left = 20;
      const attempt = (): void => {
        if (!current()) return;
        try {
          const el = document.querySelector<HTMLElement & { disabled?: boolean }>("[data-make-minutes]");
          if (el && !el.disabled) { el.focus?.(); return; }
        } catch {}
        if (left-- > 0 && typeof window !== "undefined") window.setTimeout(attempt, 50);
      };
      attempt();
    } else {
      refocusIfLost(() => document.querySelector<HTMLElement>("[data-make-minutes]"), 20, current);
    }
  } finally {
    if (current()) pastStore.set({ retrying: false });
  }
}

function minutesRequestCurrent(): () => boolean {
  const turn = ++retryGeneration;
  const currentView = detailViewCurrent();
  return () => retryGeneration === turn && currentView();
}

interface MinutesProgressFocus {
  sid: string;
  id: number;
  current: () => boolean;
}

export const minutesProgressFocus = createStore<{ pending: MinutesProgressFocus | null }>({ pending: null });
let progressFocusGeneration = 0;
export function oweMinutesProgressFocus(sid: string, current: () => boolean = () => true): void {
  const id = ++progressFocusGeneration;
  const currentView = detailViewCurrent();
  minutesProgressFocus.set({ pending: {
    sid, id,
    current: () => progressFocusGeneration === id && currentView() && current()
      && pastStore.get().viewSid === sid && !pastStore.get().localView,
  } });
}
export function takeMinutesProgressFocus(sid: string | null | undefined, id = minutesProgressFocus.get().pending?.id): boolean {
  const pending = minutesProgressFocus.get().pending;
  if (!pending || pending.sid !== sid || pending.id !== id) return false;
  minutesProgressFocus.set({ pending: null });
  return pending.current();
}
export function __resetMinutesFocusForTest(): void {
  ++progressFocusGeneration;
  minutesProgressFocus.set({ pending: null });
}

/** 회의를 옮겨 다녀도 보관한 글은 해당 회의의 저장본을 읽은 뒤에만 제안한다. */
function offerRetainedNote(sid: string): void {
  const fresh = noteStore.get();
  if (fresh.sid !== sid || pastStore.get().viewSid !== sid) return;
  const missing = (blocks: MemoBlock[]) => blocks.filter((b) => b.text.trim() && !fresh.blocks.some((f) => f.text.includes(b.text.trim())));
  // Newest trash transition first; choosing it must not erase an older choice.
  for (const kept of retainedNotes(sid).toReversed()) {
    const lines = kept.kind === "info" ? [] : missing(kept.blocks);
    const memoChanged = lines.length > 0;
    const info = Object.fromEntries(Object.entries(kept.changes).filter(([key, value]) => value !== fresh.info[key as keyof NoteInfo]));
    if (memoChanged || Object.keys(info).length) {
      pastStore.set({ restoreOffer: { sid, entry: kept, blocks: lines, info, memoChanged, remaining: retainedNoteCount(sid), infoOnly: kept.kind === "info", memoOnly: kept.kind === "memo", storage: kept.storage } });
      return;
    }
  }
  if (pastStore.get().restoreOffer?.sid === sid) pastStore.set({ restoreOffer: null });
}

onNoteLoaded(offerRetainedNote);

/** Local and peer restoration both keep the lock until fresh inputs are loaded. */
async function showRestoredSession(s: Session, current: () => boolean): Promise<boolean> {
  const loaded = await forceReloadNoteAfterRestore(s, undefined, current);
  if (!loaded || !current()) return false;
  trashedKnown.delete(s.session_id);
  pastStore.set({
    ...(pastStore.get().trashedSid === s.session_id ? { trashedSid: null } : {}),
    detailError: "", detailRetry: null, selected: s,
  });
  reg.wsPast.bind(s.session_id);
  if (hasWork(s)) reg.wsPast.reveal();
  else reg.wsPast.hide();
  ensureLivePoll();
  return true;
}

/** 삭제된 회의 복원(옛 화면의 restoreSession). */
export async function restoreSession(sid: string): Promise<void> {
  detailCache.delete(sid);
  // 휴지통 시절 화면에 둔 글을 기억해 둔다. 복원 뒤 서버 글과 다르면 한 번만 되넣기를 제안한다(자동 합침 없음).
  freezeNoteSaves(sid);
  const turn = detailGeneration;
  const epoch = noteDeletionEpoch(sid);
  const current = () => detailGeneration === turn && noteDeletionEpoch(sid) === epoch && pastStore.get().viewSid === sid;
  try {
    const restored = await postJSON<{ session?: Session }>("/api/meetings/restore", { session_id: sid });
    if (current() && restored.session) rememberLiveNote(sid, restored.session.note_revision ?? "", true);
    await refreshSessions(true);
    // 묶음이 없어도 동결을 풀며, 화면을 바꾸기 전 모든 비동기 경계에서 현재 회의를 확인한다.
    if (!current()) return;
    const freshSession = await fetchDetail(sid);
    if (!current()) return;
    if (!freshSession) throw new Error("복원된 회의를 불러오지 못했습니다. 다시 열어 주세요.");
    await showRestoredSession(freshSession, current);
  } catch (err) {
    if (current()) pastStore.set({ detailError: `복원하지 못했습니다: ${errMsg(err)}`, detailRetry: { kind: "restore", sid } });
  }
}

export async function retryDetailError(): Promise<void> {
  const retry = pastStore.get().detailRetry;
  if (!retry) return;
  switch (retry.kind) {
    case "stop": await stopStalled(retry.sid); break;
    case "finalize": await finalizeReceived(retry.sid); break;
    case "restore": await restoreSession(retry.sid); break;
    case "retry": await retryDetail(retry.opts ? { ...retry.opts } : {}); break;
    case "load": await openDetail(retry.sid); break;
  }
}

/** 복원 뒤 되넣기 제안에서 「넣기」: 휴지통 시절 간직한 글을 복원된 회의에 저장한다. 한 번만 묻는다. */
export function acceptRestoreOffer(): void {
  const offer = pastStore.get().restoreOffer;
  if (!offer) return;
  // 간직한 글은 같은 회의 노트에만 되돌린다(다른 회의를 열어 두면 그 회의에 쓰지 않게).
  if (noteStore.get().sid !== offer.sid || pastStore.get().viewSid !== offer.sid) {
    pastStore.set({ restoreOffer: null });
    return;
  }
  pastStore.set({ restoreOffer: null });
  if (offer.infoOnly) {
    const selected = offer.entry;
    void saveRetainedInfo(offer.sid, offer.info ?? {}).then((saved) => {
      if (!saved) return;
      consumeRetainedEntry(offer.sid, selected);
      offerRetainedNote(offer.sid);
    });
    return;
  }
  if (offer.memoChanged !== false) putBackMemo(offer.blocks);
  if (offer.info) { setNoteInfo(offer.info); flushNoteInfo(); }
  consumeRetainedEntry(offer.sid, offer.entry);
  offerRetainedNote(offer.sid);
}

/** 복원 뒤 되넣기 제안에서 「버리기」: 서버에 남은 글로 화면을 되돌린다. 한 번만 묻는다. */
export function dismissRestoreOffer(): void {
  const offer = pastStore.get().restoreOffer;
  if (!offer) return;
  pastStore.set({ restoreOffer: null });
  consumeRetainedEntry(offer.sid, offer.entry);
  offerRetainedNote(offer.sid);
}

export async function restoreFromHash(initial = true): Promise<boolean> {
  const hash = location.hash;
  const list = isListHash(hash);
  const sid = list ? null : detailSidFromHash(hash);
  if (!list && !sid) return false;

  let filtersChanged = false;
  if (list) {
    const filters = filtersFromHash(hash);
    const previous = pastStore.get().filters;
    filtersChanged = FILTER_KEYS.some((key) => filters[key] !== previous[key]);
    if (filtersChanged) {
      if (searchTimer !== null) window.clearTimeout(searchTimer);
      searchTimer = null;
      setPastFilters(filters, false);
    }
    pastStore.set({ mobileView: "list" });
  }

  const current = detailViewCurrent();
  if (initial) await refreshFacets();
  if (initial || filtersChanged) await refreshSessions(true);
  if (sid && current() && location.hash === hash) await openDetail(sid, "restore");
  return true;
}

/* ---------------- 삭제 대화상자(옛 화면 §8) ---------------- */

export function deleteConfirmPhrase(title: string, sid: string): string {
  const shown = title.trim();
  return shown && shown !== sid ? shown : "제목 없는 회의";
}

export function openDeleteDialog(sid: string, title: string, onDeleted?: () => void): void {
  pastStore.set({
    deleteDlg: { open: true, sid, title, input: "", error: "", busy: false, onDeleted },
  });
}

export async function openDeleteForSession(sid: string, onDeleted?: () => void): Promise<void> {
  let title = "";
  try {
    const data = await getJSON<{ session?: Session }>(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
    const raw = data?.session?.title;
    title = typeof raw === "string" ? raw : "";
  } catch {}
  openDeleteDialog(sid, title, onDeleted);
}

export async function openDeleteForCurrent(): Promise<void> {
  const sid = pastStore.get().viewSid;
  if (sid) await openDeleteForSession(sid, () => void openDetail(sid));
}

export function onDeleteInputChanged(value: string): void {
  const d = pastStore.get().deleteDlg;
  pastStore.set({ deleteDlg: { ...d, input: value } });
}

export function closeDeleteDialog(): void {
  const d = pastStore.get().deleteDlg;
  pastStore.set({ deleteDlg: { ...d, open: false, error: "" } });
}

export async function moveMeetingToTrash(sid: string, title: string): Promise<void> {
  detailCache.delete(sid);
  deletedHere.add(sid);
  try {
    await postJSON("/api/meetings/delete", { session_id: sid, confirm_title: title });
  } catch (err) {
    deletedHere.delete(sid);
    throw err;
  }
  markTrashed(sid);
  await refreshSessions(true);
}

export async function onDeleteConfirm(): Promise<void> {
  const d = pastStore.get().deleteDlg;
  if (!d.open || d.busy) return;
  pastStore.set({ deleteDlg: { ...d, busy: true, error: "" } });
  try {
    await moveMeetingToTrash(d.sid, d.title);
    if (pastStore.get().deleteDlg.sid === d.sid) {
      pastStore.set({ deleteDlg: { open: false, sid: "", title: "", input: "", error: "", busy: false } });
      d.onDeleted?.();
    }
  } catch (err) {
    if (pastStore.get().deleteDlg.sid !== d.sid) return;
    const status = (err as { status?: number }).status;
    pastStore.set({
      deleteDlg: {
        ...pastStore.get().deleteDlg,
        busy: false,
        error:
          status === 409 ? `지금은 삭제할 수 없습니다: ${errMsg(err)}` : `삭제하지 못했습니다: ${errMsg(err)}`,
      },
    });
  }
}

reg.past = { refreshSessions, refreshFacets, openDetail, openLocal, showsLocal: () => pastStore.get().localView, restoreFromHash };
reg.dialogs = { openDelete: openDeleteForSession };
