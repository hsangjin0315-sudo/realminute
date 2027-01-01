/*!
 * The rotate-ccw and rotate-cw icon paths in Skip10 are copied from Lucide 1.49.0.
 * https://github.com/lucide-icons/lucide
 *
 * ISC License
 *
 * Copyright (c) 2026 Lucide Icons and Contributors
 *
 * Permission to use, copy, modify, and/or distribute this software for any
 * purpose with or without fee is hereby granted, provided that the above
 * copyright notice and this permission notice appear in all copies.
 *
 * THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
 * WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
 * MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
 * ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
 * WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
 * ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
 * OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
 */
// 아래에 붙어 있는 재생 막대(PC·폰 공통). 상태는 player-store가 갖고, 여기서는 그리기만 한다.
// 상태: 불러오는 중 · 재생 가능 · 받는 중 · 이동 불가(길이 모름) · 재생 실패 · 음성 없음.
import { useEffect, useState } from "react";
import { IconButton } from "@astryxdesign/core/IconButton";
import { Selector } from "@astryxdesign/core/Selector";
import { Pause, Play, Download, Volume2, VolumeX } from "lucide-react";
import { useStore } from "../../lib/store.ts";
import { fmtShort } from "../../lib/format.ts";
import { Button, buttonClass } from "../../ui/button.tsx";
import { ProgressRing } from "../../ui/status.tsx";
import { PLAYBACK_RATES, rateLabel, sliderValueText } from "./player-core.ts";
import { audioUrl, playerActive, playerStore, retryPlayer, seekTo, setRate, skipBy, toggleMute, togglePlay } from "./player-store.ts";

/** 글을 쓰는 곳(입력칸·편집기·선택 상자)이나 자기 키 동작이 있는 부품에서는 스페이스를 재생에 쓰지 않는다. */
export function spaceBelongsToTarget(t: EventTarget | null): boolean {
  if (!(t instanceof HTMLElement)) return false;
  if (t.isContentEditable) return true;
  // 녹취 줄·시각 칩은 방금 눌러 포커스가 남기 쉽다: 스페이스는 그 줄을 다시 누르는 게 아니라 재생·일시정지다.
  if (t.closest("[data-seg], .ts-chip")) return false;
  if (t.closest("input, textarea, select, button, a[href], summary, [contenteditable=''], [contenteditable='true']")) return true;
  return !!t.closest("[role='menuitem'], [role='radio'], [role='slider'], [role='tab'], [role='checkbox'], [role='option'], [role='dialog']");
}

