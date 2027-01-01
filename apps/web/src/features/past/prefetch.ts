// 지난 회의 목록 행에 마우스를 올리거나 키보드로 닿았을 때 상세·회의록을 미리 읽어 두는 메모리 캐시.
// 읽기(GET)만 쓰고 실패는 조용히 넘긴다. 미리 읽은 값은 화면을 빨리 채우는 용도이며,
// 상세를 열 때는 언제나 뒤에서 새로 읽어 바로잡는다.
import { getJSON, q } from "../../lib/api.ts";
import { Limiter, TtlCache } from "../../lib/swr-cache.ts";
import { bucketOf } from "../../lib/policy.ts";
import { liveNoteRevision } from "../../lib/live.ts";
import { noteDeletionEpoch } from "../note/note-store.ts";
import type { Session } from "../../types.ts";

export const DETAIL_TTL_MS = 30_000;
export const DETAIL_MAX_ENTRIES = 20;
export const HOVER_DELAY_MS = 150;
const TOUCH_PREFETCH_ROWS = 3;

export interface DocPrefetch {
  html: string;
  issuer: string;
  version: number | null;
}

export const detailCache = new TtlCache<Session>(DETAIL_TTL_MS, DETAIL_MAX_ENTRIES);
// Detail reads that started before a local save must not undo its acknowledgment.
const savedDetailEpochs = new Map<string, number>();
export const savedDetailEpoch = (sid: string) => savedDetailEpochs.get(sid) ?? 0;
export function markDetailSaved(sid: string): void {
  savedDetailEpochs.set(sid, savedDetailEpoch(sid) + 1);
}

/** All asynchronous detail publishers share the save and lifecycle boundaries. */
export function detailReadCurrent(sid: string): () => boolean {
  const saved = savedDetailEpoch(sid);
  const deletion = noteDeletionEpoch(sid);
  const revision = liveNoteRevision(sid);
  return () => savedDetailEpoch(sid) === saved && noteDeletionEpoch(sid) === deletion && liveNoteRevision(sid) === revision;
}
export const docCache = new TtlCache<DocPrefetch>(DETAIL_TTL_MS, DETAIL_MAX_ENTRIES);
const limiter = new Limiter(2, 6);
const inflight = new Set<string>();

/** 미리 읽을 만한 행인가: 삭제된(휴지통) 행은 제외. */
export function prefetchable(s: Session): boolean {
  return bucketOf(s) !== "deleted";
}

function schedule(key: string, run: () => Promise<void>): void {
  if (inflight.has(key)) return;
  inflight.add(key);
  limiter.schedule(() => run().finally(() => inflight.delete(key)));
}

export function prefetchSession(row: Session): void {
  if (!prefetchable(row)) return;
  const sid = row.session_id;
  if (!detailCache.get(sid)) {
    schedule(`d:${sid}`, async () => {
      const current = detailReadCurrent(sid);
      const data = await getJSON<{ session?: Session }>(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
      if (data?.session && current()) detailCache.set(sid, data.session);
    });
  }
  // 작업공간이 열 때 읽는 회의록 HTML(GET, 읽기 전용). 녹음 중이거나 회의록이 아직 없으면 건너뛴다.
  if (row.minutes_current_version && row.status !== "recording" && !docCache.get(sid)) {
    schedule(`m:${sid}`, async () => {
      const data = await getJSON<Record<string, unknown>>(
        `/api/meetings/minutes/html?${q({ session_id: sid, version: "current", variant: "main" })}`,
      );
      if (data.html === undefined) return;
      docCache.set(sid, {
        html: String(data.html),
        issuer: typeof data.issuer === "string" ? data.issuer : "",
        version: typeof data.version === "number" ? data.version : null,
      });
    });
  }
}

/** 행 위에 머문 시간이 HOVER_DELAY_MS를 넘기면 미리 읽는다. 돌려준 함수를 부르면 취소. */
export function prefetchAfterDwell(row: Session): () => void {
  if (!prefetchable(row)) return () => {};
  const t = window.setTimeout(() => prefetchSession(row), HOVER_DELAY_MS);
  return () => window.clearTimeout(t);
}

/** 터치 기기(호버 없음)에서는 한가할 때 맨 위 몇 줄만 미리 읽는다. 돌려준 함수를 부르면 취소. */
export function prefetchTopRowsWhenIdle(rows: Session[]): () => void {
  if (typeof window === "undefined" || !window.matchMedia?.("(hover: none)").matches) return () => {};
  const targets = rows.filter(prefetchable).slice(0, TOUCH_PREFETCH_ROWS);
  if (!targets.length) return () => {};
  const run = () => targets.forEach(prefetchSession);
  const w = window as Window & {
    requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
    cancelIdleCallback?: (id: number) => void;
  };
  if (w.requestIdleCallback) {
    const id = w.requestIdleCallback(run, { timeout: 2000 });
    return () => w.cancelIdleCallback?.(id);
  }
  const id = window.setTimeout(run, 500);
  return () => window.clearTimeout(id);
}

export interface Dwell {
  start: (row: Session) => void;
  stop: () => void;
  dispose: () => void;
}

export function createDwell(): Dwell {
  let cancel: (() => void) | null = null;
  const stop = () => {
    cancel?.();
    cancel = null;
  };
  return {
    start: (row: Session) => {
      stop();
      cancel = prefetchAfterDwell(row);
    },
    stop,
    dispose: stop,
  };
}
