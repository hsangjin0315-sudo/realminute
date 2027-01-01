// 진행 도넛: 처리 단계 수만큼 고리를 나누고, 지난 단계는 채우고, 지금 단계는 아는 만큼만 채운다.
// 퍼센트는 서버가 실제로 센 값(음성 전사의 구간 수)이 있을 때만 보인다. 없으면 「단계 k/n」으로만 말한다.
import { cn } from "../lib/cn.ts";
import { donutArcs, donutCenter } from "./progress-donut-core.ts";

export function ProgressDonut({ labels, step, progress, paused, size = 64, center = true, className }: {
  /** 단계 이름(AudioSteps와 같은 순서). */
  labels: string[];
  /** 지금 단계 번호(0부터). 마지막 단계면 모두 채운다. 음수면 그리지 않는다. */
  step: number;
  /** 지금 단계의 실제 진행(서버가 센 값). 없으면 그 칸은 비운 채 숨 쉬듯 깜박인다. */
  progress?: { done: number; total: number } | null;
  /** 답을 기다리는 등 멈춘 단계. */
  paused?: boolean;
  size?: number;
  /** 가운데 글자(작은 도넛은 끈다). */
  center?: boolean;
  className?: string;
}) {
  if (step < 0 || labels.length === 0) return null;
  const arcs = donutArcs(labels.length, step, progress);
  const text = donutCenter(labels, step, progress);
  const r = 15.5;
  const c = 2 * Math.PI * r;
  return (
    <div role="img" aria-label={text.label} className={cn("relative shrink-0", className)} style={{ width: size, height: size }}>
      <svg viewBox="0 0 36 36" aria-hidden className="size-full -rotate-90">
        {arcs.map((a, i) => (
          <g key={i}>
            <circle cx="18" cy="18" r={r} fill="none" stroke="var(--c-line-strong)" strokeWidth="3.5"
              strokeDasharray={`${a.length * c} ${c}`} strokeDashoffset={-a.start * c} />
            {a.fill > 0 ? (
              <circle cx="18" cy="18" r={r} fill="none" stroke={paused && a.current ? "var(--c-warn)" : "var(--c-brand)"} strokeWidth="3.5"
                strokeDasharray={`${a.length * a.fill * c} ${c}`} strokeDashoffset={-a.start * c}
                className="transition-[stroke-dasharray] duration-300" />
            ) : null}
            {a.current && a.fill === 0 && !paused ? (
              <circle cx="18" cy="18" r={r} fill="none" stroke="var(--c-brand)" strokeWidth="3.5" opacity="0.35"
                strokeDasharray={`${a.length * c} ${c}`} strokeDashoffset={-a.start * c} className="animate-pulse" />
            ) : null}
          </g>
        ))}
      </svg>
      {center ? (
        <div aria-hidden className="absolute inset-0 flex items-center justify-center text-center leading-tight">
          <span className="text-(length:--rm-size-control) font-semibold tabular-nums text-fg">{text.big}</span>
        </div>
      ) : null}
    </div>
  );
}
