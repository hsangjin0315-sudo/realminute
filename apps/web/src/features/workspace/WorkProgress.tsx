// 경과 시간은 1초마다 바뀌므로 화면 읽기 프로그램에는 읽히지 않게 aria-hidden으로 둔다.
import { Toolbar } from "@astryxdesign/core/Toolbar";
import { InternationalizationProvider } from "@astryxdesign/core/i18n";
import koKR from "@astryxdesign/core/locales/ko-KR.generated.js";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { motion, useReducedMotion } from "motion/react";
import { Check, ChevronDown, ChevronRight } from "lucide-react";
import { WIKI_FEATURES } from "../../lib/config.ts";
import { useStore } from "../../lib/store.ts";
import { refocusIfLost } from "../../lib/focus.ts";
import { cn } from "../../lib/cn.ts";
import { findVersion, fmtClock, fmtElapsed, versionLabel, versionShortLabel } from "../../lib/format.ts";
import { cleanNoticeText, cleanUserError } from "../../lib/user-copy.ts";
import { audioStepLabels, donutCenter } from "../../ui/progress-donut-core.ts";
import { STAGE_META, WORKING_STAGES, audioStepIndex, describeSession, queueText, stoppedByText, workNow, workTitle } from "../../lib/policy.ts";
import type { ChatMessage, Session, VersionRecord } from "../../types.ts";
import { useTick } from "../../lib/use-tick.ts";
import { Button } from "../../ui/button.tsx";
import { Menu, MenuContent, MenuItem, MenuTrigger, Popover, PopoverContent, PopoverTrigger } from "../../ui/overlay.tsx";
import { flowStore } from "../new/flow-store.ts";
import { minutesProgressFocus, pastStore, takeMinutesProgressFocus } from "../past/past-store.ts";
import { isMemoOnly } from "../past/audio-check.ts";
import { NOTICE_CONTROL, NoticeCard } from "../past/NoticeCard.tsx";
import { editStore } from "./edit-store.ts";
import { generationComplete } from "./review-gate.ts";
import { ReviewChanges } from "./ReviewChanges.tsx";
import { reviewWork, wsOp, wsStore } from "./workspace-store.ts";
import { goAnswer } from "./review-ui.ts";

/** 이 작업공간이 지금 일하는 중인지와 그 단계. */
export function useWorking() {
  const s = useStore(wsStore());
  const stage = s.lastJobStage || s.lastFetchStage;
  return { s, stage, working: WORKING_STAGES.has(stage) };
}

function Elapsed({ since, className }: { since: number | null | undefined; className?: string }) {
  const now = useTick(since != null);
  if (since == null) return null;
  return <span aria-hidden className={className ?? "font-mono tabular-nums text-fg-muted"}>{fmtElapsed((now - since) / 1000)}</span>;
}

function useWorkSession(sid: string | null) {
  const selected = useStore(pastStore, (state) => state.selected);
  const flowSource = useStore(flowStore, (flow) => flow.recordingSid === sid ? flow.audioSource : null);
  const session = selected?.session_id === sid ? selected : null;
  const source = flowSource ?? (
    session?.recording_source === "upload" ? "upload"
    : session?.recording_source === "portal_recording" ? "recording" : null
  );
  return { source, memoOnly: !!session && isMemoOnly(session), queue: session?.queue };
}

function StepLine({ labels, current, elapsed }: { labels: string[]; current: number; elapsed: ReactNode }) {
  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-x-1.5 gap-y-1 text-(length:--rm-size-label)">
      <ol aria-label="진행 단계" className="flex flex-wrap items-center gap-x-1.5 gap-y-1">
        {labels.map((label, i) => (
          <li key={label} aria-current={i === current ? "step" : undefined}
            className={cn("flex items-center gap-1", i < current ? "text-fg-muted" : i === current ? "font-medium text-fg" : "text-fg-faint")}>
            {i > 0 ? <ChevronRight aria-hidden className="size-3 text-fg-faint" /> : null}
            {i < current ? <Check aria-hidden className="size-3" /> : null}
            <span>{label}</span>
            {i < current ? <span className="sr-only">완료</span> : null}
          </li>
        ))}
      </ol>
      <span className="ml-auto shrink-0 whitespace-nowrap">{elapsed}</span>
    </div>
  );
}

