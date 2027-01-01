import { useSend } from "../note/press.ts";
import { useEffect, useState, type ReactNode, useRef } from "react";
import { motion, useReducedMotion } from "motion/react";
import { ArchiveRestore, AudioLines, ChevronDown, ChevronRight, FilePenLine, Square } from "lucide-react";
import { has, WIKI_FEATURES } from "../../lib/config.ts";
import { cleanUserError } from "../../lib/user-copy.ts";
import { useStore } from "../../lib/store.ts";
import { liveStore } from "../../lib/live.ts";
import { otherEditorNames, type LinkState, type LiveSummary } from "../../lib/live-core.ts";
import { backupText, JOIN_REASONS, joinOffer, joinRefusal, standingRefusal } from "../../lib/recording-join.ts";
import { bucketOf, canEndPausedRecording, canFinalizeReceived, isStalled, recordingElapsedSec, sessionOwner, STAGE_META, unconfirmedRecorder, WORKING_STAGES } from "../../lib/policy.ts";
import { findVersion, fmtElapsed, fmtKoDuration } from "../../lib/format.ts";
import { useTick } from "../../lib/use-tick.ts";
import { Button } from "../../ui/button.tsx";
import { Popover, PopoverContent, PopoverTrigger } from "../../ui/overlay.tsx";
import { Sheet } from "../../ui/sheet.tsx";
import { useDevice, useMinutesHandoff } from "../new/device-hooks.ts";
import { ACTION_LABEL, deviceNotices, noticeView } from "../new/device-notices.ts";
import { runDeviceAction, SAVE_FAILED_TEXT, saveFailure, saveNoticeAudio } from "../new/DeviceNotices.tsx";
import { flowStore } from "../new/flow-store.ts";
import { IDLE_HINTS } from "../new/RecorderDock.tsx";
import { isFollowerRecording, joinDevice } from "../note/device.ts";
import { recordingFinishReady, recordingSources } from "../new/recording-finish.ts";
import { useTrashPurgePolicy } from "../new/rec-setup.ts";
import { contextSourceLabel, missingContextSources } from "../workspace/context-label.ts";
import { editOp, editStore, PERSONAL_CANCEL_NOTE } from "../workspace/edit-store.ts";
import { AUDIO_ARRIVAL_PHASES, coEditBlockReason } from "../workspace/review-gate.ts";
import { openDialog } from "../workspace/review-ui.ts";
import { TranscriptDecision } from "../workspace/TranscriptDecision.tsx";
import { AwaitCard, WorkCard } from "../workspace/WorkProgress.tsx";
import { recoveryNotice, reviewWork, wikiNotice, wsOp, wsStore } from "../workspace/workspace-store.ts";
import { reflectWiki } from "../workspace/reflect-wiki.ts";
import { dropoutText, isMemoOnly, isSilentAudio, micCauseText } from "./audio-check.ts";
import { backupCoverageText, backupMissedRemainingSilence } from "./backup-coverage.ts";
import { visibleDetailNotices, type DetailNoticeKey } from "./detail-notices.ts";
import { minutesBasis, ReceivedConfirmSheet, RECEIVED_AUDIO_LABEL, useMeetingConfirm, useReceivedConfirm } from "./MakeMinutesButton.tsx";
import { BareNotices, NOTICE_CONTROL, NoticeCard, NoticeSlotContext, type NoticeTone } from "./NoticeCard.tsx";
import { dockAlreadySaysIt, materialsAdded, uploadNotice } from "./notice-host.ts";
import { acceptRestoreOffer, dismissRestoreOffer, hasWork, isLive, pastStore, restoreSession, retryDetail, retryDetailError, stopStalled } from "./past-store.ts";
import { RecordingRecovery, useRecoveryOffered } from "./RecordingRecovery.tsx";
import { rebuildChoices } from "./rebuild-recommendation.ts";
import { issueGuidance, issueRangeText, languageCoversLow, recordingIssues } from "./recording-issues.ts";
import { TRASH_RESTORE_HINT } from "./trash-copy.ts";
import { useWikiPrivate, WikiPrivateNotice } from "./WikiPrivateNotice.tsx";
import type { Session } from "../../types.ts";

export type NoticeKey = Exclude<DetailNoticeKey, "finalize"> | "audio" | "audio_info" | "transcript_check" | "recovery" | "attachments"
  | "detail_error" | "working" | "review" | "await" | "doc_error" | "doc_raw" | "recommend" | "transcribed"
  | "join_refused" | "edit_note" | "handoff" | "versions_error" | "restore" | "outcome" | "context" | "confirm_failed" | "wiki_failed" | "wiki_private"
  | "device_recovery" | "coedit" | "backup_live" | "join_blocked" | "following" | "materials_added" | "device_audio" | "upload";

const PRIORITY: NoticeKey[] = [
  "detail_error",
  "deleted",
  "recovery",
  "stalled",
  "backup",
  "join_refused",
  "edit_note",
  "device_audio",
  "working",
  "review",
  "handoff",
  "await",
  "doc_error",
  "versions_error",
  "audio",
  "unsafe",
  "transcript_check",
  "hold",
  "restore",
  "outcome",
  "issues",
  "dropout",
  "silent",
  "recommend",
  "attachments",
  "upload",
  "context",
  "materials_added",
  "confirm_failed",
  "wiki_failed",
  "wiki_private",
  "device_recovery",
  "doc_raw",
  "audio_info",
  "coedit",
  "following",
  "backup_live",
  "join_blocked",
  "transcribed",
];

const QUIET = new Set<NoticeKey>(["working", "review", "await", "audio_info", "transcribed", "handoff", "edit_note", "coedit", "backup_live", "join_blocked", "following"]);

export function splitLead(text: string): { title: string; desc?: string } {
  const at = text.indexOf(". ");
  if (at < 0) return { title: text.replace(/\.$/, "") };
  return { title: text.slice(0, at), desc: text.slice(at + 2) };
}

export const noticeParts: { kept?: (sid: string) => ReactNode } = {};

export function attentionCount(order: NoticeKey[]): number {
  return order.filter((key) => !QUIET.has(key)).length;
}

export interface NoticeStack<K extends string = string> {
  order: K[];
  render: (key: K) => ReactNode;
}

