import type { FlowState } from "./flow-store.ts";
import { CHUNK_STALL_TEXT, RECOVER_TEXT, RESTORED_TEXT, STORE_FAILED_TEXT, SYSTEM_AUDIO_STALL_TEXT, WAKE_UNSUPPORTED_TEXT } from "./flow.ts";
import { systemSilentText } from "./mic-silence.ts";
import { pendingAudioText } from "./pending-audio.ts";

/**
 * 화면 키보드가 가린 아래쪽 높이(px). 도크를 이만큼 올려 키보드 바로 위에 붙인다.
 * visualViewport가 없는 브라우저는 0.
 */
export function keyboardInset(innerHeight: number, vv: { height: number; offsetTop: number } | null | undefined): number {
  if (!vv) return 0;
  return Math.max(0, Math.round(innerHeight - vv.height - vv.offsetTop));
}

export type BarTone = "ok" | "warn" | "danger";
export interface BarMessage { key: string; tone: "info" | "warn" | "danger"; text: string }
export interface StatusBarModel {
  tone: BarTone;
  messages: BarMessage[];
  /** 저장·보내기 상태 한 칸. */
  save: { text: string; tone: "ok" | "progress" | "warn" };
}

const ONLINE_PREFIX = "녹음 중 · ";

/**
 * 녹음 중 상태 막대의 내용. 마이크 경고·복구 안내·소리 저장 멈춤·연결 끊김이 모두 여기로 모인다.
 * 어조는 가장 무거운 쪽을 따른다. 문구는 flowStore가 이미 가진 것을 그대로 쓴다.
 */
export function statusBarModel(f: Pick<FlowState, "isRecording" | "stateText" | "micText" | "recNotice"> &
  Partial<Pick<FlowState, "systemAudioFeedback" | "paused" | "nativeInterruption" | "nativeLoginWarning" | "nativeUploadWarning" | "nativeAudioWarning">> &
  { wakeUnsupported?: boolean; storeFailed?: boolean; pendingSec?: number | null; sendingBehind?: boolean }): StatusBarModel {
  const messages: BarMessage[] = [];
  const recovering = f.isRecording && f.stateText === RECOVER_TEXT;
  const stalled = f.isRecording && (f.stateText === CHUNK_STALL_TEXT || f.stateText === SYSTEM_AUDIO_STALL_TEXT);
  const held = f.isRecording && f.stateText.startsWith(ONLINE_PREFIX);
  if (f.isRecording && f.wakeUnsupported) {
    messages.push({ key: "wake", tone: "warn", text: WAKE_UNSUPPORTED_TEXT });
  }
  if (f.isRecording && f.storeFailed) {
    messages.push({ key: "store", tone: "danger", text: STORE_FAILED_TEXT });
  }

  if (f.isRecording && f.nativeInterruption) messages.push({ key: "interruption", tone: "warn", text: f.nativeInterruption });
  if (f.isRecording && f.nativeLoginWarning) messages.push({ key: "native-login", tone: "danger", text: f.nativeLoginWarning });
  if (f.isRecording && f.nativeUploadWarning) messages.push({ key: "upload", tone: "danger", text: f.nativeUploadWarning.message });
  if (f.isRecording && f.nativeAudioWarning) messages.push({ key: "audio", tone: "danger", text: f.nativeAudioWarning });
  if (f.recNotice && !messages.some(m => m.text === f.recNotice)) {
    messages.push({ key: "notice", tone: f.recNotice === RESTORED_TEXT ? "info" : "danger", text: f.recNotice });
  }
  if (recovering) messages.push({ key: "recover", tone: "warn", text: f.stateText });
  if (stalled) messages.push({ key: "stall", tone: "warn", text: f.stateText });
  // 다시 연결하는 동안은 마이크 문구가 같은 말을 되풀이하므로 뺀다.
  if (f.isRecording && f.micText && !recovering) messages.push({ key: "mic", tone: "danger", text: f.micText });
  if (f.isRecording && !f.paused && f.systemAudioFeedback?.kind === "silent") {
    messages.push({ key: "system-silent", tone: "danger", text: systemSilentText(f.systemAudioFeedback.minutes) });
  }
  const login = held && f.stateText.includes("로그인");
  if (login) messages.push({ key: "login", tone: "warn", text: f.stateText.slice(ONLINE_PREFIX.length) });

  let save: StatusBarModel["save"];
  if (recovering || stalled) save = { text: "저장 안 됨", tone: "warn" };
  else if (login) save = f.pendingSec != null
    ? { text: `로그인이 풀려 녹음을 보내지 못하고 있습니다 · ${pendingAudioText(f.pendingSec)}`, tone: "warn" }
    : { text: "로그인이 풀려 녹음을 보내지 못하고 있습니다", tone: "warn" };
  else if (held) save = f.pendingSec != null
    ? { text: `연결이 끊겨 녹음을 이 기기에 모아 두고 있습니다 · ${pendingAudioText(f.pendingSec)}`, tone: "warn" }
    : { text: "연결이 끊겨 녹음을 이 기기에 모아 두고 있습니다", tone: "warn" };
  else if (f.pendingSec != null) {
    save = f.pendingSec > 0
      ? { text: pendingAudioText(f.pendingSec), tone: "progress" }
      : { text: pendingAudioText(0), tone: "ok" };
  } else if (f.sendingBehind) save = { text: "이전 녹음을 보내고 있습니다", tone: "progress" };
  else save = { text: "녹음이 저장되고 있습니다", tone: "ok" };

  const tone: BarTone = messages.some((m) => m.tone === "danger") ? "danger"
    : messages.some((m) => m.tone === "warn") || save.tone === "warn" ? "warn" : "ok";
  return { tone, messages, save };
}

/** 경고 문장을 첫 문장과 나머지로 나눈다(「. 」 기준). 나눌 곳이 없거나 나머지가 비면 나머지는 빈 문자열. */
export function splitWarning(text: string): { head: string; rest: string } {
  const m = /\.\s+/.exec(text);
  if (!m) return { head: text, rest: "" };
  const rest = text.slice(m.index + m[0].length).trim();
  return rest ? { head: text.slice(0, m.index + 1), rest } : { head: text, rest: "" };
}

/**
 * Phone keyboard open: a text field in the note has focus and the visible height is well under the
 * device screen height. Works whether the browser shrinks only the visual viewport (iOS, new Chrome)
 * or the layout viewport too. Wide screens and mouse devices never count.
 */
export function keyboardOpen(o: { textFocused: boolean; visibleHeight: number; screenHeight: number; phone: boolean }): boolean {
  if (!o.phone || !o.textFocused || o.screenHeight <= 0) return false;
  return o.visibleHeight < o.screenHeight * 0.72;
}

/** Short save state for row 1 of the recording unit; the long sentence stays in the warning line. */
export function shortSaveText(tone: "ok" | "progress" | "warn"): string {
  return tone === "ok" ? "저장됨" : tone === "progress" ? "보내는 중" : "저장 안 됨";
}

export function dockStatusLineShown(o: {
  isRecording: boolean; isStarting: boolean; stateText: string;
  ring: unknown; tone: unknown; audioFaultMessage?: string | null; idleHint?: boolean;
}): boolean {
  if (o.isRecording || o.isStarting) return false;
  if (o.audioFaultMessage != null && o.stateText === o.audioFaultMessage) return false;
  return !o.idleHint || o.ring != null || o.tone != null;
}

/** Pause longer than this adds a reminder line to row 1 (ms). */
export const LONG_PAUSE_MS = 30 * 60 * 1000;

