import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";

export function RecorderPopover({ open, onOpenChange, opener, label, focusFirst, children }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  opener: HTMLElement | null;
  label: string;
  focusFirst?: boolean;
  children: ReactNode;
}) {
  const reduced = useReducedMotion();
  const panel = useRef<HTMLDivElement>(null);
  const [pos, setPos] = useState({ bottom: 96, left: 12, originX: 50, maxHeight: 360 });
  useLayoutEffect(() => {
    if (panel.current) panel.current.inert = !open;
    if (!open || !opener) return;
    const measure = () => {
      const rect = opener.getBoundingClientRect();
      const width = Math.min(320, window.innerWidth - 24);
      const center = rect.left + rect.width / 2;
      const left = Math.min(Math.max(center - width / 2, 12), window.innerWidth - width - 12);
      setPos({
        bottom: Math.max(8, window.innerHeight - rect.top + 8),
        left,
        originX: Math.min(85, Math.max(15, (center - left) * 100 / width)),
        maxHeight: Math.max(80, rect.top - (window.visualViewport?.offsetTop ?? 0) - 20),
      });
    };
    measure();
    window.addEventListener("resize", measure);
    window.visualViewport?.addEventListener("resize", measure);
    window.visualViewport?.addEventListener("scroll", measure);
    return () => {
      window.removeEventListener("resize", measure);
      window.visualViewport?.removeEventListener("resize", measure);
      window.visualViewport?.removeEventListener("scroll", measure);
    };
  }, [open, opener]);
  useEffect(() => {
    if (!open) return;
    if (focusFirst) (panel.current?.querySelector<HTMLElement>("button:not(:disabled)") ?? panel.current)?.focus({ preventScroll: true });
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      onOpenChange(false);
      opener?.focus({ preventScroll: true });
    };
    const onPointer = (event: PointerEvent) => {
      const target = event.target;
      if (target instanceof Node && (panel.current?.contains(target) || opener?.contains(target))) return;
      onOpenChange(false);
    };
    document.addEventListener("keydown", onKey, true);
    document.addEventListener("pointerdown", onPointer, true);
    return () => {
      document.removeEventListener("keydown", onKey, true);
      document.removeEventListener("pointerdown", onPointer, true);
    };
  }, [open, opener, onOpenChange, focusFirst]);

  return createPortal(
    <AnimatePresence>
      {open ? (
        <motion.div
          ref={panel}
          role="dialog"
          aria-label={label}
          tabIndex={-1}
          className="fixed z-50 w-[min(320px,calc(100vw-24px))] overflow-auto rounded-2xl border border-line bg-raised p-3 shadow-pop outline-none"
          style={{ bottom: pos.bottom, left: pos.left, maxHeight: pos.maxHeight, transformOrigin: `${pos.originX}% 100%` }}
          initial={reduced ? { opacity: 0 } : { opacity: 0, scale: 0.96, y: 6 }}
          animate={reduced ? { opacity: 1 } : { opacity: 1, scale: 1, y: 0 }}
          exit={reduced ? { opacity: 0 } : { opacity: 0, scale: 0.97, y: 4 }}
          transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 320, damping: 28 }}
        >
          {children}
        </motion.div>
      ) : null}
    </AnimatePresence>,
    document.body,
  );
}