export type MeetingNotices = NoticeStack<NoticeKey>;

const NONE: MeetingNotices = { order: [], render: () => null };

function StopRecordingNotice({ s, title, desc, confirmText, label, role }: {
  s: Session; title: string; desc: string; confirmText: string; label: string; role?: "status";
}) {
  const confirm = useMeetingConfirm(s.session_id, stopStalled);
  return (
    <>
      <NoticeCard
        tone="warn"
        role={role}
        title={title}
        desc={desc}
        noMake
        actions={<Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={confirm.ask}><Square />{label}</Button>}
      />
      <Sheet
        open={confirm.confirming}
        onOpenChange={(open) => { if (!open && !confirm.busy) confirm.cancel(); }}
        title="녹음을 마칠까요?"
        description={confirmText}
        footer={<>
          <Button variant="secondary" autoFocus className="h-11 lg:h-8" disabled={confirm.busy} onClick={confirm.cancel}>그대로 두기</Button>
          <Button variant="dangerSolid" className="min-h-11 flex-1 lg:min-h-8" disabled={confirm.busy} onClick={() => void confirm.go()}>지금 마치기</Button>
        </>}
      />
    </>
  );
}

function StalledNotice({ s }: { s: Session }) {
  const owner = sessionOwner(s);
  const cause = owner ? `${owner}님에게 확인하세요.` : "녹음한 사람을 확인할 수 없습니다.";
  return (<>
    <p role="status" className="sr-only">
      {`녹음 업로드가 끊겼습니다. 녹음 화면이 닫혔거나 연결이 끊겼을 수 있습니다. ${cause}`}
    </p>
    <StopRecordingNotice
      s={s}
      title={`녹음 업로드가 ${fmtKoDuration(s.audio_silence_sec ?? 0)}째 끊겼습니다`}
      desc={`녹음 화면이 닫혔거나 연결이 끊겼을 수 있습니다. ${cause}`}
      confirmText="지금까지 받은 음성으로 녹음을 마칩니다. 녹음한 기기가 다시 연결되면 남은 음성을 이어 보냅니다."
      label="녹음 마치기"
    />
  </>);
}

function BackupStopNotice({ s }: { s: Session }) {
  const owner = sessionOwner(s);
  return (
    <StopRecordingNotice
      s={s}
      role="status"
      title="예비 녹음이 이미 저장됐습니다"
      desc={`${owner ? `${owner}님의 ` : ""}녹음이 일시정지 상태로 남아 있습니다. 이 녹음을 마치면 저장된 예비 음성으로 회의록을 만듭니다.`}
      confirmText="지금까지 받은 음성으로 이 녹음을 마칩니다. 회의록은 저장된 예비 녹음의 음성으로 만듭니다. 누가 마쳤는지는 회의에 남습니다."
      label="이 녹음 마치기"
    />
  );
}

function FollowingNotice({ session }: { session: Session }) {
  const row = useStore(liveStore, (s) => s.sessions[session.session_id]);
  const link = useStore(liveStore, (s) => s.link);
  const main = recordingSources(row ?? session, null, link).sources[0];
  const uncertain = unconfirmedRecorder(session);
  const ticking = !uncertain && link === "up" && !!row && !!session.received_chunks && !row.paused && !row.recording_stalled && !row.relay_sealed;
  const now = useTick(ticking);
  const elapsed = ticking ? recordingElapsedSec(session.recording_started_at, now, session) : null;
  return (
    <NoticeCard
      tone="neutral"
      title={<>
        <span role="status" aria-live="polite">{main?.name} · {uncertain || main?.state}</span>
        {elapsed != null ? <span aria-label="녹음 시간" className="ml-2 font-mono tabular-nums">{fmtElapsed(elapsed)}</span> : null}
      </>}
      desc="회의록 진행 상태는 여기에서 확인할 수 있습니다. 메모는 아래에서 쓸 수 있습니다."
      noMake
    />
  );
}

export type AudioKind = "unconfirmed" | "checking" | "partial" | "unknown" | "received" | "backup";

interface DeviceRow { id: string; name: string; state: string }

export interface AudioNote { kind: AudioKind; rows: DeviceRow[] }

export function audioNote(
  s: Session,
  live: LiveSummary | undefined,
  link: LinkState,
  o: { hasMinutes: boolean; localRecording: boolean },
): AudioNote | null {
  const note = storedAudioNote(s, live, link, o);
  return note && {
    ...note,
    rows: note.rows.map((row) => {
      const coverage = backupCoverageText(s, row.id);
      return coverage ? { ...row, state: `${row.state} · ${coverage}` } : row;
    }),
  };
}

function storedAudioNote(
  s: Session,
  live: LiveSummary | undefined,
  link: LinkState,
  o: { hasMinutes: boolean; localRecording: boolean },
): AudioNote | null {
  if (canFinalizeReceived(s)) return { kind: "unconfirmed", rows: backupRows(s, live, o.localRecording) };
  const plan = recordingSources(live?.recording_finish_requested ? live : s, null, link);
  if (plan.requested) {
    const kind: AudioKind | null = plan.pending ? "checking"
      : !recordingFinishReady(s) ? "unknown"
        : plan.partial ? "partial" : null;
    if (!kind) return null;
    return { kind, rows: plan.sources.length > 1 || kind === "unknown" ? plan.sources : [] };
  }
  if (s.status !== "completed") return null;
  const rows = backupRows(s, live, o.localRecording);
  if (o.hasMinutes && (s.finalized_by?.id || s.finalized_by?.name)) return { kind: "received", rows };
  const unsaved = (live?.backup_sources ?? s.backup_sources ?? []).some((b) => !b.upload_complete);
  return rows.length > 0 && unsaved ? { kind: "backup", rows } : null;
}

function backupRows(s: Session, live: LiveSummary | undefined, localRecording: boolean): DeviceRow[] {
  if (localRecording) return [];
  return (live?.backup_sources ?? s.backup_sources ?? []).map((b) => ({
    id: b.session_id,
    name: `예비 녹음 · ${(b.owner_name ?? "").trim() || "다른 기기"}`,
    state: b.upload_complete ? "음성 보관 완료" : b.status === "recording" ? "종료 확인 전" : "음성 보관 미확인",
  }));
}

