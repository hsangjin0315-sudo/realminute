import { Toast as T } from "radix-ui";
import { Check, UsersRound, X } from "lucide-react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { cn } from "../lib/cn.ts";
import { useStore } from "../lib/store.ts";
import { dismissToast, toastStore, type ToastItem, type ToastTone } from "../lib/toast.ts";
import { Dot } from "./status.tsx";

const DURATION_MS: Record<ToastTone, number> = { ok: 4000, warn: 8000, meeting: 3200 };

function ToastRow({ item }: { item: ToastItem }) {
  const reduced = useReducedMotion();
  const meeting = item.tone === "meeting";
  const content = (
    <>
      {meeting ? (
        <span aria-hidden className="grid size-7 shrink-0 place-items-center rounded-full bg-brand-soft text-brand">
          {item.context?.open ? <Check className="size-4" /> : <UsersRound className="size-3.5" />}
        </span>
      ) : <Dot tone={item.tone === "warn" ? "warn" : "brand"} className="mt-[7px]" />}
      <T.Description className="min-w-0 flex-1 text-(length:--rm-size-control) leading-relaxed">
        <span className={meeting ? "block font-medium" : undefined}>{item.text}</span>
        {item.context && <span className="block truncate text-(length:--rm-size-label) text-fg-muted">{item.context.detail}</span>}
      </T.Description>
      {item.context?.open && <T.Action altText="해당 회의 열기" onClick={item.context.open} className="min-h-11 shrink-0 px-2 text-brand">열기</T.Action>}
      <T.Close aria-label="알림 닫기" className={cn(
        "flex shrink-0 items-center justify-center text-fg-muted hover:bg-hover",
        meeting ? "size-11 rounded-full" : "-mr-1 size-6 rounded-sm",
      )}>
        <X aria-hidden className="size-3.5" />
      </T.Close>
    </>
  );
  return (
    <T.Root
      asChild={meeting}
      open={meeting ? true : undefined}
      duration={DURATION_MS[item.tone]}
      type={item.tone === "warn" ? "foreground" : "background"}
      onOpenChange={(open) => { if (!open) dismissToast(item.id); }}
      className={cn(
        "flex gap-2.5 border border-line bg-raised text-fg shadow-pop",
        meeting
          ? "pointer-events-auto max-w-full items-center rounded-xl bg-raised py-1.5 pr-1.5 pl-2.5"
          : "items-start rounded-md px-3 py-2.5 motion-safe:data-[state=open]:animate-in-pop",
      )}
    >
      {meeting ? (
        <motion.li
          layout={reduced ? false : "position"}
          initial={reduced ? false : { opacity: 0, y: 12, scale: 0.97 }}
          animate={{ opacity: 1, y: 0, scale: 1 }}
          exit={reduced ? { opacity: 0 } : { opacity: 0, y: 10, scale: 0.98, pointerEvents: "none" }}
          transition={{ duration: reduced ? 0 : 0.26, ease: [0.22, 1, 0.36, 1] }}
        >
          {content}
        </motion.li>
      ) : content}
    </T.Root>
  );
}

export function Toaster() {
  const { items } = useStore(toastStore);
  return (
    <>
      <T.Provider label="알림" swipeDirection="up">
        {items.filter((item) => item.tone !== "meeting").map((item) => <ToastRow key={item.id} item={item} />)}
        <T.Viewport label="알림 ({hotkey})" className="fixed left-1/2 top-[calc(var(--app-top,0px)+12px)] z-50 flex w-[min(calc(100vw-32px),420px)] -translate-x-1/2 flex-col gap-2 outline-none" />
      </T.Provider>
      <T.Provider label="회의 알림" swipeDirection="right">
        <AnimatePresence initial={false}>
          {items.filter((item) => item.tone === "meeting").map((item) => <ToastRow key={item.id} item={item} />)}
        </AnimatePresence>
        <T.Viewport hotkey={["F9"]} label="회의 알림 ({hotkey})" className="pointer-events-none fixed top-[calc(max(env(safe-area-inset-top),var(--app-top,0px))+12px)] right-[max(12px,env(safe-area-inset-right))] z-50 flex w-[min(calc(100vw-24px),400px)] flex-col items-end gap-2 outline-none" />
      </T.Provider>
    </>
  );
}
