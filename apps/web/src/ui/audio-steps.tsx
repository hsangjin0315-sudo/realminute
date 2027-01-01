import { Check } from "lucide-react";
import { cn } from "../lib/cn.ts";
import { audioStepLabels } from "./progress-donut-core.ts";
import { Dot, ProgressRing } from "./status.tsx";

export function AudioSteps({ source, step, paused, progress, className }: {
  source?: "upload" | "recording" | null;
  step: number;
  paused?: boolean;
  progress?: { done: number; total: number } | null;
  className?: string;
}) {
  const labels = audioStepLabels(source);
  return <ol aria-label="처리 단계" data-progress={progress ? "" : undefined} className={cn("audio-steps flex flex-wrap items-center gap-x-2 gap-y-2 text-(length:--rm-size-small)", className)}>
    {labels.map((label, i) => <li key={label} className="flex items-center gap-2">
      {i > 0 ? <span aria-hidden className="audio-sep h-px w-4 bg-line-strong" /> : null}
      {i < step || (i === 3 && step === 3) ? (
        <span className="flex items-center gap-1.5 text-fg-muted"><Check aria-hidden className="size-3.5 text-brand" />{label}</span>
      ) : i === step ? (
        <span className="flex items-center gap-1.5 font-medium text-fg" aria-current="step">
          {paused ? <Dot tone="warn" /> : <ProgressRing mode={progress ? "fill" : "spin"} ratio={progress ? progress.done / progress.total : 0} className="size-3.5" />}
          {label}{progress ? <span className="text-(length:--rm-size-count) font-normal text-fg-muted tabular-nums"> {progress.done}/{progress.total} 구간</span> : null}
        </span>
      ) : <span className="text-fg-faint">{label}</span>}
    </li>)}
  </ol>;
}
