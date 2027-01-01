import { ChevronDown } from "lucide-react";
import type { ComponentProps, ReactNode } from "react";
import { cn } from "../lib/cn.ts";

const control =
  "w-full min-w-0 rounded-md border border-line-strong bg-raised text-(length:--rm-size-control) text-fg shadow-xs " +
  "placeholder:text-fg-faint transition-colors hover:border-fg-faint " +
  "focus-visible:border-brand focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50";

/** 속성표(노션식)처럼 테두리 없이 두었다가 올리거나 누르면 드러나는 입력칸. */
const quiet =
  "w-full min-w-0 rounded-md border border-transparent bg-transparent text-(length:--rm-size-control) text-fg " +
  "placeholder:text-fg-faint transition-colors hover:bg-hover " +
  "focus-visible:border-line-strong focus-visible:bg-raised focus-visible:outline-none";

type Tone = { quiet?: boolean };

export function Input({ className, quiet: q, ...props }: ComponentProps<"input"> & Tone) {
  return <input className={cn(q ? quiet : control, "h-8 px-2.5 max-sm:h-11", className)} {...props} />;
}

export function Checkbox({ className, ...props }: ComponentProps<"input">) {
  return <input type="checkbox" className={cn("size-4 shrink-0 accent-brand", className)} {...props} />;
}

export function Textarea({ className, quiet: q, ...props }: ComponentProps<"textarea"> & Tone) {
  return (
    <textarea
      className={cn(q ? quiet : control, q ? "min-h-8 max-sm:min-h-11 resize-none" : "min-h-16 resize-y",
        "px-2.5 py-1.5 leading-relaxed [field-sizing:content]", className)}
      {...props}
    />
  );
}

export function Select({ className, quiet: q, children, ...props }: ComponentProps<"select"> & Tone) {
  return (
    <div className={cn("relative min-w-0", className)}>
      <select className={cn(q ? quiet : control, "h-8 appearance-none truncate pl-2.5 pr-8 max-sm:h-11")} {...props}>
        {children}
      </select>
      <ChevronDown aria-hidden className="pointer-events-none absolute top-1/2 right-2.5 size-3.5 -translate-y-1/2 text-fg-faint" />
    </div>
  );
}

export function Field({ label, htmlFor, hint, children, className }: {
  label: ReactNode; htmlFor?: string; hint?: ReactNode; children: ReactNode; className?: string;
}) {
  return (
    <div className={cn("flex min-w-0 flex-col gap-1.5", className)}>
      <label htmlFor={htmlFor} className="text-(length:--rm-size-label) font-medium text-fg-muted">{label}</label>
      {children}
      {hint ? <p className="text-(length:--rm-size-label) leading-snug text-fg-faint">{hint}</p> : null}
    </div>
  );
}

/** 설정 목록식 속성 한 줄: 왼쪽에 아이콘+짧은 이름(고정 폭 좁은 칸), 오른쪽에 값. 폰에서도 가로로 둔다. 여러 줄 칸은 오른쪽 칸 안에서 아래로 자란다. */
export function PropRow({ icon, label, htmlFor, labelId, onLabelClick, children, hint }: {
  icon?: ReactNode; label: ReactNode; htmlFor?: string; labelId?: string; onLabelClick?: () => void; children: ReactNode; hint?: ReactNode;
}) {
  const Label = htmlFor ? "label" : "span";
  return (
    <div className="grid min-w-0 grid-cols-[88px_minmax(0,1fr)] items-start gap-x-2 py-0.5 sm:gap-x-3">
      <Label htmlFor={htmlFor} id={labelId} onClick={onLabelClick} className={cn("flex min-h-11 items-center gap-1.5 text-(length:--rm-size-control) leading-tight text-fg-muted sm:min-h-8 [&_svg]:size-4 [&_svg]:shrink-0 [&_svg]:text-fg-faint", onLabelClick && "cursor-pointer")}>
        {icon}
        {label}
      </Label>
      <div className="min-w-0">
        {children}
        {hint ? <p className="px-2.5 pt-1 text-(length:--rm-size-label) leading-snug text-fg-faint">{hint}</p> : null}
      </div>
    </div>
  );
}
