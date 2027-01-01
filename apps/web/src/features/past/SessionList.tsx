import { getNativeBridge } from "../../lib/native-bridge.ts";
import { pullGesture } from "./pull-refresh.ts";
import { flowStore } from "../new/flow-store.ts";
import { describeSession, STATUS_TEXT, WORKING_STAGES, unconfirmedRecorder } from "../../lib/policy.ts";
import { List, ListItem } from "@astryxdesign/core/List";
import { StatusDot, type StatusDotVariant } from "@astryxdesign/core/StatusDot";
// 회의 목록. 옛 화면의 appendSessionRow·refreshSessions 상태 문구를 옮겼다.
// 진행 중인 회의를 위에 올리고, 행마다 진행 표시와 지금 편집 중인 사람을 보인다(옛 「지금 작업 중」 띠를 대신한다).
import { memo, useEffect, useMemo, useState, type TouchEvent } from "react";
import { useStore } from "../../lib/store.ts";
import {
  recordingElapsedSec,
  formatSessionWhen,
  sessionOwnerShort,
} from "../../lib/policy.ts";
import { renderedRowBadge } from "./row-badge.ts";
import { cn } from "../../lib/cn.ts";
import { openLocal } from "./past-store.ts";
import { useDeviceAlert, useLocalAlerts, useUnlistedAlerts } from "./GlobalNotices.tsx";
import { Badge, PaneState, ProgressRing, type Tone } from "../../ui/status.tsx";
import { Button } from "../../ui/button.tsx";
import { useTick } from "../../lib/use-tick.ts";
import { fmtElapsed } from "../../lib/format.ts";
import { createDwell, prefetchTopRowsWhenIdle } from "./prefetch.ts";
import { liveStore } from "../../lib/live.ts";
import { NO_RESULT_STATUS, isLive, isListLoadFailure, openDetail, pastStore, refreshSessions, resetFilters } from "./past-store.ts";
import type { Session } from "../../types.ts";
import { activeBackup } from "../../lib/recording-join.ts";
import { issueBadgeText } from "./recording-issues.ts";
import { RowActivity } from "../presence/presence.tsx";

const statusDotVariant: Record<Tone, StatusDotVariant> = {
  neutral: "neutral",
  brand: "success",
  warn: "warning",
  danger: "error",
  rec: "error",
  progress: "accent",
};

const SessionRow = memo(function SessionRow({ s, current, backup, onStart, onStop }: {
  s: Session; current: string | null | undefined; backup: ReturnType<typeof activeBackup>;
  onStart: (s: Session) => void; onStop: () => void;
}) {
  const badge = renderedRowBadge(s);
  const [localStage, since] = useStore(flowStore, (f) => f.recordingSid === s.session_id && f.jobActive
    ? [f.stageText, WORKING_STAGES.has(f.stage) ? f.jobStartedAt : null] as const : ["", null] as const);
  const serverWork = s.transcribe_status === "transcribing" || WORKING_STAGES.has(s.queue?.stage ?? "")
    || WORKING_STAGES.has(s.review_stage ?? "") || (s.queue?.position ?? 0) > 0;
  const work = localStage || (serverWork && s.status !== "recording" && !s.recording_finish_pending ? describeSession(s) : "");
  const issueBadge = issueBadgeText(s);
  const deviceAlert = useDeviceAlert(s.session_id);
  const title = s.title?.trim() || "제목 없는 회의";
  const uncertain = unconfirmedRecorder(s);
  const recording = s.status === "recording" && !s.recording_finish_requested && !uncertain;
  const showRecordingStatus = recording && badge.text === STATUS_TEXT.active;
  const recordingLabel = s.paused ? "일시정지 중"
    : s.relay_sealed ? "마치는 중" : "녹음 중";
  const status = work || (showRecordingStatus ? recordingLabel : badge.text);
  const now = useTick((recording && !s.paused) || (!!work && since != null));
  const elapsed = recording ? recordingElapsedSec(s.recording_started_at, now, s)
    : work && since != null ? (now - since) / 1000 : null;
  const meta = [formatSessionWhen(s), sessionOwnerShort(s), recording && backup && `예비 녹음 ${backup.owner_name?.trim() || "다른 기기"}`].filter(Boolean).join(" · ");
  return (
    <ListItem
      isSelected={current === s.session_id}
      align="first-line"
      onClick={() => void openDetail(s.session_id, "push")}
      onPointerEnter={(e) => { if (e.pointerType === "mouse") onStart(s); }}
      onPointerLeave={onStop}
      onFocus={() => onStart(s)}
      onBlur={onStop}
      label={(
        <span className="flex min-w-0 items-center justify-between gap-2">
          <span title={title} className="min-w-0 truncate type-list-title text-fg">{title}</span>
          <span title={status} className="inline-flex h-5 max-w-[52%] shrink-0 items-center gap-1 rounded-sm border border-line bg-surface px-1.5 text-(length:--rm-size-small) font-medium text-fg-muted">
            {work ? <ProgressRing mode="spin" className="size-3 shrink-0" /> : (
              <StatusDot aria-hidden variant={showRecordingStatus ? "error" : statusDotVariant[badge.tone]}
                label={status} isPulsing={!uncertain && isLive(s)} />
            )}
            <span className="truncate">{status}</span>
          </span>
        </span>
      )}
      description={(
        <span className="block min-w-0 text-(length:--rm-size-label) leading-snug text-fg-muted">
          <span className="flex items-baseline justify-between gap-2">
            <span title={meta} className="min-w-0 truncate">{meta}</span>
            {elapsed != null && <span aria-label={recording ? "녹음 시간" : "작업 경과 시간"} className="shrink-0 font-mono tabular-nums">{fmtElapsed(elapsed)}</span>}
          </span>
          <RowActivity sid={s.session_id} />
          {uncertain && <span className="block">{uncertain}</span>}
          {issueBadge && <Badge tone="warn">{issueBadge}</Badge>}
          {deviceAlert && <Badge tone="warn">이 기기 확인 필요</Badge>}
        </span>
      )}
    />
  );
});

