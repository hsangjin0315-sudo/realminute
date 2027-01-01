import { AnimatePresence, animate, motion, useMotionValue, useReducedMotion, type AnimationPlaybackControls } from "motion/react";
import { Trash2 } from "lucide-react";
import { useEffect, useRef, useState, type ComponentProps } from "react";

import { cn } from "../../lib/cn.ts";
import { holdDeleteCancelNotice, holdDeleteLabel } from "./hold-delete.ts";

const HOLD_MS = 1200;
const HOLD_KEYS = new Set([" ", "Enter"]);

export function HoldDeleteButton({ busy, onConfirm, className, ...props }: ComponentProps<"button"> & { busy: boolean; onConfirm: () => void }) {
  const progress = useMotionValue(0);
  const reduce = useReducedMotion();
  const [holding, setHolding] = useState(false);
  const [cancelled, setCancelled] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const animation = useRef<AnimationPlaybackControls | null>(null);
  const label = holdDeleteLabel(busy, holding);
  const notice = holdDeleteCancelNotice(cancelled, busy, holding);

  function cancel() {
    if (timer.current === null) return;
    clearTimeout(timer.current);
    timer.current = null;
    animation.current?.stop();
    setHolding(false);
    setCancelled(true);
    if (reduce) progress.set(0);
    else animation.current = animate(progress, 0, { duration: progress.get() * 0.3, ease: [0.23, 1, 0.32, 1] });
  }

  function start() {
    if (busy || timer.current !== null) return;
    animation.current?.stop();
    progress.set(0);
    setHolding(true);
    setCancelled(false);
    if (reduce) progress.set(1);
    else animation.current = animate(progress, 1, { duration: HOLD_MS / 1000, ease: "linear" });
    timer.current = setTimeout(() => {
      timer.current = null;
      setHolding(false);
      if (document.visibilityState !== "hidden" && document.hasFocus()) onConfirm();
      progress.set(0);
    }, HOLD_MS);
  }

  useEffect(() => {
    function unfocus() {
      if (timer.current === null) return;
      clearTimeout(timer.current);
      timer.current = null;
      animation.current?.stop();
      progress.set(0);
      setHolding(false);
      setCancelled(true);
    }
    window.addEventListener("blur", unfocus);
    document.addEventListener("visibilitychange", unfocus);
    return () => {
      window.removeEventListener("blur", unfocus);
      document.removeEventListener("visibilitychange", unfocus);
      if (timer.current !== null) clearTimeout(timer.current);
      timer.current = null;
      animation.current?.stop();
    };
  }, [progress]);

  return (
    <button
      {...props}
      type="button"
      aria-label={label}
      disabled={busy}
      onBlur={cancel}
      onContextMenu={(event) => event.preventDefault()}
      onPointerDown={(event) => {
        if (event.button !== 0) return;
        if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
        start();
      }}
      onPointerUp={cancel}
      onPointerCancel={cancel}
      onPointerLeave={cancel}
      onKeyDown={(event) => {
        if (!HOLD_KEYS.has(event.key)) return;
        event.preventDefault();
        if (!event.repeat) start();
      }}
      onKeyUp={(event) => {
        if (!HOLD_KEYS.has(event.key)) return;
        event.preventDefault();
        cancel();
      }}
      className={cn("relative inline-flex h-8 touch-none select-none items-center justify-center overflow-hidden rounded-md bg-rec-soft px-2.5 text-(length:--rm-size-control) font-medium text-danger outline-none focus-visible:ring-2 focus-visible:ring-danger disabled:opacity-60 max-sm:h-11", className)}
    >
      <motion.span aria-hidden className="pointer-events-none absolute inset-0 origin-left bg-danger/20" style={{ scaleX: progress }} />
      {holding || busy ? <span role="progressbar" aria-label="삭제 진행률" className="sr-only" /> : null}
      <AnimatePresence initial={false} mode="popLayout">
        <motion.span key={label} className="relative inline-flex items-center gap-2 whitespace-nowrap"
          initial={reduce ? false : { opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          exit={reduce ? undefined : { opacity: 0, y: -10 }}
          transition={{ duration: reduce ? 0 : 0.2, ease: [0.23, 1, 0.32, 1] }}
        >
          <Trash2 aria-hidden className="size-4" />{label}
        </motion.span>
      </AnimatePresence>
      {notice === "" ? null : <span role="status" className="sr-only">{notice}</span>}
    </button>
  );
}