const MEMO_STAGES = ["메모로 작성·검토", "작성 완료"];

export function WorkCard({ review = false }: { review?: boolean }) {
  const { s, stage: workStage } = useWorking();
  const tracking = review ? reviewWork(s) : null;
  const stage = tracking?.stage ?? workStage;
  const startedAt = review ? tracking?.startedAt : s.work?.startedAt;
  const now = useTick(review && startedAt != null && WORKING_STAGES.has(stage));
  const op = wsOp();
  const w = s.work;
  const { source, memoOnly, queue } = useWorkSession(s.sid);
  const kind = w?.kind ?? "new";
  const queued = stage === "queued";
  const progress = stage === "running" ? w?.progress ?? null : null;
  const audio = !review && kind === "new" && (!memoOnly || progress != null);
  const labels = review ? ["검토 요청", "회의록 검토", "검토 완료"] : audio ? audioStepLabels(source)
    : kind === "answer" ? ["답변 반영·검토", "작성 완료"]
    : kind === "revise" ? ["수정 요청 반영·검토", "작성 완료"]
    : kind === "transcript" ? ["녹취록 다시 전사", "녹취록 저장 완료"]
    : kind === "author" ? ["회의록 다시 작성·검토", "작성 완료"]
    : MEMO_STAGES;
  const current = review ? (stage === "completed" ? labels.length : stage === "submitting" ? 0 : 1)
    : queued ? -1 : audio ? audioStepIndex(stage) : 0;
  const reviewQueue = queueText(queue) || workNow(stage);
  const detail = [
    review ? (queued ? reviewQueue : current === 1 && startedAt != null && now - startedAt >= 180000
      ? "검토에 시간이 걸리고 있습니다." : "") : queued ? queueText(queue) || w?.text || "앞선 작업이 끝나면 바로 시작합니다." : w?.text || (audio ? workNow(stage) : ""),
    progress && audio ? `${progress.done}/${progress.total} 구간 처리 · ${donutCenter(labels, current, progress).big}`
    : progress && kind === "transcript" ? `${progress.done}/${progress.total} 구간 처리` : "",
  ].filter(Boolean);
  const hasDoc = !!s.docHtml || !!s.docRaw;
  const done = review && stage === "completed";
  const title = review ? (done ? "검토 완료" : "회의록을 검토하는 중입니다")
    : queued ? STAGE_META.queued.text : workTitle(kind, hasDoc);
  const cardRef = useRef<HTMLElement>(null);
  const lifetime = useRef({ mounted: false });
  const { pending } = useStore(minutesProgressFocus);
  useEffect(() => {
    const card = { mounted: true };
    lifetime.current = card;
    return () => { card.mounted = false; };
  }, [s.sid]);
  useEffect(() => {
    if (!pending || !takeMinutesProgressFocus(s.sid, pending.id)) return;
    const card = lifetime.current;
    refocusIfLost(() => cardRef.current, 20, () => card.mounted && pending.current());
  }, [s.sid, pending]);
  return (
    <div id={review ? undefined : "mtg-body-progress"} className="scroll-mt-28">
      <NoticeCard
        focusRef={cardRef}
        tone={done ? "neutral" : "progress"}
        role="status"
        label="진행 상황"
        title={title}
        desc={detail.length ? cleanNoticeText(detail.join(" ")) : undefined}
        detail={<StepLine labels={labels} current={queued && !review ? -1 : current}
          elapsed={<Elapsed since={startedAt} className="font-mono text-(length:--rm-size-small) tabular-nums text-fg-faint" />} />}
        noMake
        quiet={s.cancelVisible && (!review || WORKING_STAGES.has(stage)) ? (
          <Button variant="danger" size="sm" className={cn("whitespace-nowrap", NOTICE_CONTROL)} disabled={s.cancelBusy} onClick={() => void op.onWorkspaceCancel()}>
            {s.cancelBusy ? "취소하는 중…" : "작업 취소"}
          </Button>
        ) : undefined}
      />
    </div>
  );
}

