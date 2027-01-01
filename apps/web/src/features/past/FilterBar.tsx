import { Search, SlidersHorizontal, X } from "lucide-react";
import { useCallback, useId, useRef } from "react";
import { OverflowList } from "@astryxdesign/core/OverflowList";
import { useStore } from "../../lib/store.ts";
import { WIKI_FEATURES } from "../../lib/config.ts";
import { Button } from "../../ui/button.tsx";
import { NoticeRetry } from "../../ui/status.tsx";
import { Field, Input, Select } from "../../ui/field.tsx";
import { Popover, PopoverContent, PopoverTrigger } from "../../ui/overlay.tsx";
import {
  DEFAULT_FILTERS,
  pastStore,
  refreshFacets,
  refreshSessions,
  resetFilters,
  setFilter,
  setQuery,
  type PastFilters,
} from "./past-store.ts";
import { TRASH_STATUS_LABEL } from "./trash-copy.ts";
import { isImeComposing } from "../../lib/ime.ts";

const KIND_OPTIONS: [string, string][] = [["all", "전체"], ["project", "사업 회의"], ["ops", "운영회의"]];
const SINCE_OPTIONS: [string, string][] = [["", "전체"], ["30", "최근 30일"], ["180", "최근 180일"]];
const SORT_OPTIONS: [string, string][] = [["date_desc", "최신 회의일"], ["date_asc", "오래된 회의일"], ["created_desc", "최근 생성순"]];
const STATUS_OPTIONS: [string, string][] = [
  ["all", "전체"], ["active", "진행 중"], ["awaiting", "답변 필요"],
  ["done", "작성 완료"], ["failed", "문제 발생"], ["deleted", TRASH_STATUS_LABEL],
];
const WIKI_OPTIONS: [string, string][] = [
  ["all", "전체"], ["done", "반영됨"], ["working", "반영 중"], ["needs", "확인 필요"], ["none", "미반영"],
];

const labelOf = (options: [string, string][], value: string) =>
  options.find(([v]) => v === value)?.[1] ?? value;

type FilterChip = { key: keyof PastFilters; label: string };

function HiddenChipsPopover({ hiddenChips, headingId, listRef, onClear, onResetAll }: {
  hiddenChips: FilterChip[];
  headingId: string;
  listRef: React.RefObject<HTMLDivElement | null>;
  onClear: (key: keyof PastFilters, index: number) => void;
  onResetAll: () => void;
}) {
  return (
    <Popover>
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label={`숨겨진 필터 ${hiddenChips.length}개 보기`}
          title={`숨겨진 필터 ${hiddenChips.length}개`}
          className="inline-flex h-6 shrink-0 cursor-pointer items-center rounded-sm border border-line bg-surface px-2 text-(length:--rm-size-label) font-medium tabular-nums text-fg hover:bg-hover max-sm:h-11 max-sm:px-3 pointer-coarse:min-h-11"
        >
          +{hiddenChips.length}
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" aria-labelledby={headingId} className="w-72 max-w-[calc(100vw-2rem)] p-2">
        <p id={headingId} className="px-2 pb-1 text-(length:--rm-size-small) font-medium text-fg-faint">숨겨진 필터 {hiddenChips.length}개</p>
        <div ref={listRef} className="flex flex-col gap-1">
          {hiddenChips.map((c, index) => (
            <button
              key={`${c.key}:${c.label}`}
              type="button"
              aria-label={`${c.label} 지우기`}
              className="flex min-h-8 w-full cursor-pointer items-center justify-between gap-2 rounded-sm px-2 py-1.5 text-left text-(length:--rm-size-label) leading-snug text-fg hover:bg-hover max-sm:min-h-11 pointer-coarse:min-h-11"
              onClick={() => onClear(c.key, index)}
            >
              <span className="min-w-0 flex-1 break-words">{c.label}</span><X aria-hidden className="size-3.5 shrink-0 text-fg-muted" />
            </button>
          ))}
        </div>
        <hr className="my-1.5 border-line" />
        <Button variant="ghost" size="sm" className="w-full justify-start max-sm:h-11 pointer-coarse:min-h-11" onClick={onResetAll}>필터 초기화</Button>
      </PopoverContent>
    </Popover>
  );
}

