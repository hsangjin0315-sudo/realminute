import { useLayoutEffect, useRef, useState } from "react";
import { motion, useReducedMotion, type Transition } from "motion/react";
import type { KeyboardEvent, ReactNode } from "react";
import { cn } from "../lib/cn.ts";

export const smoothTabSpring = { type: "spring", stiffness: 420, damping: 38 } satisfies Transition;

export interface SegOption<T extends string> {
  value: T; label: ReactNode; hidden?: boolean; dot?: boolean;
  /** 주황 개수 표시(답변이 필요한 질문 수 등). label은 스크린리더용 문구. */
  badge?: { count: number; label: string };
}

/** 둘~넷 중 하나 고르기(기록용/제출용, 회의록/대화 등). 단일 선택이라 radiogroup·radio로 알린다. */
export function Segmented<T extends string>({ value, onChange, options, label, className, smooth = false }: {
  value: T; onChange: (v: T) => void; options: SegOption<T>[]; label: string; className?: string; smooth?: boolean;
}) {
  const visible = options.filter((o) => !o.hidden);
  const selected = Math.max(0, visible.findIndex((o) => o.value === value));
  const buttons = useRef<(HTMLButtonElement | null)[]>([]);
  const group = useRef<HTMLDivElement>(null);
  const [clip, setClip] = useState<string>();
  const reduce = useReducedMotion();

  useLayoutEffect(() => {
    const track = group.current;
    const button = buttons.current[selected];
    if (!smooth || !track || !button) return;
    const measure = () => {
      const box = track.getBoundingClientRect();
      const item = button.getBoundingClientRect();
      if (box.width === 0) return;
      setClip(`inset(${item.top - box.top}px ${box.right - item.right}px ${box.bottom - item.bottom}px ${item.left - box.left}px round 999px)`);
    };
    measure();
    const resize = new ResizeObserver(measure);
    resize.observe(track);
    buttons.current.slice(0, visible.length).forEach((item) => { if (item) resize.observe(item); });
    return () => resize.disconnect();
  }, [selected, smooth, visible.length]);

  const move = (index: number) => {
    if (visible.length === 0) return;
    const next = ((index % visible.length) + visible.length) % visible.length;
    onChange(visible[next].value);
    buttons.current[next]?.focus();
  };

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "ArrowRight" || e.key === "ArrowDown") {
      e.preventDefault();
      move(selected + 1);
    } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
      e.preventDefault();
      move(selected - 1);
    } else if (e.key === "Home") {
      e.preventDefault();
      move(0);
    } else if (e.key === "End") {
      e.preventDefault();
      move(visible.length - 1);
    }
  };

  const itemClass = smooth
    ? "relative inline-flex h-7 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full px-3.5 text-sm font-medium max-sm:h-11 max-sm:min-w-11 max-sm:justify-center max-sm:px-2.5"
    : "relative inline-flex h-7 max-sm:h-11 max-sm:min-w-11 max-sm:justify-center shrink-0 items-center gap-1.5 whitespace-nowrap rounded-sm px-2.5 text-(length:--rm-size-label) font-medium";

  const content = (o: SegOption<T>, overlay = false) => (
    <>
      {o.label}
      {o.dot ? <span role="img" aria-label="새 내용" className={cn("size-1.5 rounded-full", overlay ? "bg-white" : "bg-brand")} /> : null}
      {o.badge && o.badge.count > 0 ? (
        <span role="img" aria-label={o.badge.label} className="inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-warn px-1 text-(length:--rm-size-count) leading-none font-semibold text-black">{o.badge.count}</span>
      ) : null}
    </>
  );

  return (
    <div
      ref={group}
      role="radiogroup"
      aria-label={label}
      onKeyDown={onKeyDown}
      className={cn(
        "relative inline-flex shrink-0 items-center bg-hover",
        smooth ? "h-9 gap-0 rounded-full p-1 max-sm:h-13" : "h-8 gap-0.5 rounded-md p-0.5 max-sm:h-12",
        className,
      )}
    >
      {visible.map((o, i) => (
        <button
          key={o.value}
          type="button"
          role="radio"
          aria-checked={o.value === value}
          tabIndex={i === selected ? 0 : -1}
          ref={(el) => { buttons.current[i] = el; }}
          onClick={() => onChange(o.value)}
          className={cn(
            itemClass,
            "text-fg-muted transition-colors hover:text-fg",
            !smooth && "aria-checked:bg-raised aria-checked:text-fg aria-checked:shadow-xs",
          )}
        >
          {content(o)}
        </button>
      ))}
      {smooth && clip ? (
        <motion.div
          aria-hidden="true"
          className="pointer-events-none absolute inset-0 flex items-center rounded-full bg-zinc-700 p-1 text-white dark:bg-zinc-600"
          initial={false}
          animate={{ clipPath: clip }}
          transition={reduce ? { duration: 0 } : smoothTabSpring}
        >
          {visible.map((o) => (
            <span key={o.value} data-segmented-label="" className={itemClass}>
              {content(o, true)}
            </span>
          ))}
        </motion.div>
      ) : null}
    </div>
  );
}
