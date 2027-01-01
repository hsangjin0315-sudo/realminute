// 녹취 칸(PC 오른쪽 칸·폰의 「녹취」 단추). 시간대별 줄을 버튼으로 그리고, 누르면 그 시점부터 재생한다.
// 재생 중인 줄은 강조하고 따라간다. 사람이 직접 스크롤하면 따라가기는 꺼진다(WCAG 2.2.2).
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { TextInput } from "@astryxdesign/core/TextInput";
import { IconButton } from "@astryxdesign/core/IconButton";
import { motion, useReducedMotion } from "motion/react";
import { ChevronDown, ChevronUp, Highlighter, LocateFixed } from "lucide-react";
import { useStore } from "../../lib/store.ts";
import { fmtTimer } from "../../lib/format.ts";
import { cn } from "../../lib/cn.ts";
import { WORKING_STAGES } from "../../lib/policy.ts";
import { Button } from "../../ui/button.tsx";
import { PaneState } from "../../ui/status.tsx";
import { pastStore } from "../past/past-store.ts";
import { isMemoOnly } from "../past/audio-check.ts";
import { playFrom, playerNow, playerStore } from "./player-store.ts";
import { transcriptFailureCTA } from "./review-gate.ts";
import { setTab } from "./review-ui.ts";
import { activeSegmentIndex, alignWords, searchSegments, seekSecond, speakerLabel, transcriptRowLabel, wordProgress, type TranscriptSegment } from "./transcript.ts";
import { SpeakerMapping } from "./SpeakerMapping.tsx";
import { wsOp, wsStore } from "./workspace-store.ts";
import { isImeComposing } from "../../lib/ime.ts";

interface RowProps {
  seg: TranscriptSegment;
  index: number;
  active: boolean;
  readAlong: boolean;
  follow: boolean;
  matched: boolean;
  current: boolean;
  highlighted: boolean;
  query: string;
  onPlay: (sec: number) => void;
  onHighlight?: (index: number) => void;
  onLine: (rowEl: HTMLLIElement, top: number, bottom: number) => void;
}

/** 검색어와 같은 글자를 표시한다. */
function Highlighted({ text, query }: { text: string; query: string }) {
  const q = query.trim();
  if (!q) return <>{text}</>;
  const lower = text.toLocaleLowerCase();
  const needle = q.toLocaleLowerCase();
  const parts: React.ReactNode[] = [];
  let from = 0;
  for (let at = lower.indexOf(needle); at !== -1; at = lower.indexOf(needle, from)) {
    if (at > from) parts.push(text.slice(from, at));
    parts.push(<mark key={at} className="rounded-[3px] bg-warn-soft px-0.5 text-fg">{text.slice(at, at + needle.length)}</mark>);
    from = at + needle.length;
  }
  parts.push(text.slice(from));
  return <>{parts}</>;
}

function ReadAlongPill({ text, content, query }: { text: React.RefObject<HTMLSpanElement | null>; content: string; query: string }) {
  const [lines, setLines] = useState<{ left: number; right: number; top: number; origin: number; originRight: number }[]>([]);
  const reduce = useReducedMotion();

  useLayoutEffect(() => {
    const target = text.current;
    const parent = target?.parentElement;
    if (!target || !parent) return;
    const measure = () => {
      const outer = parent.getBoundingClientRect();
      const em = Number.parseFloat(getComputedStyle(target).fontSize);
      const pad = em * 0.16;
      setLines(Array.from(target.getClientRects(), (line) => {
        const origin = line.left - outer.left + Math.min(em * 0.5, line.width / 2);
        return {
          left: line.left - outer.left - pad,
          right: outer.right - line.right - pad,
          top: line.top - outer.top + (line.height - em * 1.3) / 2,
          origin,
          originRight: outer.width - origin,
        };
      }));
    };
    measure();
    const resize = new ResizeObserver(measure);
    resize.observe(parent);
    document.fonts.addEventListener("loadingdone", measure);
    return () => {
      resize.disconnect();
      document.fonts.removeEventListener("loadingdone", measure);
    };
  }, [text, content, query]);

  return lines.map(({ left, right, top, origin, originRight }, i) => (
    <motion.span
      key={i}
      aria-hidden="true"
      data-read-along=""
      className="pointer-events-none absolute h-[1.3em] rounded-[.34em] bg-brand/25"
      style={{ top }}
      initial={reduce ? false : { left: origin, right: originRight, opacity: 0 }}
      animate={{ left, right, opacity: 1 }}
      transition={reduce ? { duration: 0 } : {
        left: { type: "spring", stiffness: 210, damping: 26 },
        right: { type: "spring", stiffness: 520, damping: 40 },
        opacity: { type: "spring", stiffness: 300, damping: 30 },
      }}
    />
  ));
}

