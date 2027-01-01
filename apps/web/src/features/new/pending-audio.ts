// 기기에만 남은 녹음 분량 표시(순수 함수). 분량은 시계가 아니라
// 아직 서버·클라우드 접수가 확인하지 않은 조각 수에서 잰다(1조각 ≈ 1초).
import { fmtKoDuration } from "../../lib/format.ts";
import { createStore } from "../../lib/store.ts";

/** 아직 확인되지 않은 기기 보관 음성. flowStore와 따로 둔다(기존 도크 스냅샷 비교를 깨지 않게).
 *  owner는 이 수가 어느 녹음(줄)의 것인지(세션·작업 열쇠)다. 도크가 다른 일(파일 올리기 등)로
 *  넘어가면 null이 되어 낡은 녹음 수가 새 화면을 덮지 않는다. */
export const pendingStore = createStore<{ pendingSec: number | null; producedSec: number | null; owner: string | null }>({
  pendingSec: null,
  producedSec: null,
  owner: null,
});

/** 조각 수 → 남은 초. 조각은 1초 음성이다. 이상치는 0으로 접는다. */
export function pendingSecOf(count: number): number {
  if (!Number.isFinite(count) || count <= 0) return 0;
  return Math.min(Math.floor(count), 100000);
}

/** 남은 초 → 독·막대 문구. 0이면 다 보냈다고 말한다. */
export function pendingAudioText(pendingSec: number): string {
  const sec = !Number.isFinite(pendingSec) || pendingSec <= 0 ? 0 : Math.min(Math.floor(pendingSec), 100000);
  if (sec <= 0) return "보낼 음성 없음 · 모두 보냄";
  return `이 기기에 남은 녹음 ${fmtKoDuration(sec)} · 보내는 중`;
}

/** 녹음 저장 단계 도넛용 진행. 센 값이 없으면 null(도넛은 돈다). */
export function pendingAudioProgress(
  producedSec: number | null | undefined,
  pendingSec: number | null | undefined,
): { done: number; total: number } | null {
  const total = Number(producedSec);
  if (!Number.isFinite(total) || total <= 0) return null;
  const pending = Number(pendingSec);
  const rest = Number.isFinite(pending) && pending > 0 ? Math.min(Math.floor(pending), Math.floor(total)) : 0;
  return { done: Math.max(0, Math.floor(total) - rest), total: Math.floor(total) };
}

/** 그 녹음의 저장 단계 도넛에만 기기-남은 분량을 쓴다. 파일 올리기·다른 단계·주인
 *  모름에는 쓰지 않아, 먼저 마친 녹음 수가 새 파일 올리기의 진행을 덮지 않는다. */
export function recordingStepProgress(
  audioSource: "upload" | "recording" | null | undefined,
  step: number,
  producedSec: number | null | undefined,
  pendingSec: number | null | undefined,
): { done: number; total: number } | null {
  if (step !== 0 || audioSource !== "recording") return null;
  return pendingAudioProgress(producedSec, pendingSec);
}

/** 마친 뒤(녹음 중이 아님)에도 확인할 조각이 남았으면 남은 분량을 보인다. 0이면 다 보냈다고
 *  말한다. 녹음 중·파일 올리기·모르는 값이면 null(그 화면의 기존 문구가 맡는다). */
export function pendingAfterStopText(o: {
  isRecording: boolean;
  audioSource: "upload" | "recording" | null | undefined;
  owner: string | null | undefined;
  producedSec: number | null | undefined;
  pendingSec: number | null | undefined;
}): string | null {
  if (o.isRecording) return null;
  if (o.audioSource === "upload") return null;
  if (o.owner == null || o.pendingSec == null) return null;
  const produced = Number(o.producedSec);
  if (!Number.isFinite(produced) || produced <= 0) return null;
  return pendingAudioText(o.pendingSec);
}
