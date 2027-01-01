// Bottom sheet for the recording controls. On a phone it slides up from the bottom edge (safe-area aware);
// on a wide screen it is a centred dialog. Radix gives focus trapping and Esc to close.
import { Dialog as D } from "radix-ui";
import { useRef, type ReactNode } from "react";
import { cn } from "../lib/cn.ts";

export function Sheet({ open, onOpenChange, title, description, children, footer, className, focusTitle, returnFocus }: {
  open: boolean; onOpenChange: (open: boolean) => void; title: ReactNode; description?: ReactNode;
  children?: ReactNode; footer?: ReactNode; className?: string; focusTitle?: boolean;
  returnFocus?: React.RefObject<HTMLButtonElement | null>;
}) {
  const panel = useRef<HTMLDivElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const dragStart = useRef<number | null>(null);
  return (
    <D.Root open={open} onOpenChange={onOpenChange}>
      <D.Portal>
        <D.Overlay className="fixed inset-0 z-50 bg-black/40 data-[state=open]:animate-in-fade" />
        <D.Content
          ref={panel}
          data-sheet
          aria-describedby={description ? undefined : ""}
          onOpenAutoFocus={(event) => {
            if (!focusTitle) return;
            event.preventDefault();
            heading.current?.focus({ preventScroll: true });
          }}
          onCloseAutoFocus={(event) => {
            if (!returnFocus?.current) return;
            event.preventDefault();
            returnFocus.current.focus({ preventScroll: true });
          }}
          className={cn(
            "fixed z-50 flex max-h-[85dvh] flex-col bg-raised text-fg shadow-pop",
            "inset-x-0 bottom-0 rounded-t-2xl pb-[env(safe-area-inset-bottom)]",
            "lg:inset-x-auto lg:bottom-auto lg:top-1/2 lg:left-1/2 lg:w-[440px] lg:-translate-x-1/2 lg:-translate-y-1/2 lg:rounded-md lg:pb-0",
            className,
          )}
        >
          <div
            aria-hidden
            data-sheet-handle
            className="flex h-5 shrink-0 touch-none items-center justify-center lg:hidden"
            onPointerDown={(event) => {
              if (!event.isPrimary || event.button !== 0) return;
              dragStart.current = event.clientY;
              event.currentTarget.setPointerCapture(event.pointerId);
            }}
            onPointerMove={(event) => {
              if (dragStart.current === null || !event.currentTarget.hasPointerCapture(event.pointerId) || !panel.current) return;
              panel.current.style.transform = `translateY(${Math.max(0, event.clientY - dragStart.current)}px)`;
            }}
            onPointerUp={(event) => {
              if (dragStart.current !== null && event.clientY - dragStart.current >= 72) onOpenChange(false);
            }}
            onLostPointerCapture={() => {
              dragStart.current = null;
              panel.current?.style.removeProperty("transform");
            }}
          >
            <span className="h-1 w-9 rounded-full bg-line-strong" />
          </div>
          <div className="px-5 pt-4">
            <D.Title ref={heading} tabIndex={focusTitle ? -1 : undefined} className="text-(length:--rm-size-section) font-semibold tracking-tight outline-none">{title}</D.Title>
          </div>
          {description || children ? (
            <div className="min-h-0 flex-1 overflow-auto overscroll-contain px-5 pt-1.5 pb-3">
              {description ? <D.Description className="text-(length:--rm-size-control) leading-relaxed text-fg-muted">{description}</D.Description> : null}
              {children ? <div className="pt-1.5">{children}</div> : null}
            </div>
          ) : null}
          {footer ? <div className="flex gap-2 px-5 pt-3 pb-4">{footer}</div> : null}
        </D.Content>
      </D.Portal>
    </D.Root>
  );
}