export function FilterBar() {
  const headingId = useId();
  const overflowHeadingId = useId();
  const chipRowRef = useRef<HTMLDivElement | null>(null);
  const hiddenListRef = useRef<HTMLDivElement | null>(null);
  const filterBtnRef = useRef<HTMLButtonElement | null>(null);
  const filterHeadingRef = useRef<HTMLHeadingElement>(null);
  const openedFilterByPointer = useRef(false);
  const { filters, projectFacets, participantFacets, facetError } = useStore(pastStore);
  const f = filters;

  const FIELDS: { id: string; label: string; k: keyof PastFilters; opts?: [string, string][]; facets?: "project" | "participant"; hide?: boolean }[] = [
    { id: "mtg-kind-filter", label: "구분", k: "kind", opts: KIND_OPTIONS },
    { id: "mtg-project-filter", label: "사업", k: "project", facets: "project" },
    { id: "mtg-participant-filter", label: "참석자", k: "participant", facets: "participant" },
    { id: "mtg-since", label: "기간", k: "sinceDays", opts: SINCE_OPTIONS },
    { id: "mtg-status-filter", label: "상태", k: "status", opts: STATUS_OPTIONS },
    { id: "mtg-wiki-filter", label: "위키 반영", k: "wiki", opts: WIKI_OPTIONS, hide: !WIKI_FEATURES },
  ];
  const facetOf = (which: "project" | "participant") => (which === "project" ? projectFacets : participantFacets);

  const chips: FilterChip[] = [];
  if (f.q.trim()) chips.push({ key: "q", label: `검색: ${f.q.trim()}` });
  if (f.kind !== "all") chips.push({ key: "kind", label: `구분: ${labelOf(KIND_OPTIONS, f.kind)}` });
  if (f.project) {
    chips.push({ key: "project", label: `사업: ${projectFacets.find((p) => p.value === f.project)?.label ?? f.project}` });
  }
  if (f.participant) {
    chips.push({ key: "participant", label: `참석자: ${participantFacets.find((p) => p.value === f.participant)?.label ?? f.participant}` });
  }
  if (f.sinceDays) chips.push({ key: "sinceDays", label: `기간: ${labelOf(SINCE_OPTIONS, f.sinceDays)}` });
  if (f.status !== "all") chips.push({ key: "status", label: `상태: ${labelOf(STATUS_OPTIONS, f.status)}` });
  if (WIKI_FEATURES && f.wiki !== "all") chips.push({ key: "wiki", label: `위키: ${labelOf(WIKI_OPTIONS, f.wiki)}` });

  const clearChip = (key: keyof PastFilters) => setFilter(key, DEFAULT_FILTERS[key]);

  const handleOverflowChange = useCallback(() => {}, []);

  const focusFirstVisibleChip = () => {
    const buttons = Array.from(
      chipRowRef.current?.querySelectorAll<HTMLButtonElement>('button[aria-label$=" 지우기"]') ?? [],
    ).filter((b) => !b.closest("[inert]"));
    if (buttons.length > 0) buttons[0].focus();
    else filterBtnRef.current?.focus();
  };

  const handleClearVisible = (key: keyof PastFilters, index: number) => {
    clearChip(key);
    requestAnimationFrame(() => {
      if (document.activeElement && document.activeElement !== document.body) return;
      const buttons = Array.from(
        chipRowRef.current?.querySelectorAll<HTMLButtonElement>('button[aria-label$=" 지우기"]') ?? [],
      ).filter((b) => !b.closest("[inert]"));
      const target = buttons[Math.min(index, buttons.length - 1)];
      if (target) target.focus();
      else filterBtnRef.current?.focus();
    });
  };

  const handleResetAll = () => {
    resetFilters();
    filterBtnRef.current?.focus();
  };

  return (
    <div className="flex flex-col gap-2 border-b border-line p-3" role="search" aria-label="회의 찾기">
      <div className="relative">
        <Search aria-hidden className="absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-fg-faint" />
        <Input
          type="search"
          id="mtg-q"
          className="pl-8"
          maxLength={200}
          placeholder="회의명·사업명·참석자로 찾기"
          aria-label="검색(회의명·사업명·참석자)"
          autoComplete="off"
          value={f.q}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              if (isImeComposing(e)) return;
              void refreshSessions(true);
            }
          }}
        />
      </div>
      <div className="flex items-center gap-2">
        <Popover>
          <PopoverTrigger asChild>
            <Button
              ref={filterBtnRef}
              variant="secondary"
              size="sm"
              onClickCapture={(event) => { openedFilterByPointer.current = event.detail > 0; }}
            ><SlidersHorizontal />필터
              {chips.length > 0 ? (
                <span className="rounded-sm bg-inverse px-1 text-(length:--rm-size-small) text-inverse-fg tabular-nums">{chips.length}</span>
              ) : null}
            </Button>
          </PopoverTrigger>
          <PopoverContent
            aria-labelledby={headingId}
            className="grid gap-3"
            onOpenAutoFocus={(event) => {
              if (!openedFilterByPointer.current || !filterHeadingRef.current) return;
              event.preventDefault();
              filterHeadingRef.current.focus({ preventScroll: true });
            }}
          >
            <h2 ref={filterHeadingRef} id={headingId} tabIndex={-1} className="text-(length:--rm-size-control) font-medium text-fg-muted outline-none">필터</h2>
            {FIELDS.filter((fd) => !fd.hide).map((fd) => (
              <Field key={fd.id} label={fd.label} htmlFor={fd.id}>
                <Select id={fd.id} value={f[fd.k]} onChange={(e) => setFilter(fd.k, e.target.value)}>
                  {fd.facets ? (
                    <>
                      <option value="">전체</option>
                      {facetOf(fd.facets).map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
                    </>
                  ) : (
                    (fd.opts ?? []).map(([v, label]) => <option key={v} value={v}>{label}</option>)
                  )}
                </Select>
              </Field>
            ))}
            <div>
              <Button variant="ghost" size="sm" onClick={resetFilters}>필터 초기화</Button>
            </div>
          </PopoverContent>
        </Popover>
        <Select
          quiet
          id="mtg-sort-filter"
          aria-label="정렬"
          className="ml-auto w-36"
          value={f.sort}
          onChange={(e) => setFilter("sort", e.target.value)}
        >
          {SORT_OPTIONS.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
        </Select>
      </div>
      {chips.length > 0 ? (
        <div ref={chipRowRef} className="astryx-workspace min-w-0">
          <OverflowList
            gap={1.5}
            minVisibleItems={1}
            className="w-full items-center"
            onOverflowChange={handleOverflowChange}
            overflowRenderer={(overflowItems) => {
              const hiddenChips = overflowItems.map(({ index }) => chips[index]).filter((c): c is FilterChip => Boolean(c));
              if (hiddenChips.length === 0) return null;
              return (
                <HiddenChipsPopover
                  hiddenChips={hiddenChips}
                  headingId={overflowHeadingId}
                  listRef={hiddenListRef}
                  onClear={(key, index) => {
                    clearChip(key);
                    requestAnimationFrame(() => {
                      const buttons = hiddenListRef.current?.querySelectorAll<HTMLButtonElement>('button[aria-label$=" 지우기"]');
                      const target = buttons && buttons.length > 0 ? buttons[Math.min(index, buttons.length - 1)] : null;
                      if (target?.isConnected) target.focus();
                      else focusFirstVisibleChip();
                    });
                  }}
                  onResetAll={handleResetAll}
                />
              );
            }}
          >
            {chips.map((c, index) => (
              <button
                key={`${c.key}:${c.label}`}
                type="button"
                aria-label={`${c.label} 지우기`}
                title={c.label}
                className="inline-flex h-6 max-w-[13.5rem] shrink-0 cursor-pointer items-center gap-1 rounded-sm bg-hover px-2 text-(length:--rm-size-label) text-fg-muted hover:text-fg max-sm:h-11 max-sm:px-3 pointer-coarse:min-h-11"
                onClick={() => handleClearVisible(c.key, index)}
              >
                <span className="truncate">{c.label}</span><X aria-hidden className="size-3 shrink-0" />
              </button>
            ))}
          </OverflowList>
        </div>
      ) : null}
      {facetError ? (
        <p role="alert" className="text-(length:--rm-size-label) leading-snug text-fg-muted">{facetError} <NoticeRetry onRetry={() => void refreshFacets()}>다시 불러오기</NoticeRetry></p>
      ) : null}
    </div>
  );
}
