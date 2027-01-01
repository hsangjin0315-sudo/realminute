import type { ReactNode } from "react";
import { cn } from "../lib/cn.ts";
import { Button } from "./button.tsx";
import { noticeRole, noticeToneLabel } from "./notice-role.ts";

export type Tone = "neutral" | "brand" | "warn" | "danger" | "rec" | "progress";

const dotTone: Record<Tone, string> = {
  neutral: "bg-fg-faint",
  brand: "bg-brand",
  warn: "bg-warn",
  danger: "bg-danger",
  rec: "bg-rec",
  progress: "bg-brand",
};

/** 6px 상태 점. 색은 상태 신호에만 쓴다. */
export function Dot({ tone = "neutral", pulse, className }: { tone?: Tone; pulse?: boolean; className?: string }) {
  return (
    <span
      aria-hidden
      className={cn("inline-block size-1.5 shrink-0 rounded-full", dotTone[tone], (pulse || tone === "progress") && "animate-pulse-dot", className)}
    />
  );
}

export function Badge({ tone = "neutral", children, className }: { tone?: Tone; children: ReactNode; className?: string }) {
  return (
    <span className={cn(
      "inline-flex h-5 shrink-0 items-center gap-1.5 rounded-sm border border-line bg-surface px-1.5 text-(length:--rm-size-small) font-medium text-fg-muted",
      className,
    )}>
      <Dot tone={tone} />
      {children}
    </span>
  );
}

/** 진행 링: spin=회전(끝을 모르는 대기), fill=비율(음성 정리 구간 등). */
export function ProgressRing({ mode, ratio = 0, className }: { mode: "spin" | "fill"; ratio?: number; className?: string }) {
  const r = 7;
  const c = 2 * Math.PI * r;
  const offset = mode === "fill" ? c * (1 - Math.min(1, Math.max(0, ratio))) : c * 0.7;
  return (
    <svg viewBox="0 0 18 18" aria-hidden className={cn("size-4 shrink-0 -rotate-90", mode === "spin" && "animate-spin", className)}>
      <circle cx="9" cy="9" r={r} fill="none" stroke="var(--c-line-strong)" strokeWidth="2" />
      <circle cx="9" cy="9" r={r} fill="none" stroke="var(--c-brand)" strokeWidth="2" strokeLinecap="round"
        strokeDasharray={c} strokeDashoffset={offset} className="transition-[stroke-dashoffset] duration-300" />
    </svg>
  );
}

/** 빈 상태: 무엇이 비었는지와 다음 행동 하나. */
export function EmptyState({ title, body, action, className }: {
  title: ReactNode; body?: ReactNode; action?: ReactNode; className?: string;
}) {
  return (
    <div className={cn("flex flex-col items-center justify-center gap-2 px-6 py-16 text-center", className)}>
      <p className="text-(length:--rm-size-body) font-medium text-fg">{title}</p>
      {body ? <p className="max-w-sm text-(length:--rm-size-control) text-fg-muted">{body}</p> : null}
      {action ? <div className="pt-2">{action}</div> : null}
    </div>
  );
}

export function Callout({ tone = "neutral", children, action, className }: {
  tone?: "neutral" | "warn" | "danger" | "brand"; children: ReactNode; action?: ReactNode; className?: string;
}) {
  const kind = tone === "brand" ? "neutral" : tone;
  const label = noticeToneLabel(tone);
  return (
    <div role={noticeRole(tone)} data-pane-note={kind}
      className={cn("flex items-start gap-2.5 text-(length:--rm-size-control) leading-snug text-fg", className)}>
      <span className="flex h-[calc(var(--rm-size-control)*1.375)] shrink-0 items-center"><Dot tone={kind} /></span>
      <div className="min-w-0 flex-1 [&_button]:mr-2 [&_button]:mt-2">
        {label ? <span className="sr-only">{label}: </span> : null}{children}
        {action ? <div className="flex flex-wrap items-center">{action}</div> : null}
      </div>
    </div>
  );
}

export function PaneState({ kind, children, onRetry, retryLabel = "다시 불러오기", className }: {
  kind: "loading" | "empty" | "error"; children: ReactNode; onRetry?: () => void; retryLabel?: string; className?: string;
}) {
  return (
    <div role={kind === "error" ? "alert" : "status"} data-pane-state={kind}
      className={cn("flex flex-wrap items-center gap-2.5 px-4 py-3 text-(length:--rm-size-control) leading-snug text-fg-muted", className)}>
      {kind === "loading" ? <ProgressRing mode="spin" className="size-3.5" /> : <Dot tone={kind === "error" ? "danger" : "neutral"} />}
      <span className="min-w-0 flex-1">{children}</span>
      {onRetry ? <Button variant="secondary" size="sm" onClick={onRetry}>{retryLabel}</Button> : null}
    </div>
  );
}

export function AppStrip({ tone = "neutral", children, action, end, testId }: {
  tone?: "neutral" | "warn"; children: ReactNode; action?: ReactNode; end?: ReactNode; testId?: string;
}) {
  return (
    <div role="status" data-app-strip={tone} data-testid={testId} className="border-b border-line bg-surface">
      <div className="mx-auto flex max-w-[1680px] flex-wrap items-center gap-2.5 px-4 py-2 text-(length:--rm-size-control) leading-snug text-fg sm:px-6">
        <Dot tone={tone} />
        <p className="min-w-0">{children}</p>
        {action}
        {end ? <span className="ml-auto flex shrink-0 items-center gap-1">{end}</span> : null}
      </div>
    </div>
  );
}

export function NoticeRetry({ onRetry, children, disabled }: { onRetry: () => void; children: ReactNode; disabled?: boolean }) {
  return <Button variant="secondary" size="sm" disabled={disabled} onClick={onRetry}>{children}</Button>;
}

export function NoticeClose({ onClose, children = "닫기" }: { onClose: () => void; children?: ReactNode }) {
  return <Button variant="ghost" size="sm" onClick={onClose}>{children}</Button>;
}
