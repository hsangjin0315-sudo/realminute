// 회의 음성 재생기의 상태와 동작. <audio> 요소는 이 모듈에 하나만 두고, 아래 재생 막대·녹취 줄·회의록 시각 표시가
// 모두 같은 seek/play 함수를 부른다. 회의를 바꾸거나 노트 칸이 바뀌면 멈추고 비운다.
import { pageFetch } from "../../lib/csrf.ts";
import { createStore } from "../../lib/store.ts";
import { fmtTimer } from "../../lib/format.ts";
import { PLAYBACK_RATES, audioErrorText, clampSeek, clampVolume, isSeekableDuration, toggleMuteVolume } from "./player-core.ts";

export type PlayerPhase = "idle" | "loading" | "ready" | "unseekable" | "error" | "missing";

export interface PlayerState {
  sid: string | null;
  phase: PlayerPhase;
  /** 데이터를 더 받는 중이라 잠시 멈춰 있다(waiting). */
  buffering: boolean;
  playing: boolean;
  position: number;
  /** 파일이 알려 준 길이. 모르면 0. */
  duration: number;
  rate: number;
  /** 음소거 여부와 음소거 직전 사용자 음량(0~1). 회의를 바꿔도 지킨다. */
  muted: boolean;
  volume: number;
  /** 준비 전에 눌러 둔 위치. 준비되면 그 시점부터 재생한다. */
  pending: number | null;
  /** 상태 한 줄(준비 대기·이동 안 됨 등). */
  note: string;
  /** 오류·음성 없음의 이유 한 줄. */
  error: string;
  /** 서버가 재생용 사본을 아직 만드는 중일 수 있다(길이를 모르는 녹음). */
  preparing: boolean;
}

const PREFS_KEY = "realminute-player-prefs";

interface PlayerPrefs { rate: number; muted: boolean; volume: number }

function savedRate(rate: unknown): number {
  return typeof rate === "number" && PLAYBACK_RATES.some((r) => r === rate) ? rate : 1;
}

function savedVolume(volume: unknown): number {
  return typeof volume === "number" && Number.isFinite(volume) ? Math.min(1, Math.max(0, volume)) : 1;
}

function loadPrefs(): PlayerPrefs {
  try {
    const raw = localStorage.getItem(PREFS_KEY);
    if (!raw) return { rate: 1, muted: false, volume: 1 };
    const data = JSON.parse(raw) as Partial<PlayerPrefs>;
    return { rate: savedRate(data.rate), muted: data.muted === true, volume: savedVolume(data.volume) };
  } catch {
    return { rate: 1, muted: false, volume: 1 };
  }
}

function savePrefs(prefs: PlayerPrefs): void {
  try { localStorage.setItem(PREFS_KEY, JSON.stringify({ rate: prefs.rate, muted: prefs.muted, volume: prefs.volume })); } catch {}
}

/** 오디오 요소에서 직접 바뀐 음량·음소거를 상태와 저장 설정에 반영한다. */
function syncAudioPrefs(a: HTMLAudioElement): void {
  const st = playerStore.get();
  const volume = savedVolume(a.volume);
  const muted = typeof a.muted === "boolean" ? a.muted : st.muted;
  if (st.volume === volume && st.muted === muted) return;
  playerStore.set({ volume, muted });
  savePrefs({ rate: st.rate, volume, muted });
}

const initial = (): PlayerState => ({
  sid: null, phase: "idle", buffering: false, playing: false, position: 0, duration: 0, ...loadPrefs(),
  pending: null, note: "", error: "", preparing: false,
});

export const playerStore = createStore<PlayerState>(initial());

export const audioUrl = (sid: string, recoveryId?: string) => `/api/meetings/audio?session_id=${encodeURIComponent(sid)}`
  + (recoveryId ? `&recovery=${encodeURIComponent(recoveryId)}` : "");

export function playerNow(): number {
  if (el) {
    try {
      const t = el.currentTime;
      if (Number.isFinite(t)) return t;
    } catch {}
  }
  return playerStore.get().position;
}

let el: HTMLAudioElement | null = null;
let playbackReady = false;
let recoveryId: string | undefined;
let seekTarget: number | null = null;
let rePrepare: number | null = null;

