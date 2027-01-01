// 상시 연결(WebSocket /api/meetings/ws). 누가 무엇을 하는지, 회의 상태 변화, 회의 서버(PC) 연결 여부를
// 화면에 곧바로 알린다.
import { config } from "./config.ts";
import {
  DOWN_GRACE_MS, PROBE_PATH, applySession, backoffMs, classifyProbe, socketUrl,
  type LinkState, type LiveSummary, type Presence,
} from "./live-core.ts";
import { createStore } from "./store.ts";
import { getJSON, isGoneError } from "./api.ts";
import { askPageAccount, pageAccountBlocked, pageAccountState, session, setPageAccount, PAGE_ACCOUNT_KEY } from "./csrf.ts";

export interface LiveState {
  link: LinkState;
  me: { id: string; name: string; who?: string; screen?: string } | null;
  /** 지금 진행 중인 회의(녹음·음성 정리·작성). 팀 전체. */
  sessions: Record<string, LiveSummary>;
  presence: Presence;
  /** 클라우드가 대신 띄운 화면에서 서버가 다시 연결되었으면 true — 새로 고치면 회의 목록이 보인다. */
  backAfterOffline: boolean;
}

export const liveStore = createStore<LiveState>({
  link: config.deviceOffline ? "net" : config.offline ? "down" : "connecting",
  me: null,
  sessions: {},
  presence: { online: [], editing: {}, people: [] },
  backAfterOffline: false,
});

type Listener = (msg: Record<string, any>) => void;
const listeners = new Set<Listener>();

// Opened copies keep their identity independently of mutable live summaries.
// Only an authoritative restore/read may replace an already opened identity.
const noteCopies = new Map<string, { revision: string }>();
export const liveNoteRevision = (sid: string): string | undefined => noteCopies.get(sid)?.revision;
export function rememberLiveNote(sid: string, revision: string, restoring = false): void {
  const copy = noteCopies.get(sid);
  if ((!copy || restoring) && copy?.revision !== revision) noteCopies.set(sid, { revision });
}

function deliver(msg: Record<string, any>): void {
  if (msg.t === "session" && msg.session?.session_id) {
    if (msg.session.status === "deleted") {
      const copy = noteCopies.get(String(msg.session.session_id));
      if (copy) noteCopies.set(String(msg.session.session_id), { ...copy });
    }
    liveStore.set({ sessions: applySession(liveStore.get().sessions, msg.session) });
  }
  for (const fn of listeners) {
    try { fn(msg); } catch (err) { console.warn(err); }
  }
}