interface TimedBox {
  left: number;
  top: number;
  width: number;
  height: number;
}

function TimedReadAlong({ seg, text, follow, row, onLine }: {
  seg: TranscriptSegment;
  text: React.RefObject<HTMLSpanElement | null>;
  follow: boolean;
  row: React.RefObject<HTMLLIElement | null>;
  onLine: (rowEl: HTMLLIElement, top: number, bottom: number) => void;
}) {
  const reduce = useReducedMotion();
  const playing = useStore(playerStore, (p) => p.playing);
  const stored = useStore(playerStore, (p) => p.position);
  const aligned = useMemo(() => (seg.words ? alignWords(seg.text, seg.words) : null), [seg]);
  const [epoch, setEpoch] = useState(0);
  const [cover, setCover] = useState<{ full: TimedBox[]; part: TimedBox | null; line: number } | null>(null);
  const last = useRef("");
  const lastLine = useRef(-1);

  useEffect(() => { last.current = ""; lastLine.current = -1; setCover(null); }, [seg]);
  useEffect(() => { if (follow) lastLine.current = -1; }, [follow]);

  useEffect(() => {
    const host = text.current;
    const parent = host?.parentElement;
    if (!host || !parent) return;
    const bump = () => setEpoch((e) => e + 1);
    const resize = new ResizeObserver(bump);
    resize.observe(parent);
    document.fonts.addEventListener("loadingdone", bump);
    return () => {
      resize.disconnect();
      document.fonts.removeEventListener("loadingdone", bump);
    };
  }, [text, seg]);

  const paint = useCallback((now: number) => {
    if (!aligned) return;
    let pos = wordProgress(aligned, now);
    if (reduce) {
      pos = 0;
      for (const w of aligned) {
        if (now < w.start_sec) break;
        pos = now < w.end_sec ? w.start : w.end;
      }
    }
    const host = text.current;
    const parent = host?.parentElement;
    const node = host?.firstChild;
    if (!host || !parent || !(node instanceof Text)) return;
    const end = Math.max(0, Math.min(pos, node.data.length));
    const key = `${epoch}:${end}`;
    if (last.current === key) return;
    const outer = parent.getBoundingClientRect();
    const range = document.createRange();
    range.setStart(node, 0);
    range.setEnd(node, end);
    const rects = Array.from(range.getClientRects(), (r) => ({
      left: r.left - outer.left,
      top: r.top - outer.top,
      width: r.width,
      height: r.height,
    })).filter((r) => r.width > 0.5 && r.height > 0);
    last.current = key;
    if (rects.length === 0) {
      setCover(null);
      return;
    }
    setCover({ full: rects.slice(0, -1), part: rects[rects.length - 1] ?? null, line: rects.length - 1 });
  }, [aligned, reduce, epoch, text]);

  useEffect(() => {
    if (!playing) return;
    let raf = 0;
    const tick = () => {
      paint(playerNow());
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [playing, paint]);

  useEffect(() => {
    if (!playing) paint(playerNow());
  }, [playing, stored, paint]);

  useEffect(() => {
    if (!cover || !follow) return;
    if (lastLine.current === cover.line) return;
    lastLine.current = cover.line;
    const rowEl = row.current;
    const host = text.current?.parentElement;
    if (!rowEl || !host || !cover.part) return;
    const base = host.getBoundingClientRect().top - rowEl.getBoundingClientRect().top;
    onLine(rowEl, base + cover.part.top, base + cover.part.top + cover.part.height);
  }, [cover, follow, onLine, row, text]);

  if (!cover) return null;
  return (
    <>
      {cover.full.map((r, i) => (
        <span key={i} aria-hidden="true" data-read-along="" className="pointer-events-none absolute rounded-[.34em] bg-brand/25" style={{ left: r.left, top: r.top, width: r.width, height: r.height }} />
      ))}
      {cover.part ? (
        <span aria-hidden="true" data-read-along="" className="pointer-events-none absolute rounded-[.34em] bg-brand/25" style={{ left: cover.part.left, top: cover.part.top, width: cover.part.width, height: cover.part.height }} />
      ) : null}
    </>
  );
}

const Row = memo(function Row({ seg, index, active, readAlong, follow, matched, current, highlighted, query, onPlay, onHighlight, onLine }: RowProps) {
  const text = useRef<HTMLSpanElement>(null);
  const row = useRef<HTMLLIElement>(null);
  const who = speakerLabel(seg.speaker);
  const timed = useMemo(() => (seg.words && !query.trim() ? alignWords(seg.text, seg.words) : null), [seg, query]);
  return (
    <li ref={row} data-seg={index} className={cn("flex items-stretch gap-0.5", !readAlong && "[contain-intrinsic-size:auto_44px] [content-visibility:auto]")}>
      {/* astryx-allow: 녹취 줄 재생 버튼은 시간·화자·읽어주기 표시를 한 줄에 두는 기존 레이아웃을 유지한다 */}
      <button
        type="button"
        aria-current={active ? "true" : undefined}
        aria-label={transcriptRowLabel(seg)}
        data-match={matched ? (current ? "current" : "other") : undefined}
        title={`${fmtTimer(seg.start_sec)}부터 듣기`}
        onClick={() => onPlay(seekSecond(seg))}
        className={cn(
          "flex w-full gap-2 rounded-md border-l-2 border-transparent px-2.5 py-2 text-left text-(length:--rm-size-control) leading-relaxed hover:bg-hover max-sm:min-h-11",
          active && "border-brand",
          active && !readAlong && "bg-brand-soft",
          current && (!active || readAlong) && "bg-warn-soft/60",
          highlighted && "border-warn bg-warn-soft",
        )}
      >
        <span className="w-[4.25rem] shrink-0 font-mono text-(length:--rm-size-label) leading-relaxed tabular-nums text-fg-faint">{fmtTimer(seg.start_sec)}</span>
        <span className="relative min-w-0 flex-1">
          {readAlong ? (
            timed ? (
              <TimedReadAlong seg={seg} text={text} follow={follow} row={row} onLine={onLine} />
            ) : (
              <ReadAlongPill text={text} content={seg.text} query={query} />
            )
          ) : null}
          {who ? <span className="relative mr-1.5 font-medium text-fg-muted">{who}</span> : null}
          <span ref={text} className="relative text-fg"><Highlighted text={seg.text} query={query} /></span>
        </span>
      </button>
      <span className="inline-flex items-center justify-center max-sm:min-h-11 max-sm:min-w-11">
        <IconButton
          data-highlight-toggle=""
          label={highlighted ? "하이라이트 해제" : "하이라이트 표시"}
          icon={<Highlighter className="size-4" />}
          variant={highlighted ? "secondary" : "ghost"}
          aria-pressed={highlighted}
          isDisabled={!onHighlight}
          onClick={() => onHighlight?.(index)}
        />
      </span>
    </li>
  );
});

/** 비어 있는 이유를 말한다. */
function emptyReason(): string {
  const sel = pastStore.get().selected;
  const stage = wsStore().get().lastJobStage || wsStore().get().lastFetchStage;
  if (sel && isMemoOnly(sel)) return "소리 없는 녹음입니다. 녹취가 없습니다.";
  if (WORKING_STAGES.has(stage)) return "전사하는 중입니다.";
  return "아직 전사된 녹취가 없습니다.";
}

export function TranscriptPanel({ shown, className }: { shown: boolean; className?: string }) {
  const ws = useStore(wsStore());
  const op = wsOp();
  const t = ws.transcript;
  const segs = t.segments;
  const position = useStore(playerStore, (p) => p.position);
  const readAlong = useStore(playerStore, (p) => p.sid === ws.sid
    && (p.phase === "ready" || p.phase === "unseekable")
    && (p.playing || p.position > 0));
  const [follow, setFollow] = useState(true);
  const [query, setQuery] = useState("");
  const [matchPos, setMatchPos] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);
  const fixing = useRef(0);

  useEffect(() => { setFollow(true); setQuery(""); setMatchPos(0); }, [ws.sid]);

  const active = useMemo(() => activeSegmentIndex(segs, position), [segs, position]);
  const highlights = useMemo(() => new Set(t.highlights), [t.highlights]);
  const onHighlight = useCallback((index: number) => { void op.toggleTranscriptHighlight(index); }, [op]);
  const hits = useMemo(() => searchSegments(segs, query), [segs, query]);
  const currentHit = hits.length ? hits[Math.min(matchPos, hits.length - 1)] : -1;
  const hitSet = useMemo(() => new Set(hits), [hits]);

  /** 줄을 칸 안에서만 가운데 위쪽으로 가져온다(창 전체가 움직이지 않게). */
  const reveal = useCallback((i: number, block: "start" | "center" = "center") => {
    const box = listRef.current;
    const row = box?.querySelector<HTMLElement>(`[data-seg="${i}"]`);
    if (!box || !row || box.clientHeight === 0) return;
    const top = block === "center" ? row.offsetTop - box.clientHeight / 3 : row.offsetTop - 8;
    fixing.current = Date.now();
    box.scrollTo({ top: Math.max(0, top), behavior: "instant" });
  }, []);

  const revealLine = useCallback((rowEl: HTMLLIElement, top: number, bottom: number) => {
    const box = listRef.current;
    if (!box || box.clientHeight === 0) return;
    const rowTop = rowEl.offsetTop;
    const lineTop = rowTop + top;
    const lineBottom = rowTop + bottom;
    const pad = 56;
    const viewTop = box.scrollTop;
    const viewBottom = viewTop + box.clientHeight;
    if (lineTop < viewTop + pad) {
      box.scrollTo({ top: Math.max(0, lineTop - box.clientHeight / 3), behavior: "instant" });
    } else if (lineBottom > viewBottom - pad) {
      box.scrollTo({ top: Math.max(0, lineBottom - (box.clientHeight * 2) / 3), behavior: "instant" });
    }
  }, []);

  useEffect(() => {
    if (follow && shown && active >= 0) reveal(active);
  }, [active, follow, shown, reveal, t.status]);

  useEffect(() => { setMatchPos(0); }, [query]);
  useEffect(() => {
    if (currentHit >= 0) { setFollow(false); reveal(currentHit); }
  }, [currentHit, reveal]);

  // 사람이 직접 스크롤하면 따라가기를 끄고, 진행 중이던 자동 스크롤 동작도 멈춘다(WCAG 2.2.2).
  const stopFollow = useCallback(() => {
    setFollow(false);
    const box = listRef.current;
    if (box) box.scrollTo({ top: box.scrollTop, behavior: "instant" });
  }, []);
  const jumpToCurrent = () => {
    setFollow(true);
    if (active >= 0) reveal(active);
  };
  const onPlay = useCallback((sec: number) => playFrom(sec), []);
  const step = (d: number) => {
    if (!hits.length) return;
    setMatchPos((i) => (i + d + hits.length) % hits.length);
  };

  return (
    <section aria-label="녹취" className={cn("flex min-h-0 flex-col", className)}>
      {t.status === "ready" ? (
        <SpeakerMapping sid={ws.sid} segments={segs} onApplied={() => void op.loadTranscript()} />
      ) : null}
      {t.status === "ready" && t.error ? (
        <PaneState kind="error" onRetry={() => void op.loadTranscript()}>{t.error}</PaneState>
      ) : null}
      {t.status === "ready" ? (
        <div className="astryx-workspace flex flex-wrap items-center gap-2 border-b border-line px-3 py-2">
          <div className="min-w-0 flex-1 basis-40">
            <TextInput
              type="search"
              label="녹취에서 찾기"
              isLabelHidden
              value={query}
              onChange={(v) => setQuery(v)}
              placeholder="녹취에서 찾기"
              hasClear
              startIcon="search"
              enterKeyHint="search"
              onKeyDown={(e) => {
                if (e.key !== "Enter") return;
                e.preventDefault();
                if (isImeComposing(e)) return;
                step(e.shiftKey ? -1 : 1);
              }}
            />
          </div>
          {query.trim() ? (
            <div className="flex items-center gap-1">
              <span role="status" className="min-w-12 text-center text-(length:--rm-size-label) tabular-nums text-fg-muted">
                {hits.length ? `${Math.min(matchPos, hits.length - 1) + 1}/${hits.length}` : "없음"}
              </span>
              <span className="inline-flex items-center justify-center max-sm:min-h-11 max-sm:min-w-11">
                <IconButton label="이전 결과" icon={<ChevronUp className="size-4" />} variant="ghost" isDisabled={!hits.length} onClick={() => step(-1)} />
              </span>
              <span className="inline-flex items-center justify-center max-sm:min-h-11 max-sm:min-w-11">
                <IconButton label="다음 결과" icon={<ChevronDown className="size-4" />} variant="ghost" isDisabled={!hits.length} onClick={() => step(1)} />
              </span>
            </div>
          ) : null}
          <div className="ml-auto flex items-center gap-1.5">
            <Button
              variant={follow ? "secondary" : "ghost"}
              size="md"
              className="max-sm:h-11"
              aria-pressed={follow}
              title="재생하는 줄을 따라 화면이 움직입니다. 직접 스크롤하면 꺼집니다."
              onClick={() => (follow ? setFollow(false) : jumpToCurrent())}
            >
              따라가기 {follow ? "켜짐" : "꺼짐"}
            </Button>
            <Button variant="ghost" size="md" className="max-sm:h-11" disabled={active < 0} onClick={jumpToCurrent}>
              <LocateFixed />현재 위치로
            </Button>
          </div>
        </div>
      ) : null}
      {t.status === "ready" ? (
        <div
          ref={listRef}
          tabIndex={0}
          aria-label="녹취 줄 목록"
          onWheel={stopFollow}
          onTouchMove={stopFollow}
          onPointerDown={(e) => { if (e.target === e.currentTarget) stopFollow(); }}
          onKeyDown={(e) => { if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End"].includes(e.key) && e.target === e.currentTarget) stopFollow(); }}
          className="relative min-h-0 flex-1 overflow-y-auto px-2 py-2"
        >
          <ol className="flex flex-col gap-0.5">
            {segs.map((seg, i) => (
              <Row
                key={`${seg.start_sec}-${i}`}
                seg={seg}
                index={i}
                active={i === active}
                readAlong={shown && readAlong && i === active}
                follow={follow}
                matched={hitSet.has(i)}
                current={i === currentHit}
                highlighted={highlights.has(i)}
                query={query}
                onPlay={onPlay}
                onHighlight={t.error ? undefined : onHighlight}
                onLine={revealLine}
              />
            ))}
          </ol>
        </div>
      ) : (
        <div className="flex flex-1 flex-col">
          {t.status === "loading" || t.status === "idle" ? (
            <PaneState kind="loading">녹취를 불러오는 중입니다.</PaneState>
          ) : t.status === "error" ? (
            <PaneState kind="error" onRetry={() => void op.loadTranscript()}>{`녹취를 불러오지 못했습니다. ${t.error}`}</PaneState>
          ) : (() => {
            const cta = ws.recovery?.action === "review_resume"
              ? null : transcriptFailureCTA(ws.recovery?.phase, ws.recoveryLine, ws.recovery);
            return (
              <PaneState kind="empty" onRetry={cta?.showDocRetry ? () => setTab("doc") : undefined} retryLabel="회의록 탭에서 다시 작성">
                {emptyReason()}{cta ? ` ${cta.line}` : ""}
              </PaneState>
            );
          })()}
        </div>
      )}
    </section>
  );
}