function ensure(): HTMLAudioElement {
  if (el) return el;
  const a = document.createElement("audio");
  a.preload = "metadata";
  a.addEventListener("loadedmetadata", () => onMeta(a));
  a.addEventListener("durationchange", () => onMeta(a, true));
  a.addEventListener("timeupdate", () => playerStore.set({ position: a.currentTime }));
  a.addEventListener("play", () => playerStore.set({ playing: true }));
  a.addEventListener("pause", () => playerStore.set({ playing: false }));
  a.addEventListener("ended", () => playerStore.set({ playing: false }));
  a.addEventListener("waiting", () => playerStore.set({ buffering: true, note: "음성을 받는 중입니다." }));
  const settled = () => {
    const st = playerStore.get();
    if (st.buffering || st.note === "음성을 받는 중입니다.") playerStore.set({ buffering: false, note: st.note === "음성을 받는 중입니다." ? "" : st.note });
  };
  a.addEventListener("playing", settled);
  a.addEventListener("canplay", settled);
  a.addEventListener("seeked", () => {
    playerStore.set({ position: a.currentTime });
    verifySeek(a);
  });
  a.addEventListener("error", () => void onError(a));
  a.addEventListener("volumechange", () => syncAudioPrefs(a));
  const st = playerStore.get();
  a.playbackRate = st.rate;
  a.volume = clampVolume(st.volume);
  a.muted = st.muted;
  el = a;
  return a;
}

function onMeta(a: HTMLAudioElement, fromChange = false): void {
  const st = playerStore.get();
  if (st.phase === "error" || st.phase === "missing" || st.phase === "idle") return;
  if (fromChange && a.readyState < 1) return;
  const finite = isSeekableDuration(a.duration);
  const was = st.phase;
  playerStore.set({
    duration: finite ? a.duration : 0,
    phase: finite ? "ready" : "unseekable",
    preparing: !finite && !playbackReady,
    note: finite ? (st.note.startsWith("이 녹음은 아직") ? "" : st.note) : st.note,
  });
  if (!finite && was !== "unseekable") scheduleReprepare();
  const pending = playerStore.get().pending;
  if (pending !== null && a.readyState >= 1) {
    playerStore.set({ pending: null });
    playFrom(pending);
  }
}

/** 멈춰 있을 때만 파일을 다시 읽어 길이가 생겼는지 본다. 멈춘 자리는 잃지 않게 돌려놓는다(길이를 몰라도 브라우저가 옮겨 준다). */
function reprobe(): void {
  const a = el;
  const st = playerStore.get();
  if (!a || st.phase !== "unseekable" || !a.paused || st.pending !== null) return;
  const at = a.currentTime;
  a.load();
  a.playbackRate = playerStore.get().rate;
  a.addEventListener("loadedmetadata", () => { if (at > 0) { try { a.currentTime = at; } catch { /* 옮길 수 없음 */ } } }, { once: true });
}

/** 길이를 모르는 녹음은 서버가 재생용 사본을 만들 수 있다. 서버가 준비됐다고 알리기 전에도 몇 번 다시 확인한다. */
function scheduleReprepare(): void {
  if (rePrepare !== null) window.clearTimeout(rePrepare);
  let tries = 0;
  const tick = () => {
    rePrepare = null;
    if (playerStore.get().phase !== "unseekable" || tries >= 4) return;
    tries += 1;
    reprobe();
    rePrepare = window.setTimeout(tick, 20000);
  };
  rePrepare = window.setTimeout(tick, 20000);
}

/** 길이를 모르는 녹음에서 옮긴 자리를 브라우저가 지키지 못하면(처음으로 돌아감) 그대로 말한다. */
function verifySeek(a: HTMLAudioElement): void {
  const target = seekTarget;
  seekTarget = null;
  if (target === null || playerStore.get().phase !== "unseekable") return;
  if (Math.abs(a.currentTime - target) > 3) {
    playerStore.set({ note: "이 녹음은 아직 원하는 위치로 옮길 수 없어 있던 자리에서 재생합니다. 재생용 파일을 준비하는 중입니다." });
  }
}

async function onError(a: HTMLAudioElement): Promise<void> {
  const sid = playerStore.get().sid;
  const src = a.src;
  if (!sid || !src) return;
  let status: number | null = null;
  try {
    const res = await pageFetch(src, { headers: { Range: "bytes=0-0" } });
    status = res.status;
  } catch {
    status = null;
  }
  if (playerStore.get().sid !== sid || a.src !== src) return;
  const why = audioErrorText(status);
  playerStore.set({ phase: why.kind, error: why.text, playing: false, buffering: false, pending: null, note: "" });
}