export function SessionList() {
  const { sessions, total, loading, viewSid, listStatus, listStale, mobileView } = useStore(pastStore);
  const liveSessions = useStore(liveStore, (live) => live.sessions);
  const current = viewSid;
  const hasMore = sessions.length > 0 && sessions.length < total;
  const listLoadFailed = isListLoadFailure(listStatus);
  const localAlerts = useLocalAlerts();
  const unlisted = useUnlistedAlerts();
  const localView = useStore(pastStore, (p) => p.localView);
  const noResults = listStatus === NO_RESULT_STATUS;
  // 진행 중인 회의를 위로. 나머지는 서버가 준 순서 그대로(정렬은 안정적이다).
  const rows = useMemo(() => sessions.toSorted((a, b) => Number(isLive(b)) - Number(isLive(a))), [sessions]);
  useEffect(() => {
    if (listStale || mobileView !== "list" || location.hash.startsWith("#past")) return;
    return prefetchTopRowsWhenIdle(sessions);
  }, [sessions, listStale, mobileView]);
  // 마우스·키보드: 150ms 머물면 미리 읽고, 벗어나면 취소한다.
  const dwell = useMemo(() => createDwell(), []);
  useEffect(() => () => dwell.dispose(), [dwell]);
  const startDwell = dwell.start;
  const stopDwell = dwell.stop;

  const [armed, setArmed] = useState(false);
  const [pull] = useState(() => pullGesture(setArmed));
  const pullTarget = (el: HTMLElement) => {
    let scrollTop = el.scrollTop;
    for (let parent = el.parentElement; parent; parent = parent.parentElement) {
      if (parent.scrollTop > scrollTop) scrollTop = parent.scrollTop;
    }
    const docTop = el.ownerDocument?.scrollingElement?.scrollTop ?? 0;
    return { scrollTop: Math.max(scrollTop, docTop) };
  };
  const pullHandlers = getNativeBridge() ? {
    onTouchStart: (e: TouchEvent<HTMLElement>) => pull.start(e.touches[0].clientY, pullTarget(e.currentTarget)),
    onTouchMove: (e: TouchEvent<HTMLElement>) => pull.move(e.touches[0].clientY, pullTarget(e.currentTarget)),
    onTouchEnd: () => { if (pull.end()) void refreshSessions(true); },
    onTouchCancel: () => pull.cancel(),
  } : {};

  return (
    <>
      {listStale ? (
        <PaneState kind={loading ? "loading" : "error"} className="border-b border-line" onRetry={loading ? undefined : () => void refreshSessions(true)}>{listStatus}</PaneState>
      ) : !loading && listLoadFailed ? (
        <PaneState kind="error" onRetry={() => void refreshSessions(true)}>{listStatus}</PaneState>
      ) : null}
      {localAlerts > 0 ? (
        <button type="button" data-local-room aria-current={localView ? "true" : undefined} onClick={() => void openLocal()}
          className={cn("flex w-full cursor-pointer items-center justify-between gap-2 border-b border-line px-4 py-2.5 text-left hover:bg-hover", localView && "bg-hover")}>
          <span className="min-w-0 truncate type-list-title text-fg">이 기기에 남은 녹음</span>
          <Badge tone="warn">이 기기 확인 필요 {localAlerts}</Badge>
        </button>
      ) : null}
      {unlisted.map((u) => (
        <button key={u.sid} type="button" data-alert-room={u.sid} aria-current={!localView && viewSid === u.sid ? "true" : undefined} onClick={() => void openDetail(u.sid, "push")}
          className={cn("flex w-full cursor-pointer items-center justify-between gap-2 border-b border-line px-4 py-2.5 text-left hover:bg-hover", !localView && viewSid === u.sid && "bg-hover")}>
          <span className="min-w-0 truncate type-list-title text-fg">{u.label}</span>
          <Badge tone="warn">{u.badge}</Badge>
        </button>
      ))}
      {armed ? <p role="status" className="py-2 text-center text-(length:--rm-size-label) text-fg-muted">놓으면 목록을 새로고침합니다</p> : null}
      {rows.length > 0 ? <List
        density="balanced"
        hasDividers
        className="astryx-workspace min-h-0 flex-1 overflow-y-auto overscroll-y-contain px-1 [--color-accent:var(--c-brand)] [--color-accent-muted:var(--c-hover)]"
        {...pullHandlers}
      >
        {rows.map((s) => (
          <SessionRow
            key={s.session_id}
            s={s}
            current={current}
            backup={activeBackup(liveSessions[s.session_id] ?? s)}
            onStart={startDwell}
            onStop={stopDwell}
          />
        ))}
      </List> : null}
      {rows.length === 0 && !loading && !listLoadFailed && listStatus ? (
        <PaneState kind="empty" onRetry={noResults ? resetFilters : undefined} retryLabel="필터 초기화">
          {noResults ? "검색 결과가 없습니다." : listStatus}
        </PaneState>
      ) : null}
      {hasMore ? (
        <div className="p-3">
          <Button variant="secondary" size="sm" className="w-full" onClick={() => void refreshSessions(false)}>
            더 보기
          </Button>
        </div>
      ) : null}
    </>
  );
}