async function reconcileLegacyDeletion(msg: Record<string, any>): Promise<void> {
  const sid = String(msg.session.session_id);
  const copy = noteCopies.get(sid);
  try {
    // An active authoritative read disproves this unversioned deletion notice.
    await getJSON(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
  } catch (err) {
    if (isGoneError(err) && noteCopies.get(sid) === copy) deliver(msg);
  }
}

/** 서버 메시지 구독(목록 갱신·공동 편집이 쓴다). 반환값으로 구독을 끊는다. */
export function onLive(fn: Listener): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

let ws: WebSocket | null = null;
let attempt = 0;
let downTimer: number | null = null;
let retryTimer: number | null = null;
let started = false;
let authenticated = false;
let accountVersion = 0;
let heldIn: Record<string, any>[] = [];
let heldOut: Record<string, unknown>[] = [];
const BEFORE_REQUEST_LISTENERS = { capture: true };

function accountInBrowser(): string | null {
  try { return localStorage.getItem(PAGE_ACCOUNT_KEY); } catch { return null; }
}

function markAccountInBrowser(user: string): void {
  try { localStorage.setItem(PAGE_ACCOUNT_KEY, user); } catch {}
}

/** Tabs hear a storage change only when the value differs, so each sign-out writes a new one. */
export const tellTabsSignedOut = (): void => markAccountInBrowser(`signed-out:${Date.now()}`);

export async function waitForServerSignOut(): Promise<void> {
  for (let tries = 0; tries < 10; tries++) {
    const { user } = await askPageAccount().catch(() => ({ user: null }));
    if (user !== session().userId) return;
    await new Promise((resolve) => window.setTimeout(resolve, 500));
  }
}

function sessionRejected(): void {
  accountVersion++;
  authenticated = false;
  heldIn = [];
  heldOut = [];
  if (session().userId) setPageAccount("rejected");
  if (ws) {
    ws.onmessage = null;
    ws.close();
  }
  liveStore.set({ me: null, sessions: {}, presence: { online: [], editing: {}, people: [] } });
  deliver({ t: "signed-out" });
}

function openPage(user: string): void {
  setPageAccount("confirmed");
  deliver({ t: "session-open", user });
  const [received, sending] = [heldIn, heldOut];
  heldIn = [];
  heldOut = [];
  received.forEach(receive);
  sending.forEach(sendLive);
}

function browserAccountChanged(): boolean {
  const seen = accountInBrowser();
  if (seen === null || seen === session().userId) return false;
  if (pageAccountState() !== "rejected") sessionRejected();
  return true;
}

function recheckPageAccount(): void {
  const user = session().userId;
  if (!user || pageAccountState() === "checking") return;
  if (!browserAccountChanged() && !pageAccountBlocked()) {
    setPageAccount("checking");
    deliver({ t: "session-checking" });
  }
  void probe();
}

function accountUnreachable(user: string): void {
  if (pageAccountState() === "checking" && accountInBrowser() === user) openPage(user);
}

/** 회의 서버에 닿지 않는 상태면 true(녹음·파일 올리기만 됨). */
export function serverDown(): boolean {
  const link = liveStore.get().link;
  return link === "down" || link === "net";
}

export function sendLive(message: Record<string, unknown>): boolean {
  if (!ws || ws.readyState !== WebSocket.OPEN || (session().userId && !authenticated)) return false;
  if (pageAccountState() === "checking") {
    heldOut.push(message);
    return true;
  }
  ws.send(JSON.stringify(message));
  return true;
}

function setLink(link: LinkState): void {
  if (liveStore.get().link !== link) liveStore.set({ link });
}

async function probe(): Promise<LinkState> {
  const pageUser = session().userId;
  const version = accountVersion;
  try {
    if (!pageUser) {
      const { status } = await fetch(PROBE_PATH, { cache: "no-store" });
      if (status === 401) sessionRejected();
      return classifyProbe({ status }, navigator.onLine);
    }
    const { status, user } = await askPageAccount();
    if (version === accountVersion) {
      if (status === 401 || (user !== null && user !== pageUser)) sessionRejected();
      else if (user === null) accountUnreachable(pageUser);
      else {
        markAccountInBrowser(pageUser);
        openPage(pageUser);
      }
    }
    return classifyProbe({ status }, navigator.onLine);
  } catch {
    if (version === accountVersion) accountUnreachable(pageUser);
    return classifyProbe({ error: true }, navigator.onLine);
  }
}

function scheduleDownCheck(): void {
  if (downTimer !== null) return;
  downTimer = window.setTimeout(async () => {
    downTimer = null;
    if (ws && ws.readyState === WebSocket.OPEN) return;
    setLink(await probe());
  }, DOWN_GRACE_MS);
}

function scheduleRetry(): void {
  if (retryTimer !== null) return;
  retryTimer = window.setTimeout(() => {
    retryTimer = null;
    connect();
  }, backoffMs(attempt++));
}

function receive(msg: Record<string, any>): void {
  if (msg.t === "hello") {
    if (config.offline || config.deviceOffline) liveStore.set({ backAfterOffline: true });
    setLink("up");
    let sessions: Record<string, LiveSummary> = {};
    for (const s of msg.sessions ?? []) sessions = applySession(sessions, s);
    liveStore.set({ me: msg.me ?? null, sessions, presence: msg.presence ?? liveStore.get().presence });
  } else if (msg.t === "session" && msg.session?.status === "deleted") {
    const revision = msg.session.note_revision;
    if (typeof revision !== "string") { void reconcileLegacyDeletion(msg); return; }
    const copy = noteCopies.get(String(msg.session.session_id));
    if (copy && copy.revision !== revision) return;
  } else if (msg.t === "presence" && msg.presence) {
    liveStore.set({ presence: msg.presence });
  }
  deliver(msg);
}

function connect(): void {
  if (typeof WebSocket === "undefined") return;
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
  let socket: WebSocket;
  try {
    socket = new WebSocket(socketUrl(location));
  } catch {
    scheduleDownCheck();
    scheduleRetry();
    return;
  }
  ws = socket;
  authenticated = false;
  heldIn = [];
  heldOut = [];
  socket.onopen = () => {
    if (ws !== socket) return;
    attempt = 0;
    if (downTimer !== null) {
      window.clearTimeout(downTimer);
      downTimer = null;
    }
    if (!session().userId) {
      if (config.offline || config.deviceOffline) liveStore.set({ backAfterOffline: true });
      setLink("up");
    }
  };
  socket.onmessage = (ev) => {
    if (ws !== socket) return;
    let msg: Record<string, any>;
    try {
      msg = JSON.parse(String(ev.data));
    } catch {
      return;
    }
    const pageUser = session().userId;
    if (pageUser && msg.t === "hello") {
      if (msg.me?.id !== pageUser) {
        sessionRejected();
        return;
      }
      authenticated = true;
      markAccountInBrowser(pageUser);
      if (pageAccountBlocked()) openPage(pageUser);
    }
    if (pageUser && !authenticated) return;
    if (pageAccountState() === "checking") heldIn.push(msg);
    else receive(msg);
  };
  socket.onclose = () => {
    if (ws !== socket) return;
    ws = null;
    if (liveStore.get().link === "up") setLink("connecting");
    for (const fn of listeners) fn({ t: "closed" });
    scheduleDownCheck();
    scheduleRetry();
  };
}

/** 앱 시작 때 한 번 부른다. 화면을 다시 보거나 인터넷이 돌아오면 바로 다시 붙는다. */
export function startLive(): void {
  if (started) return;
  started = true;
  window.addEventListener("minutes-session-ended", sessionRejected);
  if (pageAccountBlocked()) sessionRejected();
  connect();
  if (typeof WebSocket === "undefined" && session().userId) void probe().then(setLink);
  const now = () => {
    attempt = 0;
    if (retryTimer !== null) {
      window.clearTimeout(retryTimer);
      retryTimer = null;
    }
    connect();
  };
  window.addEventListener("online", now);
  window.addEventListener("offline", () => setLink("net"));
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      recheckPageAccount();
      now();
    }
  }, BEFORE_REQUEST_LISTENERS);
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) recheckPageAccount();
  }, BEFORE_REQUEST_LISTENERS);
  if (session().userId) {
    window.addEventListener("storage", (event) => {
      if (event.key !== PAGE_ACCOUNT_KEY || event.newValue === session().userId) return;
      if (event.newValue === null) recheckPageAccount();
      else if (pageAccountState() !== "rejected") sessionRejected();
    });
  }
}
