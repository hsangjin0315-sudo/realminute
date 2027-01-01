import type { ReactNode } from "react";
import { cn } from "../../lib/cn.ts";

export function NoteToolbar({ navigation, title, actions, className }: {
  navigation: ReactNode;
  title: ReactNode;
  actions: ReactNode;
  className?: string;
}) {
  return (
    <div
      data-note-toolbar
      className={cn(
        "border-b border-line bg-canvas",
        "max-lg:sticky max-lg:top-[var(--app-top)] max-lg:z-20",
        "[&_[role=alert]]:max-lg:absolute [&_[role=alert]]:max-lg:inset-x-3 [&_[role=alert]]:max-lg:top-full [&_[role=alert]]:max-lg:rounded-md [&_[role=alert]]:max-lg:border [&_[role=alert]]:max-lg:border-line [&_[role=alert]]:max-lg:bg-canvas [&_[role=alert]]:max-lg:px-3 [&_[role=alert]]:max-lg:py-2 [&_[role=alert]]:max-lg:shadow-pop",
        className,
      )}
    >
      <div className="mx-auto flex w-full items-center gap-1 px-2 py-2 max-lg:h-16 sm:px-5 lg:flex-wrap lg:px-8 lg:py-3 [&_button]:max-lg:min-h-11 [&_button]:max-lg:min-w-11 [&_input]:max-lg:min-h-11">
        <span className="flex shrink-0 items-center">{navigation}</span>
        <div className="min-w-0 flex-1 lg:order-3 lg:basis-full">{title}</div>
        <span className="flex shrink-0 items-center lg:order-2 lg:ml-auto lg:gap-1">{actions}</span>
      </div>
    </div>
  );
}
