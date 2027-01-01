// 녹음 소리 검사 표시. 마이크가 소리를 받지 못한 무음 녹음은 표시가 없으면
// 지어낸 전사와 회의록으로 이어진다. 서버의 audio_check를 목록 배지와 노트 경고로 보인다.
import type { Session } from "../../types.ts";

export function isSilentAudio(s: Session): boolean {
  return s.audio_check?.silent === true;
}

/** 소리 없는 녹음을 메모만으로 쓴 회의(지금 회의록은 지어낸 전사가 아니라 메모 기반). */
export function isMemoOnly(s: Session): boolean {
  return s.last_transcript_receipt?.mode === "memo_only";
}

/** 1분 넘게 소리가 끊긴 구간 문구(「12~15분」). 없으면 빈 문자열. */
export function dropoutText(s: Session): string {
  if (isSilentAudio(s)) return "";
  const spans = s.audio_check?.spans ?? [];
  const min = (sec: number) => Math.floor(sec / 60);
  return spans
    .slice(0, 4)
    .map(([a, b]) => (b == null ? `${min(a)}분부터 끝까지` : `${min(a)}~${Math.max(min(a) + 1, Math.ceil(b / 60))}분`))
    .join(", ");
}

const EVENT_TEXT: Record<string, string> = {
  zero: "마이크에서 소리가 0으로 들어왔습니다(음소거 키·입력 볼륨·마이크 스위치)",
  quiet: "마이크로 소리가 거의 들어오지 않았습니다",
  muted: "윈도우나 다른 프로그램이 마이크를 막았습니다",
  ended: "마이크 연결이 끊겼습니다",
  restarted: "마이크가 끊겼다가 다시 연결됐습니다(끊긴 동안은 녹음되지 않음)",
  suspended: "녹음 기기가 잠들어 그동안 녹음되지 않았습니다",
  lost: "마이크를 다시 연결하지 못해 녹음이 멈췄습니다",
};

/** 녹음 기기가 남긴 마이크 정보로 원인 단서(서버 describe_mic_cause와 같은 문장). 남긴 것이 없으면 빈 문자열. */
export function micCauseText(s: Session): string {
  const info = s.mic_info ?? {};
  const parts: string[] = [];
  if (info.label) parts.push(`녹음 장치: ${info.label}.`);
  const first = (s.mic_events ?? []).find((e) => e.kind in EVENT_TEXT);
  if (info.muted) {
    parts.push("녹음을 시작할 때 이미 마이크가 막혀 있었습니다.");
  } else if (first) {
    const sec = Math.floor(first.sec || 0);
    const when = sec >= 60 ? `${Math.floor(sec / 60)}분 ${sec % 60}초` : `${sec}초`;
    parts.push(`녹음 ${when} 무렵 ${EVENT_TEXT[first.kind]}.`);
  }
  if ((info.device_count ?? 0) > 1) parts.push(`이 PC에는 다른 마이크가 ${(info.device_count ?? 0) - 1}개 더 있었습니다.`);
  return parts.join(" ");
}

/** 서버가 잰 녹음 공백(#554): 일시정지를 뺀 녹음 시간과 서버가 실제로 받은 음성의 차이.
 *  잰 값이 없는(예전·올린 파일) 회의는 빈 문자열. 시작·끝 맞춤 오차는 GAP_MIN_SEC까지 「없음」으로 본다.
 *  화면이 꺼졌던 때는 녹음 기기가 남긴 기록(hidden)으로 덧붙인다. */
export const GAP_MIN_SEC = 5;
export function gapCheckText(s: Session): string {
  const gap = s.audio_check?.gap_sec;
  if (typeof gap !== "number") return "";
  if (gap <= GAP_MIN_SEC) return "녹음 공백 없음";
  const offs = (s.mic_events ?? []).filter((e) => e.kind === "hidden" && typeof e.gap_sec === "number")
    .slice(0, 4).map((e) => `${Math.floor((e.sec || 0) / 60)}분 무렵 ${e.gap_sec}초`);
  return `녹음 중 약 ${gap}초가 녹음되지 않았습니다`
    + (offs.length ? ` · 화면이 꺼졌던 때: ${offs.join(", ")}` : "");
}