const AUDIO_COPY: Record<AudioKind, { tone: NoticeTone; title: string; before: string; after: string }> = {
  unconfirmed: {
    tone: "warn",
    title: "마지막 음성까지 도착했는지 확인하지 못했습니다",
    before: "녹음한 기기에서 이 회의를 다시 열면 남은 음성을 보냅니다. 기다리기 어려우면 지금까지 받은 음성으로 만들 수 있습니다.",
    after: "녹음한 기기에서 이 회의를 다시 열면 남은 음성을 보냅니다.",
  },
  checking: {
    tone: "neutral",
    title: "기기별 음성 보관을 확인하고 있습니다",
    before: "확인이 끝나면 회의록을 만들 수 있습니다.",
    after: "",
  },
  partial: {
    tone: "warn",
    title: "일부 구간은 음성 보관을 확인하지 못했습니다",
    before: "받은 음성으로 회의록을 만들 수 있습니다. 확인하지 못한 구간은 들어가지 않습니다.",
    after: "확인하지 못한 구간은 회의록에 들어가지 않았을 수 있습니다.",
  },
  unknown: {
    tone: "warn",
    title: "음성 보관을 아직 확인하지 못했습니다",
    before: "확인되면 회의록을 만들 수 있습니다.",
    after: "",
  },
  received: {
    tone: "neutral",
    title: "받은 음성으로 만든 회의록입니다",
    before: "",
    after: "녹음 끝부분의 일부 음성은 들어가지 않았을 수 있습니다.",
  },
  backup: {
    tone: "neutral",
    title: "예비 녹음의 음성 보관을 확인하지 못했습니다",
    before: "",
    after: "",
  },
};

function DeviceRows({ rows, label = "기기별 상태" }: { rows: DeviceRow[]; label?: string }) {
  if (!rows.length) return null;
  return (
    <details className="group mt-1.5 text-(length:--rm-size-label) text-fg-muted">
      <summary className="inline-flex cursor-pointer select-none list-none items-center gap-0.5 font-medium hover:text-fg max-sm:min-h-11 pointer-coarse:min-h-11 [&::-webkit-details-marker]:hidden">
        <ChevronRight aria-hidden className="size-3.5 transition-transform group-open:rotate-90" />{label}
      </summary>
      <ul className="mt-1 flex flex-col gap-1">
        {rows.map((row) => (
          <li key={row.id} className="flex flex-wrap items-baseline justify-between gap-x-3">
            <span className="min-w-0 break-words font-medium text-fg">{row.name}</span>
            <span>{row.state}</span>
          </li>
        ))}
      </ul>
    </details>
  );
}

function AudioNotice({ s, note, hasMinutes, recovery }: { s: Session; note: AudioNote; hasMinutes: boolean; recovery: ReactNode }) {
  const copy = AUDIO_COPY[note.kind];
  const confirm = useReceivedConfirm(s);
  const canMake = note.kind === "unconfirmed" && minutesBasis(s) === "receivedBeforeLastAudioConfirmed";
  return (
    <>
      <NoticeCard
        tone={copy.tone}
        role="status"
        title={copy.title}
        desc={(hasMinutes ? copy.after : copy.before) || undefined}
        detail={<DeviceRows rows={note.rows} />}
        noMake={note.kind === "unconfirmed"}
        actions={!canMake ? recovery || undefined : (
          <><Button variant="primary" size="sm" className={NOTICE_CONTROL} data-make-minutes onClick={confirm.ask}><FilePenLine />{RECEIVED_AUDIO_LABEL}</Button>{recovery}</>
        )}
      />
      {canMake ? <ReceivedConfirmSheet confirm={confirm} /> : null}
    </>
  );
}

function DetailErrorNotice() {
  const { detailError, detailRetry, retrying, viewSid, selected } = useStore(pastStore);
  const send = useSend(viewSid, selected?.session_id === viewSid ? selected?.author_model : undefined);
  const [busy, setBusy] = useState(false);
  const sidRef = useRef(viewSid);
  sidRef.current = viewSid;
  useEffect(() => { setBusy(false); }, [viewSid]);
  const onRetry = async () => {
    if (busy || retrying) return;
    const sid = viewSid;
    setBusy(true);
    try {
      await retryDetailError();
    } finally {
      if (sidRef.current === sid) setBusy(false);
    }
  };
  return (
    <NoticeCard
      tone="danger"
      role="alert"
      title={detailError}
      noMake={!!detailRetry}
      actions={detailRetry ? (
        <Button variant="secondary" size="sm" className={NOTICE_CONTROL} disabled={busy || retrying}
          data-make-minutes={detailRetry.kind === "retry" ? "" : undefined} onClick={() => void onRetry()}>{detailRetry.kind === "retry"
            ? send.label("다시 시도", { write: detailRetry.opts?.operation !== "transcript_only", voice: detailRetry.opts?.operation !== "author_only" && !detailRetry.opts?.memoOnly && !detailRetry.opts?.acceptLow })
            : detailRetry.kind === "finalize" ? send.label("다시 시도") : "다시 시도"}</Button>
      ) : undefined}
    />
  );
}

export interface EmptyNotice { tone: NoticeTone; title: string; desc?: ReactNode; action: ReactNode }

