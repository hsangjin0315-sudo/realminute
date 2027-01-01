import { Dialog as D, DropdownMenu as M, Popover as P } from "radix-ui";
import { X } from "lucide-react";
import { useEffect, type ComponentProps, type ReactNode } from "react";
import { cn } from "../lib/cn.ts";
import { guardBackgroundInput } from "../lib/modal-guard.ts";
import { Button } from "./button.tsx";

const surface = "rounded-md bg-raised text-fg shadow-pop";
const enter = "data-[state=open]:animate-in-pop";

export function Dialog({ open, onOpenChange, title, description, children, footer, className, wide, trigger, onOpenAutoFocus, onCloseAutoFocus }: {
  open: boolean; onOpenChange: (open: boolean) => void; title: ReactNode; description?: ReactNode;
  children?: ReactNode; footer?: ReactNode; className?: string; wide?: boolean; trigger?: ReactNode;
  onOpenAutoFocus?: (event: Event) => void; onCloseAutoFocus?: (event: Event) => void;
}) {
  useEffect(() => {
    if (!open) return;
    document.addEventListener("beforeinput", guardBackgroundInput, true);
    return () => document.removeEventListener("beforeinput", guardBackgroundInput, true);
  }, [open]);
  return (
    <D.Root open={open} onOpenChange={onOpenChange}>
      {trigger ? <D.Trigger asChild>{trigger}</D.Trigger> : null}
      <D.Portal>
        <D.Overlay className="fixed inset-0 z-50 bg-black/40 data-[state=open]:animate-in-fade" />
        <D.Content
          onOpenAutoFocus={onOpenAutoFocus}
          onCloseAutoFocus={onCloseAutoFocus}
          className={cn(
            surface, enter,
            "fixed top-1/2 left-1/2 z-50 flex max-h-[calc(100dvh-32px)] w-[min(480px,calc(100vw-32px))] -translate-x-1/2 -translate-y-1/2 flex-col",
            wide && "w-[min(860px,calc(100vw-32px))]",
            className,
          )}
        >
          <div className="flex items-start justify-between gap-4 px-5 pt-5">
            <div className="min-w-0">
              <D.Title className="text-(length:--rm-size-reading) font-semibold tracking-tight">{title}</D.Title>
              {description ? null : <D.Description className="sr-only">{typeof title === "string" ? title : ""}</D.Description>}
            </div>
            <D.Close asChild>
              <Button variant="ghost" size="iconSm" aria-label="닫기"><X /></Button>
            </D.Close>
          </div>
          <div className="min-h-0 flex-1 overflow-auto overscroll-contain px-5 py-4">
            {description ? <D.Description className="-mt-2.5 mb-4 text-(length:--rm-size-control) leading-relaxed text-fg-muted">{description}</D.Description> : null}
            {children}
          </div>
          {footer ? <div className="flex justify-end gap-2 border-t border-line px-5 py-3">{footer}</div> : null}
        </D.Content>
      </D.Portal>
    </D.Root>
  );
}

export const Menu = M.Root;
export const MenuTrigger = M.Trigger;

export function MenuContent({ className, align = "end", ...props }: ComponentProps<typeof M.Content>) {
  return (
    <M.Portal>
      <M.Content align={align} sideOffset={6} collisionPadding={8}
        className={cn(surface, enter, "z-50 min-w-52 max-h-(--radix-dropdown-menu-content-available-height) overflow-y-auto overscroll-contain p-1", className)} {...props} />
    </M.Portal>
  );
}

export function MenuItem({ className, ...props }: ComponentProps<typeof M.Item>) {
  return (
    <M.Item
      className={cn(
        "flex h-8 cursor-pointer items-center gap-2 rounded-sm px-2 text-(length:--rm-size-control) outline-none select-none",
        "data-[highlighted]:bg-hover data-[disabled]:pointer-events-none data-[disabled]:opacity-45 [&_svg]:size-4 [&_svg]:text-fg-muted",
        className,
      )}
      {...props}
    />
  );
}

export const MenuSeparator = () => <M.Separator className="my-1 h-px bg-line" />;
export const MenuLabel = ({ children }: { children: ReactNode }) => (
  <M.Label className="px-2 pt-1.5 pb-1 text-(length:--rm-size-small) font-medium text-fg-faint">{children}</M.Label>
);

export const Popover = P.Root;
export const PopoverTrigger = P.Trigger;
export function PopoverContent({ className, align = "start", onCloseAutoFocus, ...props }: ComponentProps<typeof P.Content>) {
  return (
    <P.Portal>
      <P.Content
        align={align}
        sideOffset={6}
        collisionPadding={8}
        className={cn(surface, enter, "z-50 w-80 max-w-[calc(100vw-1rem)] max-h-(--radix-popover-content-available-height) overflow-y-auto overscroll-contain p-3", className)}
        {...props}
        onCloseAutoFocus={(event) => {
          onCloseAutoFocus?.(event);
          const active = document.activeElement;
          if (active && active !== document.body && event.target instanceof HTMLElement && !event.target.contains(active)) {
            event.preventDefault();
          }
        }}
      />
    </P.Portal>
  );
}
