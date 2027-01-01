// 진행 도넛의 계산(화면과 떼어 시험한다).

export function audioStepLabels(source?: "upload" | "recording" | null): string[] {
  return [source === "upload" ? "파일 보내기" : source === "recording" ? "녹음 저장" : "음성 접수", "전사", "작성·검토", "작성 완료"];
}

/** 고리 한 칸: 시작 위치·길이(둘레 비율), 채운 비율(0..1), 지금 단계인지. */
export interface DonutArc { start: number; length: number; fill: number; current: boolean }

/** 칸 사이 틈(둘레 비율). */
const GAP = 0.02;

export function donutArcs(n: number, step: number, progress?: { done: number; total: number } | null): DonutArc[] {
  const last = n - 1;
  const each = 1 / n;
  const ratio = progress && progress.total > 0 ? Math.min(1, Math.max(0, progress.done / progress.total)) : 0;
  return Array.from({ length: n }, (_, i) => {
    // 마지막 단계(완료)에 닿으면 모두 채운다.
    const done = i < step || (step >= last && i <= last);
    const current = i === step && step < last;
    return {
      start: i * each + GAP / 2,
      length: Math.max(0, each - GAP),
      fill: done ? 1 : current ? ratio : 0,
      current,
    };
  });
}

/** 가운데 글자와 화면 읽기용 설명. 퍼센트는 실제로 센 값이 있을 때만. */
export function donutCenter(labels: string[], step: number, progress?: { done: number; total: number } | null): {
  big: string; small: string; label: string;
} {
  const n = labels.length;
  const name = labels[Math.min(step, n - 1)] ?? "";
  if (step >= n - 1) return { big: name, small: name, label: `${n}단계 모두 끝남` };
  if (progress && progress.total > 0) {
    const pct = Math.floor(Math.min(1, Math.max(0, progress.done / progress.total)) * 100);
    return { big: `${pct}%`, small: name, label: `${n}단계 중 ${step + 1}단계 ${name}, ${progress.done}/${progress.total} 구간(${pct}%)` };
  }
  return { big: `${step + 1}/${n}`, small: `${name} 단계`, label: `${n}단계 중 ${step + 1}단계 ${name} 진행 중` };
}
