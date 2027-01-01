// 대화 언어 고르기. 칸에는 고른 언어만 짧은 칩으로 보이고, 누르면 시트(PC는 대화상자)가 열린다:
// 위에 검색, 그 아래 「선택됨」(누르면 뺀다), 그 아래 나머지 언어 목록(누르면 선택됨으로 올라간다).
// 값은 예전 그대로 「ko-uz」 형식이다(normalizeSpeechLanguage). 마지막 한 언어는 뺄 수 없다.
import { useRef, useState } from "react";
import { Check, ChevronDown, Search, X } from "lucide-react";
import { cn } from "../lib/cn.ts";
import { languageChips, splitLanguages, toggleLanguage } from "../lib/speech-lang-pick.ts";
import { Button } from "./button.tsx";
import { Sheet } from "./sheet.tsx";

export function SpeechLanguagePicker({ id, value, onChange, disabled = false, labelledBy, compact = false }: {
  id: string; value: string; onChange: (value: string) => void; disabled?: boolean; labelledBy?: string; compact?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const [query, setQuery] = useState("");
  const chips = languageChips(value);
  const { selected, rest } = splitLanguages(value, query);
  const close = (o: boolean) => { setOpen(o); if (!o) setQuery(""); };
  return (
    <>
      <button
        type="button"
        ref={trigger}
        id={id}
        aria-labelledby={labelledBy}
        aria-haspopup="dialog"
        disabled={disabled}
        onClick={() => setOpen(true)}
        className={cn(
          "flex w-full min-w-0 cursor-pointer items-center gap-1.5 rounded-md border border-transparent py-1 text-left text-(length:--rm-size-control) text-fg hover:bg-hover disabled:cursor-not-allowed disabled:opacity-50 max-sm:min-h-11",
          compact ? "min-h-11 px-1" : "min-h-8 px-2.5",
        )}
      >
        {compact ? (
          <span className="min-w-0 flex-1 truncate" title={chips.join(", ")}>{chips.join(", ")}</span>
        ) : (
          <span className="flex min-w-0 flex-1 flex-wrap gap-1">
            {chips.map((name) => (
              <span key={name} className="rounded-full bg-hover px-2.5 py-0.5 text-(length:--rm-size-label)">{name}</span>
            ))}
          </span>
        )}
        <ChevronDown aria-hidden className="size-3.5 shrink-0 text-fg-faint" />
      </button>
      <Sheet
        open={open}
        onOpenChange={close}
        title="대화 언어"
        focusTitle
        returnFocus={trigger}
        footer={<Button variant="primary" className="h-11 flex-1 lg:h-8" onClick={() => close(false)}>완료</Button>}
      >
        <div className="relative">
          <Search aria-hidden className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-fg-faint" />
          <input
            type="search"
            aria-label="언어 검색"
            placeholder="검색"
            autoComplete="off"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            className="h-11 w-full rounded-md border border-line-strong bg-raised pr-3 pl-9 text-(length:--rm-size-body) text-fg placeholder:text-fg-faint focus-visible:border-brand focus-visible:outline-none lg:h-9"
          />
        </div>
        <h3 className="mt-4 mb-1.5 text-(length:--rm-size-label) font-medium text-fg-muted">선택됨</h3>
        <ul aria-label="선택된 언어" className="flex flex-wrap gap-2">
          {selected.map(([code, name]) => (
            <li key={code}>
              <button
                type="button"
                aria-label={`${name} 빼기`}
                disabled={selected.length === 1}
                onClick={() => onChange(toggleLanguage(value, code))}
                className="inline-flex h-9 cursor-pointer items-center gap-1.5 rounded-full bg-inverse px-3 text-(length:--rm-size-control) text-inverse-fg disabled:cursor-default"
              >
                {name}
                {selected.length > 1 ? <X aria-hidden className="size-3.5" /> : <Check aria-hidden className="size-3.5" />}
              </button>
            </li>
          ))}
        </ul>
        <ul aria-label="언어 목록" className={cn("-mx-2 mt-3 max-h-[40dvh] overflow-auto border-t border-line pt-1")}>
          {rest.map(([code, name]) => (
            <li key={code}>
              <button
                type="button"
                onClick={() => onChange(toggleLanguage(value, code))}
                className="flex min-h-11 w-full cursor-pointer items-center rounded-md px-2 text-left text-(length:--rm-size-body) text-fg hover:bg-hover"
              >
                {name}
              </button>
            </li>
          ))}
          {rest.length === 0 ? <li className="px-2 py-3 text-(length:--rm-size-control) text-fg-muted">결과 없음</li> : null}
        </ul>
      </Sheet>
    </>
  );
}