export function bindPlayer(sid: string | null, opts: { playbackReady?: boolean; recoveryId?: string } = {}): void {
  const wasReady = playbackReady;
  playbackReady = opts.playbackReady === true;
  const cur = playerStore.get();
  if (cur.sid === sid && recoveryId === opts.recoveryId) {
    if (sid && !wasReady && playbackReady && cur.phase === "unseekable") reprobe();
    return;
  }
  recoveryId = opts.recoveryId;
  if (rePrepare !== null) window.clearTimeout(rePrepare);
  rePrepare = null;
  seekTarget = null;
  if (el && cur.sid) syncAudioPrefs(el);
  const { rate, muted, volume } = playerStore.get();
  if (el) {
    el.pause();
    el.removeAttribute("src");
    el.load();
  }
  playerStore.set({ ...initial(), rate, muted, volume, sid, phase: sid ? "loading" : "idle" });
  if (!sid) return;
  const a = ensure();
  a.src = audioUrl(sid, recoveryId);
  a.load();
  a.playbackRate = rate;
  a.volume = clampVolume(volume);
  a.muted = muted;
}

export function retryPlayer(): void {
  const st = playerStore.get();
  if (!st.sid || !el) return;
  playerStore.set({ phase: "loading", error: "", note: "", buffering: false, pending: null });
  el.src = audioUrl(st.sid, recoveryId);
  el.load();
  el.playbackRate = st.rate;
  el.volume = clampVolume(st.volume);
  el.muted = st.muted;
}

/** 재생 단추. 준비 전에도 누를 수 있다(브라우저가 준비되는 대로 재생한다). */
export function togglePlay(): void {
  const a = el;
  const st = playerStore.get();
  if (!a || st.phase === "idle" || st.phase === "missing") return;
  if (st.phase === "error") return retryPlayer();
  if (a.paused) {
    void a.play().catch(() => playerStore.set({ note: "재생을 시작하지 못했습니다. 재생 단추를 다시 눌러 주세요." }));
  } else {
    a.pause();
  }
}

/** 위치만 옮긴다(막대·±10초). 재생 중이었으면 계속 재생한다. */
export function seekTo(sec: number): void {
  const a = el;
  const st = playerStore.get();
  if (!a || (st.phase !== "ready" && st.phase !== "unseekable")) return;
  const to = clampSeek(sec, st.duration || null);
  try {
    a.currentTime = to;
  } catch { /* 옮길 수 없는 구간 */ }
  playerStore.set({ position: to });
}

export function skipBy(delta: number): void {
  const a = el;
  if (!a || playerStore.get().phase !== "ready") return;
  seekTo(a.currentTime + delta);
}

/** 녹취 줄·회의록 시각 표시를 누르면: 그 시점으로 옮겨 재생한다. 준비 전이면 준비되는 대로. */
export function playFrom(sec: number): void {
  const a = el;
  const st = playerStore.get();
  if (!a || st.phase === "idle") return;
  if (st.phase === "missing") {
    playerStore.set({ note: "들을 수 있는 음성이 없어 재생하지 못했습니다." });
    return;
  }
  if (st.phase === "error") {
    playerStore.set({ note: "음성을 재생하지 못하는 상태입니다. 「다시 불러오기」를 눌러 보세요." });
    return;
  }
  if (a.readyState < 1) {
    playerStore.set({ pending: sec, note: `음성을 불러오는 중입니다. 준비되면 ${fmtTimer(sec)}부터 재생합니다.` });
    return;
  }
  seekTarget = st.phase === "unseekable" ? sec : null;
  try {
    a.currentTime = sec;
  } catch { /* 옮길 수 없는 구간 */ }
  playerStore.set({ position: sec, pending: null, note: st.phase === "unseekable" ? st.note : "" });
  void a.play().catch(() => playerStore.set({ note: "재생을 시작하지 못했습니다. 재생 단추를 눌러 주세요." }));
}

export function setRate(rate: number): void {
  playerStore.set({ rate });
  savePrefs(playerStore.get());
  if (el) el.playbackRate = rate;
}

/** 음소거 단추. 음소거 중에는 직전 음량을 지키고, 해제하면 그 음량으로 되돌린다(0이면 안전한 기본값). */
export function toggleMute(): void {
  const a = el;
  if (!a) return;
  const st = playerStore.get();
  if (st.phase === "idle" || st.phase === "missing") return;
  const current = st.muted ? st : { ...st, volume: clampVolume(a.volume) };
  const next = toggleMuteVolume(current);
  playerStore.set({ muted: next.muted, volume: next.volume });
  savePrefs(playerStore.get());
  if (!next.muted) a.volume = next.volume;
  a.muted = next.muted;
}

/** 지금 재생 중인지(스페이스 키 처리용). */
export function playerActive(): boolean {
  const st = playerStore.get();
  return st.sid !== null && st.phase !== "idle" && st.phase !== "missing";
}