export function isWorkLogMessage(m: ChatMessage | null | undefined): boolean {
  const role = m?.role ?? "";
  const kind = m?.kind ?? "";
  if (!m || !role) return false;
  if (role === "system") return true;
  if (role === "agent" && (kind === "stage" || kind === "report" || kind === "revision" || kind === "review")) {
    const hasJob = !!m.job_id || m.version != null || !!m.source;
    if (!hasJob) return false;
    return true;
  }
  return false;
}

export function sessionWorkEvents(s: Session | null | undefined): ChatMessage[] {
  if (!s) return [];
  const events: ChatMessage[] = [];
  const stopped = stoppedByText(s);
  if (stopped) events.push({ id: `${s.session_id}:stopped`, ts: s.stopped_by?.at, role: "system", kind: "stage", text: stopped });
  const who = (s.finalized_by?.name || s.finalized_by?.id || "").trim();
  if (who) {
    events.push({ id: `${s.session_id}:finalized`, ts: s.finalized_by?.at, role: "system", kind: "stage",
      text: `${who}님이 받은 음성으로 회의록 만들기를 시작했습니다.` });
  }
  return events;
}

export function workLogEvents(messages: ChatMessage[], s: Session | null | undefined): ChatMessage[] {
  const log = messages.filter(isWorkLogMessage);
  const extra = sessionWorkEvents(s);
  if (!extra.length) return log;
  const when = (m: ChatMessage) => Date.parse(m.ts ?? "") || 0;
  return [...extra, ...log].sort((a, b) => when(a) - when(b));
}

export function isChatVisibleMessage(m: ChatMessage | null | undefined): boolean {
  return !isWorkLogMessage(m);
}

function workLogText(event: ChatMessage): { text: string; version: string; result: boolean } {
  const body = cleanUserError(event.text?.trim() ?? "");
  const result = event.kind === "report" || event.kind === "revision";
  const version = event.version != null ? `v${event.version}` : "";
  const text = result && !body ? `새 판본${version ? ` ${version}` : ""}을 만들었습니다.` : body;
  return { text, version, result };
}

export function WorkLog({ events }: { events: ChatMessage[] }) {
  return (
    <ol className="relative flex flex-col gap-2 pl-4 before:absolute before:top-2 before:bottom-2 before:left-[5px] before:w-px before:bg-line-strong">
      {events.map((event, idx) => {
        const { text, version, result } = workLogText(event);
        const isLatest = idx === events.length - 1;
        return (
          <li key={event.id} className="relative flex items-baseline gap-2 text-(length:--rm-size-label) leading-snug text-fg-muted">
            <span
              aria-hidden
              className={cn(
                "absolute top-[6px] -left-4 size-[7px] rounded-full ring-2 ring-surface",
                isLatest ? "bg-brand" : "bg-fg-faint",
              )}
            />
            <span className="min-w-0 flex-1 whitespace-pre-wrap break-words [overflow-wrap:anywhere] text-fg">
              {result && text && version ? (
                <span className="mr-1.5 inline-flex items-center rounded bg-hover px-1.5 py-0.2 font-mono text-(length:--rm-size-small) font-medium text-fg-muted">{version}</span>
              ) : null}
              {text}
            </span>
            {event.ts ? <time dateTime={event.ts} className="shrink-0 font-mono text-(length:--rm-size-small) tabular-nums text-fg-faint">{fmtClock(event.ts)}</time> : null}
          </li>
        );
      })}
    </ol>
  );
}