function useSpaceToggle(enabled: boolean) {
  useEffect(() => {
    if (!enabled) return;
    let handled = false;
    const onKey = (e: KeyboardEvent) => {
      if (e.code !== "Space" || e.repeat || e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
      if (spaceBelongsToTarget(e.target) || !playerActive()) return;
      // 열린 대화상자·메뉴가 있으면 건드리지 않는다.
      if (document.querySelector("[role='dialog'], [role='menu']")) return;
      e.preventDefault();
      handled = true;
      togglePlay();
    };
    // 버튼은 스페이스를 뗄 때 눌림으로 처리되므로, 우리가 쓴 스페이스는 뗄 때도 막는다.
    const onUp = (e: KeyboardEvent) => {
      if (e.code === "Space" && handled) { handled = false; e.preventDefault(); }
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("keyup", onUp);
    return () => { document.removeEventListener("keydown", onKey); document.removeEventListener("keyup", onUp); };
  }, [enabled]);
}

/** 돌림 화살표 안에 10을 넣은 아이콘(lucide의 rotate 경로 + 글자 10). */
function Skip10({ dir }: { dir: "back" | "fwd" }) {
  return (
    <svg aria-hidden viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" className="!size-6">
      {dir === "back" ? (
        <><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" /><path d="M3 3v5h5" /></>
      ) : (
        <><path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" /><path d="M21 3v5h-5" /></>
      )}
      <text x="12" y="15.4" textAnchor="middle" fontSize="8" fontWeight="700" fill="currentColor" stroke="none">10</text>
    </svg>
  );
}

export function AudioBar({ sid, active, hintTotal = 0 }: { sid: string; active: boolean; hintTotal?: number }) {
  const p = useStore(playerStore);
  useSpaceToggle(active);
  // 막대를 끄는 동안(끌고 있는 동안)에는 화면 값을 따로 들고 있다가 손을 뗄 때 옮긴다.
  const [drag, setDrag] = useState<number | null>(null);
  const loading = p.phase === "loading";
  const failed = p.phase === "error";
  const missing = p.phase === "missing";
  const seekable = p.phase === "ready";
  const total = p.duration > 0 ? p.duration : null;
  const shown = drag ?? p.position;
  const spokenTotal = total ?? undefined;

  if (missing) {
    return (
      <div role="region" aria-label="재생기" className="flex items-center gap-2 border-t border-line bg-canvas px-4 py-2.5 text-(length:--rm-size-control) text-fg-muted">
        <p role="status">{p.error}</p>
      </div>
    );
  }

  return (
    <div role="region" aria-label="재생기" className="border-t border-line bg-canvas px-3 py-2 sm:px-4">
      {failed ? (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <p role="alert" className="min-w-0 basis-full text-(length:--rm-size-control) text-fg sm:basis-0 sm:flex-1">
            {`음성을 재생하지 못했습니다. ${p.error}`}
          </p>
          <div className="flex shrink-0 flex-wrap items-center gap-2">
            <Button variant="secondary" size="sm" className="max-sm:h-11" onClick={retryPlayer}>다시 불러오기</Button>
            <a
              href={audioUrl(sid)}
              download
              className={buttonClass({ variant: "secondary", size: "sm", className: "max-sm:h-11" })}
            >
              <Download />녹음 내려받기
            </a>
          </div>
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 sm:flex-nowrap sm:gap-x-3">
          <div role="group" aria-label="앞뒤 10초와 재생" className="flex shrink-0 items-center gap-1">
            <span className="inline-flex items-center justify-center max-sm:min-h-11 max-sm:min-w-11">
              <IconButton label="10초 뒤로" icon={<Skip10 dir="back" />} variant="ghost" tooltip="10초 뒤로" isDisabled={!seekable} onClick={() => skipBy(-10)} />
            </span>
            <span className="inline-flex items-center justify-center max-sm:min-h-11 max-sm:min-w-11">
              <IconButton
                label={loading ? "음성을 불러오는 중" : p.playing ? "일시정지" : "재생"}
                icon={loading ? <ProgressRing mode="spin" className="[&_circle]:stroke-inverse-fg/35 [&_circle:last-child]:stroke-inverse-fg" /> : p.playing ? <Pause className="size-4" /> : <Play className="size-4" />}
                variant="primary"
                className="rm-play-circle"
                aria-busy={loading}
                onClick={togglePlay}
              />
            </span>
            <span className="inline-flex items-center justify-center max-sm:min-h-11 max-sm:min-w-11">
              <IconButton label="10초 앞으로" icon={<Skip10 dir="fwd" />} variant="ghost" tooltip="10초 앞으로" isDisabled={!seekable} onClick={() => skipBy(10)} />
            </span>
          </div>
          <div className="ml-auto flex shrink-0 items-center gap-1 sm:ml-0">
            <span className="inline-flex items-center justify-center max-sm:min-h-11 max-sm:min-w-11">
              <IconButton
                label={p.muted ? "음소거 해제" : "음소거"}
                icon={p.muted ? <VolumeX className="size-4" /> : <Volume2 className="size-4" />}
                variant="ghost"
                tooltip={p.muted ? "음소거 해제" : "음소거"}
                isDisabled={p.phase === "idle" || p.phase === "missing"}
                onClick={toggleMute}
              />
            </span>
            <Selector
              label="재생 속도"
              isLabelHidden
              variant="secondary"
              size="sm"
              value={String(p.rate)}
              onChange={(v) => { if (v != null) setRate(Number(v)); }}
              options={PLAYBACK_RATES.map((r) => ({ value: String(r), label: rateLabel(r) }))}
            />
          </div>
          <div className="order-last flex min-w-0 basis-full items-center gap-2 sm:order-none sm:basis-auto sm:flex-1">
            <span className="w-11 shrink-0 text-right font-mono text-(length:--rm-size-label) tabular-nums text-fg-muted">{fmtShort(shown)}</span>
            <input
              type="range"
              aria-label="재생 위치"
              aria-valuetext={sliderValueText(shown, spokenTotal ?? null)}
              className="h-6 min-w-0 flex-1 cursor-pointer accent-[var(--c-brand)] disabled:cursor-not-allowed disabled:opacity-40"
              min={0}
              max={total ?? 1}
              step={1}
              value={total ? Math.min(shown, total) : 0}
              disabled={!seekable}
              onChange={(e) => setDrag(Number(e.target.value))}
              onPointerUp={() => { if (drag !== null) { seekTo(drag); setDrag(null); } }}
              onKeyUp={() => { if (drag !== null) { seekTo(drag); setDrag(null); } }}
              onBlur={() => { if (drag !== null) { seekTo(drag); setDrag(null); } }}
            />
            <span className="w-11 shrink-0 font-mono text-(length:--rm-size-label) tabular-nums text-fg-muted">{total ? fmtShort(total) : hintTotal > 0 ? fmtShort(hintTotal) : "--:--"}</span>
          </div>
        </div>
      )}
      <p role="status" aria-live="polite" className="empty:hidden mt-1 text-(length:--rm-size-label) leading-snug text-fg-muted">
        {failed ? "" : p.buffering ? "음성을 받는 중입니다." : p.phase === "unseekable" && !p.note ? (p.preparing ? "재생용 파일을 준비하는 중입니다. 준비되면 막대로 옮길 수 있습니다." : "이 녹음은 길이 정보가 없어 막대로 옮길 수 없습니다. 재생은 됩니다.") : p.note}
      </p>
    </div>
  );
}