export function NotificationStack<K extends string>({ notices, make = null, empty = null }: { notices: NoticeStack<K>; make?: ReactNode; empty?: EmptyNotice | null }) {
  const { order, render } = notices;
  const [lead, ...rest] = order;
  const [open, setOpen] = useState(false);
  const reduced = useReducedMotion();
  if (!lead) {
    return empty ? <BareNotices><NoticeCard tone={empty.tone} title={empty.title} desc={empty.desc} actions={empty.action} /></BareNotices> : null;
  }
  const more = rest.length > 0 ? (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button type="button" aria-label={`그 밖의 알림 ${rest.length}건 보기`} className="-my-0.5 inline-flex h-7 shrink-0 cursor-pointer items-center gap-1 rounded-sm border border-line bg-surface px-2 text-(length:--rm-size-label) font-medium tabular-nums text-fg-muted hover:bg-hover hover:text-fg max-sm:h-11 pointer-coarse:min-h-11">외 {rest.length}건<ChevronDown aria-hidden className="size-3.5" /></button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-[min(20rem,calc(100vw-2.5rem))] max-h-[min(60dvh,420px,var(--radix-popover-content-available-height))] overflow-y-auto p-2.5">
        <motion.div initial={reduced ? false : { opacity: 0, y: -4, scale: 0.98 }} animate={{ opacity: 1, y: 0, scale: 1 }} transition={reduced ? { duration: 0 } : { type: "spring", stiffness: 420, damping: 32 }}>
          <p className="px-1 pb-2 text-(length:--rm-size-label) font-semibold text-fg">그 밖의 알림 {rest.length}건</p>
          <BareNotices>
            <div className="flex flex-col gap-2">
              {rest.map((key) => <div key={key}>{render(key)}</div>)}
            </div>
          </BareNotices>
        </motion.div>
      </PopoverContent>
    </Popover>
  ) : null;
  return (
    <NoticeSlotContext.Provider value={{ make, more }}>
      <div>{render(lead)}</div>
    </NoticeSlotContext.Provider>
  );
}

export function BodyNotices({ empty = null, make = null }: { empty?: EmptyNotice | null; make?: ReactNode }) {
  const notices = useMeetingNotices();
  if (!notices.order.length && !empty) return null;
  return <NoticePlace><NotificationStack notices={notices} make={make} empty={empty} /></NoticePlace>;
}

export function NoticePlace({ children }: { children: ReactNode }) {
  return (
    <div className="px-5 pt-4 sm:px-8">
      <div className="notice-slot">{children}</div>
    </div>
  );
}

