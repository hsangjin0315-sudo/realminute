// 재생기의 순수 계산: 읽어 주는 시간 글, 재생 속도, 오류 문구. 화면·오디오와 무관해 시험하기 쉽다.

/** 읽어 주는 길이: "34초", "12분 34초", "47분", "1시간 2분". */
export function fmtSpoken(totalSec: number): string {
  const t = Math.max(0, Math.floor(Number.isFinite(totalSec) ? totalSec : 0));
  const h = Math.floor(t / 3600);
  const m = Math.floor((t % 3600) / 60);
  const s = t % 60;
  if (h > 0) return m > 0 ? `${h}시간 ${m}분` : `${h}시간`;
  if (m > 0) return s > 0 ? `${m}분 ${s}초` : `${m}분`;
  return `${s}초`;
}

/** 슬라이더 aria-valuetext: "12분 34초 / 47분". 전체 길이를 모르면 현재 위치만. */
export function sliderValueText(position: number, duration: number | null): string {
  return duration != null && Number.isFinite(duration) && duration > 0
    ? `${fmtSpoken(position)} / ${fmtSpoken(duration)}`
    : fmtSpoken(position);
}

export const PLAYBACK_RATES = [0.75, 1, 1.25, 1.5, 2] as const;

export function rateLabel(rate: number): string {
  return `${rate}×`;
}

/** 위치를 0~전체 길이 안으로 맞춘다. 길이를 모르면 0 이상만 지킨다. */
export function clampSeek(sec: number, duration: number | null): number {
  const s = Number.isFinite(sec) ? Math.max(0, sec) : 0;
  return duration != null && Number.isFinite(duration) && duration > 0 ? Math.min(s, duration) : s;
}

/** 길이가 정해진 파일인가. 브라우저 녹음 WebM은 길이·색인이 없어 Infinity로 온다. */
export function isSeekableDuration(duration: number): boolean {
  return Number.isFinite(duration) && duration > 0;
}

/** 음성 응답의 상태 코드를 사용자 문장으로. status가 null이면 연결 자체가 안 된 것, 200대면 형식 문제. */
export function audioErrorText(status: number | null): { kind: "missing" | "error"; text: string } {
  if (status === 404) return { kind: "missing", text: "이 회의에는 들을 수 있는 음성이 없습니다." };
  if (status === null) return { kind: "error", text: "연결이 끊겨 음성을 받지 못했습니다." };
  if (status >= 200 && status < 300) return { kind: "error", text: "이 브라우저에서는 이 음성 형식을 재생하지 못합니다." };
  if (status === 401) return { kind: "error", text: "음성을 들을 권한이 없습니다." };
  if (status === 403) return { kind: "missing", text: "이 녹음을 들을 권한이 없습니다." };
  return { kind: "error", text: `서버가 음성을 보내지 못했습니다(오류 ${status}).` };
}

/** 음소거를 풀 때 직전 음량이 0이면 조용히 남지 않게 되돌리는 안전한 음량. */
export const DEFAULT_UNMUTE_VOLUME = 0.8;

/** 오디오 요소가 받는 0~1 범위로 맞춘다. 알 수 없는 값이면 기본 음량을 쓴다. */
export function clampVolume(volume: number): number {
  return Number.isFinite(volume) ? Math.min(1, Math.max(0, volume)) : DEFAULT_UNMUTE_VOLUME;
}

/** 음소거 해제 시 되돌릴 음량. 0이었으면 안전한 기본값으로 복원한다. */
export function volumeAfterUnmute(volume: number): number {
  const clamped = clampVolume(volume);
  return clamped > 0 ? clamped : DEFAULT_UNMUTE_VOLUME;
}

export interface MuteVolumeState { muted: boolean; volume: number }

/** 음소거 단추를 눌렀을 때의 상태 전이. 음소거 중에는 직전 사용자 음량을 지킨다. */
export function toggleMuteVolume(state: MuteVolumeState): MuteVolumeState {
  if (!state.muted) return { muted: true, volume: clampVolume(state.volume) };
  return { muted: false, volume: volumeAfterUnmute(state.volume) };
}
