import { useRef, useState } from "react";
import { Check, ChevronDown, Search } from "lucide-react";
import { cn } from "../lib/cn.ts";
import { filterTranslationLanguages, translationLanguageName } from "../lib/caption-translation-languages.ts";
import { Sheet } from "./sheet.tsx";

export function CaptionTranslationPicker({
  value,
  onChange,
  disabled = false,
  fallbackValue,
  embedded = false,
}: {
  value: string | null;
  onChange: (value: string | null) => void;
  disabled?: boolean;
  fallbackValue?: string;
  embedded?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const [query, setQuery] = useState("");
  const currentName = translationLanguageName(value);
  const displayName = currentName ?? (embedded ? translationLanguageName(fallbackValue ?? null) : null);
  const trimmed = query.trim().toLowerCase();
  const matches = filterTranslationLanguages(query);
  const showOff = !trimmed || "번역 끄기 off".includes(trimmed);
  const close = (nextOpen: boolean) => {
    setOpen(nextOpen);
    if (!nextOpen) setQuery("");
  };
  const pick = (next: string | null) => {
    close(false);
    onChange(next);
  };
  return (
    <>
      <button
        type="button"
        ref={trigger}
        aria-label={currentName ? `자막 번역 언어, ${currentName}` : "자막 번역 언어, 꺼짐"}
        aria-haspopup="dialog"
        disabled={disabled}
        onClick={() => setOpen(true)}
        className={cn(
          "inline-flex min-h-11 cursor-pointer items-center gap-1.5 text-(length:--rm-size-control) transition-colors duration-150 hover:bg-hover focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand disabled:cursor-not-allowed disabled:opacity-50 motion-reduce:transition-none",
          embedded
            ? cn("rounded-r-md px-2.5", currentName ? "font-medium text-fg" : "text-fg-muted")
            : "rounded-sm border border-line bg-raised px-2.5 text-fg",
        )}
      >
        <span>{embedded ? (displayName ?? "언어") : (currentName ? `${currentName} 번역` : "자막 번역")}</span>
        <ChevronDown aria-hidden className="size-3.5 shrink-0 text-fg-faint" />
      </button>
      <Sheet open={open} onOpenChange={close} title="자막 번역 언어" focusTitle returnFocus={trigger}>
        <div className="relative">
          <Search aria-hidden className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-fg-faint" />
          <input
            type="search"
            aria-label="번역 언어 검색"
            placeholder="검색"
            autoComplete="off"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            className="h-11 w-full rounded-md border border-line-strong bg-raised pr-3 pl-9 text-(length:--rm-size-body) text-fg placeholder:text-fg-faint focus-visible:border-brand focus-visible:outline-none lg:h-9"
          />
        </div>
        <ul aria-label="번역 언어 목록" className={cn("-mx-2 mt-3 max-h-[45dvh] overflow-auto border-t border-line pt-1")}>
          {showOff ? (
            <li>
              <button
                type="button"
                onClick={() => pick(null)}
                className="flex min-h-11 w-full cursor-pointer items-center justify-between rounded-md px-2 text-left text-(length:--rm-size-body) text-fg hover:bg-hover"
              >
                <span>번역 끄기</span>
                {value === null ? <Check aria-hidden className="size-4 text-brand" /> : null}
              </button>
            </li>
          ) : null}
          {matches.map(([code, name]) => (
            <li key={code}>
              <button
                type="button"
                data-lang-code={code}
                onClick={() => pick(code)}
                className="flex min-h-11 w-full cursor-pointer items-center justify-between rounded-md px-2 text-left text-(length:--rm-size-body) text-fg hover:bg-hover"
              >
                <span>{name}</span>
                {value === code ? <Check aria-hidden className="size-4 text-brand" /> : null}
              </button>
            </li>
          ))}
          {!showOff && matches.length === 0 ? <li className="px-2 py-3 text-(length:--rm-size-control) text-fg-muted">결과 없음</li> : null}
        </ul>
      </Sheet>
    </>
  );
}