export function useMeetingNotices(): MeetingNotices {
  const { selected, retrying, trashedSid, detailError, restoreOffer } = useStore(pastStore);
  const handoff = useMinutesHandoff(selected?.session_id ?? null);
  const refusal = useStore(joinRefusal);
  const recoveryOffered = useRecoveryOffered(selected ?? null);
  const send = useSend(selected?.session_id, selected?.author_model);
  const flow = useStore(flowStore);
  const dockOn = useStore(dockAlreadySaysIt, (d) => d.on);
  const addedSid = useStore(materialsAdded, (m) => m.sid);
  const deviceItems = useStore(deviceNotices, (d) => d.items);
  const saveFailedKey = useStore(saveFailure, (f) => f.key);
  const upload = useStore(uploadNotice);
  const deleted = selected?.status === "deleted" || bucketOf(selected) === "deleted";
  const automaticPurge = useTrashPurgePolicy(deleted);
  const ws = useStore(wsStore());
  const wiki = wikiNotice(ws);
  const op = wsOp();
  const edit = useStore(editStore());
  const wikiPrivate = useWikiPrivate(selected?.session_id ?? "", `${selected?.project_source ?? ""}/${selected?.project_id ?? ""}`);
  const device = useDevice();
  const live = useStore(liveStore);
  if (!selected) return NONE;
  const sid = selected.session_id;
  const deviceRow = deleted ? undefined : Object.values(deviceItems).map((n) => ({ n, v: noticeView(n) }))
    .find(({ n, v }) => n.meeting.sid === sid && v.needsPerson && n.key !== handoff?.key);
  const liveRow = live.sessions[sid];
  const localRecording = device.at === "meeting" && device.sid === sid && device.phase === "recording";
  const movedToTrash = deleted && trashedSid === sid;
  const here = ws.sid === sid;
  const hasMinutes = (here && (!!ws.docHtml || !!ws.docRaw)) || !!selected.minutes_current_version;
  const editing = edit.open && edit.sid === sid;
  const stage = here ? ws.lastJobStage || ws.lastFetchStage : "";
  const busy = retrying || editing || isLive(selected) || WORKING_STAGES.has(stage) || stage === "awaiting_answer";
  const issues = recordingIssues(selected);
  const combined = languageCoversLow(selected);
  const showTranscriptCheck = here && ws.transcriptCheck;
  const visibleIssues = showTranscriptCheck
    ? issues.filter((i) => i.kind !== "language_mismatch" && i.kind !== "transcript_low")
    : issues;
  const attachmentLoadFailure = here ? ws.attachmentLoadFailure : null;
  const progress = here && !deleted && reviewWork(ws);
  const recoveryCopy = recoveryNotice(ws.recovery);
  const reviewError = ws.reviewRequestError?.version === ws.currentVersion ? ws.reviewRequestError.line : "";
  const showReviewAction = ws.reviewResume && ws.currentVariant === "main" &&
    ws.currentVersion != null && ws.recovery?.target_version === ws.currentVersion && !progress && !ws.recoveryStatusError;
  const activeSrc = (liveRow?.status === "recording" ? liveRow : null) ?? (selected.status === "recording" ? selected : null);
  const portalActive = activeSrc?.recording_source === "portal_recording";
  const waitingForFinish = portalActive || !!(liveRow?.recording_finish_pending ?? selected.recording_finish_pending);
  const prematureTotal = waitingForFinish && ws.recovery?.phase === "chunk-total-missing";
  const showRecovery = here && !ws.transcriptCheck && !prematureTotal && (ws.recoveryStatusError ||
    showReviewAction || (!progress && !!reviewError) || (!ws.reviewResume && !!ws.recoveryLine));
  const audio = deleted ? null : audioNote(selected, liveRow, live.link, { hasMinutes, localRecording });
  const baseNotices = visibleDetailNotices(selected).filter((key): key is Exclude<DetailNoticeKey, "finalize"> => {
    if (key === "finalize") return false;
    if (key === "deleted") return deleted;
    if (key === "stalled") return !deleted && isStalled(selected);
    if (key === "backup") return !deleted && !isStalled(selected) && canEndPausedRecording(selected);
    if (key === "issues") return visibleIssues.length > 0;
    if (key === "silent" || key === "unsafe") return isSilentAudio(selected);
    if (key === "dropout") return !isSilentAudio(selected) && !!dropoutText(selected);
    return !deleted && !isSilentAudio(selected) && selected.review_stage === "transcript_low" && !(here && ws.transcriptCheck);
  });
  const sameAudioRecovery = audio?.kind === "unconfirmed" && AUDIO_ARRIVAL_PHASES.has(ws.recovery?.phase ?? "")
    && !ws.recoveryStatusError && !showReviewAction && !(reviewError && !progress);
  const drafting = !hasMinutes && (WORKING_STAGES.has(stage) || stage === "awaiting_answer");
  const audioKey: NoticeKey | null = !audio || drafting ? null
    : audio.kind === "received" || audio.kind === "backup" ? "audio_info" : "audio";
  const hasDoc = here && (!!ws.docHtml || !!ws.docRaw);
  const working = here && !deleted && WORKING_STAGES.has(stage);
  const choices = rebuildChoices(selected, { deleted, confirmed: here && !!ws.confirmed });
  const recommended = choices.recommended?.text ? choices.recommended : null;
  const docError = here && !deleted && !hasDoc && !!ws.docError;
  const eop = editOp();
  const editNote = edit.noteFor === sid ? edit.note.filter((line) => line !== PERSONAL_CANCEL_NOTE) : [];
  const offer = !deleted && !movedToTrash && restoreOffer?.sid === sid ? restoreOffer : null;
  const finishRequested = liveRow?.recording_finish_requested ?? selected.recording_finish_requested;
  const backupLive = deleted || localRecording || finishRequested || !activeSrc ? "" : backupText(liveRow?.backup_sources ?? selected.backup_sources);
  const joinState = joinOffer(liveRow, joinDevice(device, live.link));
  const refused = deleted ? "" : standingRefusal(refusal, sid, liveRow)?.reason ?? "";
  const blocked = deleted || refused || joinState.kind !== "blocked" ? "" : joinState.reason;
  const blockedByBackup = !!backupLive && blocked === JOIN_REASONS["backup-taken"];
  const coEdit = deleted || editing ? "" : coEditBlockReason(otherEditorNames(live.presence, sid, live.me?.screen));
  const missingSources = !here || deleted || editing ? [] : missingContextSources(ws.contextStatus ?? selected.context_status);
  const waitingDevice = !!handoff && !deleted && !hasMinutes && !drafting;
  const outcome = !dockOn && !deleted && flow.recordingSid === sid && flow.mode === "idle" && !flow.jobActive && !IDLE_HINTS.has(flow.stateText);
  const following = isFollowerRecording(device, selected) && !deleted && !ws.visible && !hasWork(selected) && !handoff && !finishRequested;
  const recovery = recoveryOffered && !deleted ? <RecordingRecovery key={`${sid}:${selected.note_revision ?? ""}`} meeting={selected} /> : null;
  const shown = new Set<NoticeKey>([
    ...baseNotices,
    ...(detailError ? ["detail_error" as const] : []),
    ...(working ? ["working" as const] : progress ? ["review" as const] : []),
    ...(here && !deleted && stage === "awaiting_answer" ? ["await" as const] : []),
    ...(docError ? ["doc_error" as const] : here && !deleted && ws.docFailed ? ["doc_raw" as const] : []),
    ...(recommended && !working ? ["recommend" as const] : []),
    ...(!deleted && stage === "transcript_completed" && !recommended ? ["transcribed" as const] : []),
    ...(audioKey ? [audioKey] : []),
    ...(showTranscriptCheck ? ["transcript_check" as const] : []),
    ...(showRecovery && !sameAudioRecovery ? ["recovery" as const] : []),
    ...(attachmentLoadFailure ? ["attachments" as const] : []),
    ...(refused ? ["join_refused" as const] : blocked && !blockedByBackup ? ["join_blocked" as const] : []),
    ...(editNote.length ? ["edit_note" as const] : []),
    ...(deviceRow ? ["device_audio" as const] : []),
    ...(waitingDevice ? ["handoff" as const] : []),
    ...(upload.sid === sid && !deleted ? ["upload" as const] : []),
    ...(here && !deleted && ws.versionError ? ["versions_error" as const] : []),
    ...(offer ? ["restore" as const] : []),
    ...(outcome ? ["outcome" as const] : []),
    ...(missingSources.length ? ["context" as const] : []),
    ...(here && !deleted && addedSid === sid && ws.currentVersion != null ? ["materials_added" as const] : []),
    ...(WIKI_FEATURES && here && !deleted && ws.confirmLine && ws.confirmFailed ? ["confirm_failed" as const] : []),
    ...(WIKI_FEATURES && here && !deleted && wiki?.alert ? ["wiki_failed" as const] : []),
    ...(wikiPrivate && here && !deleted ? ["wiki_private" as const] : []),
    ...(recovery && !audioKey ? ["device_recovery" as const] : []),
    ...(coEdit ? ["coedit" as const] : []),
    ...(backupLive ? ["backup_live" as const] : []),
    ...(following ? ["following" as const] : []),
  ]);
  const order = PRIORITY.filter((key) => shown.has(key));

  const render = (key: NoticeKey): ReactNode => {
    if (key === "detail_error") return <DetailErrorNotice />;
    if (key === "working") return <WorkCard />;
    if (key === "review") return <WorkCard review />;
    if (key === "await") return <AwaitCard />;
    if (key === "doc_error" || key === "doc_raw") {
      const raw = key === "doc_raw";
      return (
        <NoticeCard
          tone={raw ? "neutral" : "danger"}
          role={raw ? "status" : "alert"}
          title={raw ? "서식을 불러오지 못해 원문을 표시합니다" : "회의록을 불러오지 못했습니다"}
          desc={ws.docError || undefined}
          noMake
          actions={<Button variant="secondary" size="sm" className={NOTICE_CONTROL}
            onClick={() => void op.refreshDoc(ws.docErrorVersion ?? (raw ? ws.currentVersion : null) ?? "current", ws.docErrorVariant || ws.currentVariant)}>다시 불러오기</Button>}
        />
      );
    }
    if (key === "recommend") {
      if (!recommended) return null;
      const [reason, advice] = recommended.text.replace(/\.$/, "").split(". ");
      return (
        <NoticeCard
          tone="warn"
          role="status"
          title={advice ?? reason}
          desc={advice ? `${reason}.` : undefined}
          noMake
          actions={<>
            {recommended.transcribe ? (
              <Button variant="secondary" size="sm" className={NOTICE_CONTROL} disabled={busy} onClick={() => void retryDetail({ operation: "transcript_only" })}><AudioLines />{send.label("녹취록 다시 전사", { write: false })}</Button>
            ) : null}
            {recommended.write ? (
              <Button variant="secondary" size="sm" className={NOTICE_CONTROL} disabled={busy} onClick={() => void retryDetail({ operation: "author_only" })}><FilePenLine />{send.label("회의록 다시 작성", { voice: false })}</Button>
            ) : null}
          </>}
        />
      );
    }
    if (key === "transcribed") {
      const waitingConsent = !hasMinutes && selected.awaiting_reference_consent === true;
      return (
        <NoticeCard
          tone="neutral"
          role="status"
          title={hasMinutes ? STAGE_META.transcript_completed.text : "녹취록을 만들었습니다"}
          desc={waitingConsent ? "사내 자료를 AI에 보낼지 확인이 필요해 녹취까지 먼저 만들었습니다. 「회의록 만들기」를 눌러 확인하면 이어서 작성합니다." : undefined}
        />
      );
    }
    if (key === "attachments") {
      if (!attachmentLoadFailure) return null;
      return (
        <NoticeCard
          tone="warn"
          role="status"
          title="첨부 파일 목록을 불러오지 못했습니다"
          desc={attachmentLoadFailure.reason}
          actions={<>
            <Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={attachmentLoadFailure.retry}>다시 불러오기</Button>
          </>}
        />
      );
    }
    if (key === "deleted") {
      return (
        <NoticeCard
          tone="warn"
          title="휴지통에 있는 회의입니다"
          desc={movedToTrash
            ? `회의가 휴지통으로 옮겨졌고, 쓰던 초안은 보존됐습니다. ${automaticPurge ? "30일 안에 " : ""}휴지통에서 복원하면 이어서 쓸 수 있습니다.`
            : automaticPurge ? "삭제 후 30일 안에 복원할 수 있으며, 이후에는 완전히 삭제됩니다." : TRASH_RESTORE_HINT}
          actions={<>{movedToTrash ? (
            <Button variant="primary" size="sm" className={NOTICE_CONTROL} onClick={() => void restoreSession(selected.session_id)}>
              <ArchiveRestore />복원
            </Button>
          ) : null}</>}
        />
      );
    }
    if (key === "stalled") return <StalledNotice s={selected} />;
    if (key === "backup") return <BackupStopNotice s={selected} />;
    if (key === "audio" || key === "audio_info") {
      return audio ? <AudioNotice s={selected} note={audio} hasMinutes={hasMinutes} recovery={recovery} /> : null;
    }
    if (key === "join_refused" || key === "join_blocked") {
      const copy = splitLead(refused || blocked);
      return <NoticeCard tone={refused ? "danger" : "neutral"} role={refused ? "alert" : "status"} title={copy.title} desc={copy.desc} noMake />;
    }
    if (key === "following") return <FollowingNotice session={selected} />;
    if (key === "coedit") {
      const copy = splitLead(coEdit);
      return <NoticeCard tone="neutral" role="status" title={copy.title} desc={copy.desc} noMake />;
    }
    if (key === "backup_live") {
      return <NoticeCard tone="neutral" role="status" title={backupLive} desc={blockedByBackup ? blocked : undefined} noMake />;
    }
    if (key === "edit_note") {
      const [first, ...others] = editNote;
      return (
        <NoticeCard
          tone="neutral"
          role="status"
          title={first.replace(/\.$/, "")}
          desc={others.length ? others.map((line) => <span key={line} className="mt-1 block first:mt-0">{line}</span>) : undefined}
          noMake
          quiet={<Button variant="ghost" size="sm" className={NOTICE_CONTROL} onClick={() => eop.dismissNote()}>닫기</Button>}
        />
      );
    }
    if (key === "device_audio") {
      if (!deviceRow) return null;
      const { n, v } = deviceRow;
      const copy = splitLead(v.body);
      const acts = v.actions.filter((a) => a !== "discard" && a !== "open");
      return (
        <NoticeCard
          tone={v.tone}
          role={v.tone === "danger" ? "alert" : "status"}
          title={copy.title}
          desc={saveFailedKey === n.key ? `${copy.desc ?? ""} ${SAVE_FAILED_TEXT}`.trim() : copy.desc}
          noMake
          actions={acts.length ? acts.map((a) => (
            <Button key={a} variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={() => runDeviceAction(n.key, a)}>{ACTION_LABEL[a]}</Button>
          )) : undefined}
          quiet={v.actions.includes("discard") ? (
            <Button variant="danger" size="sm" className={NOTICE_CONTROL} onClick={() => runDeviceAction(n.key, "discard")}>{ACTION_LABEL.discard}</Button>
          ) : undefined}
        />
      );
    }
    if (key === "upload") {
      const copy = splitLead(upload.text);
      return (
        <NoticeCard
          tone={upload.tone}
          role={upload.tone === "danger" ? "alert" : "status"}
          title={copy.title}
          desc={copy.desc}
          noMake
          quiet={<Button variant="ghost" size="sm" className={NOTICE_CONTROL} onClick={() => uploadNotice.set({ sid: null, tone: "warn", text: "" })}>닫기</Button>}
        />
      );
    }
    if (key === "handoff") {
      if (!handoff) return null;
      const view = noticeView(handoff);
      const copy = splitLead(view.body);
      return (
        <NoticeCard
          tone="progress"
          role="status"
          title={copy.title}
          desc={saveFailedKey === handoff.key ? `${copy.desc ?? ""} ${SAVE_FAILED_TEXT}`.trim() : copy.desc}
          noMake
          actions={view.actions.includes("save") ? (
            <Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={() => saveNoticeAudio(handoff.key)}>{ACTION_LABEL.save}</Button>
          ) : undefined}
        />
      );
    }
    if (key === "versions_error") {
      return (
        <NoticeCard
          tone="danger"
          role="alert"
          title="판본 목록을 불러오지 못했습니다"
          desc={ws.versionError}
          noMake
          actions={<Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={() => void op.refreshVersions()}>다시 불러오기</Button>}
        />
      );
    }
    if (key === "restore") {
      if (!offer) return null;
      return (
        <NoticeCard
          tone="warn"
          role="status"
          title={offer.infoOnly ? "이 기기에 보관한 회의 정보를 다시 넣을까요?"
            : offer.memoOnly ? "저장하지 못해 이 기기에 보관한 메모를 다시 넣을까요?"
            : "휴지통에 있는 동안 적은 회의 정보와 메모를 다시 넣을까요?"}
          desc={<>
            <span className="block">{offer.infoOnly ? "현재 메모는 그대로 둡니다." : offer.memoOnly ? "지금 메모는 지우지 않고 새 줄로 넣습니다." : "지금 적힌 글은 지우지 않습니다."}</span>
            {offer.infoOnly && offer.storage !== "draft" ? <span className="mt-1 block">창을 닫으면 보관한 회의 정보가 사라질 수 있습니다.</span> : null}
            {(offer.remaining ?? 1) > 1 ? <span className="mt-1 block">보관한 글이 {offer.remaining}개 있습니다. 최근 글부터 하나씩 확인해 주세요.</span> : null}
          </>}
          detail={noticeParts.kept ? (
            <details className="group mt-1.5 text-(length:--rm-size-label) text-fg-muted">
              <summary className="inline-flex cursor-pointer select-none list-none items-center gap-0.5 font-medium hover:text-fg max-sm:min-h-11 pointer-coarse:min-h-11 [&::-webkit-details-marker]:hidden">
                <ChevronRight aria-hidden className="size-3.5 transition-transform group-open:rotate-90" />보관한 내용 보기
              </summary>
              {noticeParts.kept(offer.sid)}
            </details>
          ) : null}
          noMake
          actions={<Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={acceptRestoreOffer}>다시 넣기</Button>}
          quiet={<Button variant="ghost" size="sm" className={NOTICE_CONTROL} onClick={dismissRestoreOffer}>버리기</Button>}
        />
      );
    }
    if (key === "outcome") {
      const copy = splitLead(flow.stateText);
      return (
        <NoticeCard
          tone={flow.tone === "warn" || flow.tone === "danger" ? flow.tone : "neutral"}
          role="status"
          title={copy.title}
          desc={copy.desc}
          detail={flow.stateDetail ? <DeviceRows label="자세히" rows={[{ id: "detail", name: flow.stateDetail, state: "" }]} /> : null}
          noMake
        />
      );
    }
    if (key === "context") {
      return (
        <NoticeCard
          tone="warn"
          role="status"
          title="참고 자료 일부를 확인하지 못했습니다"
          desc="회의록에 빠졌을 수 있습니다. 자료가 복구된 뒤 회의록을 다시 만들면 연결을 다시 확인합니다."
          detail={<DeviceRows label="자료별 상태" rows={missingSources.map(({ key: id, source }) => ({
            id,
            name: ({ search: "근거 검색", projects: "사업 자료", vocabulary: "표기 단어집", weekly_plan: "주간계획 자료" } as Record<string, string>)[id] ?? id,
            state: contextSourceLabel(source),
          }))} />}
          noMake
        />
      );
    }
    if (key === "materials_added") {
      return (
        <NoticeCard
          tone="neutral"
          role="status"
          title="자료가 추가됐습니다"
          desc="회의록을 다시 만들면 추가한 자료가 반영됩니다."
          quiet={<Button variant="ghost" size="sm" className={NOTICE_CONTROL} onClick={() => materialsAdded.set({ sid: null })}>닫기</Button>}
        />
      );
    }
    if (key === "confirm_failed") {
      return (
        <NoticeCard
          tone="warn"
          role="status"
          title={ws.confirmLine.replace(/\.$/, "")}
          noMake
          actions={<Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={() => void op.onConfirmOpen()}>다시 시도</Button>}
        />
      );
    }
    if (key === "wiki_private") return <WikiPrivateNotice sid={sid} />;
    if (key === "wiki_failed" && wiki) {
      const retry = wiki.retry === "status" ? { label: "다시 확인", disabled: false, run: op.refreshWikiStatus }
        : wiki.retry === "approve" ? { label: "다시 시도", disabled: ws.wikiBusy, run: op.onWikiApprove }
        : wiki.retry === "reflect" ? { label: "다시 시도", disabled: ws.wikiBtnDisabled, run: reflectWiki }
        : null;
      return (
        <NoticeCard
          tone={retry ? "danger" : "neutral"}
          role={retry ? "alert" : "status"}
          {...splitLead(wiki.line)}
          noMake
          actions={retry ? <Button variant="secondary" size="sm" className={NOTICE_CONTROL} disabled={retry.disabled} onClick={() => void retry.run()}>{retry.label}</Button> : undefined}
        />
      );
    }
    if (key === "device_recovery") {
      return (
        <NoticeCard
          tone="neutral"
          role="status"
          title="기기에 남은 녹음으로 복구할 수 있습니다"
          desc="자동으로 보내기가 끝나지 않았다면 녹음한 기기에 남은 원본을 확인해 주세요."
          noMake
          actions={recovery}
        />
      );
    }
    if (key === "transcript_check") return <TranscriptDecision />;
    if (key === "recovery") {
      if (!has("review") && showReviewAction && !ws.recoveryStatusError) {
        const byAi = !!findVersion(ws.versionIndex, ws.currentVersion)?.profile?.writer;
        return <NoticeCard tone="neutral" role="status" title={byAi ? "AI가 작성한 초안입니다" : "녹취에서 발언을 추린 초안입니다"}
          desc={byAi ? "녹취와 대조해 결정 내용과 담당자를 직접 확인하세요."
            : "문서 구성을 확인했습니다. 녹취와 대조해 결정 내용과 담당자를 직접 확인하세요."} noMake />;
      }
      const interrupted = ws.recovery?.reason_code === "author_interrupted";
      const reviewFailed = ws.recovery?.review_job?.stage === "failed";
      const failed = !!ws.recoveryStatusError || ws.recovery?.phase === "minutes_failed";
      const title = ws.recoveryStatusError ? ws.recoveryStatusMessage
        : reviewError && !progress ? "검토를 시작하지 못했습니다"
        : showReviewAction ? (interrupted ? `v${ws.currentVersion} 검토가 중단됐습니다`
          : reviewFailed ? "검토를 마치지 못했습니다" : `v${ws.currentVersion} 검토가 남았습니다`)
        : recoveryCopy?.title ?? ws.recoveryLine;
      return (
        <NoticeCard tone={failed ? "danger" : "warn"} role={failed ? "alert" : "status"}
          title={typeof title === "string" ? cleanUserError(title) : title}
          desc={ws.recoveryStatusError ? undefined : reviewError && !progress ? cleanUserError(reviewError)
            : showReviewAction ? "검토 모델을 1회 호출합니다." : recoveryCopy?.detail ?? (ws.recoveryDetail ? cleanUserError(ws.recoveryDetail) : undefined)}
          actions={<>{ws.recoveryStatusError ? (
            <Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={() => void op.refreshRecoveryStatus()}>다시 확인</Button>
          ) : showReviewAction ? (
            <Button variant="secondary" size="sm" className={NOTICE_CONTROL} onClick={() => void op.onReviewResume()}>{send.label("검토 이어하기", { voice: false })}</Button>
          ) : null}</>}
        />
      );
    }
    if (key === "issues") {
      const onlyGap = visibleIssues.length === 1 && visibleIssues[0].kind === "audio_gap";
      const gapRange = onlyGap ? issueRangeText(visibleIssues[0]) : "";
      const canRetranscribeIssue = !showTranscriptCheck
        && !deleted
        && selected.status !== "preparing"
        && selected.status !== "recording"
        && visibleIssues.some((i) => i.kind === "language_mismatch" || i.kind === "transcript_low");
      return (
        <NoticeCard
          tone="warn"
          title={onlyGap
            ? (gapRange ? `${gapRange} 구간의 음성이 빠졌습니다` : "녹음 일부 구간의 음성이 빠졌습니다")
            : "녹음·전사 상태를 확인해 주세요"}
          desc={onlyGap
            ? "빠진 구간은 회의록에 반영되지 않습니다. 녹취를 함께 확인하거나 메모를 보태 주세요."
            : visibleIssues.map((issue, i) => {
              const range = issueRangeText(issue);
              const text = issue.kind === "audio_gap"
                ? (range
                  ? `${range} 구간의 음성이 빠졌습니다. 빠진 구간은 회의록에 반영되지 않습니다.`
                  : "녹음 일부 구간의 음성이 빠졌습니다. 녹취를 함께 확인해 주세요.")
                : issue.kind === "language_mismatch"
                  ? "설정한 대화 언어와 실제 발언이 다를 수 있습니다. 언어를 바꿔 다시 전사해 보세요."
                  : issue.kind === "transcript_low"
                    ? "음성이 작거나 흐려 일부만 전사됐습니다. 대화 언어를 확인하거나 메모를 보태 주세요."
                    : `${issue.label}. ${issueGuidance(issue, combined && issue.kind === "language_mismatch")}`;
              return <span key={i} className="mt-1 block first:mt-0.5">{text}</span>;
            })}
          actions={<>{canRetranscribeIssue ? (
            <Button variant="secondary" size="sm" className={NOTICE_CONTROL} disabled={busy} onClick={() => openDialog("retranscribe")}>{send.label("다시 전사 · 언어 변경")}</Button>
          ) : null}</>}
        />
      );
    }
    if (key === "silent" || key === "unsafe") {
      const memoOnly = isMemoOnly(selected);
      return (
        <NoticeCard
          tone={memoOnly ? "warn" : "danger"}
          role={memoOnly ? undefined : "alert"}
          title={memoOnly
            ? "음성 없이 메모만으로 작성한 회의록입니다"
            : "녹음에 소리가 들어오지 않았습니다"}
          desc={<>
            <span className="block">
              {memoOnly
                ? "메모에 없는 발언은 담기지 않았습니다. 메모를 보완한 뒤 다시 작성할 수 있습니다."
                : `현재 전사와 회의록은 부정확할 수 있습니다. 녹음한 PC의 마이크 음소거와 입력 장치를 확인하고, ${send.noAi ? "메모로 회의록을 쓰려면 작성 AI를 고르세요." : "이 회의는 메모만으로 다시 작성해 주세요."}`}
            </span>
            {!memoOnly && micCauseText(selected) ? <span className="mt-1 block">{micCauseText(selected)}</span> : null}
          </>}
          actions={<>{deleted || send.noAi ? null : (
            <Button
              variant={memoOnly ? "secondary" : "primary"}
              size="sm"
              className={NOTICE_CONTROL}
              title="전사 없이 메모·참석자·참고 자료만으로 회의록을 씁니다"
              disabled={busy}
              onClick={() => void retryDetail({ memoOnly: true })}
            >
              <FilePenLine />{send.label("메모만으로 작성", { voice: false })}
            </Button>
          )}</>}
        />
      );
    }
    if (key === "dropout") {
      return (
        <NoticeCard
          tone="warn"
          title={`${dropoutText(selected)} 구간에 소리가 녹음되지 않았습니다`}
          desc={"해당 구간의 발언은 회의록에 빠졌거나 부정확할 수 있습니다. 필요하면 녹취를 확인하거나 메모를 보태 주세요."
            + (backupMissedRemainingSilence(selected) ? " 예비 녹음으로도 이 구간을 채우지 못했습니다." : "")}
        />
      );
    }
    return (
      <NoticeCard
        tone="warn"
        title="녹음에서 말을 찾지 못했습니다"
        desc={send.noAi ? "대화 언어를 바꿔 다시 전사해 보세요. 메모로 회의록을 쓰려면 작성 AI를 고르세요." : "대화 언어를 바꿔 다시 전사하거나 메모만으로 작성할 수 있습니다."}
        actions={<>
          <Button
            variant="secondary"
            size="sm"
            className={NOTICE_CONTROL}
            disabled={busy}
            onClick={() => openDialog("retranscribe")}
          >
            {send.label("언어 바꿔 다시 전사")}
          </Button>
          {send.noAi ? null : <Button
            variant="secondary"
            size="sm"
            className={NOTICE_CONTROL}
            title="전사 없이 메모·참석자·참고 자료만으로 회의록을 씁니다"
            disabled={busy}
            onClick={() => void retryDetail({ memoOnly: true })}
          >
            <FilePenLine />{send.label("메모만으로 작성", { voice: false })}
          </Button>}
        </>}
      />
    );
  };
  return { order, render };
}
