import { useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { motion, useReducedMotion } from "motion/react";
import { Dialog } from "radix-ui";

export function DynamicMenu({ open, onOpenChange, title, description, children, notice, footer, width = 300 }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  description?: ReactNode;
  children: ReactNode;
  notice?: ReactNode;
  footer: ReactNode;
  width?: number;
}) {
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      {open ? (
        <Dialog.Portal>
          <DynamicPanel title={title} description={description} notice={notice} footer={footer} width={width}>{children}</DynamicPanel>
        </Dialog.Portal>
      ) : null}
    </Dialog.Root>
  );
}

function DynamicPanel({ title, description, notice, footer, width, children }: {
  title: string;
  description?: ReactNode;
  notice?: ReactNode;
  footer: ReactNode;
  width: number;
  children: ReactNode;
}) {
  const inner = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLElement | null>(null);
  const [size, setSize] = useState({ width: 150, height: 52 });
  const reduced = useReducedMotion();
  const panel = { width: 150, height: 52, borderRadius: 26 };
  const transition = reduced ? { duration: 0 } : {
    type: "spring" as const, stiffness: 320, damping: 26, mass: 1,
    height: { type: "spring" as const, stiffness: 240, damping: 22, mass: 1 },
  };
  useLayoutEffect(() => {
    const content = inner.current;
    if (!content) return;
    const measure = () => {
      const w = content.offsetWidth;
      const h = content.offsetHeight;
      setSize((old) => old.width === w && old.height === h ? old : { width: w, height: h });
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(content);
    return () => observer.disconnect();
  }, []);
  return (
    <>
      <Dialog.Overlay asChild>
        <motion.div
          className="fixed inset-0 z-50 bg-black/40"
          initial={reduced ? false : { opacity: 0 }}
          animate={{ opacity: 1 }}
          transition={{ duration: reduced ? 0 : 0.18 }}
        />
      </Dialog.Overlay>
      <Dialog.Content
        asChild
        onOpenAutoFocus={() => {
          if (document.activeElement instanceof HTMLElement) opener.current = document.activeElement;
        }}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          if (opener.current?.isConnected && document.activeElement === document.body) {
            opener.current.focus({ preventScroll: true });
          }
        }}
        aria-describedby={description ? undefined : ""}
      >
        <motion.div
          className="fixed bottom-[max(12px,env(safe-area-inset-bottom))] left-1/2 z-50 -translate-x-1/2 overflow-hidden bg-raised text-fg shadow-pop lg:top-1/2 lg:bottom-auto lg:-translate-y-1/2"
          initial={reduced ? false : panel}
          animate={{ ...size, borderRadius: 26 }}
          transition={transition}
        >
          <div className="absolute inset-x-0 top-0 flex h-[52px] items-center justify-between gap-1 pl-5 pr-2">
            <Dialog.Title className="truncate text-(length:--rm-size-reading) font-semibold tracking-tight">{title}</Dialog.Title>
            <Dialog.Close type="button" aria-label="메뉴 접기" className="relative size-11 shrink-0 cursor-pointer rounded-full hover:bg-hover">
              {[-1, 1].map((side) => (
                <motion.span
                  aria-hidden key={side} className="absolute top-[21px] left-[13px] h-0.5 w-[18px] rounded-full bg-current"
                  initial={reduced ? false : { y: side * 4, rotate: 0 }}
                  animate={{ y: 0, rotate: side * -45 }}
                  transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 380, damping: 24 }}
                />
              ))}
            </Dialog.Close>
          </div>
          <div ref={inner} className="flex max-h-[min(85dvh,calc(100dvh-24px))] flex-col pt-[52px]" style={{ width: `min(${width}px, calc(100vw - 24px))` }}>
            <motion.div className="min-h-0 overflow-auto px-3 pb-2"
              initial={reduced ? false : { opacity: 0, y: 18 }}
              animate={{ opacity: 1, y: 0 }}
              transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 260, damping: 22, delay: 0.08 }}
            >
              {description ? <Dialog.Description className="px-2 pt-1 pb-2 text-(length:--rm-size-control) leading-relaxed text-fg-muted">{description}</Dialog.Description> : null}
              {children}
            </motion.div>
            {notice ? <div className="shrink-0 border-t border-line px-1">{notice}</div> : null}
            <div className="flex shrink-0 flex-wrap gap-2 px-3 pt-1 pb-3">{footer}</div>
          </div>
        </motion.div>
      </Dialog.Content>
    </>
  );
}