export function WorkStatus({ sid, owner, settings }: { sid: string; owner: ReactNode; settings?: ReactNode }) {
  const selected = useStore(pastStore, (s) => s.selected);
  const ws = useStore(wsStore());
  const e = useStore(editStore());
  const op = wsOp();
  const [logOpen, setLogOpen] = useState(false);
  const reduced = useReducedMotion();
  useEffect(() => { setLogOpen(false); }, [sid]);
  const stage = ws.sid === sid ? ws.lastJobStage || ws.lastFetchStage : "";
  if (!selected || selected.session_id !== sid) return null;
  const here = ws.sid === sid;
  const hasDoc = here && (!!ws.docHtml || !!ws.docRaw);
  const editing = e.open && e.sid === sid;
  const versions = ws.versionIndex?.versions ?? [];
  const showFallback = ws.currentVersion != null && !versions.some((r) => Number(r?.version) === Number(ws.currentVersion));
  const docLoaded = hasDoc && !ws.docFailed && !ws.docError;
  const showComplete = hasDoc && !ws.sending && generationComplete(stage, {
    loaded: docLoaded && selected.session_id === ws.sid,
    variant: ws.currentVariant,
    viewedVersion: ws.currentVersion,
    latestVersion: ws.versionIndex?.current_version,
  });
  const working = here && WORKING_STAGES.has(stage);
  const workEvents = here ? workLogEvents(ws.chatMessages, selected) : [];
  const showVersion = hasDoc && !editing;
  const showLog = !editing && (showVersion || workEvents.length > 0);
  if (!showLog && !owner && !settings) return null;
  const kind = ws.work?.kind ?? "new";
  const questionCount = stage === "awaiting_answer" ? pendingQuestionCount(ws) : 0;
  const summaryLabel = working ? (kind === "revise" ? "수정 중" : kind === "answer" ? "답변 반영 중" : "새 판본 만드는 중")
    : showComplete ? "작성 완료"
    : stage === "awaiting_answer" ? (questionCount > 0 ? `확인 질문 ${questionCount}건` : "확인 질문")
    : stage && STAGE_META[stage] ? STAGE_META[stage].text
    : describeSession(selected);
  return (
    <section aria-label="작업 현황" id="mtg-work-status">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        {showVersion ? (
          <>
            <div className="flex h-8 items-center max-sm:h-11 pointer-coarse:h-11">
            <InternationalizationProvider locale="ko-KR" messages={{ "ko-KR": koKR }}>
            <Toolbar
              label="회의록 동작"
              size="sm"
              startContent={(
                <Menu>
                  <MenuTrigger asChild>
                    <button
                      type="button"
                      aria-label="볼 판본 선택"
                      className="inline-flex h-8 cursor-pointer items-center gap-1 rounded-md px-2.5 text-(length:--rm-size-control) font-medium text-fg hover:bg-hover max-sm:h-11 pointer-coarse:min-h-11"
                    >
                      {ws.currentVersion != null ? `v${ws.currentVersion}` : "판본"}
                      <ChevronDown aria-hidden className="size-3.5 text-fg-faint" />
                    </button>
                  </MenuTrigger>
                  <MenuContent align="start" aria-label="판본 선택" className="w-max min-w-0 max-w-[min(20rem,calc(100vw-2rem))]">
                      {versions.map((r) => (
                        <MenuItem key={r.version} className="h-auto min-h-11 py-2 lg:min-h-8 pointer-coarse:min-h-11" title={versionLabel(r, ws.versionIndex?.current_version)} onSelect={() => op.onVersionChange(String(r.version))}>
                          <Check aria-hidden className={cn("size-4 shrink-0", Number(r.version) === Number(ws.currentVersion) ? "text-brand" : "invisible")} />
                          <span className="min-w-0 flex-1 whitespace-normal break-words">{versionShortLabel(r, ws.versionIndex?.current_version)}</span>
                        </MenuItem>
                      ))}
                      {showFallback ? (
                        <MenuItem className="h-auto min-h-11 py-2 lg:min-h-8 pointer-coarse:min-h-11" onSelect={() => op.onVersionChange(String(ws.currentVersion))}>
                          <Check aria-hidden className="size-4 shrink-0 text-brand" />
                          <span className="min-w-0 flex-1 whitespace-normal break-words">{versionShortLabel({ version: ws.currentVersion } as VersionRecord, ws.currentVersion)}</span>
                        </MenuItem>
                      ) : null}
                    </MenuContent>
                </Menu>
              )}
            />
            </InternationalizationProvider>
            </div>
            <ReviewChanges sid={ws.sid} version={ws.currentVersion} record={findVersion(ws.versionIndex, ws.currentVersion)} />
          </>
        ) : null}
        {showLog ? (
          <Popover open={logOpen} onOpenChange={setLogOpen}>
            <PopoverTrigger asChild>
              <button type="button" title={summaryLabel} className="inline-flex h-8 cursor-pointer items-center gap-1.5 rounded-md px-2 text-(length:--rm-size-control) font-medium text-fg hover:bg-hover max-sm:h-11 pointer-coarse:min-h-11">
                <span>작업 기록</span>
                {workEvents.length > 0 ? (
                  <span className="rounded-full bg-hover px-1.5 py-0.5 font-mono text-(length:--rm-size-small) font-medium tabular-nums text-fg-muted">{workEvents.length}</span>
                ) : null}
                <ChevronDown aria-hidden className={cn("size-3.5 shrink-0 text-fg-faint motion-safe:transition-transform", logOpen && "rotate-180")} />
              </button>
            </PopoverTrigger>
            <PopoverContent align="start" className="w-[min(24rem,calc(100vw-2rem))] max-h-[min(55dvh,360px,var(--radix-popover-content-available-height))] overflow-y-auto p-3">
              <motion.div initial={reduced ? false : { opacity: 0, y: -4, scale: 0.98 }} animate={{ opacity: 1, y: 0, scale: 1 }} transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 420, damping: 32 }}>
                <div className="flex max-w-[40rem] flex-col gap-2">
                  {showComplete && WIKI_FEATURES && !ws.confirmed && ws.mayConfirm ? <p className="text-xs text-fg-muted">확인 후 최종본으로 확정하세요.</p> : null}
                  {workEvents.length > 0 ? <WorkLog events={workEvents} /> : <p className="text-xs text-fg-muted">작업 기록이 없습니다.</p>}
                </div>
              </motion.div>
            </PopoverContent>
          </Popover>
        ) : null}
        {settings ? <span className="flex h-8 items-center max-sm:h-11 pointer-coarse:h-11">{settings}</span> : null}
        {owner ? <span className={cn("ml-auto", showVersion && "py-1.5")}>{owner}</span> : null}
      </div>
    </section>
  );
}

export function pendingQuestionCount(s: ReturnType<ReturnType<typeof wsStore>["get"]>): number {
  const latest = s.chatMessages.findLast((m) => m?.kind === "question");
  return latest?.questions?.length || latest?.question_ids?.length || s.confirmQuestions.length || 0;
}

export function AwaitCard() {
  const s = useStore(wsStore());
  const n = pendingQuestionCount(s);
  return (
    <div id="mtg-body-progress" className="scroll-mt-28">
      <NoticeCard
        tone="warn"
        role="status"
        label="확인 질문 대기"
        title={n > 0 ? `확인 질문 ${n}건에 답해 주세요` : "확인 질문에 답해 주세요"}
        desc="모르는 질문은 비워 두면 미확인으로 처리합니다."
        noMake
        actions={<Button variant="primary" size="sm" className={NOTICE_CONTROL} onClick={goAnswer}>답하러 가기</Button>}
      />
    </div>
  );
}
