import { createContext, useContext, type ReactNode, type Ref } from "react";
import { Banner, type BannerStatus } from "@astryxdesign/core/Banner";
import { ProgressRing } from "../../ui/status.tsx";

export type NoticeTone = "neutral" | "warn" | "danger" | "progress";

const BANNER_STATUS = { neutral: "info", warn: "warning", danger: "error", progress: "info" } satisfies Record<NoticeTone, BannerStatus>;

export interface NoticeSlot { make: ReactNode; more: ReactNode }

const BARE: NoticeSlot = { make: null, more: null };

export const NoticeSlotContext = createContext<NoticeSlot>(BARE);

export function BareNotices({ children }: { children: ReactNode }) {
  return <NoticeSlotContext.Provider value={BARE}>{children}</NoticeSlotContext.Provider>;
}

export const NOTICE_CONTROL = "max-sm:min-h-11 pointer-coarse:min-h-11";

export function NoticeCard({ tone, title, desc, detail, actions, quiet, role, noMake, label, focusRef }: {
  tone: NoticeTone; title: ReactNode; desc?: ReactNode; detail?: ReactNode;
  actions?: ReactNode; quiet?: ReactNode; role?: "status" | "alert"; noMake?: boolean; label?: string;
  focusRef?: Ref<HTMLElement>;
}) {
  const slot = useContext(NoticeSlotContext);
  const lead = noMake ? null : slot.make;
  const heading = (
    <div className="flex items-center gap-3">
      <div className="min-w-0 flex-1 break-words [overflow-wrap:anywhere] text-(length:--rm-size-body) font-medium leading-snug">{title}</div>
      {slot.more}
    </div>
  );
  const body = desc || detail || lead || actions || quiet ? (
    <>
      {desc ? <div data-notice-description="" className="min-w-0 break-words leading-snug [overflow-wrap:anywhere]">{desc}</div> : null}
      {detail}
      {lead || actions || quiet ? (
        <div data-notice-actions="">
          {lead}{actions}
          {quiet ? <span className="ml-auto flex w-full items-center justify-end gap-2">{quiet}</span> : null}
        </div>
      ) : null}
    </>
  ) : undefined;
  return (
    <section ref={focusRef} tabIndex={focusRef ? -1 : undefined} data-notice={tone} aria-label={label}
      className="notice-frame text-(length:--rm-size-control)">
      <div role={role}>
        <Banner status={BANNER_STATUS[tone]} title={heading} container="card" collapsible={false}
          icon={tone === "progress" ? <ProgressRing mode="spin" /> : undefined}>
          {body}
        </Banner>
      </div>
    </section>
  );
}
