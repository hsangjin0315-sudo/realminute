// 녹음 중 마이크 이상 감지. 원인을 가를 수 있는 만큼 갈라 알린다.
// - muted: 트랙이 음소거됨(윈도우 개인정보 설정·다른 프로그램이 마이크를 가져감 등). 바로 알린다.
// - ended: 마이크 연결이 끊김(장치 분리). 바로 알린다.
// - zero: 표본이 정확히 0(음소거 키·입력 볼륨 0·하드웨어 스위치). 실제 마이크는 조용한 방에서도 0이 아니다.
// - quiet: 서버의 무음 판정(최대 음량 −80dB 이하)만큼 조용함이 이어짐.
export const MIC_SILENT_PEAK = 1e-4;
export const MIC_ZERO_MS = 5_000;
export const MIC_SILENT_MS = 20_000;

export const SILENCE_ALERT_MS = 60_000;

export function systemSilentText(minutes: number): string {
  return `공유한 소리가 ${minutes}분째 들어오지 않습니다. 회의 소리가 나오는 출력 장치와 공유한 탭·화면을 확인하세요.`;
}

export type MicProblem = "muted" | "ended" | "zero" | "quiet" | null;

/** 표본 묶음의 최대 진폭(−1~1 기준 절댓값). */
export function peakOf(samples: Float32Array): number {
  let peak = 0;
  for (let i = 0; i < samples.length; i++) {
    const v = Math.abs(samples[i]);
    if (v > peak) peak = v;
  }
  return peak;
}

export function createMicWatch() {
  let zeroSince: number | null = null;
  let quietSince: number | null = null;
  return {
    feed(peak: number, now: number, track: { muted?: boolean; ended?: boolean } = {}): MicProblem {
      if (track.ended) return "ended";
      if (track.muted) return "muted";
      zeroSince = peak === 0 ? zeroSince ?? now : null;
      quietSince = peak <= MIC_SILENT_PEAK ? quietSince ?? now : null;
      if (zeroSince != null && now - zeroSince >= MIC_ZERO_MS) return "zero";
      if (quietSince != null && now - quietSince >= MIC_SILENT_MS) return "quiet";
      return null;
    },
    reset() {
      zeroSince = null;
      quietSince = null;
    },
  };
}

/** 녹음 중 경고 문구. label = 녹음 장치 이름, others = 이 PC의 다른 마이크 수. */
export function micProblemText(problem: MicProblem, label: string, others: number): string {
  if (!problem) return "";
  const mic = label ? `「${label}」` : "마이크";
  const lead = {
    muted: `${mic}가 막혀 있습니다. 윈도우 설정의 마이크 권한이나, 줌·팀즈 같은 다른 프로그램이 마이크를 쓰고 있는지 확인하세요.`,
    ended: `${mic} 연결이 끊겼습니다. 마이크·헤드셋이 빠졌는지 확인하세요.`,
    zero: `${mic}에서 소리가 0으로 들어옵니다. 마이크 음소거 키, 윈도우 소리 설정의 입력 볼륨, 마이크·헤드셋의 음소거 스위치를 확인하세요.`,
    quiet: `${mic}로 소리가 들어오지 않습니다. 마이크가 꺼져 있거나 다른 장치가 잡혔을 수 있습니다.`,
  }[problem];
  const tail = others > 0
    ? ` 이 PC에 다른 마이크가 ${others}개 있습니다. 녹음을 끝내고 「마이크」에서 다른 장치를 골라 다시 녹음할 수 있습니다.`
    : "";
  return `${lead} 이대로면 소리 없는 녹음이 됩니다.${tail}`;
}
