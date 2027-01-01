import { liveNoteRevision, liveStore, onLive, serverDown } from "../../lib/live.ts";
import type { LiveSummary } from "../../lib/live-core.ts";
import { backupReady, chooseRecording, clearJoinRefusal, joinBlock, joinableRecordings, joinReason, recordingJoinChoice, refuseJoin } from "../../lib/recording-join.ts";
import { toast } from "../../lib/toast.ts";
import { cleanNoticeText, cleanUserError } from "../../lib/user-copy.ts";
import { gapPlacesText, rangeSeqs } from "../../lib/recording-gaps.ts";
import { askConfirm } from "../../lib/confirm.ts";
import { notifyJobStage, notifyRecordingSilence } from "../../lib/completion-alerts.ts";
import { AttachmentSubmissionCancelled, ShortRecordingCancelled, confirmShortRecording, isShortConfirmUiAvailable, postTranscribe, shortRecordingChoice } from "../../lib/attachment-submission.ts";
import { ReferenceConsentCancelled } from "../../lib/reference-consent.ts";
// 녹음 시작·조각 전송·중지·짧은 녹음 게이트·파일 올리기·참고 파일·전사 접수·작업 폴링.
// 옛 화면의 녹음·조각, 중지·업로드·첨부·접수·폴링, 복구 중 새 회의 부분을 DOM 대신 flowStore로 옮겼다.
// 함수 이름은 옛 화면과 같게 둔다(추적용). reg.flow 등록은 이 모듈 최상위에서 한다.
import { ApiError, errMsg, getJSON, isGoneError, postBinary, postJSON, q, retryable, untilSent, waitForRetry } from "../../lib/api.ts";
import {
  answeredIntake, awaitingKey, cachedIntake, cloudIntakeKnown, cloudRecordingOn, intakeSender, recordKeyAnswer, bundleUnsupported, putRecordingPart, putRecordingParts, recordingStatus, intakeForgotten, sealRecordingItem, sendViaIntake, cloudParts, unrecoverableFields,
  setRecordingPause, sha256Hex, startRecordingItem, type IntakeMeta, type IntakeSender, type RecordingSealMeta, type RetryPolicy,
} from "../../lib/intake.ts";
import { cancelGuard } from "../../lib/cancel-guard.ts";
import { bundleWaitMs, takeBundle } from "./bundle.ts";
import { pageAccountBlocked, session } from "../../lib/csrf.ts";
import { config, ATTACH_MAX_BYTES, ATTACH_MAX_COUNT, has, attachMaxMb } from "../../lib/config.ts";
import { dateInZone, fmtShort, zonedIso } from "../../lib/format.ts";
import { recordingExport } from "../../lib/webm-recording.ts";
import { jobsNeedOwner, needsTemporaryId, noteAuthorKnown, offlineScreen, pageUser, recordingGate, recordingPrincipal, rememberedRecordingOwner } from "../../lib/offline-shell.ts";
import { getNativeBridge, type NativeBridge, type NativeClaim, type NativeRecordingFinishedEvent, type NativeSegmentUploadStateEvent } from "../../lib/native-bridge.ts";
import { outbox, temporaryId, temporaryPrincipal, type JobUpdate, type OutAttachment, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { STAGE_META, TERMINAL_STAGES, WORKING_STAGES, queueText, workInfo, type WorkInfo } from "../../lib/policy.ts";
import { createStore } from "../../lib/store.ts";
import { refocusIfLost } from "../../lib/focus.ts";
import { reg } from "../../registry.ts";
import { applyJobQueue, currentRebuildJob, detailViewCurrent, finishRebuild, openLanding, pastStore } from "../past/past-store.ts";
import { TRASH_RESTORE_HINT, trashPolicy } from "../past/trash-copy.ts";
import { bindLocal, bindNote, flushLocalNote, infoOf, leaveEarlierNote, noteRevisionFor, noteStore, noteUnsaved, numberLocalNote, onNoteGone, reloadLocalNote, reopenLocalRecordingNote, retainRefusedInfo, setNoteInfo, settleNoteMemo, takeLocalNote, type NoteInfo } from "../note/note-store.ts";
import { optionsStore, projectOptions } from "../note/options.ts";
import { MEETING_PURPOSE_OPTIONS } from "../../lib/meeting-purpose.ts";
import { carryInto, carryNote, carryRecordingNote, promoteRecordingNote, takeRecordingNoteIntoStop, type HoldNote, type NoteCarry } from "../note/carry.ts";
import { deviceMeeting, ownsNote, viewOf, type DeviceMeeting } from "../note/device.ts";
import { claimLocalNote, closeRecordingNote, leftNotes, confirmNoteAuthor, hasText, hasUnnumberedNote, localNoteStore, openFollowUpNote, openRecordingNote, readLocalNote, recordingNote, recordingNoteOpen, releaseLocalNote, takeLeftNote, temporaryRecordingOf, writeLocalNote, EMPTY_LOCAL_INFO, type LocalNote } from "../note/local-note.ts";
import { fromWire, type StampClock, type WireBlock } from "../note/memo-core.ts";
import { authorPress, askToSendExcerpts, mustAskExcerpts, recordChoice, withPress, type Press } from "../note/press.ts";
import { announceCloudStart, ensurePrepared, heldNoteFor, preparedSettled, setPrepared } from "./prepared.ts";
import { flowStore, setFloatState, type DockMode, type FlowState } from "./flow-store.ts";
import { clearNotice, deviceNotices, discardBusyText, discardElsewhereText, discardConfirmText, GONE_DELETE_FAILED_TEXT, meetingLabel, noticeView, setNotice, temporaryAccount, type DeviceNotice, type MeetingRef, type NoticeAction, type NoticeState, type ServerCopy } from "./device-notices.ts";
import { pendingStore } from "./pending-audio.ts";
import { offerHandover, type HandAccount } from "./handover.ts";
import type { Tone } from "../../ui/status.tsx";
import type { Session } from "../../types.ts";
import { audioFileError, audioMime, validMeetingDate } from "./audio-file.ts";
import { createMicWatch, MIC_SILENT_PEAK, micProblemText, peakOf, SILENCE_ALERT_MS, systemSilentText, type MicProblem } from "./mic-silence.ts";
import { createCaptionInput, type CaptionInput } from "../../lib/caption-input.ts";
import { createCaptionResults } from "../../lib/caption-results.ts";
import { captionStreamPref, isCaptionStreamEnabled } from "../../lib/caption-stream-pref.ts";
import { hasLiveSystemAudio, listMics, macSystemAudio, micInfo, openMic, openSystemAudio, pickedInput, pickedMic, setPickedMic, stopCapture, SystemAudioShareError, SYSTEM_AUDIO_LABEL, SYSTEM_AUDIO_START_ENDED, type RecordingInput, type RecordingInputKind } from "./mic.ts";
import { recBody, recSetupValues, repeatFormFromPast, setRecSetup, type RepeatSeed } from "./rec-setup.ts";

const LAST_KEY = "ax-meetings-last-session";
const CHUNK_FETCH_TIMEOUT_MS = 60000;
export const UPLOAD_BTN_LABEL = "회의록 만들기";
export const SELECTIVE_MAKE_LABEL = "선택대로 회의록 만들기";
export const CHUNK_LOSS_HEAD =
  "녹음 일부가 서버에 도착하지 않아 회의록을 만들지 않았습니다. 녹음은 이 기기에 남아 있습니다. 목록에서 이 회의를 열어 다시 보내세요.";
export const CHUNK_UNASSEMBLED_HEAD =
  "서버가 받은 녹음 일부를 음성 파일에 붙이지 못해 회의록을 만들지 않았습니다. 녹음은 이 기기에 남아 있습니다. 목록에서 이 회의를 열어 다시 보내세요.";
export const DAMAGED_PART_HEAD =
  "서버가 받은 녹음 일부가 손상됐고 이 기기에도 원본이 없어 회의록을 만들지 않았습니다. 「다시 보내기」를 누르면 빠진 구간을 확인하고 남은 녹음으로 마칠 수 있습니다.";
export const DAMAGED_PART_FINISHED =
  "빠진 구간을 두고 녹음을 마쳤습니다.";
export const CLOUD_CHUNK_LOSS_HEAD =
  "녹음 일부가 클라우드에 도착하지 않아 회의록을 만들지 않았습니다. 녹음은 이 기기에 남아 있습니다. 목록에서 이 회의를 열어 다시 보내세요.";
export const EXCLUDED_CHUNK_HEAD =
  "서버가 먼저 마쳐 뒤에 도착한 일부는 회의록에 들어가지 않습니다.";
const IDLE_TEXT = "녹음을 시작하거나 녹음 파일을 선택하세요.";

export function chunkLossDetail(ref: string, missing: string, reason: string): string {
  return `${ref} · 빠진 조각 ${missing} · ${reason}`;
}

export function attachmentsHoldContinue(origin: string): string {
  return origin === "short"
    ? `「${UPLOAD_BTN_LABEL}」를 눌러 계속하세요`
    : `「${SELECTIVE_MAKE_LABEL}」를 눌러 계속하세요`;
}

export function excludedChunkDetail(count: number, seqs: string): string {
  return `빠진 조각 ${count}건(${seqs}번)`;
}

let mediaRecorder: MediaRecorder | null = null;
let audioStream: MediaStream | null = null;
type RecordingStart = { stream: MediaStream | null; job: OutJob | null; released?: boolean };
let starting: RecordingStart | null = null;
let recordingStartGeneration = 0;
let timerId: number | null = null;
let startEpoch = 0;
let inputsFixupPending = false;
let uploadFixupPending = false;
/** 마침이 저장하지 못한 칸. 다시 저장은 이 칸만 보낸다(저장된 메모를 방 밖에서 덮어 동료가 고친 것을 지우지 않게). */
let fixupFields: Array<"memo_blocks" | "participants_text"> = [];
let uploadForceShort = false;
let uploadFileKey: string | null = null;
let pendingUploadFile: File | null = null;
let attachmentsHold: { origin: string; job: OutJob | null; retryHeldJob?: true } | null = null;
// 녹음 중 마이크 음량 표시용(새 기능, 녹음 동작에는 영향 없음).
let analyser: AnalyserNode | null = null;
let audioCtx: AudioContext | null = null;
const micWatch = createMicWatch();
let silenceBuf: Float32Array<ArrayBuffer> | null = null;
/** 이번 녹음의 마이크 경고 기록(마칠 때 서버에 남긴다)과 경고 문구에 쓸 장치 이름·다른 마이크 수. */
let micEvents: { sec: number; kind: string; gap_sec?: number }[] = [];
let micLabel = "";
let micAlert: { since: number; sent: boolean } | null = null;
let micOthers = 0;
/** 마지막으로 사건 목록을 서버에 미리 보낸 벽시계 시각. */
let micReportAt = 0;
/** 녹음 중 사건 목록을 다시 보내는 간격. 마침·봉인 전에 창이 닫혀도 기록이 남게 한다(#552). */
const MIC_REPORT_MS = 30000;

let job: OutJob | null = null;          // 이 창에서 지금 녹음 중인(또는 막 만든 올리기) 보관 작업. 마무리 함수들은 이 전역을 읽지 않고 인자로 받은 작업만 다룬다.
const active = new Set<OutJob>();       // 이 창에서 아직 마무리 중인 보관 작업(새 녹음이 그 참고 파일을 넘겨받지 않게)
const locks = new Map<string, () => void>();
let lastExtraPaths: string[] = [];
let storedOk = false;                   // 이 기기 보관 가능 여부(문구용)
void outbox.ok().then((v) => { storedOk = v; });
/** 아직 확인되지 않은 기기 보관 조각 수(1조각 ≈ 1초). 줄(녹음)마다 따로 세고,
 *  지금 도크가 맡은 녹음(pendingOwner) 것만 화면에 싣는다. 전역 하나로 세면
 *  새 녹음이 이전 녹음의 밀린 조각을 지우고, 늦게 온 이전 응답이 새 녹음 수를 깎는다.
 *  flowStore와 따로 둔다(기존 도크 스냅샷 비교를 깨지 않게). */
const producedByLane = new Map<string, number>();
const pendingByLane = new Map<string, Set<number>>();
let pendingOwner: string | null = null;
function syncPending() {
  if (!pendingOwner) {
    pendingStore.set({ pendingSec: null, producedSec: null, owner: null });
    return;
  }
  pendingStore.set({
    pendingSec: pendingByLane.get(pendingOwner)?.size ?? 0,
    producedSec: producedByLane.get(pendingOwner) ?? 0,
    owner: pendingOwner,
  });
}
function trackProduced(sid: string, seq: number) {
  producedByLane.set(sid, (producedByLane.get(sid) ?? 0) + 1);
  let s = pendingByLane.get(sid);
  if (!s) { s = new Set(); pendingByLane.set(sid, s); }
  s.add(seq);
  if (pendingOwner === sid) syncPending();
}
/** 확인된 조각을 한 번만 차감한다. 다시 보낸 같은 조각이 또 와도 두 번 세지 않는다. */
function trackAcked(sid: string, seq: number): boolean {
  const s = pendingByLane.get(sid);
  if (!s || !s.has(seq)) return false;
  s.delete(seq);
  if (pendingOwner === sid) syncPending();
  return true;
}
/** 마침 때 서버가 빠뜨렸다고 한 조각을 기다림에 되돌린다(만든 수는 그대로). */
function trackRequeued(sid: string, seq: number) {
  let s = pendingByLane.get(sid);
  if (!s) { s = new Set(); pendingByLane.set(sid, s); }
  if (!s.has(seq)) {
    s.add(seq);
    if (pendingOwner === sid) syncPending();
  }
}
/** 이 녹음의 수를 화면에 싣는다. 이미 센 값은 그대로 둔다(뒤에서 잇는 작업도 합친다). */
function ownPending(sid: string) {
  pendingOwner = sid;
  if (!pendingByLane.has(sid)) pendingByLane.set(sid, new Set());
  if (!producedByLane.has(sid)) producedByLane.set(sid, 0);
  syncPending();
}
/** 도크가 다른 일로 넘어가면 화면을 비운다. 뒤에서 오는 응답은 각자 줄에 남아 dock 수를 건드리지 않는다. */
function disownPending() {
  pendingOwner = null;
  syncPending();
}
/** Forget only the deleted recording, after its local audio has been removed. */
function clearDeletedPending(key: string, sid: string | null) {
  unsavedRecoveryStops.delete(key);
  for (const k of sid && sid !== key ? [sid, key] : [key]) {
    producedByLane.delete(k);
    pendingByLane.delete(k);
    if (pendingOwner === k) disownPending();
  }
}
/** 시험용: 줄별 개수와 화면 맡김을 모두 비운다. */
export function __resetPendingForTest(): void {
  producedByLane.clear();
  pendingByLane.clear();
  pendingOwner = null;
  syncPending();
}
/** 도크 주인 번호. 새 녹음·올리기·넘겨받기가 도크를 가져갈 때 1 오른다. 마무리·진행 확인은 시작 때 번호를
 *  쥐고, 번호가 바뀌면 도크·입력칸·참고 파일 목록을 건드리지 않고 뒤에서 마저 끝낸다(-1 = 처음부터 뒤에서). */
let dockGen = 0;
const front = (g: number) => g === dockGen;
const SERVER_STUCK_MS = 5 * 60 * 1000;  // 서버 오류가 이만큼 이어지면 기다림 문구를 경고로 바꾼다
/** Server-side forced stop for long recordings (mirrors RECORDING_AUTO_STOP_SEC = 4h). */
const RECORDING_AUTO_STOP_SEC = 4 * 3600;
/** No chunk for this long while recording means nothing is being saved (#312). */
export const CHUNK_STALL_MS = 3000;
/** Stall warning shown in the dock status line while no chunk arrives. */
export const CHUNK_STALL_TEXT = "녹음이 저장되지 않고 있습니다 · 마이크·화면을 확인하세요";
export const SYSTEM_AUDIO_STALL_TEXT = "녹음이 저장되지 않고 있습니다 · 브라우저의 소리 공유 상태를 확인하세요";
const stallText = (kind: RecordingInputKind | undefined) => kind === "system" ? SYSTEM_AUDIO_STALL_TEXT : CHUNK_STALL_TEXT;
let lastChunkAt = 0;
/**
 * Pause: wall-clock ms when the user paused, 0 when not paused. MediaRecorder.pause() stops the chunks, so the
 * server (direct) or the cloud Worker (cloud) is told too (signalPause), or the recording would be judged disconnected.
 */
let pausedAt = 0;
/** Wall-clock ms of finished pauses. The server's 4h auto-stop counts recorded time, so pauses are left out of it. */
let pausedTotalMs = 0;
/** Seconds of the wall clock that passed with no audio being produced (stalls, recovery, sleep). */
let silentSec = 0;
/** Recording length that counts only time audio was produced. Chunk counts are not a clock: real chunks run a little over a second. */
function audioElapsed(now: number): number {
  if (pausedAt) now = pausedAt;  // paused: the clock is frozen at the moment of the pause
  const pending = Math.max(0, (now - lastChunkAt - CHUNK_STALL_MS) / 1000);
  return Math.max(0, (now - startEpoch) / 1000 - silentSec - pending);
}
/** Audio is flowing again (or the recorder was replaced): book any silent gap and restart the stall clock. */
function closeSilence(now: number) {
  if (pausedAt) return;  // paused time is booked once, on resume
  // 화면이 꺼진 동안(복귀 신호 전에 쌓인 조각이 먼저 오는 경우 포함) 시간은 무음으로 깎지 않는다. 공백은 회의 뒤 서버가 잰다.
  if (hiddenAt) { lastChunkAt = now; return; }
  silentSec += Math.max(0, (now - lastChunkAt - CHUNK_STALL_MS) / 1000);
  lastChunkAt = now;
}
/** True when recording but MediaRecorder has produced no chunk for a few seconds. */
function chunkStalled(now: number): boolean {
  if (!flowStore.get().isRecording) return false;
  if (pausedAt) return false;  // a paused MediaRecorder produces no chunks by design
  if (now - startEpoch < CHUNK_STALL_MS) return false;
  return now - lastChunkAt >= CHUNK_STALL_MS;
}
let autoStopFiredFor: string | null = null;
/** Server auto-stop notice: safely stop the device recorder and run the normal
 *  client finalization (drain pending/final chunks, then finishJob). Guarded so
 *  parallel chunk responses trigger a single stop for the active recording. */
function autoStopRecording(sid: string) {
  if (!sid || !flowStore.get().isRecording) return;
  if (flowStore.get().recordingSid !== sid && job?.key !== sid) return;
  if (autoStopFiredFor === sid) return;
  autoStopFiredFor = sid;
  void stopRecording();
}

/** 한 녹음(세션)의 조각 전송 줄. 녹음마다 따로 두어 새 녹음이 이전 녹음의 밀린 조각을 건드리지 않고,
 *  밀린 조각은 여러 개를 함께 보낸다(1초 조각을 하나씩 보내면 1시간분에 왕복 지연만 10분 안팎). */
interface Lane {
  queue: (Omit<OutChunk, "sid"> & { saved: Promise<unknown>; at?: number })[];
  busy: number;
  failed: { seq: number; reason: string }[];
  excluded: { seq: number; size: number }[];
  /** 서버가 오디오 손상으로 거절한 조각(#96). 받지 않은 게 아니라 붙이지 못한
   *  것이라 마침을 막지 않는다 — 마침은 있는 음성 그대로 진행한다. */
  damaged: { seq: number; reason: string }[];
  onWait: (err: unknown) => void;
  /** 클라우드 녹음: 조각을 회의 서버 대신 클라우드 접수로 보낸다. */
  send?: (item: { seq: number; blob: Blob }) => Promise<unknown>;
  /** 클라우드 녹음: 1초 조각을 10초 묶음으로 한 번에 보낸다(bundle.ts). 없으면 조각마다 send. */
  /** 클라우드 녹음: 시작 정보를 먼저 보낸다(같은 내용이라 여러 번 불러도 한 번만 나간다). */
  start?: () => ReturnType<typeof startRecordingItem>;
  sendBundle?: (items: { seq: number; blob: Blob }[]) => Promise<unknown>;
  /** 마침·취소·이어 보내기: 묶음을 못 채워도 기다리지 않고 남은 조각을 바로 보낸다. */
  flush?: boolean;
  timer?: ReturnType<typeof setTimeout>;
  /** 조각 전송이 회의 없음(404)으로 거절된 적 있는지. 마침 전에도 회의 삭제를 알 수 있다. */
  gone?: boolean;
  finishAt?: string;
  target?: () => Promise<string>;
  deviceFirst?: boolean;
  storeOnly?: boolean;
  heldAfterFinish?: Set<number>;
}
const CHUNK_PARALLEL = 6;
const lanes = new Map<string, Lane>();
function lane(sid: string): Lane {
  let l = lanes.get(sid);
  if (!l) lanes.set(sid, l = { queue: [], busy: 0, failed: [], excluded: [], damaged: [], onWait: () => {} });
  return l;
}

export function getAnalyser(): AnalyserNode | null {
  return analyser;
}

type ApiErr = { status?: number; data?: Record<string, unknown> };

export function gapEvidenceBody(
  j: Pick<OutJob, "sendFailures" | "hadOffline" | "interrupted">,
): Record<string, unknown> {
  const body: Record<string, unknown> = {};
  if (j.sendFailures?.length) body.send_failures = [...j.sendFailures];
  if (j.hadOffline) body.device_offline = true;
  if (j.interrupted) body.tab_closed = true;
  return body;
}

function apiBlock(err: unknown): string | undefined {
  const data = (err as ApiErr)?.data;
  return typeof data?.block === "string" ? (data.block as string) : undefined;
}

function showMeeting(sid: string) {
  if (pastStore.get().viewSid !== sid) return;
  if (reg.wsPast?.sid() === sid) reg.wsPast.reveal();
  else void reg.past?.openDetail(sid).then(() => { if (reg.wsPast?.sid() === sid) reg.wsPast.reveal(); });
}

export function device(): DeviceMeeting {
  const f = flowStore.get();
  return deviceMeeting({
    recording: f.isRecording, recordingSid: f.recordingSid, preparedSid: f.preparedSid, backupOf: f.backupOf,
    held: f.held, local: localNoteStore.get().active,
  });
}

export function clock(): StampClock | null {
  const d = device();
  if (d.at === "none" || !ownsNote(d, noteStore.get())) return null;
  const f = flowStore.get();
  if (d.phase === "recording") return { source: "recording", startMs: f.recStartWall || null };
  if (f.uploadMode) return { source: "none", startMs: null };
  return { source: d.phase === "finishing" ? "post" : "pre", startMs: f.recStartWall || null };
}

export async function openDevice(): Promise<void> {
  const d = device();
  if (d.at === "meeting") return reg.past?.openDetail(d.sid);
  if (d.at === "local") return reg.past?.openLocal();
  const sid = flowStore.get().recordingSid;
  if (sid) return reg.past?.openDetail(sid);
}

export function deviceCloudItem(): string | null {
  const key = flowStore.get().held?.key ?? job?.key;
  const j = [...active].find((a) => a.key === key) ?? (job?.key === key ? job : null);
  return j?.cloudStart ? j.key : null;
}

export async function ensureUploadTarget(): Promise<string | null> {
  await numberMainVersionNote();
  const sid = await ensurePrepared();
  if (sid) followDevice();
  return sid;
}

function followDevice(): void {
  const st = pastStore.get();
  const v = viewOf(st.viewSid, st.localView);
  if (v.kind === "none" || v.kind === "local") void openDevice();
}

function holdDock(j: OutJob, sid: string | null = j.sid): void {
  flowStore.set({ held: { key: j.key, sid, backupOf: j.backupOf ?? null, sending: true } });
}

function releaseDock(j: OutJob | null): void {
  const h = flowStore.get().held;
  if (h && (!j || h.key === j.key)) flowStore.set({ held: null });
}

const stopInfo = (j: OutJob): NoteInfo => infoOf(
  { ...j.stopBody, session_id: j.sid ?? j.key } as Session,
  typeof j.stopBody.participants_text === "string" ? j.stopBody.participants_text : "",
  projectOptions());

const handedOf = (j: OutJob): string | null =>
  typeof j.cloudStart?.prepared_session_id === "string" ? j.cloudStart.prepared_session_id : j.native?.prepared ?? null;

const holdOn = (j: OutJob): HoldNote => (note) => {
  if (note) j.unsentNote = note;
  else delete j.unsentNote;
};

function heldFields(j: OutJob): Record<string, unknown> {
  const held = Object.entries(j.unsentNote ?? {}).filter(([key]) => !(key in j.stopBody));
  const guestOnly = held.map(([key]) => key).filter((key) => !(j.cancelRefused && key === "memo_blocks"));
  return { ...Object.fromEntries(held), ...(guestOnly.length ? { guest_only_fields: guestOnly } : {}) };
}

function holdLeftMemo(j: OutJob, left: WireBlock[] = []): void {
  if (!left.length) return;
  const held = (j.unsentNote?.memo_blocks ?? []) as WireBlock[];
  j.unsentNote = { ...j.unsentNote, memo_blocks: [...held.filter((b) => !left.some((l) => l.id === b.id)), ...left] };
}

type PreCancelInputs = Pick<OutJob, "stopBody" | "unsentNote">;
const inputsBeforeCancel = new WeakMap<OutJob, PreCancelInputs>();

async function holdNoteForStop(j: OutJob): Promise<NoteCarry | null> {
  if (!j.sid || j.cloudStart || j.backupOf) return null;
  const { stopBody, unsentNote } = inputsBeforeCancel.get(j) ?? j;
  inputsBeforeCancel.set(j, { stopBody, unsentNote });
  const carry = await carryNote("stop", j.sid);
  Object.assign(j, { stopBody: { ...stopBody, ...carry.body }, unsentNote });
  holdLeftMemo(j, carry.leftMemo);
  await saveJob(j);
  return carry;
}

async function learnedSid(j: OutJob, sid: string): Promise<void> {
  if (j.sid === sid && j.noteKey !== "local") return;
  j.sid = sid;
  if (job === j && recCtx?.job === j && audioStream && flowStore.get().isRecording && !pausedAt) {
    const ctx = recCtx;
    if (ctx && ctx.job === j) captionStartIfCurrent(ctx, recGen);
  }
  if (job === j && flowStore.get().isRecording) {
    flowStore.set({ recordingSourceSid: sid });
    void reconcileRecordingFinish();
  }
  if (flowStore.get().held?.key === j.key) holdDock(j, sid);
  if (job === j && !j.backupOf) rememberRecording(sid);
  if (j.noteKey === "local" && j.step === "stop") {
    Object.assign(j.stopBody, takeRecordingNoteIntoStop(j.key, sid));
    j.noteKey = "meeting";
  }
  const moved = j.noteKey === "local" ? promoteRecordingNote(j.key, sid, holdOn(j)) : null;
  if (moved) j.noteKey = "meeting";
  await saveJob(j);
  if (moved) {
    await moved;
    if (job === j) await saveJob(j);
    return;
  }
  const st = pastStore.get();
  const handed = handedOf(j);
  if (!handed || handed === sid || j.backupOf) return;
  if (flowStore.get().preparedSid === handed) setPrepared(null);
  if (!j.handedCarried && j.step === "recording") {
    const carry = await carryNote("start", sid, handed);
    const atIntake = fromWire(j.cloudStart?.memo_blocks);
    try {
      await carryInto(sid, noteRevisionFor(sid), carry.body, atIntake);
      j.handedCarried = true;
      await saveJob(j);
    } catch {}
  }
  if (j.handedCarried && st.viewSid === handed) await reg.past?.openDetail(sid);
}

const sleepTimers = (fn: () => void, ms: number): unknown =>
  typeof window !== "undefined" && typeof window.setTimeout === "function"
    ? window.setTimeout(fn, ms)
    : setTimeout(fn, ms);
const clearSleepTimer = (timer: unknown): void => {
  if (timer === undefined) return;
  if (typeof window !== "undefined" && typeof window.clearTimeout === "function") window.clearTimeout(timer as number);
  else clearTimeout(timer as ReturnType<typeof globalThis.setTimeout>);
};

const sleep = (ms: number, signal?: AbortSignal): Promise<void> => new Promise((resolve) => {
  if (signal?.aborted) { resolve(); return; }
  let timer: unknown;
  const onAbort = () => { clearSleepTimer(timer); resolve(); };
  timer = sleepTimers(() => { signal?.removeEventListener("abort", onAbort); resolve(); }, ms);
  signal?.addEventListener("abort", onAbort, { once: true });
});

const cloudFollowCtls = new Map<string, AbortController>();

function trackCloudFollow(key: string): AbortSignal {
  cloudFollowCtls.get(key)?.abort();
  const ctl = new AbortController();
  cloudFollowCtls.set(key, ctl);
  return ctl.signal;
}

function stopCloudFollow(key: string): void {
  cloudFollowCtls.get(key)?.abort();
  cloudFollowCtls.delete(key);
}

/** 이 창이 그 작업을 맡고 있다는 표시. 다른 창이 다시 열려도 같은 작업을 동시에 잇지 않는다. */
function holdLock(key: string) {
  let release!: () => void;
  const held = new Promise<void>((r) => { release = r; });
  void navigator.locks?.request(`enp-outbox:${key}`, async () => {
    await held;
    await damageRecovering.get(key);
  }).catch(() => {});
  locks.set(key, release);
}

function canReplaceRecording(latest: OutJob, next: OutJob): boolean {
  return (!latest.sid || latest.sid === next.sid) && sameRecoveryOwner(latest, next)
    && (latest.step !== "discard" || next.step === "discard")
    && (!latest.deviceVerified || !!next.deviceVerified)
    && latest.pendingRecoveryStop?.recoverySid === next.pendingRecoveryStop?.recoverySid
    && latest.pendingRecoveryStop?.sourceSid === next.pendingRecoveryStop?.sourceSid
    && (!latest.audioDamaged || !!next.audioDamaged);
}

const uncreatedRecordings = new WeakSet<OutJob>();

async function saveJob(j: OutJob | null, mode: "create" | "update" = "update") {
  if (!j) return undefined;
  const direct = j.origin === "recording" && !j.cloudStart && !j.native;
  if (direct && mode === "create" && j.step === "recording" && !j.devicePrincipal) uncreatedRecordings.add(j);
  const guard = (latest: OutJob | undefined, next: OutJob) => {
    if (!latest) return uncreatedRecordings.has(j);
    uncreatedRecordings.delete(j);
    return canReplaceRecording(latest, next);
  };
  const saved = await outbox.putJob(j, direct && mode === "update" ? guard : undefined);
  if (saved !== undefined) uncreatedRecordings.delete(j);
  const deliveredToServer = j.step === "transcribe";
  if (saved !== undefined || deliveredToServer) unstoredFinishes.delete(j.key);
  if (saved !== undefined && j.key === `upload:${startedUpload}`) startedUpload = null;
  return saved;
}

function hasDeviceRecoverySubmission(j: OutJob): boolean {
  return !!j.devicePrincipal && (!!j.audioDamaged || !!j.submissionHeld);
}

type SubmissionAccess = (change?: (latest: OutJob) => void) => Promise<JobUpdate>;

function deviceSubmission(j: OutJob | null): SubmissionAccess | null {
  if (!j || !hasDeviceRecoverySubmission(j)) return null;
  const { key, sid, devicePrincipal, step, submissionHeld } = j;
  const current = (latest: OutJob) => latest.sid === sid && latest.devicePrincipal === devicePrincipal
    && latest.step === step && latest.step !== "discard" && !latest.remoteFinishAt && !latest.remoteFinishHeld
    && hasDeviceRecoverySubmission(latest) && (!submissionHeld || !!latest.submissionHeld);
  return async change => {
    const result = change ? await outbox.updateJob(key, latest => {
      if (!current(latest)) return false;
      change(latest);
    }) : await outbox.readJob(key);
    if (result.kind === "updated") {
      if (!change && !current(result.job)) return { kind: "inactive" };
      j.transcribeTried = result.job.transcribeTried;
      j.submissionHeld = result.job.submissionHeld;
      if (result.job.deviceVerified) {
        j.deviceVerified = true;
        delete j.audioDamaged;
      }
    }
    return result;
  };
}

const pendingReceipts = new Map<string, Pick<OutAttachment, "id" | "attachmentId"> & Pick<OutJob, "sid" | "devicePrincipal">>();

function pendingReceiptFor(j: OutJob) {
  const receipt = pendingReceipts.get(j.key);
  return receipt && receipt.sid === j.sid && receipt.devicePrincipal === j.devicePrincipal ? receipt : undefined;
}

async function updateSubmission(j: OutJob, access: SubmissionAccess | null, change: (latest: OutJob) => void): Promise<JobUpdate> {
  if (access) return access(change);
  change(j);
  await saveJob(j);
  return { kind: "updated", job: j };
}

const deviceBindings = new Map<string, Promise<string>>();
const storageFailures = new Map<string, Set<number>>();
const unstored = new Set<string>();
let savingAudio = 0;
let halting = false;

async function releaseNoteOf(key: string): Promise<void> {
  const open = recordingNoteOpen(key);
  flushLocalNote();
  const hadNote = localNoteStore.get().active;
  releaseLocalNote(key);
  if (hadNote && !localNoteStore.get().active && pastStore.get().localView) openLanding();
  if (!open) return;
  if (noteStore.get().mode === "local") {
    await bindNote(null, projectOptions());
    await bindLocal();
  }
  await showOthers(key);
}

async function numberMainVersionNote(): Promise<void> {
  if (!hasUnnumberedNote()) return;
  const [own, others] = await Promise.all([outbox.jobs(), outbox.others()]);
  if (!own.length && !others.length && await outbox.empty() !== true) return;
  const waits = (j: OutJob) => j.noteKey === "local" && j.step !== "discard" && temporaryId(j) === null;
  const waiting = [...own.filter(waits).map(({ key }) => ({ key, own: true })), ...others.filter(waits).map(({ key }) => ({ key, own: false }))];
  if (numberLocalNote(waiting) && !localNoteStore.get().active && pastStore.get().localView) openLanding();
  await showOthers();
}

const interruptedRecordings = async (): Promise<ReadonlySet<string>> =>
  new Set((await outbox.jobs()).filter((j) => j.origin === "recording" && j.step === "recording").map((j) => j.key));

async function adoptKeptNote(j: OutJob): Promise<void> {
  if (j.sid && recordingNote(j.key)) await promoteRecordingNote(j.key, j.sid);
}

async function persistDeviceChunk(j: OutJob, chunk: OutChunk): Promise<void> {
  for (;;) {
    if (j.step === "discard" && !j.sid && !deviceBindings.has(j.key)) return;
    const saved = await outbox.putRecordingChunk(chunk, j);
    const failed = storageFailures.get(j.key) ?? new Set<number>();
    if (saved) failed.delete(chunk.seq);
    else failed.add(chunk.seq);
    if (failed.size) storageFailures.set(j.key, failed);
    else storageFailures.delete(j.key);
    if (job === j) flowStore.set({ storeFailed: failed.size > 0 });
    if (j.step !== "recording" && j.step !== "discard") {
      if (!saved || (failed.size === 0 && deviceNotices.get().items[j.key]?.state.kind === "store-failed")) {
        notify(j, { kind: failed.size ? "store-failed" : "retained" });
      }
    }
    if (saved) return;
    await sleep(2000);
  }
}

function bindDeviceRecording(j: OutJob): Promise<string> {
  if (j.sid) return Promise.resolve(j.sid);
  const pending = deviceBindings.get(j.key);
  if (pending) return pending;
  const bind = (async () => {
    if (navigator.onLine === false) throw new TypeError("offline");
    const result = await postJSON<{ session_id?: unknown; notice?: unknown; can_discard?: unknown }>("/api/meetings/start", j.deviceStart,
      { signal: AbortSignal.timeout(8000) });
    if (typeof result.session_id !== "string" || !result.session_id) throw new Error("missing recording session");
    if (typeof result.notice === "string") toast(result.notice, "warn");
    const sid = result.session_id;
    const ownNote = job === j && flowStore.get().isRecording;
    if (ownNote && result.can_discard === false && !j.backupOf) flowStore.set({ discardBlocked: true });
    if (ownNote) await learnedSid(j, sid);
    else {
      j.sid = sid;
      if (flowStore.get().held?.key === j.key) holdDock(j, sid);
      await saveJob(j);
    }
    await refreshJobFinish(j);
    if (ownNote && job === j) followDevice();
    else if (flowStore.get().held?.key === j.key && !flowStore.get().isRecording) {
      rememberRecording(sid);
      followDevice();
    }
    return sid;
  })().finally(() => { deviceBindings.delete(j.key); });
  deviceBindings.set(j.key, bind);
  return bind;
}

type DeviceReceipt = { len?: number; sha?: string };

function deviceReceipts(sid: string, verify = false) {
  return getJSON<{ receipts: Record<string, DeviceReceipt>; complete?: boolean; status?: string }>(
    `/api/meetings/session?${q({ id: sid, device_receipts: 1, verify: verify ? 1 : undefined })}`,
    AbortSignal.timeout(60000),
  );
}

async function matchingReceipt(chunk: OutChunk, receipt: DeviceReceipt | undefined): Promise<boolean> {
  return receipt?.len === chunk.blob.size && receipt.sha === await sha256Hex(chunk.blob);
}

type DeviceProof = Awaited<ReturnType<typeof deviceReceipts>>;

async function deviceCopyConfirmed(j: OutJob, sid: string, wait: (err: unknown) => void, stopReceipts?: DeviceProof): Promise<boolean> {
  const local = await outbox.chunkInventory(j.key);
  if (!local?.length || local.length !== j.produced) return false;
  let proof: DeviceProof;
  try {
    proof = stopReceipts ?? await untilSent(() => deviceReceipts(sid, true), wait);
  } catch {
    return false;
  }
  if (!proof.complete || !proof.receipts || Object.keys(proof.receipts).length !== local.length) return false;
  for (const [seq, chunk] of local.entries()) {
    if (chunk.seq !== seq || !await matchingReceipt(chunk, proof.receipts[String(seq)])) return false;
  }
  return true;
}

async function verifyDeviceCopy(j: OutJob, wait: (err: unknown) => void, proof?: DeviceProof): Promise<boolean> {
  if (!j.devicePrincipal || j.deviceVerified) return true;
  if (!j.sid || !await deviceCopyConfirmed(j, j.sid, wait, proof)) return false;
  j.deviceVerified = true;
  await saveJob(j);
  if (deviceNotices.get().items[j.key]?.state.kind !== "minutes-requested") clearNotice(j.key);
  return true;
}

async function dropJob(j: OutJob | null, keepPending = false, { keepAttachments = false } = {}): Promise<boolean> {
  if (!j) return true;
  const held = flowStore.get().held;
  if (held?.key === j.key && held.sending) flowStore.set({ held: { ...held, sending: false } });
  if (job?.key === j.key) job = null;
  for (const a of active) if (a.key === j.key) active.delete(a);
  if (!j.backupOf && !j.remoteFinishAt && j.attachments.length > 0) {
    const finished = new Set(j.attachments.map((a) => a.id));
    const items = attachStore.get().items;
    const recordingSid = j.sid ?? j.key;
    attachStore.set({ items: keepAttachments
      ? items.map((p) => finished.has(p.id) ? { ...p, recordingSid } : p)
      : items.filter((p) => !finished.has(p.id)) });
  }
  if (j.sid) lanes.delete(j.sid);
  lanes.delete(j.key);
  cloudSenders.delete(j.key);
  pauseSigs.delete(j.key);
  // 화면에 싣던 녹음이 아니면 줄별 개수도 버린다. 맡던 녹음은 마친 뒤에도
  // 남은 분량(0이면 다 보냄)을 보여 주므로 다음 도크가 비울 때까지 둔다.
  for (const k of j.sid && j.sid !== j.key ? [j.sid, j.key] : [j.key]) {
    if (k !== pendingOwner) { producedByLane.delete(k); pendingByLane.delete(k); }
  }
  // A refused direct stop releases the UI/lock, but keeps its resume job and audio.
  if (!keepPending && j.keepDeviceParts && j.step !== "discard") {
    unstoredFinishes.delete(j.key);
    await releaseNoteOf(j.key);
    j.step = "kept";
    delete j.noteKey;
    await saveJob(j);
    notify(j, { kind: "kept-parts" });
  } else if (!keepPending && (!j.devicePrincipal || j.deviceVerified || j.step === "discard")) {
    unstoredFinishes.delete(j.key);
    await releaseNoteOf(j.key);
    if (j.devicePrincipal) {
      if (await outbox.clearRecording(j.key)) {
        if (deviceNotices.get().items[j.key]?.state.kind !== "minutes-requested") clearNotice(j.key);
        storageFailures.delete(j.key);
        pendingReceipts.delete(j.key);
      } else {
        locks.get(j.key)?.();
        locks.delete(j.key);
        return false;
      }
    } else {
      if (deviceNotices.get().items[j.key]?.state.kind !== "minutes-requested") clearNotice(j.key);
      await outbox.delJob(j.key);
      if (j.sid) await outbox.delChunks(j.sid);
      if (j.cloudStart) await outbox.delChunks(j.key);
    }
  }
  locks.get(j.key)?.();
  locks.delete(j.key);
  return true;
}
const whatOf = (j: OutJob) => (j.origin === "upload" ? "파일" : j.step === "discard" ? "취소한 녹음" : "녹음");

function sessionRow(sid: string): Session | null {
  const st = pastStore.get();
  return (st.selected?.session_id === sid ? st.selected : null) ?? st.sessions.find((s) => s.session_id === sid) ?? null;
}

const str = (v: unknown) => (typeof v === "string" && v ? v : null);

function meetingRef(sid: string | null, known: Record<string, unknown> = {}, idSid: string | null = sid): MeetingRef {
  const row = sid ? sessionRow(sid) : null;
  return { sid, label: meetingLabel({
    title: row?.title || str(known.title),
    startedAt: row?.recording_started_at ?? str(known.recording_started_at),
    meetingDate: row?.meeting_date ?? str(known.meeting_date),
    timeZone: str((row as { time_zone?: unknown } | null)?.time_zone) ?? str(known.time_zone),
    sid: idSid,
  }) };
}

const uploadTarget = (j: OutJob): string | null =>
  j.origin === "upload" && j.uploadQuery ? new URLSearchParams(j.uploadQuery).get("prepared_session_id") : null;

function meetingOf(j: OutJob): MeetingRef {
  const sid = j.backupOf ?? j.sid ?? uploadTarget(j);
  if (j.origin === "upload" && j.file instanceof File) return { label: meetingLabel({ fileName: j.file.name }), sid };
  return meetingRef(sid, { title: j.stopBody.title, ...j.cloudStart, ...j.deviceStart }, sid ?? (j.cloudStart || j.deviceStart ? null : j.key));
}

function noticeOf(j: OutJob, state: NoticeState): DeviceNotice {
  return { key: j.key, what: whatOf(j), meeting: meetingOf(j), state,
    wholeAudio: j.file ? "file" : deviceNotices.get().items[j.key]?.wholeAudio ?? null };
}

async function learnStoredAudio(j: OutJob): Promise<void> {
  if (j.file || j.origin !== "recording") return;
  const stored = await outbox.chunkInventory(j.key);
  const cur = deviceNotices.get().items[j.key];
  if (!cur) return;
  const wholeAudio = stored ? (stored.length > 0 ? "chunks" : null) : j.produced > 0 ? "chunks" : cur.wholeAudio;
  if (cur.wholeAudio !== wholeAudio) setNotice({ ...cur, wholeAudio });
}

function notify(target: OutJob | string, state: NoticeState, sid: string | null = null): void {
  const j = typeof target === "string" ? [job, ...active].find((x) => x?.key === target) ?? null : target;
  if (j) {
    const waiting = state.kind === "sending" || state.kind === "offline" || state.kind === "cloud-wait";
    const held = storageFailures.has(j.key) ? "store-failed" : "retained";
    setNotice(noticeOf(j, j.devicePrincipal && !j.deviceVerified && waiting ? { kind: held } : state));
    void learnStoredAudio(j);
    return;
  }
  const key = target as string;
  const cur = deviceNotices.get().items[key];
  setNotice(cur ? { ...cur, state } : { key, what: "녹음", meeting: meetingRef(sid), wholeAudio: null, state });
}

/** 새 녹음·올리기·넘겨받기가 도크를 가져간다. 마무리 중이던 작업은 뒤에서 마저 보낸다. */
function takeDock() {
  dockGen += 1;
  disownPending();
  for (const a of active) if (!deviceNotices.get().items[a.key]) notify(a, { kind: "sending" });
  flowStore.set({ jobActive: false, stage: "", held: null });
}
function endInNotice(target: OutJob | string, state: NoticeState, sid: string | null = null) {
  notify(target, state, sid);
  void reg.past?.refreshSessions(true);
}
/** 작업이 끝나 새 녹음·올리기를 다시 받는다. */
function idleButtons() {
  if (starting) return;
  flowStore.set({ recStartDisabled: false, uploadDisabled: !pendingUploadFile, uploadTitle: "" });
}

export async function newMeeting(seed?: RepeatSeed): Promise<void> {
  if (starting) return;
  const d = device();
  if (d.at === "local" && d.phase !== "preparing") { await openDevice(); return; }
  if (flowStore.get().isRecording) { await openDevice(); return; }
  takeDock();
  rememberRecording(null);
  flowStore.set({ hasRecorded: false, uploadMode: false, recStartWall: 0, stage: "", stageText: "", jobStartedAt: null });
  idleButtons();
  refreshFloat(pendingUploadFile ? "file-ready" : "idle");
  setFloatState("새 파일을 선택하거나 녹음을 시작하세요. 이전 회의의 질문은 목록에서 그 회의를 열어 나중에 답할 수 있습니다.");
  await numberMainVersionNote();
  const had = flowStore.get().preparedSid;
  const seedLater = !!had || !!readLocalNote()?.owner;
  if (!had) {
    if (seed && !seedLater) seedLocal(seed);
    flowStore.set({ creating: true });
    pastStore.set({ mobileView: "detail" });
  }
  let sid: string | null;
  try { sid = await ensurePrepared(); } finally { flowStore.set({ creating: false }); }
  if (flowStore.get().isRecording) return;
  if (!sid) { await reg.past?.openLocal(); return; }
  await reg.past?.openDetail(sid);
  if (seed && seedLater) seedNote(sid, seed);
}

function seedForBlanks(seed: RepeatSeed, info: NoteInfo): Partial<NoteInfo> {
  const hasProject = !!info.projectValue || !!info.projectEtc.trim();
  const blank = (key: keyof RepeatSeed) => {
    if (key === "projectValue" || key === "projectEtc") return !hasProject;
    if (key === "participantsStatus") return !info.participantsText.trim();
    return key === "meetingPurpose" ? info.meetingPurpose === "auto" || !info.meetingPurpose : !info[key].trim();
  };
  return Object.fromEntries((Object.keys(seed) as (keyof RepeatSeed)[]).filter(blank).map((key) => [key, seed[key]]));
}

function seedLocal(seed: RepeatSeed): void {
  const kept = readLocalNote();
  const info = kept?.info ?? EMPTY_LOCAL_INFO;
  writeLocalNote({ info: { ...info, ...seedForBlanks(seed, info) }, blocks: kept?.blocks ?? [], sent: kept?.sent ?? null });
}

function seedNote(sid: string, seed: RepeatSeed): void {
  const apply = () => {
    const n = noteStore.get();
    if (n.sid !== sid || !n.loaded) return false;
    setNoteInfo(seedForBlanks(seed, n.info));
    return true;
  };
  if (apply()) return;
  const off = noteStore.subscribe(() => { if (apply() || noteStore.get().sid !== sid) off(); });
}

export function repeatPastIntoNew(s: Session, note?: RepeatSeed | null, noteLoaded?: boolean): void {
  if (flowStore.get().isRecording) return;
  const { speechLanguage, audience, ...seed } = repeatFormFromPast(s, note, noteLoaded);
  setRecSetup({ speechLanguage, audience });
  void newMeeting(seed);
}

function attachmentsForNextRecording(): PendingFile[] {
  if (attachmentsHold && !attachmentsHold.job) return [];
  const taken = new Set([...active].flatMap((a) => a.attachments.map((x) => x.id)));
  return attachStore.get().items
    .filter((p) => !taken.has(p.id) && !p.attachmentId && !p.recordingSid)
    .map((p) => ({ ...p, status: "pending", error: "" }));
}

function attachSnapshot(sid: string | null = null): OutAttachment[] {
  return attachStore.get().items.filter((p) => !p.excluded && (!p.recordingSid || p.recordingSid === sid))
    .map((p) => ({ id: p.id, name: p.file.name, blob: p.file, attachmentId: p.attachmentId }));
}
const neverReachedServer = (err: unknown) =>
  typeof navigator === "undefined" || err instanceof TypeError || (err as Error)?.name === "AbortError" || !navigator.onLine;

function waitReason(err: unknown): "offline" | "key-wait" | "login" | "server" | "busy" {
  if (neverReachedServer(err)) return "offline";
  if (awaitingKey(err)) return "key-wait";
  if (!(err instanceof ApiError)) return "busy";
  if (err.status === 401) return "login";
  return err.status >= 500 || err.status === 408 || err.status === 429 ? "server" : "busy";
}

/** 연결을 기다리는 동안의 중립 문구(빨간색 아님). what = "녹음" | "파일" | "참고 파일" | "입력".
 *  도크를 내준 작업(g가 지난 번호)은 도크 대신 그 작업의 안내(key)에 쓴다.
 *  연결 문제가 아니라 서버 오류가 SERVER_STUCK_MS 넘게 이어지면 경고로 바꾸고 세션 번호를 보인다. */
function waitNote(what: string, g: number, key: string, sid: () => string | null) {
  let since = 0;
  return (err: unknown) => {
    const srv = err instanceof ApiError && err.status >= 500 ? err.status : 0;
    since = srv ? since || Date.now() : 0;
    const mins = since && Date.now() - since >= SERVER_STUCK_MS ? Math.round((Date.now() - since) / 60000) : 0;
    const why = err === null ? "busy" : waitReason(err);
    const status = err instanceof ApiError ? err.status : 0;
    if (!front(g)) {
      notify(key, mins ? { kind: "stuck", minutes: mins, status: srv }
        : why === "offline" ? { kind: "offline" }
        : why === "key-wait" ? { kind: "key-wait" }
        : why === "login" ? { kind: "login" }
        : why === "server" ? { kind: "server-busy", status }
        : { kind: "sending" }, sid());
      return;
    }
    if (err === null || why === "busy" || flowStore.get().isRecording) return;
    if (why === "offline" && what === "녹음") {
      setFloatState("녹음을 마쳤습니다.");
      return;
    }
    setFloatState(
      mins ? `${what}은 이 기기에 저장돼 있습니다. 서버가 ${mins}분째 받지 못하고 있습니다(응답 ${srv}). 계속 다시 보냅니다. 세션 번호 ${sid() ?? "없음"}`
      : why === "key-wait" ? `${what}은 이 기기에 저장돼 있습니다. 보낼 수 있게 되면 자동으로 보냅니다.`
      : why === "login" ? `${what}은 이 기기에 저장됐습니다. 다시 로그인하면 이어서 보냅니다.`
      : why === "server" ? `${what}은 이 기기에 저장됐습니다. 서버가 받지 못해 다시 보내는 중입니다(응답 ${status}).`
      : storedOk ? `${what}은 이 기기에 저장됐습니다. 연결되면 자동으로 보냅니다. 다음 녹음은 바로 시작해도 됩니다.`
      : `${what}은 이 창에 보관 중입니다. 연결되면 자동으로 보냅니다. 보낼 때까지 이 창을 닫지 마세요.`,
      mins ? { tone: "warn" } : undefined,
    );
  };
}

export function rememberRecording(sid: string | null) {
  // 예비 녹음(#314)은 이 기기의 회의가 아니다: 노트·메모가 그 번호에 붙지 않게 한다.
  if (sid && [job, ...active].some((x) => !!x?.backupOf && x.sid === sid)) sid = null;
  flowStore.set({ recordingSid: sid });
  try {
    if (sid) localStorage.setItem(LAST_KEY, sid);
    else localStorage.removeItem(LAST_KEY);
  } catch { /* 저장소 차단 시 무시 */ }
}

/* ---------------- 플로팅 바 ---------------- */

export function refreshFloat(mode: DockMode) {
  const held = flowStore.get().held;
  if ((mode === "error" || mode === "short-gate") && held?.sending) flowStore.set({ held: { ...held, sending: false } });
  // 타이머·취소·이동 버튼 표시는 RecorderDock이 mode·jobActive에서 직접 그린다.
  flowStore.set({ mode });
}

export function cancelCurrentJob() {
  const sid = flowStore.get().recordingSid;
  if (!sid) return;
  // 연타 방어: 보내는 중에는 두 번째 요청을 보내지 않는다.
  if (!cancelGuard.begin()) return;
  setFloatState("취소하는 중입니다.");
  postJSON("/api/meetings/cancel", { session_id: sid })
    .then((res) => {
      cancelGuard.end(true);
      // 따라가던 작업이 없어도 취소된 상태가 도크에 반영되도록 한 번 따라간다(이미 따라가는 중이면 그대로 합류).
      const jobId = typeof res?.job_id === "string" ? res.job_id : "";
      if (jobId) void pollJob(jobId);
    })
    .catch((err: unknown) => {
      cancelGuard.end(false);
      setFloatState(err instanceof ApiError && err.status === 409
        ? "이미 끝났거나 취소된 작업입니다."
        : `취소하지 못했습니다: ${errMsg(err)}`);
    });
}

/* ---------------- 녹음 시작(옛 화면의 startRecording) ---------------- */

/** 마이크 실패를 이름으로 가려 쉬운 한국어로 바꾼다. 원문은 console.warn에만 남긴다. */
export function micErrorMessage(err: unknown): string {
  const name = (err as Error)?.name;
  console.warn(err instanceof Error ? err.message : String(err));
  if (name === "NotFoundError" || name === "OverconstrainedError") {
    return "마이크를 찾지 못했습니다. 마이크를 연결한 뒤 다시 누르세요. 메모는 그대로 보관됩니다.";
  }
  // 운영체제가 막으면 브라우저는 「Permission denied by system」으로 거절한다(주소창 권한은 허용인데도).
  if (name === "NotAllowedError" && /system/i.test((err as Error)?.message ?? "")) {
    return "윈도우가 이 브라우저의 마이크 사용을 막았습니다. 윈도우 설정 → 개인 정보 및 보안 → 마이크에서 「앱이 마이크에 액세스하도록 허용」과 이 브라우저를 켜세요. 메모는 그대로 보관됩니다.";
  }
  if (name === "NotAllowedError" || name === "SecurityError") {
    return "마이크 사용이 허용되지 않았습니다. 브라우저 주소창의 권한 설정에서 마이크를 허용하세요. 메모는 그대로 보관됩니다.";
  }
  if (name === "NotReadableError" || name === "AbortError") {
    return "마이크를 열지 못했습니다. 줌·팀즈 같은 다른 프로그램이 마이크를 쓰고 있거나 윈도우 마이크 권한이 꺼져 있을 수 있습니다. 확인한 뒤 다시 누르세요. 메모는 그대로 보관됩니다.";
  }
  const cause = typeof name === "string" && name !== "" && name !== "Error" ? `(${name})` : "";
  return `마이크를 쓸 수 없습니다${cause}. 브라우저와 윈도우의 마이크 권한을 확인한 뒤 다시 누르세요. 메모는 그대로 보관됩니다.`;
}

async function backupTarget(sid: string): Promise<LiveSummary | Session | null> {
  const snap = liveStore.get();
  if (snap.sessions[sid]) return snap.sessions[sid];
  let http: LiveSummary | Session | null = null;
  try {
    const data = await getJSON<{ session?: Session }>(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
    if (data?.session && data.session.session_id === sid) http = data.session;
  } catch {
    http = null;
  }
  if (liveStore.get() !== snap) return liveStore.get().sessions[sid] ?? null;
  return http;
}
async function refuseJoinOf(sid: string, target: LiveSummary | Session): Promise<void> {
  const code = joinBlock(target) ?? "unverified";
  refuseJoin(sid, joinReason(code), code === "unverified", liveStore.get().sessions[sid]);
  await reg.past?.openDetail(sid);
}
function joinUnverified(sid: string) {
  refuseJoin(sid, joinReason("unverified"), true, liveStore.get().sessions[sid]);
  setFloatState(`${joinReason("unverified")} 적은 내용은 그대로 있습니다.`, { tone: "danger" });
  refreshFloat("error");
}

function setSystemAudioFault(error: SystemAudioShareError, alongWith: string | null) {
  flowStore.set({ systemAudioFeedback: { kind: "fault", reason: error.reason, alongWith, message: error.message } });
}

function recordingInputError(text: string) {
  setFloatState(text, { tone: "danger" });
  refreshFloat("error");
}

function systemAudioStartEnded(alongWith: string | null) {
  setSystemAudioFault(new SystemAudioShareError("ended", SYSTEM_AUDIO_START_ENDED), alongWith);
  recordingInputError(SYSTEM_AUDIO_START_ENDED);
}

async function acquireRecordingInput(attempt: RecordingStart, input: RecordingInput, alongWith: string | null): Promise<MediaStream | null> {
  try {
    const stream = await (input.kind === "system" ? openSystemAudio() : openMic(input.deviceId));
    if (starting !== attempt) {
      stopCapture(stream);
      return null;
    }
    attempt.stream = stream;
    if (input.kind === "system") {
      for (const track of stream.getAudioTracks()) {
        track.addEventListener("ended", () => {
          if (starting === attempt && !flowStore.get().isRecording && !hasLiveSystemAudio(stream)) systemAudioStartEnded(alongWith);
        }, { once: true });
      }
    }
    return stream;
  } catch (err: unknown) {
    if (starting === attempt) {
      if (err instanceof SystemAudioShareError) setSystemAudioFault(err, alongWith);
      recordingInputError(input.kind === "system"
        ? (err instanceof Error ? err.message : "시스템 소리 공유를 열 수 없습니다. 녹음 시작을 다시 눌러 주세요.")
        : micErrorMessage(err));
    }
    return null;
  }
}

function closeStartingStream(attempt: RecordingStart) {
  const stream = attempt.stream;
  if (!stream) return;
  attempt.stream = null;
  stopCapture(stream);
  if (audioStream === stream) {
    audioStream = null;
    closeAnalyser();
  }
}

const NATIVE_UPLOAD_CHECK_MS = 1000;
export let nativeRecordingActive = false;
let nativeRecordingKey: string | null = null;
let nativePreparedSid: string | null = null;

const currentNativeJob = (): OutJob | null =>
  job?.native && nativeRecordingKey && job.key === nativeRecordingKey ? job : null;

function releaseNativePrepared(): void {
  if (nativePreparedSid && flowStore.get().preparedSid === nativePreparedSid) setPrepared(null);
  nativePreparedSid = null;
}
let nativeListenersBridge: NativeBridge | null = null;
let nativeListenerUnsubs: Array<() => void> = [];

function resetNativeRecording(): void {
  pausedAt = 0;
  flowStore.set({
    paused: false, pausedSince: null, recNotice: "", nativeInterruption: "",
    nativeLoginWarning: "", nativeUploadWarning: null, nativeAudioWarning: "",
  });
  if (timerId) { window.clearInterval(timerId); timerId = null; }
}

function setNativeMicSilent(silent: boolean): void {
  const micProblem: MicProblem = silent ? "quiet" : null;
  if (flowStore.get().micProblem !== micProblem) {
    flowStore.set({ micProblem, micText: micProblemText(micProblem, "", 0) });
  }
}

function nativeFinishedText(ev: NativeRecordingFinishedEvent | null): string {
  const bridge = getNativeBridge();
  if (bridge?.localRecording || (bridge?.isAndroid && !ev?.saved)) {
    if (ev?.saved) return "녹음을 이 기기에만 저장했습니다. 서버로 보내지 않았습니다.";
    if (ev?.error === "empty_recording") return "저장된 음성이 없습니다. 마이크와 저장 공간을 확인한 뒤 다시 녹음하세요.";
    if (ev?.partial) return "녹음이 끊겨 일부만 이 기기에 남았습니다. 저장 공간을 확인한 뒤 다시 녹음하세요.";
    return "녹음 저장을 확인하지 못했습니다. 앱에서 녹음 상태와 저장 공간을 확인하세요.";
  }
  const gap = typeof ev?.gapSeconds === "number" && ev.gapSeconds > 0 ? ev.gapSeconds : 0;
  const gapNote = gap > 0 ? ` 중간에 약 ${gap}초 빠짐.` : "";
  if (ev?.saved === true) {
    return `녹음을 저장했습니다.${gapNote} 서버 저장이 끝나면 회의 목록에서 확인하세요.`;
  }
  if (ev?.partial === true) {
    return `녹음이 중간에 끊겼습니다.${gapNote} 녹음된 부분은 이 iPhone 보관함에 남아 있습니다.`;
  }
  return `녹음이 끝까지 저장되지 않았습니다.${gapNote} 이 iPhone 보관함을 확인하세요.`;
}

function showNativeRecordingState(interrupted: boolean, manual = false): void {
  if (interrupted) {
    setNativeMicSilent(false);
    pausedAt ||= Date.now();
  } else if (pausedAt) {
    pausedTotalMs += Date.now() - pausedAt;
    pausedAt = 0;
  }
  const bridge = getNativeBridge();
  const msg = bridge?.localRecording
    ? "이 기기에만 녹음하고 있습니다. 마치기를 누르면 저장됩니다."
    : bridge?.isAndroid
    ? interrupted
      ? "녹음이 잠시 멈췄습니다. 앱에서 녹음 상태를 확인하세요."
      : "이 기기에 녹음하고 있습니다. 마치기를 누르면 서버로 보냅니다."
    : interrupted
    ? manual
      ? "잠금 화면에서 ‘재개’를 누르면 녹음을 이어갑니다."
      : "통화나 Siri 등으로 녹음이 잠시 멈췄습니다. 끝나거나 앱으로 돌아오면 이어서 녹음합니다."
    : "이 iPhone에 녹음하고 있습니다. 서버에 바로 올리며, 다른 앱으로 전환하거나 화면이 잠겨도 계속됩니다.";
  flowStore.set({ recNotice: msg, nativeInterruption: interrupted ? msg : "", paused: interrupted, pausedSince: pausedAt || null });
  setFloatState(msg);
}

function leaveEmptyRecordingNote(): void {
  if (!getNativeBridge()?.localRecording || !pastStore.get().localView) return;
  flushLocalNote();
  if (device().at === "none") openLanding();
}

function showNativeFinished(ev: NativeRecordingFinishedEvent | null): void {
  leaveEmptyRecordingNote();
  if (ev?.saved === true || ev?.partial === true) nativeStopUnconfirmed = false;
  if (pastStore.get().localView) {
    flushLocalNote();
    if (!localNoteStore.get().active && device().at === "none") openLanding();
  }
  const msg = nativeFinishedText(ev);
  flowStore.set({
    recStartDisabled: false,
    recStartLabel: "새 녹음 시작",
    uploadDisabled: false,
    recNotice: msg,
  });
  setFloatState(msg);
}

async function adoptNativeJob(key: string, prepared: string | null, backupOf: string | null): Promise<void> {
  const bridge = getNativeBridge();
  if (!bridge) return;
  const noteKey = backupOf || prepared ? "meeting" : "local";
  takeDock();
  job = null;
  if (noteKey === "local") {
    flushLocalNote();
    const signedIn = noteAuthorKnown();
    openRecordingNote(key, true, signedIn);
    if (!signedIn && noteStore.get().mode === "local") {
      await bindNote(null, projectOptions());
      await bindLocal();
    }
  }
  const principal = await recordingPrincipal();
  const j: OutJob = {
    key, origin: "recording", sid: backupOf ? null : prepared, step: "recording", produced: 0, elapsedSec: 0,
    stopBody: {}, forceShort: false, extraPaths: [], attachments: [], updatedAt: 0,
    noteKey,
    native: { prepared },
    ...(principal ? { account: principal } : {}),
    ...(backupOf ? { backupOf } : {}),
  };
  if (await saveJob(j) !== undefined) {
    await bridge.claimRecording(key);
    job = j;
    holdLock(key);
  }
  micEvents = [];
  if (!backupOf) attachStore.set({ items: attachmentsForNextRecording() });
  rememberRecording(backupOf ? null : prepared);
  if (!backupOf) setPrepared(null);
  flowStore.set({ backupOf, recordingSourceSid: j.sid, hasRecorded: true, recStartWall: startEpoch, meetingDate: "", audioSource: "recording" });
}

async function keptNativeJob(key: string | null): Promise<void> {
  if (!key) return;
  const kept = (await outbox.jobs()).find((x) => x.key === key && x.native && x.step === "recording");
  if (!nativeRecordingActive || nativeRecordingKey !== key) return;
  takeDock();
  job = kept ?? null;
  if (kept ? kept.noteKey === "local" : recordingNote(key)) reopenLocalRecordingNote(key, noteAuthorKnown());
  if (!kept) return;
  holdLock(key);
  flowStore.set({ backupOf: kept.backupOf ?? null, recordingSourceSid: kept.sid, hasRecorded: true, audioSource: "recording" });
}

async function finishNativeJob(j: OutJob, pressed: boolean, press?: Press, livePress = false, g = dockGen): Promise<void> {
  if (!pressed && j.native) j.native.unpressed = true;
  flowStore.set({ elapsedSec: Math.max(0, Math.floor((Date.now() - startEpoch) / 1000)) });
  refreshFloat("uploading");
  setFloatState("남은 음성을 서버에 올리는 중입니다.", { ring: "spin" });
  halting = true;
  try { await sealRecording(j, (Date.now() - startEpoch) / 1000, livePress, press); } finally { halting = false; }
  await finishJob(j, g, press, livePress);
}

async function nativeUpload(j: OutJob, g: number, wait: (err: unknown) => void): Promise<NativeClaim> {
  const bridge = getNativeBridge();
  for (;;) {
    const claim = bridge ? await bridge.claimRecording(j.key) : null;
    if (claim && claim.state !== "uploading" && claim.state !== "recording") return claim;
    if (!claim) await bridge?.syncAccount();
    if (!claim || claim.waiting) wait(new TypeError("offline"));
    else if (front(g)) setFloatState("남은 음성을 서버에 올리는 중입니다.", { ring: "spin" });
    await sleep(NATIVE_UPLOAD_CHECK_MS);
  }
}

function showNativeRecording(rec: { startedAt: number; preparedSid: string | null; recordingKey: string | null }): void {
  nativeRecordingActive = true;
  nativePreparedSid = rec.preparedSid;
  nativeRecordingKey = rec.recordingKey;
  startEpoch = rec.startedAt;
  pausedTotalMs = 0;
  resetNativeRecording();
  const elapsed = () => Math.max(0, Math.floor(((pausedAt || Date.now()) - startEpoch - pausedTotalMs) / 1000));
  timerId = window.setInterval(() => flowStore.set({ elapsedSec: elapsed() }), 1000);
  flowStore.set({
    isStarting: false,
    isRecording: true,
    recordingInputKind: "mic",
    elapsedSec: elapsed(),
    recStartDisabled: true,
    recStopDisabled: false,
    recStartLabel: "녹음 중…",
    uploadDisabled: true,
  });
  showNativeRecordingState(false);
}

async function cancelInApp(bridge: NativeBridge): Promise<{ stopped: boolean; notice: string }> {
  const canDiscard = await bridge.hasCapability("recordingDiscard");
  const res = canDiscard ? await bridge.discardRecording() : await bridge.stopRecording();
  if (bridge.localRecording) {
    if (res.error === "discard_failed") return { stopped: true, notice: "녹음은 멈췄지만 이 기기에서 음성을 지우지 못했습니다." };
    if (res.error === "not_recording") return { stopped: true, notice: "이미 녹음이 끝났습니다." };
    if (res.ok) return { stopped: true, notice: canDiscard
      ? "녹음을 취소하고 이 기기에서 음성을 삭제했습니다." : nativeFinishedText(res) };
  }
  if (res.error === "not_recording") return { stopped: true, notice: "이미 끝난 녹음입니다. 회의 목록에서 확인하세요." };
  if (!res.ok) return { stopped: false, notice: "녹음을 멈추지 못했습니다. 다시 시도하세요." };
  return {
    stopped: true,
    notice: canDiscard
      ? "녹음을 멈췄습니다. 남은 음성을 보낸 뒤 휴지통으로 옮깁니다."
      : "이 앱 버전은 녹음 취소를 지원하지 않아 저장했습니다. 지난 회의에서 삭제하세요.",
  };
}

let nativeCancelling = false;

async function cancelNativeRecording(): Promise<void> {
  const bridge = getNativeBridge();
  if (!bridge || nativeCancelling) return;
  nativeCancelling = true;
  flowStore.set({ recStopDisabled: true });
  setFloatState("녹음을 멈추는 중입니다.", { ring: "spin" });
  try {
    const { stopped, notice } = await cancelInApp(bridge);
    if (stopped) {
      nativeRecordingActive = false;
      resetNativeRecording();
      setNativeMicSilent(false);
      releaseNativePrepared();
      flowStore.set({
        isRecording: false, recordingInputKind: null, recordingSourceSid: null, backupOf: null, nativeSystemAudio: null,
        recStartDisabled: false, recStartLabel: "녹음 시작", uploadDisabled: false,
      });
      leaveEmptyRecordingNote();
      const j = currentNativeJob();
      if (j) await dropJob({ ...j, step: "discard" });
    } else {
      flowStore.set({ recStopDisabled: false });
    }
    flowStore.set({ recNotice: notice });
    setFloatState(notice);
  } finally {
    nativeCancelling = false;
  }
}

let nativeResume: Promise<void> | null = null;
let nativeSnapshotVersion = 0;
type UploadWarnings = Pick<FlowState, "nativeLoginWarning" | "nativeUploadWarning">;
const restoringWarnings = new Map<string, UploadWarnings>();

function uploadWarnings(previous: UploadWarnings | undefined, ev: NativeSegmentUploadStateEvent): UploadWarnings | null {
  if (ev.state === "completed") return { nativeLoginWarning: "", nativeUploadWarning: null };
  if (ev.state === "login") return { nativeLoginWarning: ev.message, nativeUploadWarning: null };
  const warning = ev.state === "blocked" || ev.state === "legacy" || ev.state === "retrying";
  if (!warning && previous?.nativeUploadWarning && previous.nativeUploadWarning.state !== "retrying") return null;
  return { nativeLoginWarning: previous?.nativeLoginWarning ?? "", nativeUploadWarning: warning ? ev : null };
}

export function resumeNativeRecording(): Promise<void> {
  const bridge = getNativeBridge();
  if (!bridge) return Promise.resolve();
  nativeResume ??= takeOverNativeRecording(bridge).finally(() => {
    restoringWarnings.clear();
    nativeResume = null;
  });
  return nativeResume;
}

async function takeOverNativeRecording(bridge: NativeBridge): Promise<void> {
  if (!await bridge.hasCapability("recordingState") || nativeRecordingActive) return;
  ensureNativeRecordingListeners(bridge);
  const version = nativeSnapshotVersion;
  if (bridge.localRecording) {
    const sync = await bridge.syncAccount();
    if (!sync?.ok || !sync.scoped || sync.offline) return;
  }
  const snapshot = await bridge.getRecordingState();
  if (bridge !== getNativeBridge() || nativeRecordingActive || flowStore.get().isRecording) return;
  if (version !== nativeSnapshotVersion) return takeOverNativeRecording(bridge);
  if (!snapshot) return;
  if (!snapshot.active) {
    if (snapshot.finished) showNativeFinished(snapshot.finished);
    return;
  }
  showNativeRecording({
    startedAt: snapshot.startedAt,
    preparedSid: snapshot.preparedSessionId ?? null,
    recordingKey: snapshot.recordingKey ?? null,
  });
  const warnings = snapshot.recordingKey && restoringWarnings.get(snapshot.recordingKey);
  if (warnings) flowStore.set(warnings);
  if (snapshot.interrupted) showNativeRecordingState(true, snapshot.manual);
  setNativeMicSilent(snapshot.micSilent);
  if (!bridge.localRecording) await keptNativeJob(snapshot.recordingKey ?? null);
  if (version !== nativeSnapshotVersion && bridge === getNativeBridge()) return takeOverNativeRecording(bridge);
  if (nativeRecordingActive) followDevice();
}

function ensureNativeRecordingListeners(bridge: NativeBridge): void {
  if (nativeListenersBridge === bridge) return;
  for (const unsub of nativeListenerUnsubs) unsub();
  nativeListenerUnsubs = [];
  nativeListenersBridge = bridge;
  nativeListenerUnsubs.push(
    bridge.onRecordingState(({ state, manual }) => {
      if (nativeRecordingActive) {
        showNativeRecordingState(state === "interrupted", manual);
      } else if (state === "recording" || nativeResume) {
        nativeSnapshotVersion++;
        void resumeNativeRecording();
      }
    }),
    bridge.onMicSilence(({ silent }) => {
      if (nativeRecordingActive) setNativeMicSilent(silent);
    }),
    bridge.onAccountVerified(() => {
      for (const warnings of restoringWarnings.values()) warnings.nativeLoginWarning = "";
      const { nativeLoginWarning, recNotice } = flowStore.get();
      if (nativeLoginWarning) {
        flowStore.set({ nativeLoginWarning: "", recNotice: recNotice === nativeLoginWarning ? "" : recNotice });
      }
    }),
    bridge.onSegmentUploadState((ev) => {
      if (!ev.message) return;
      if (nativeResume && !nativeRecordingActive && ev.recordingKey) {
        const warnings = uploadWarnings(restoringWarnings.get(ev.recordingKey), ev);
        if (warnings) restoringWarnings.set(ev.recordingKey, warnings);
      }
      if (nativeRecordingKey && ev.recordingKey && ev.recordingKey !== nativeRecordingKey) return;
      if (nativeRecordingActive) {
        const warnings = uploadWarnings(flowStore.get(), ev);
        if (!warnings) return;
        const recNotice = warnings.nativeUploadWarning?.message || warnings.nativeLoginWarning || ev.message;
        flowStore.set({ recNotice, ...warnings });
      } else if (ev.state === "completed" || ev.state === "blocked" || ev.state === "legacy" || ev.state === "login") {
        flowStore.set({ recNotice: ev.message });
      }
    }),
    bridge.onRecordingFinished((ev) => {
      if (!nativeRecordingActive) {
        if (nativeResume && !flowStore.get().isRecording) {
          nativeSnapshotVersion++;
          showNativeFinished(ev);
        }
        return;
      }
      nativeRecordingActive = false;
      resetNativeRecording();
      setNativeMicSilent(false);
      releaseNativePrepared();
      flowStore.set({
        isRecording: false,
        isStarting: false,
        recordingInputKind: null,
        recordingSourceSid: null,
        recStopDisabled: true,
        nativeSystemAudio: null,
      });
      releaseNativePrepared();
      showNativeFinished(ev);
      const j = currentNativeJob();
      if (j) void finishNativeJob(j, false);
    }),
    bridge.onSystemAudio(({ state, message }) => {
      if (!nativeRecordingActive) return;
      flowStore.set({
        nativeSystemAudio: state,
        nativeAudioWarning: state === "stopped" ? message : "",
        recNotice: state === "stopped" ? "" : message,
      });
    }),
  );
}

/** alongWith: 녹음 중인 그 회의를 함께 녹음한다(#314). 이 기기의 녹음은 그 회의의 예비 녹음으로 붙는다. */
export async function startRecording(alongWith?: string | null, requestedInput?: RecordingInput): Promise<void> {
  if (nativeResume) await nativeResume;
  const f = flowStore.get();
  if (starting || f.isRecording || recordingJoinChoice.get().pending) return;
  if (requestedInput?.kind === "system" && f.mode === "short-gate") return;
  const recordPress = requestedInput ? undefined : recordChoice();
  const turn = ++recordingStartGeneration;
  const currentView = detailViewCurrent();
  const input = requestedInput ?? pickedInput();
  let dock = dockGen;
  const currentFocus = () => recordingStartGeneration === turn && dockGen === dock && currentView();
  clearJoinRefusal();
  const attempt: RecordingStart = { stream: null, job: null };
  starting = attempt;
  const label = f.recStartLabel;
  const shareNotice = f.systemAudioFeedback?.kind === "fault" && f.recNotice === f.systemAudioFeedback.message;
  flowStore.set({
    isStarting: true, systemAudioFeedback: null, recNotice: shareNotice ? "" : f.recNotice,
    recStartDisabled: true, recStartLabel: "녹음 준비 중…", uploadDisabled: true,
  });
  setFloatState("녹음 준비 중…", { ring: "spin" });
  let endOnlySid = "";
  try {
  let backupOf = typeof alongWith === "string" ? alongWith : "";
  if (!backupOf && alongWith !== null && navigator.onLine !== false && !serverDown()) {
    const matches = joinableRecordings(Object.values(liveStore.get().sessions), flowStore.get().preparedSid);
    if (matches.length) {
      const choice = await chooseRecording(matches);
      if (starting !== attempt) return;
      if (choice && typeof choice === "object") {
        backupOf = choice.record;
      } else if (choice !== "separate") {
        if (choice) await reg.past?.openDetail(choice);
        return;
      }
    }
  }
  {
    const bridge = getNativeBridge();
    if (bridge) {
      const canRecord = await bridge.hasCapability("recording");
      const canUpload = canRecord && await bridge.hasCapability("serverSegmentUpload");
      if (starting !== attempt) return;
      if (canRecord && (canUpload || bridge.localRecording)) {
        if (bridge.localRecording && (input.kind === "system" || backupOf)) {
          flowStore.set({ recNotice: "이 앱에서는 이 기기의 마이크로만 따로 녹음할 수 있습니다. 새 녹음을 시작하세요." });
          return;
        }
        ensureNativeRecordingListeners(bridge);
        const synced = await bridge.syncAccount();
        if (starting !== attempt) return;
        if (!synced?.ok || (bridge.localRecording && (!synced.scoped || synced.offline))) {
          flowStore.set({
            isStarting: false,
            recStartDisabled: false,
            recStartLabel: label,
            uploadDisabled: false,
            recNotice: "계정을 확인하지 못해 녹음을 시작하지 못했습니다. 다시 로그인한 뒤 시도하세요.",
          });
          setFloatState("");
          return;
        }
        const claims = canUpload && await bridge.hasCapability("webFinish");
        if (starting !== attempt) return;
        if (backupOf) {
          const target = await backupTarget(backupOf);
          if (starting !== attempt) return;
          if (!target || !backupReady(target)) {
            if (target) await refuseJoinOf(backupOf, target);
            else joinUnverified(backupOf);
            return;
          }
        }
        const preparedSid = backupOf || bridge.localRecording ? null : await preparedSettled();
        if (starting !== attempt) return;
        if (claims && !backupOf) {
          await numberMainVersionNote();
          const interrupted = await interruptedRecordings();
          if (starting !== attempt) return;
          leaveEarlierNote(undefined, interrupted);
          reloadLocalNote();
        }
        const meetingDate = flowStore.get().meetingDate;
        const started = await bridge.startRecording(bridge.localRecording ? {} : {
          ...recBody(),
          ...(validMeetingDate(meetingDate) ? { meeting_date: meetingDate } : {}),
          ...(preparedSid ? { prepared_session_id: preparedSid } : {}),
          ...(backupOf ? { backup_of: backupOf } : {}),
        }, input.kind === "system");
        if (starting !== attempt) {
          if (started.ok && !(await cancelInApp(bridge)).stopped) await resumeNativeRecording();
          return;
        }
        if (!started.ok) {
          flowStore.set({
            isStarting: false,
            recStartDisabled: false,
            recStartLabel: label,
            uploadDisabled: false,
            recNotice: "녹음을 시작하지 못했습니다. 설정에서 마이크 권한과 저장 공간을 확인하세요.",
          });
          setFloatState("");
          if (started.error === "already_recording") await resumeNativeRecording();
          return;
        }
        showNativeRecording({ startedAt: Date.now(), preparedSid, recordingKey: started.recordingKey ?? null });
        if (claims && started.recordingKey) await adoptNativeJob(started.recordingKey, preparedSid, backupOf || null);
        if (backupOf) void reg.past?.openDetail(backupOf);
        else if (bridge.localRecording || currentNativeJob()) followDevice();
        return;
      }
    }
  }
  if (input.kind === "system") {
    const knownTarget = backupOf ? liveStore.get().sessions[backupOf] : null;
    if (knownTarget && !backupReady(knownTarget)) {
      await refuseJoinOf(backupOf, knownTarget);
      return;
    }
    // getDisplayMedia requires the click's transient activation before backupTarget can await HTTP.
    if (!await acquireRecordingInput(attempt, input, backupOf || null) || starting !== attempt) return;
  }
  if (backupOf) {
    const target = await backupTarget(backupOf);
    if (starting !== attempt) return;
    if (!target || !backupReady(target)) {
      closeStartingStream(attempt);
      if (target) await refuseJoinOf(backupOf, target);
      else joinUnverified(backupOf);
      return;
    }
  }
  const stream = attempt.stream ?? await acquireRecordingInput(attempt, input, backupOf || null);
  if (!stream || starting !== attempt) return;
  audioStream = stream;
  // 고른 마이크와 이 PC의 마이크 수: 소리가 안 들어올 때 원인 문구와 회의 기록(mic_info)에 쓴다.
  const mics = input.kind === "mic" ? await listMics() : [];
  if (starting !== attempt) return;
  const startMic: Record<string, unknown> = input.kind === "system" ? { label: SYSTEM_AUDIO_LABEL } : micInfo(stream, mics.length);
  micLabel = String(startMic.label ?? "");
  micOthers = Math.max(0, mics.length - 1);
  micEvents = [];
  micReportAt = 0;
  micWatch.reset();
  autoStopFiredFor = null;
  if (startMic.muted) micEvents.push({ sec: 0, kind: "muted" });
  // 음량 표시용 Analyser. 실패해도 녹음은 그대로 진행한다.
  openAnalyser(stream, input.kind);

  const gate = await recordingGate();
  if (starting !== attempt) return;
  const temporary = gate === "temporary";
  const typed = temporary ? temporaryAccount.get().id.trim() : "";
  if (gate === "signed-out" || (temporary && !typed)) {
    closeStartingStream(attempt);
    recordingInputError(temporary ? "아이디를 입력한 뒤 녹음하세요." : "로그인한 뒤 녹음할 수 있습니다. 새로 고쳐 로그인하세요.");
    return;
  }
  const principal = temporary ? temporaryPrincipal(typed) : await recordingPrincipal();
  if (starting !== attempt) return;
  const owner = {
    devicePrincipal: principal ?? undefined,
    pageAccount: temporary || offlineScreen() ? undefined : pageUser() || undefined,
  };
  const disconnected = temporary || navigator.onLine === false || serverDown();
  const keyAnswer = temporary ? "no-record-key" : await recordKeyAnswer();
  if (starting !== attempt) return;
  if (!backupOf) await numberMainVersionNote();
  if (starting !== attempt) return;
  const keyed = !temporary && cloudRecordingOn();
  const startedWithoutKey = !keyed && !backupOf && keyAnswer === "unanswered" && cloudIntakeKnown();
  const cloud = keyed || startedWithoutKey;
  let adoptSid = backupOf || temporary ? null : await preparedSettled(disconnected);
  if (starting !== attempt) return;
  if (!backupOf && cloud && !adoptSid && !serverDown()) {
    adoptSid = await ensurePrepared();
    if (starting !== attempt) return;
  }
  if (!backupOf) {
    const interrupted = await interruptedRecordings();
    if (starting !== attempt) return;
    leaveEarlierNote(undefined, interrupted);
    reloadLocalNote();
  }
  const takeNote = !temporary || !!backupOf || await askToCarryNote();
  if (starting !== attempt) return;
  if (temporary && !backupOf) await askToCarryFiles();
  if (starting !== attempt) return;
  const carry = backupOf || !takeNote ? null : await carryNote(cloud ? "cloud-start" : "start", adoptSid);
  if (starting !== attempt) return;

  const mimeType = ["audio/webm;codecs=opus", "audio/webm"]
    .find((type) => window.MediaRecorder?.isTypeSupported?.(type)) ?? "audio/webm";

  if (backupOf) {
    const target = await backupTarget(backupOf);
    if (starting !== attempt) return;
    if (!target || !backupReady(target)) {
      closeStartingStream(attempt);
      if (target) await refuseJoinOf(backupOf, target);
      else {
        joinUnverified(backupOf);
      }
      return;
    }
  }
  if (input.kind === "system" && !hasLiveSystemAudio(stream)) {
    systemAudioStartEnded(backupOf || null);
    return;
  }

  let created: { session_id?: string; session?: { note_revision?: string }; backup_of?: string; notice?: string; can_discard?: boolean } | null = null;
  const startReqMs = Date.now();
  const timeZone = recSetupValues().timeZone;
  const startBody: Record<string, unknown> = {
    ...(carry?.body ?? {}),
    ...(typeof carry?.body.title === "string" ? { title_ui_snapshot: carry.body.title } : {}),
    ...recBody(startReqMs),
    mime_type: mimeType,
    // The date may be edited before recording; the start time (the audio timeline base) is always the real clock.
    meeting_date: validMeetingDate(flowStore.get().meetingDate) ? flowStore.get().meetingDate : dateInZone(startReqMs, timeZone),
    recording_started_at: zonedIso(startReqMs, timeZone),
    prepared_session_id: adoptSid || undefined,
    mic_info: startMic,
    record_choice: recordPress,
    ...(backupOf ? { backup_of: backupOf } : {}),
  };
  const deviceKey = principal && !cloud && !backupOf ? crypto.randomUUID().replaceAll("-", "") : null;
  if (deviceKey) startBody.device_recording_key = deviceKey;
  if (principal && (deviceKey || cloud)) startBody.device_principal = principal;
  if (deviceKey && (temporary || navigator.onLine === false || serverDown())) created = null;
  else try {
    created = cloud ? { session_id: crypto.randomUUID() } : await postJSON("/api/meetings/start", startBody,
      deviceKey ? { signal: AbortSignal.timeout(4000) } : undefined);
    if (typeof created?.notice === "string") toast(created.notice, "warn");
  } catch (err: unknown) {
    if (starting !== attempt) return;
    if (deviceKey && (neverReachedServer(err) || (err instanceof ApiError && err.status >= 500)
        || (err instanceof Error && err.name === "TimeoutError"))) {
      created = null;
    } else {
      const refusal = backupOf && err instanceof ApiError ? joinReason(String(err.data.block ?? ""), "") : "";
      if (refusal) {
        refuseJoin(backupOf, refusal, false, liveStore.get().sessions[backupOf]);
        setFloatState(`${refusal} 적은 내용은 그대로 있습니다.`, { tone: "danger" });
        void reg.past?.openDetail(backupOf);
      } else {
        setFloatState(
          !cloud && retryable(err)
            ? "서버에 연결되지 않아 녹음을 시작할 수 없습니다. 연결된 뒤 다시 눌러 주세요."
            : `접수하지 못했습니다: ${errMsg(err)}`,
          { tone: "danger" },
        );
      }
      refreshFloat("error");
      return;
    }
  }
  if (!cloud && created?.can_discard === false) endOnlySid = created.session_id ?? "";
  const sharingEnded = starting === attempt && input.kind === "system" && !hasLiveSystemAudio(stream);
  if (starting !== attempt || sharingEnded) {
    if (sharingEnded) {
      closeStartingStream(attempt);
      systemAudioStartEnded(backupOf || null);
    }
    if (endOnlySid) {
      endAdopted(endOnlySid);
    } else if (!cloud && created?.session_id) {
      const cancelled: OutJob = {
        key: created.session_id, sid: created.session_id, origin: "recording", step: "discard",
        produced: 0, elapsedSec: 0, stopBody: {}, forceShort: false, extraPaths: [], attachments: [], updatedAt: 0,
        ...owner,
      };
      await saveJob(cancelled, "create");
      void finishJob(cancelled, -1);
    }
    return;
  }
  const backup = !!backupOf && (cloud || created?.backup_of === backupOf);
  if (!backup) attachStore.set({ items: attachmentsForNextRecording() });
  if (attachmentsHold?.job) {
    const held = attachmentsHold.job;
    void dropJob(held, !!held.audioDamaged || !!held.submissionHeld);
  }
  attachmentsHold = null;
  inputsFixupPending = false;
  setRecStopFixup(false);
  takeDock();
  dock = dockGen;
  rememberRecording(cloud || backup ? null : created?.session_id ?? null);
  flowStore.set({ uploadMode: false, backupOf: backup ? backupOf : null });
  const recordingKey = created?.session_id ?? deviceKey ?? "";
  const recJob: OutJob | null = recordingKey ? {
    key: recordingKey, origin: "recording", sid: cloud ? null : created?.session_id ?? null, step: "recording", produced: 0, elapsedSec: 0,
    stopBody: {}, forceShort: false, extraPaths: [], attachments: [], updatedAt: 0,
    noteKey: backup || (cloud ? adoptSid : created?.session_id) ? "meeting" : "local",
    unsentNote: heldNoteFor(adoptSid),
    ...owner,
    ...(!cloud && !created && deviceKey ? { deviceStart: startBody, hadOffline: true } : {}),
    ...(cloud ? { cloudStart: startedWithoutKey ? { ...startBody, anonymous: true } : startBody, bytes: 0 } : {}),
    ...(startedWithoutKey ? { startedWithoutKey } : {}),
    ...(backup ? { backupOf } : {}),
  } : null;
  job = recJob;
  attempt.job = recJob;
  carry?.accepted(cloud ? null : created?.session_id ?? null, recJob ? holdOn(recJob) : undefined);
  if (recJob) {
    holdLock(recordingKey);
    if (recJob.deviceStart && await saveJob(recJob, "create") === undefined) {
      recordingInputError(STORE_FAILED_TEXT);
      attempt.job = null;
      job = null;
      locks.get(recordingKey)?.();
      locks.delete(recordingKey);
      return;
    }
    if (!recJob.deviceStart) void saveJob(recJob, "create");
    if (starting !== attempt || attempt.released) return;
  }
  if (!cloud && !backup) setPrepared(null);
  const l = recJob?.cloudStart ? cloudLane(recJob) : lane(recordingKey);
  l.deviceFirst = !!recJob?.devicePrincipal;
  l.storeOnly = temporary;
  if (recJob?.deviceStart) l.target = () => bindDeviceRecording(recJob);
  l.onWait = (err) => {
    if (!flowStore.get().isRecording || recovering || pausedAt) return;  // paused: the status line keeps saying so
    if (chunkStalled(Date.now())) {
      const warning = stallText(input.kind);
      if (flowStore.get().stateText !== warning) setFloatState(warning, { tone: "warn" });
      return;
    }
    if (err === null) {
      setFloatState("녹음 중", { tone: "rec" });
      return;
    }
    // 로그인 만료(401)는 연결 문제가 아니다. 다시 보내기는 계속하면서 다시 로그인을 알린다.
    const login = err instanceof ApiError && err.status === 401;
    setFloatState(login
      ? "녹음 중 · 로그인이 풀렸습니다. 다시 로그인하면 이어서 보냅니다."
      : awaitingKey(err) ? "녹음 중 · 이 기기에 모아 두고 있습니다. 보낼 수 있게 되면 자동으로 보냅니다."
      : neverReachedServer(err) ? "녹음 중" : "녹음 중 · 보내는 중", { tone: "rec" });
  };

  const saveChunk = (seq: number, blob: Blob, capturedBefore?: string) => {
    const chunk = { sid: recordingKey, seq, blob, capturedBefore };
    if (recJob?.devicePrincipal) return persistDeviceChunk(recJob, chunk);
    return outbox.putChunk(chunk).then((r) => {
      if (r === undefined) unstored.add(recordingKey);
      if ((r === undefined) !== flowStore.get().storeFailed && flowStore.get().isRecording) flowStore.set({ storeFailed: r === undefined });
      return r;
    });
  };
  recCtx = { sid: recordingKey, job: recJob, lane: l, mimeType, saveChunk, inputKind: input.kind, systemAudio: null,
    captions: createCaptionInput({ enabled: config.captionInput && !backup, onChange: (event) => { captionResults.accept(event); } }) };
  captionResumePending.clear();
  recSeq = 0;
  recovering = false;
  fruitlessRestarts = 0;
  try {
    attachRecorder(recCtx);
    const { viewSid, localView } = pastStore.get();
    const expectedSid = recJob?.sid ?? adoptSid;
    if (isCaptionStreamEnabled() && (localView || !viewSid || viewSid === expectedSid)) {
      recCtx.captions.update({ kind: "preparing", stream, expectedSid });
    }
  } catch (err: unknown) {
    recCtx?.captions.close();
    const msg = err instanceof Error ? err.message : "";
    if (err instanceof SystemAudioShareError) systemAudioStartEnded(backupOf || null);
    else recordingInputError(input.kind === "system"
      ? "시스템 소리로 녹음을 시작할 수 없습니다. 녹음 시작을 다시 눌러 소리를 공유하세요."
      : `녹음을 시작할 수 없습니다: ${msg}`);
    recCtx = null;
    return;
  }
  if (recJob?.noteKey === "local") {
    flushLocalNote();
    const signedIn = temporaryId(recJob) === null && noteAuthorKnown();
    openRecordingNote(recJob.key, takeNote, signedIn);
    if (!signedIn && noteStore.get().mode === "local") {
      await bindNote(null, projectOptions());
      await bindLocal();
    }
  }
  void showOthers();
  // 클라우드 녹음은 첫 묶음(최대 10초)을 기다리지 않고 시작 정보부터 보내 서버가 회의를 일찍 열게 한다. 실패하면 첫 묶음이 다시 보낸다.
  if (recJob?.cloudStart && l.start) {
    if (!startedWithoutKey && adoptSid && !serverDown()) {
      void announceCloudStart(adoptSid, recJob.key, startBody, () => {
        if (job === recJob) flowStore.set({ discardBlocked: true });
      }).then((sid) => {
        if (sid && job === recJob && flowStore.get().isRecording && !recJob.sid) return learnedSid(recJob, sid);
      }).catch(() => {});
    }
    void watchCloudSession(recJob, l.start()).catch(() => {});
  }
  const now = Date.now();
  startEpoch = now;
  lastChunkAt = now;
  silentSec = 0;
  pausedAt = 0;
  void keepStorage();
  pausedTotalMs = 0;
  recGen += 1;
  lastTickAt = now;
  hiddenAt = 0;
  producedByLane.set(recordingKey, 0);
  pendingByLane.set(recordingKey, new Set());
  ownPending(recordingKey);
  flowStore.set({
    recNotice: "", meetingDate: "", wakeUnsupported: false, storeFailed: false,
    isRecording: true, recordingInputKind: input.kind, hasRecorded: true, recStartWall: now, elapsedSec: 0,
    recordingSourceSid: recJob?.sid ?? null,
    discardBlocked: created?.can_discard === false,
    audioSource: "recording",
    recStartDisabled: true, recStopDisabled: false,
    uploadDisabled: true, uploadTitle: RECORDING_UPLOAD_TITLE,
  });
  if (input.kind === "system") startSystemAudioMonitor(recCtx);
  onFileChosen(null);
  if (timerId) clearInterval(timerId);
  timerId = window.setInterval(tickTimer, 500);
  setFloatState(backup ? "함께 녹음 중" : "녹음 중", { tone: "rec" });
  refreshFloat("recording");
  armGuards();
  queueMicrotask(() => { if (job === recJob) void reconcileRecordingFinish(); });
  if (requestedInput?.kind === "system") {
    if (currentFocus()) void openDevice();
  } else if (backup) void reg.past?.openDetail(backupOf);
  else if (recJob?.deviceStart && !recJob.sid) void openDevice();
  else if (!cloud && adoptSid && recordingKey !== adoptSid && pastStore.get().viewSid === adoptSid) void reg.past?.openDetail(recordingKey);
  else followDevice();
  } catch (err: unknown) {
    if (starting === attempt) {
      setFloatState(`녹음을 시작할 수 없습니다: ${errMsg(err)}`, { tone: "danger" });
      refreshFloat("error");
    }
  } finally {
    if (starting === attempt) {
      starting = null;
      flowStore.set({ isStarting: false, recStartLabel: label, recStartDisabled: flowStore.get().isRecording });
      if (attempt.released && flowStore.get().isRecording) void stopRecording();
      else if (!flowStore.get().isRecording) {
        closeStartingStream(attempt);
        if (attempt.job) {
          attempt.job.step = "discard";
          const failed = attempt.job;
          if (endOnlySid) {
            endAdopted(endOnlySid);
            void dropJob(failed);
          } else void saveJob(failed).then(() => finishJob(failed, -1));
          if (job === attempt.job) { job = null; recCtx = null; rememberRecording(null); }
        }
        idleButtons();
        if (flowStore.get().stateText === "녹음 준비 중…") setFloatState("녹음을 시작하거나 녹음 파일을 선택하세요.");
        refocusIfLost(() => document.querySelector<HTMLElement>("[data-record-start]"), 20, currentFocus);
      }
    }
  }
}

function endAdopted(sid: string): void {
  void untilSent(() => postJSON("/api/meetings/stop", { session_id: sid, chunk_total: 0, interrupted: true }), () => {}).catch(() => {});
}

type FinishSummary = {
  session_id?: unknown;
  status?: unknown;
  stop_reason?: unknown;
  relay_sealed?: unknown;
  recording_finish_requested?: unknown;
  can_discard?: unknown;
};

const recordingMeeting = (j: OutJob) => j.backupOf ?? j.sid;
const FINISH_CHECK_MS = 15_000;
const FINISH_CLOCK_MAX_AGE_MS = 120_000;
const FINISH_CLOCK_TOLERANCE_MS = 250;
const REMOTE_FINISH_SAVED = "전체 녹음 마침 요청에 따라 이 기기의 녹음을 저장했습니다.";
const REMOTE_FINISH_HELD = "종료 전에 녹음했는지 확인되지 않은 음성은 이 기기에 남겨 두었습니다. 음성 파일을 저장해 확인하세요.";

function finishRequestedAt(s: FinishSummary | null | undefined): string | null {
  const marker = s?.recording_finish_requested;
  if (!marker || typeof marker !== "object" || !("at" in marker)) return null;
  return typeof marker.at === "string" && Number.isFinite(Date.parse(marker.at)) ? marker.at : null;
}

function applyRecordingFinish(j: OutJob, s: FinishSummary | null | undefined): boolean {
  if (j.native || j.origin !== "recording" || j.step === "discard" || !s || s.session_id !== recordingMeeting(j) || s.status === "deleted") return false;
  const at = finishRequestedAt(s);
  if (!at) return false;
  if (j.remoteFinishAt !== at) {
    j.remoteFinishAt = at;
    lane(j.cloudStart || j.deviceStart ? j.key : j.sid ?? j.key).finishAt = at;
    void saveJob(j);
  }
  return true;
}

/** 함께 녹음하는 회의의 녹음이 그 기기에서 끝났으면(manual) 예비 녹음도 끝낸다. 서버가 끝낸 녹음(auto)이면
 *  주 녹음 기기가 사라졌을 수 있어 예비 녹음은 계속한다. */
function followMeetingStop(s: FinishSummary | null | undefined) {
  if (!s) return;
  for (const j of active) applyRecordingFinish(j, s);
  const j = job;
  if (!j || s.session_id !== recordingMeeting(j)) return;
  if (applyRecordingFinish(j, s)) {
    if (flowStore.get().isRecording) void finishRecording();
    return;
  }
  if (!j.backupOf || !flowStore.get().isRecording) return;
  const ended = !!s.status && s.status !== "recording" && s.status !== "deleted" && s.stop_reason === "manual";
  const sealed = s.status === "recording" && s.relay_sealed === true;
  if (ended || sealed) void stopRecording();
}
onLive((msg) => {
  if (msg.t === "session" || msg.t === "recording_finish_requested") followMeetingStop(msg.session);
  if (msg.t === "hello" && Array.isArray(msg.sessions)) {
    for (const s of msg.sessions) followMeetingStop(s);
  }
});

type FinishClock = { serverMs: number; requestMonoMs: number; requestWallMs: number };

async function readRecordingState(sid: string, onUnreachable?: (err: unknown) => void): Promise<{ session?: FinishSummary; server_now?: unknown } | null> {
  try {
    return await lookup(`/api/meetings/session?${q({ id: sid, finish_check: 1 })}`);
  } catch (err: unknown) {
    if (retryable(err)) onUnreachable?.(err);
    return null;
  }
}

async function refreshJobFinish(j: OutJob, onUnreachable?: (err: unknown) => void): Promise<void> {
  const sid = recordingMeeting(j);
  if (j.origin !== "recording" || j.remoteFinishAt || !sid || j.step === "discard") return;
  applyRecordingFinish(j, (await readRecordingState(sid, onUnreachable))?.session);
}

function capturedBefore(clock: FinishClock | undefined): string | undefined {
  if (!clock) return undefined;
  const elapsed = performance.now() - clock.requestMonoMs;
  const wallElapsed = Date.now() - clock.requestWallMs;
  if (elapsed < 0 || elapsed > FINISH_CLOCK_MAX_AGE_MS || Math.abs(wallElapsed - elapsed) > FINISH_CLOCK_TOLERANCE_MS) return undefined;
  const upper = new Date(clock.serverMs + Math.max(elapsed, wallElapsed) + FINISH_CLOCK_TOLERANCE_MS + Math.ceil(elapsed / 1000));
  return Number.isFinite(upper.valueOf()) ? upper.toISOString() : undefined;
}

async function reconcileRecordingFinish(): Promise<void> {
  const ctx = recCtx;
  const j = ctx?.job;
  const sid = j && recordingMeeting(j);
  if (!ctx || !j || !sid || !recAlive(ctx)) return;
  if (ctx.finishCheck) return ctx.finishCheck;
  const requestMonoMs = performance.now();
  const requestWallMs = Date.now();
  ctx.nextFinishCheckAt = requestWallMs + FINISH_CHECK_MS;
  const check = async () => {
    followMeetingStop(liveStore.get().sessions[sid]);
    if (!recAlive(ctx)) return;
    const state = await readRecordingState(sid);
    if (!recAlive(ctx) || recordingMeeting(j) !== sid || state?.session?.session_id !== sid) return;
    const serverMs = typeof state.server_now === "string" ? Date.parse(state.server_now) : NaN;
    if (Number.isFinite(serverMs)) ctx.finishClock = { serverMs, requestMonoMs, requestWallMs };
    followMeetingStop(state.session);
    if (state.session.can_discard === false && !j.backupOf) flowStore.set({ discardBlocked: true });
  };
  ctx.finishCheck = check().finally(() => { ctx.finishCheck = undefined; });
  return ctx.finishCheck;
}
onLive((msg) => {
  try {
    const session = msg?.session;
    if (msg?.t !== "session" || !session || typeof session.session_id !== "string") return;
    const ctx = recCtx;
    if (!ctx || !flowStore.get().isRecording) return;
    const sid = ctx.job?.sid ?? (ctx.job && handedOf(ctx.job)) ?? ctx.sid;
    if (session.session_id !== sid && session.session_id !== ctx.sid) return;
    if (session.status === "deleted" || session.status === "completed") { captionRetire(); return; }
    if (typeof liveStore === "undefined" && typeof pastStore === "undefined") {
      if (session.owner || session.note_revision) captionRetire();
      return;
    }
    const selected = typeof pastStore !== "undefined" ? pastStore.get().selected : null;
    const me = typeof liveStore !== "undefined" ? liveStore.get().me?.id : null;
    const knownOwner = (selected && selected.session_id === sid ? selected.owner : null) ?? me ?? null;
    if (typeof session.owner === "string" && session.owner && knownOwner && session.owner !== knownOwner) {
      captionRetire();
      return;
    }
    const opened = (typeof liveNoteRevision === "function" ? liveNoteRevision(sid) : undefined)
      ?? (selected && selected.session_id === sid ? selected.note_revision : undefined);
    if (typeof session.note_revision === "string" && typeof opened === "string" && session.note_revision !== opened) {
      captionRetire();
    }
  } catch {}
});
// 끊긴 동안 그 회의가 끝났으면 다시 붙었을 때 실시간 목록에 없다: 그때 한 번 물어본다.
let followLink = liveStore.get().link;
liveStore.subscribe(() => {
  const { link } = liveStore.get();
  const back = link === "up" && followLink !== "up";
  followLink = link;
  if (back) void reconcileRecordingFinish();
});

function openAnalyser(stream: MediaStream, kind: RecordingInputKind = "mic") {
  try {
    audioCtx = new AudioContext();
    const src = audioCtx.createMediaStreamSource(stream);
    analyser = audioCtx.createAnalyser();
    analyser.fftSize = kind === "system" ? 8192 : 256;
    src.connect(analyser);
    if (kind === "system" && audioCtx.state === "suspended") void audioCtx.resume().catch(() => {});
  } catch { analyser = null; }
}

const SYSTEM_AUDIO_POLL_MS = 100;
const SYSTEM_AUDIO_INITIAL_QUIET_MS = 10_000;
const SYSTEM_AUDIO_SIGNAL_HOLD_MS = 200;

type SystemAudioMonitor = {
  timer: number;
  activeSince: number;
  lastSignalAt: number | null;
  lastZeroAt: number | null;
  measuredZeroMs: number;
  silentSince: number | null;
  sampledAt: number;
  sample: () => void;
};

function startSystemAudioMonitor(ctx: RecCtx) {
  const node = analyser;
  const context = audioCtx;
  if (!node || !context || typeof node.getFloatTimeDomainData !== "function") return;
  const samples = new Float32Array(node.fftSize);
  const sampleMs = 1000 * samples.length / context.sampleRate;
  const sample = () => {
    const monitor = ctx.systemAudio;
    if (!monitor || !recAlive(ctx) || pausedAt) return;
    const current = flowStore.get().systemAudioFeedback?.kind;
    const now = performance.now();
    if (now - monitor.sampledAt > SUSPEND_GAP_MS) monitor.silentSince = null;
    monitor.sampledAt = now;
    if (context.state !== "running") {
      monitor.silentSince = null;
      monitor.activeSince = now;
      monitor.lastZeroAt = null;
      if (current !== "no-signal") flowStore.set({ systemAudioFeedback: null });
      return;
    }
    const activeSamples = Math.floor((now - monitor.activeSince) * context.sampleRate / 1000);
    if (activeSamples === 0) return;
    node.getFloatTimeDomainData(samples);
    const sampleWindow = activeSamples >= samples.length ? samples : samples.subarray(samples.length - activeSamples);
    const peak = peakOf(sampleWindow);
    monitor.silentSince = peak <= MIC_SILENT_PEAK ? monitor.silentSince ?? now : null;
    let kind: "signal" | "initial-quiet" | "quiet" | "no-signal";
    if (peak > 0) {
      monitor.lastSignalAt = now;
      kind = "signal";
    } else if (monitor.lastSignalAt !== null) {
      kind = now - monitor.lastSignalAt < SYSTEM_AUDIO_SIGNAL_HOLD_MS ? "signal" : "quiet";
    } else {
      if (monitor.lastZeroAt !== null) monitor.measuredZeroMs += Math.min(now - monitor.lastZeroAt, sampleMs);
      monitor.lastZeroAt = now;
      kind = monitor.measuredZeroMs >= SYSTEM_AUDIO_INITIAL_QUIET_MS ? "no-signal" : "initial-quiet";
    }
    const silentMs = monitor.silentSince === null ? 0 : now - monitor.silentSince;
    if (silentMs < SILENCE_ALERT_MS) {
      if (current !== kind) flowStore.set({ systemAudioFeedback: { kind } });
      return;
    }
    const minutes = Math.floor(silentMs / 60_000);
    const shown = flowStore.get().systemAudioFeedback;
    if (shown?.kind === "silent" && shown.minutes === minutes) return;
    flowStore.set({ systemAudioFeedback: { kind: "silent", minutes } });
    if (shown?.kind !== "silent") notifyRecordingSilence(systemSilentText(minutes));
  };
  const activeSince = performance.now();
  ctx.systemAudio = {
    timer: window.setInterval(sample, SYSTEM_AUDIO_POLL_MS),
    activeSince, lastSignalAt: null, lastZeroAt: activeSince, measuredZeroMs: 0,
    silentSince: null, sampledAt: activeSince, sample,
  };
  sample();
}

/* ---------------- 녹음기 생명주기 안전장치 ---------------- */

/** Chunks are still missing this long after the stall warning: treat the recorder as dead and restart it. */
const STALL_RECOVER_MS = 8000;
/** A timer gap longer than this means the device slept or the tab was frozen. */
const SUSPEND_GAP_MS = 5000;
/** Give up re-acquiring the mic after this long and finish with what was recorded. */
const RECOVER_GIVE_UP_MS = 60000;
export const RECOVER_TEXT = "마이크가 끊겨 다시 연결하는 중입니다 · 이 동안은 녹음되지 않습니다";
export const RESTORED_TEXT = "마이크가 끊겼다가 다시 연결됐습니다 · 끊긴 동안은 녹음되지 않았습니다";
export const LOST_DENIED_TEXT = "마이크 사용 권한이 없어져 녹음을 마쳤습니다. 여기까지 녹음한 내용은 저장했습니다.";
export const LOST_GONE_TEXT = "마이크를 다시 찾지 못해 녹음을 마쳤습니다. 여기까지 녹음한 내용은 저장했습니다.";
const SYSTEM_AUDIO_ENDED = "브라우저의 소리 공유가 끝나 녹음을 마쳤습니다. 지금까지 녹음한 내용을 저장합니다.";
const SYSTEM_AUDIO_RECORDER_FAILED = "시스템 소리 녹음이 멈췄습니다. 지금까지 녹음한 내용을 저장합니다. 계속하려면 새 녹음을 시작해 소리를 다시 공유하세요.";
/** 화면 켜 두기를 쓸 수 없을 때 녹음기에 띄우는 안내. */
export const WAKE_UNSUPPORTED_TEXT = "화면을 끄거나 앱을 전환하면 녹음이 멈출 수 있습니다";
/** 조각을 이 기기에 보관하지 못할 때(저장 공간 부족·사생활 보호 창 등) 녹음기에 띄우는 경고. */
export const STORE_FAILED_TEXT = "이 기기에 녹음을 보관하지 못하고 있습니다. 아직 보내지 못한 음성은 창을 닫거나 화면을 끄면 사라질 수 있습니다";
/** 마친 뒤 남은 조각·마침을 보내는 동안의 안내. 화면이 꺼지면 웹 페이지는 보내지 못한다. */
export const SEND_KEEP_SCREEN_TEXT = "남은 음성을 보내는 중입니다. 끝날 때까지 이 화면을 켜 두세요.";
export const RECORDING_UPLOAD_TITLE = "녹음 중에는 파일을 보낼 수 없습니다. 먼저 녹음을 마치세요.";
export const REC_STOP_FIXUP_LABEL = "마치기 다시 확인";
export const BACKEND_STOP_RETAIN_TEXT = "서버에서 녹음을 마쳤다는 신호를 아직 확인하지 못했습니다. 음성과 참고 파일은 보관했습니다. 잠시 후 다시 확인하세요.";
export const DISCARD_TRASH_TEXT = "녹음을 취소했습니다. 목록의 「휴지통」에서 30일 안에 복원할 수 있습니다.";
export const DISCARD_SEALED_TRASH_TEXT = "녹음을 취소했습니다. 서버가 받으면 목록의 「휴지통」으로 옮깁니다(30일 안에 복원할 수 있습니다).";
interface RecCtx {
  sid: string;
  job: OutJob | null;
  lane: Lane;
  mimeType: string;
  saveChunk: (seq: number, blob: Blob, capturedBefore?: string) => Promise<unknown>;
  captions: CaptionInput;
  inputKind: RecordingInputKind;
  systemAudio: SystemAudioMonitor | null;
  finishClock?: FinishClock;
  finishCheck?: Promise<void>;
  nextFinishCheckAt?: number;
  pendingStop?: Promise<void>;
}
let recCtx: RecCtx | null = null;
let recSeq = 0;               // 다음 조각 번호. 녹음기를 다시 만들어도 이어서 센다.
let recovering = false;
let fruitlessRestarts = 0;    // 새 녹음기가 조각 하나 못 내고 또 죽은 횟수
let wakeRecovery: (() => void) | null = null;
let lastTickAt = 0;
let guardOff: (() => void) | null = null;
interface ScreenLock { release(): Promise<void>; addEventListener?(ev: string, fn: () => void): void }
let wakeLock: ScreenLock | null = null;
let unloadInstalled = false;
/** 화면이 꺼진(숨은) 시각. 복귀 때 꺼졌던 동안을 회의 기록에 남긴다. */
let hiddenAt = 0;

const recAlive = (ctx: RecCtx) => recCtx === ctx && flowStore.get().isRecording;

export const captionResults = createCaptionResults({
  onTerminal: ({ generation, reason }) => {
    try { recCtx?.captions.invalidate({ generation, reason }); } catch {}
  },
});
const captionResumePending = new Map<string, { gen: number; ctx: RecCtx }>();
function captionPauseSettled(key: string): boolean {
  const sig = pauseSigs.get(key);
  return !sig || (sig.want === false && sig.sent === false && !sig.pump && sig.resumeAcked === true);
}
function captionStartIfCurrent(ctx: RecCtx, gen: number): void {
  if (!isCaptionStreamEnabled()) return;
  if (recCtx !== ctx || gen !== recGen) return;
  const isStarting = typeof starting !== "undefined" && starting !== null && starting.job === ctx.job;
  if ((!flowStore.get().isRecording && !isStarting) || pausedAt || recovering) return;
  const stream = audioStream;
  if (!stream) return;
  const key = ctx.job?.key ?? null;
  if (key && (captionResumePending.has(key) || !captionPauseSettled(key))) return;
  const sid = ctx.job?.sid ?? ctx.sid;
  if (!sid) return;
  const st = pastStore.get();
  if (st.trashedSid === sid) return;
  const view = viewOf(st.viewSid, Boolean(st.localView));
  if (view.kind !== "meeting" || view.sid !== sid) return;
  if (flowStore.get().isRecording) {
    const d = device();
    if (d.at !== "meeting" || d.sid !== sid) return;
  }
  const selected = st.selected;
  if (selected && selected.session_id === sid && (selected.status === "deleted" || selected.status === "completed")) return;
  const live = typeof liveStore !== "undefined" ? liveStore.get().sessions?.[sid] : undefined;
  if (live && (live.status === "deleted" || live.status === "completed")) return;
  const me = typeof liveStore !== "undefined" ? liveStore.get().me?.id : undefined;
  if (selected && selected.session_id === sid && selected.owner && live && live.owner && selected.owner !== live.owner) return;
  if (me && ((live && live.owner && live.owner !== me) || (selected && selected.session_id === sid && selected.owner && selected.owner !== me))) return;
  const opened = typeof liveNoteRevision === "function" ? liveNoteRevision(sid) : undefined;
  const wire = live && typeof live.note_revision === "string" ? live.note_revision : undefined;
  if (typeof opened === "string" && typeof wire === "string" && opened !== wire) return;
  const relayResumeId = key ? pauseSigs.get(key)?.relayResumeId : undefined;
  try { ctx.captions.update({ kind: "recording", stream, sid: ctx.job?.sid ?? null, noteRevision: opened ?? wire, relayResumeId }); } catch {}
}
function captionSignalFlushed(key: string): void {
  const pending = captionResumePending.get(key);
  if (!pending) return;
  captionResumePending.delete(key);
  captionStartIfCurrent(pending.ctx, pending.gen);
}
function captionRetire(): void {
  const ctx = recCtx;
  if (!ctx) return;
  try { ctx.captions.update({ kind: "paused" }); } catch {}
}
function captionViewRetire(): void {
  try {
    const ctx = recCtx;
    if (!ctx || !flowStore.get().isRecording || pausedAt || recovering) return;
    const sid = ctx.job?.sid ?? (ctx.job && handedOf(ctx.job)) ?? ctx.sid;
    const st = pastStore.get();
    const d = device();
    const view = viewOf(st.viewSid, Boolean(st.localView));
    if (!ctx.job?.sid && d.at === "local" && view.kind === "local") return;
    const selected = st.selected;
    const live = typeof liveStore !== "undefined" ? liveStore.get().sessions?.[sid] : undefined;
    const me = typeof liveStore !== "undefined" ? liveStore.get().me?.id : undefined;
    const opened = typeof liveNoteRevision === "function" ? liveNoteRevision(sid) : undefined;
    const wire = live && typeof live.note_revision === "string" ? live.note_revision : undefined;
    if (!sid || st.trashedSid === sid || d.at !== "meeting" || d.sid !== sid || view.kind !== "meeting" || view.sid !== sid
      || (selected && selected.session_id === sid && (selected.status === "deleted" || selected.status === "completed"))
      || (live && (live.status === "deleted" || live.status === "completed"))
      || (selected && selected.session_id === sid && selected.owner && live && live.owner && selected.owner !== live.owner)
      || (me && ((live && live.owner && live.owner !== me) || (selected && selected.session_id === sid && selected.owner && selected.owner !== me)))
      || (typeof opened === "string" && typeof wire === "string" && opened !== wire)) {
      captionRetire();
    } else {
      captionStartIfCurrent(ctx, recGen);
    }
  } catch {}
}
pastStore.subscribe(() => { captionViewRetire(); });
let lastCaptionStreamEnabled = isCaptionStreamEnabled();
captionStreamPref.subscribe(() => {
  const enabled = isCaptionStreamEnabled();
  if (enabled === lastCaptionStreamEnabled) return;
  lastCaptionStreamEnabled = enabled;
  const ctx = recCtx;
  if (!ctx) return;
  const isStarting = typeof starting !== "undefined" && starting !== null && starting.job === ctx.job;
  if (!flowStore.get().isRecording && !isStarting) return;
  if (!enabled) captionRetire();
  else captionStartIfCurrent(ctx, recGen);
});
onNoteGone((sid) => {
  try {
    const ctx = recCtx;
    if (!ctx || !flowStore.get().isRecording) return;
    if (sid === ctx.job?.sid || sid === ctx.sid || (ctx.job && sid === handedOf(ctx.job))) captionRetire();
  } catch {}
});

/** 현재 마이크 흐름으로 녹음기를 만들어 시작한다. 조각은 같은 줄·같은 번호열로 이어진다. */
function attachRecorder(ctx: RecCtx) {
  const stream = audioStream!;
  if (ctx.inputKind === "system" && !hasLiveSystemAudio(stream)) throw new SystemAudioShareError("ended", SYSTEM_AUDIO_START_ENDED);
  const rec = new MediaRecorder(stream, { mimeType: ctx.mimeType });
  rec.ondataavailable = (evt: BlobEvent) => {
    if (!evt?.data || evt.data.size === 0) return;
    const n = recSeq++;
    fruitlessRestarts = 0;
    trackProduced(ctx.sid, n);
    // Hidden tabs slow timers down; audio chunks keep arriving every second.
    ctx.systemAudio?.sample();
    const bound = capturedBefore(ctx.finishClock);
    const j = ctx.job;
    if (j) {
      j.produced = recSeq;
      closeSilence(Date.now());
      j.elapsedSec = audioElapsed(Date.now());
      if (j.cloudStart) j.bytes = (j.bytes ?? 0) + evt.data.size;
      if (!j.devicePrincipal) void saveJob(j);
    }
    savingAudio += 1;
    const saved = ctx.saveChunk(n, evt.data, bound);
    void saved.finally(() => { savingAudio -= 1; });
    closeSilence(Date.now());
    if (flowStore.get().isRecording && flowStore.get().stateText === stallText(ctx.inputKind)) {
      setFloatState("녹음 중", { tone: "rec" });
    }
    if (ctx.lane.storeOnly) return;
    ctx.lane.queue.push({ seq: n, blob: evt.data, capturedBefore: bound, saved });
    pumpLane(ctx.sid, ctx.lane);
  };
  // 사용자가 멈춘 경우는 haltRecorder가 onstop을 바꿔 쥔다. 여기로 오면 스스로 멈춘 것이다.
  rec.onstop = () => { if (mediaRecorder === rec && recAlive(ctx)) void recoverRecorder("stopped"); };
  rec.onerror = () => { if (mediaRecorder === rec && recAlive(ctx)) void recoverRecorder("error"); };
  for (const t of stream.getAudioTracks?.() ?? []) {
    t.addEventListener?.("ended", () => { if (audioStream === stream && recAlive(ctx)) void recoverRecorder("ended"); });
  }
  mediaRecorder = rec;
  rec.start(1000);
  if (typeof captionStartIfCurrent === "function") captionStartIfCurrent(ctx, recGen);
  else if (isCaptionStreamEnabled()) ctx.captions.update({ kind: "recording", stream, sid: ctx.job?.sid ?? null });
}

function pushMicEvent(kind: string, extra: { gap_sec?: number } = {}) {
  // 서버는 앞의 30개만 받는다. 마칠 때 붙이는 end 자리를 남기고, 화면 꺼짐은 마이크 고장 기록을 밀어내지 않게 8개까지만.
  if (kind === "hidden" && micEvents.filter((e) => e.kind === "hidden").length >= 8) return;
  if (micEvents.length < 29) micEvents.push({ sec: recSeq, kind, ...extra });
  reportMicEvents(Date.now(), true);
}

/** 녹음 중 마이크 사건 목록을 미리 남긴다(마침·봉인 전에 창이 닫혀도 기록이 남게, #552).
 *  best effort: 전체 목록을 매번 보내고, 실패해도 녹음에는 영향이 없다(띠도 건드리지 않는다).
 *  서버는 가장 긴 목록만 둔다. 새 경로는 두지 않고 이미 쓰는 경로를 빌린다: 직접 녹음은
 *  pause(mic_events만 보내 일시정지는 건드리지 않는다), 클라우드 녹음은 Worker pause 표시다. */
function reportMicEvents(now = Date.now(), force = false): void {
  const j = job;
  if (!flowStore.get().isRecording || micEvents.length === 0) return;
  if (!force && now - micReportAt < MIC_REPORT_MS) return;
  micReportAt = now;
  const snapshot = [...micEvents];
  if (j?.cloudStart) {
    const send = jobSender(j);
    void send("PUT", `${j.key}/pause`, JSON.stringify({ mic_events: snapshot })).catch(() => {});
    return;
  }
  if (!j?.sid) return;
  void postJSON("/api/meetings/pause", { session_id: j.sid, mic_events: snapshot }).catch(() => {});
}

function recorderDead(): boolean {
  const rec = mediaRecorder;
  if (!rec || rec.state === "inactive") return true;
  return (audioStream?.getAudioTracks?.() ?? []).some((t) => t.readyState === "ended");
}

/** 녹음기·마이크가 죽었으면 복구를 시작한다(깨어난 뒤·장치가 바뀐 뒤 부른다). */
function checkRecorderHealth() {
  if (flowStore.get().isRecording && !recovering && recorderDead()) void recoverRecorder("health");
}

/** 기기가 잠들었다 깨어난 흔적(타이머 공백·화면 복귀). 공백이 길면 기록하고 녹음기 상태를 본다. */
function noteWake(now = Date.now()) {
  if (!flowStore.get().isRecording) return;
  const gapMs = now - lastTickAt;
  // A throttled timer alone is not a sleep: real sleep or freeze also stops the chunks.
  if (!pausedAt && gapMs > SUSPEND_GAP_MS && now - lastChunkAt > SUSPEND_GAP_MS) {
    pushMicEvent("suspended", { gap_sec: Math.round(gapMs / 100) / 10 });
  }
  lastTickAt = now;
  checkRecorderHealth();
  // A live recorder gets a fresh grace period after waking; a still-silent one is caught by the stall check.
  if (!recovering) closeSilence(now);
}

/**
 * Tell the server (direct) or the cloud Worker (cloud) that this recording is paused or running again.
 * Only the latest wish matters, and the sends are strictly ordered: one request at a time, each repeated
 * through untilSent until it is accepted, then the next one if the wish changed meanwhile. A refusal
 * (old server or Worker without the route, recording already ended) ends the signalling quietly; the recording
 * itself is unaffected. A reload does not need it: the outbox job keeps `paused`, and the interrupted recording
 * is finished by resumeJob (the server's stop, or the clear in finishCloudRecording, ends the pause).
 */
interface PauseSig {
  want: boolean;
  sent: boolean;
  pump: Promise<void> | null;
  pauseStarted?: boolean;
  resumeAcked?: boolean;
  relayResumeId?: string;
}
/** One per recording (keyed by job key), so a stuck send of an earlier recording never carries a later one's wish. */
const pauseSigs = new Map<string, PauseSig>();
/** Counts started recordings: a signalling loop belonging to an older recording stops at once. */
let recGen = 0;
function signalPause(want: boolean): void {
  const j = job;
  if (!j) return;
  let sig = pauseSigs.get(j.key);
  if (!sig) pauseSigs.set(j.key, sig = { want: false, sent: false, pump: null });
  sig.want = want;
  if (want) sig.resumeAcked = false;
  if (sig.pump) return;
  const state = sig, gen = recGen;
  const send = j.cloudStart ? cloudSender(j) : null;
  const quiet = () => {};  // the dock status line says 「일시정지 중」; connection hiccups must not overwrite it
  const run = async () => {
    try {
      while (state.sent !== state.want && gen === recGen) {
        const wish = state.want;
        if (wish) state.pauseStarted = true;
        if (send) {
          const resumeId = wish ? undefined : crypto.randomUUID().replaceAll("-", "");
          const reply = await setRecordingPause(send, j.key, wish, resumeId);
          if (!wish) state.relayResumeId = reply.relay_resume_id === resumeId ? resumeId : undefined;
        } else if (j.sid) await untilSent(() => postJSON("/api/meetings/pause", { session_id: j.sid, paused: wish }), quiet);
        else return;
        state.sent = wish;
        if (!wish && !state.want) {
          state.pauseStarted = false;
          state.resumeAcked = true;
        }
      }
      if (gen === recGen && !state.want && !state.sent && !state.pauseStarted) {
        state.resumeAcked = true;
      }
    } catch { /* refused: nothing to retry */ }
  };
  state.pump = run().finally(() => {
    state.pump = null;
    if (gen === recGen && !state.want && !state.sent && state.resumeAcked) {
      try { captionSignalFlushed(j.key); } catch {}
    }
  });
}

/** Pause the recording. Time paused is not counted (clock, 4h limit), and the server is told so it is not judged disconnected. */
export function pauseRecording(): void {
  const rec = mediaRecorder;
  if (!flowStore.get().isRecording || pausedAt || recovering || !rec || rec.state !== "recording") return;
  try { rec.pause(); } catch { return; }
  recCtx?.captions.update({ kind: "paused" });
  pausedAt = Date.now();
  if (recCtx?.systemAudio) recCtx.systemAudio.lastZeroAt = null;
  flowStore.set({ paused: true, pausedSince: pausedAt });
  setFloatState("일시정지 중");
  if (job) { job.paused = true; void saveJob(job); }
  if (job) captionResumePending.delete(job.key);
  signalPause(true);
}

/** Book the paused span as silence and restart the stall clock. Returns false when not paused. */
function bookPause(now: number): boolean {
  if (!pausedAt) return false;
  silentSec += (now - pausedAt) / 1000;
  pausedTotalMs += now - pausedAt;
  pausedAt = 0;
  lastChunkAt = now;
  lastTickAt = now;
  flowStore.set({ paused: false, pausedSince: null });
  return true;
}

export function resumeRecording(): void {
  const rec = mediaRecorder;
  if (!pausedAt || !rec) return;
  const ctx = recCtx;
  const gen = recGen;
  const key = job?.key ?? null;
  try { if (rec.state === "paused") rec.resume(); } catch { return; }
  if (ctx?.systemAudio) {
    ctx.systemAudio.activeSince = performance.now();
    ctx.systemAudio.silentSince = null;
  }
  bookPause(Date.now());
  setFloatState("녹음 중", { tone: "rec" });
  if (job) { job.paused = false; void saveJob(job); }
  if (ctx && key) captionResumePending.set(key, { gen, ctx });
  signalPause(false);
  if (ctx && key && captionPauseSettled(key)) {
    captionResumePending.delete(key);
    captionStartIfCurrent(ctx, gen);
  }
}

/** 마이크를 다시 잡아 같은 녹음에 이어 붙인다. 못 잡으면 60초 뒤(또는 권한이 없으면 바로) 있는 만큼으로 마친다. */
export async function recoverRecorder(reason: string): Promise<void> {
  const ctx = recCtx;
  if (recovering || !ctx || !recAlive(ctx)) return;
  if (ctx.inputKind === "system") {
    if (reason === "mic-change") return;
    const ended = !audioStream || !hasLiveSystemAudio(audioStream);
    if (ended) setSystemAudioFault(new SystemAudioShareError("ended", SYSTEM_AUDIO_ENDED), ctx.job?.backupOf ?? null);
    await giveUp(ctx, ended ? SYSTEM_AUDIO_ENDED : SYSTEM_AUDIO_RECORDER_FAILED);
    return;
  }
  ctx.captions.update({ kind: "paused" });
  recovering = true;
  // A mic change while paused: the new recorder starts running, so book the pause and pause the new one again at the end.
  const wasPaused = bookPause(Date.now());
  console.warn(`recorder recovery (${reason})`);
  // A restarted recorder that never produced a chunk before dying again will not get better: finish with what we have.
  if (++fruitlessRestarts > 3) { await giveUp(ctx, LOST_GONE_TEXT); return; }
  setFloatState(RECOVER_TEXT, { tone: "warn" });
  const old = mediaRecorder;
  if (old) {
    old.onerror = null;
    // Let the old recorder deliver its last partial cluster before the new one starts, so two streams never interleave under consecutive seqs.
    ctx.pendingStop = new Promise<void>((resolve) => {
      if (old.state === "inactive") { resolve(); return; }
      const bound = setTimeout(resolve, 3000);
      const done = () => { clearTimeout(bound); resolve(); };
      old.onstop = done;
      try { old.stop(); } catch { done(); }
    });
    await ctx.pendingStop;
    ctx.pendingStop = undefined;
    old.onstop = null;
    old.ondataavailable = null;
  }
  audioStream?.getTracks()?.forEach((t) => t.stop());
  audioStream = null;
  const t0 = Date.now();
  const pickedBefore = pickedMic();
  for (let attempt = 0; ; attempt++) {
    if (!recAlive(ctx)) { recovering = false; return; }
    try {
      const stream = await openMic();
      // openMic forgets a missing preferred device; a short driver reset must not lose the user's choice.
      if (pickedBefore && !pickedMic()) setPickedMic(pickedBefore);
      if (!recAlive(ctx)) { stream.getTracks().forEach((t) => t.stop()); recovering = false; return; }
      audioStream = stream;
      try {
        attachRecorder(ctx);
      } catch (err) {
        stream.getTracks().forEach((t) => t.stop());
        audioStream = null;
        throw err;
      }
      closeAnalyser();
      openAnalyser(stream);
      closeSilence(Date.now());
      lastTickAt = lastChunkAt;
      pushMicEvent("restarted");
      recovering = false;
      // 화면 복귀 뒤의 복구는 꺼진 동안 몇 초가 비었는지 남긴다(뒤의 「다시 연결」과 함께).
      const prev = flowStore.get().recNotice;
      flowStore.set({ recNotice: prev.startsWith("화면이 꺼진") ? `${prev} · 다시 연결됐습니다` : RESTORED_TEXT });
      setFloatState("녹음 중", { tone: "rec" });
      if (wasPaused) pauseRecording();
      else captionStartIfCurrent(ctx, recGen);
      return;
    } catch (err: unknown) {
      const name = (err as Error)?.name;
      if (name === "NotAllowedError" || name === "SecurityError") { await giveUp(ctx, LOST_DENIED_TEXT); return; }
    }
    if (Date.now() - t0 >= RECOVER_GIVE_UP_MS) { await giveUp(ctx, LOST_GONE_TEXT); return; }
    await Promise.race([
      sleep(Math.min(1000 * 2 ** attempt, 8000)),
      new Promise<void>((resolve) => { wakeRecovery = resolve; }),
    ]);
    wakeRecovery = null;
  }
}

/** 복구할 수 없다: 평소 마침 길로 있는 만큼 봉인·마친다(서버가 봉인을 끝없이 기다리지 않게). */
async function giveUp(ctx: RecCtx, text: string): Promise<void> {
  recovering = false;
  if (!recAlive(ctx)) return;
  if (ctx.inputKind === "mic") pushMicEvent("lost");
  flowStore.set({ recNotice: text });
  await stopRecording();
}

function noteWakeUnsupported() {
  if (!flowStore.get().isRecording || flowStore.get().wakeUnsupported) return;
  flowStore.set({ wakeUnsupported: true });
}

/** 이 기기 보관본을 브라우저가 공간 정리로 지우지 않게 요청한다(거절돼도 녹음은 계속한다). */
async function keepStorage() {
  try { await navigator.storage?.persist?.(); } catch { /* 지원하지 않는 브라우저 */ }
}

/** 마친 뒤 남은 음성을 보내는 동안 잡은 화면 켜 두기 수. 0이 되고 녹음 중도 아니면 놓는다. */
let sendingHolds = 0;
const screenWanted = () => flowStore.get().isRecording || sendingHolds > 0;

/** 마친 뒤 보내는 동안 화면을 켜 둔다. 화면이 꺼졌다 돌아오면 다시 잡는다. 돌려받은 함수로 푼다. */
function holdScreenWhileSending(): () => void {
  sendingHolds += 1;
  const doc = typeof document !== "undefined" ? document : undefined;
  const again = () => { if (!doc?.hidden) void holdScreen(); };
  doc?.addEventListener("visibilitychange", again);
  void holdScreen();
  let done = false;
  return () => {
    if (done) return;
    done = true;
    sendingHolds -= 1;
    doc?.removeEventListener("visibilitychange", again);
    if (!screenWanted()) releaseScreen();
  };
}

async function holdScreen() {
  try {
    if (wakeLock || !screenWanted()) return;
    const api = (navigator as Navigator & { wakeLock?: { request(t: "screen"): Promise<ScreenLock> } }).wakeLock;
    if (!api?.request) { noteWakeUnsupported(); return; }
    const w = await api.request("screen");
    if (!w) { noteWakeUnsupported(); return; }
    if (!screenWanted()) { void w.release().catch(() => {}); return; }
    wakeLock = w;
    if (flowStore.get().wakeUnsupported) flowStore.set({ wakeUnsupported: false });
    w.addEventListener?.("release", () => { if (wakeLock === w) wakeLock = null; });
  } catch { noteWakeUnsupported(); }
}

function releaseScreen() {
  const w = wakeLock;
  wakeLock = null;
  try { void w?.release().catch(() => {}); } catch { /* ignore */ }
}

/** 화면이 꺼지면(숨으면) 시각을 적어 둔다. */
export function recorderHidden(now = Date.now()) {
  hiddenAt = flowStore.get().isRecording && !pausedAt ? now : 0;
}

/** 화면 복귀. iOS는 꺼진 동안에도 녹음하고 쌓인 조각을 복귀 뒤에 한꺼번에 넘기므로, 여기서는 공백을 판정하거나
 *  알리지 않는다. 꺼졌던 동안만 회의 기록(hidden)에 남기고, 공백은 회의 뒤 서버가 받은 음성으로 잰다(#554).
 *  녹음기가 실제로 죽었을 때만 같은 회의에 이어 붙이고 그 사실을 알린다. */
export function recorderVisible(now = Date.now()) {
  void holdScreen();
  void reconcileRecordingFinish();
  if (flowStore.get().isRecording && hiddenAt) {
    const offSec = Math.round((now - hiddenAt) / 1000);
    if (offSec >= 3) pushMicEvent("hidden", { gap_sec: offSec });
    hiddenAt = 0;
    lastTickAt = now;  // noteWake가 꺼진 시간을 잠듦으로 세지 않게
    if (!recovering && !pausedAt && recorderDead()) { void recoverRecorder("hidden"); return; }
    // 살아 있는 녹음기: 곧 올 조각을 기다린다. 꺼진 시간을 무음으로 깎지 않고, 멈춤 판정도 지금부터 센다.
    if (!pausedAt) lastChunkAt = now;
  }
  noteWake(now);
}

/** 녹음 중에만 듣는 신호: 화면 복귀·깨어남·장치 변경·마이크 권한 변경, 그리고 화면 켜 두기. */
function armGuards() {
  disarmGuards();
  const offs: (() => void)[] = [];
  const on = (target: EventTarget | undefined, ev: string, fn: () => void) => {
    if (!target?.addEventListener || !target.removeEventListener) return;
    target.addEventListener(ev, fn);
    offs.push(() => target.removeEventListener(ev, fn));
  };
  const doc = typeof document !== "undefined" ? document : undefined;
  on(doc, "visibilitychange", () => {
    if (doc?.visibilityState === "hidden") recorderHidden();
    else if (doc?.visibilityState === "visible") recorderVisible();
  });
  on(doc, "resume", () => { recorderVisible(); });
  on(doc, "freeze", persistRecordingJob);
  on(typeof window === "undefined" ? undefined : window, "online", () => { void reconcileRecordingFinish(); });
  const ctx = recCtx;
  if (ctx?.inputKind === "mic") {
    on(navigator.mediaDevices, "devicechange", () => { if (recovering) wakeRecovery?.(); else checkRecorderHealth(); });
    let off = false;
    offs.push(() => { off = true; });
    void navigator.permissions?.query?.({ name: "microphone" }).then((st) => {
      if (off) return;
      on(st, "change", () => {
        if (st.state === "denied" && recAlive(ctx)) void giveUp(ctx, LOST_DENIED_TEXT);
      });
    }).catch(() => {});
  }
  guardOff = () => offs.forEach((f) => f());
  void holdScreen();
  installUnloadGuards();
}

function disarmGuards() {
  guardOff?.();
  guardOff = null;
  releaseScreen();
  hiddenAt = 0;
  wakeRecovery?.();
}

/** 창을 닫기 전에 이 기기에 모아 둔 녹음 상태를 마지막으로 저장한다(다시 열면 이어 마친다). */
export function persistRecordingJob() {
  const j = job;
  if (!j || !flowStore.get().isRecording) return;
  try { mediaRecorder?.requestData?.(); } catch { /* 이미 멈춤 */ }
  j.produced = recSeq;
  j.elapsedSec = audioElapsed(Date.now());
  void saveJob(j);
}

let uploads = 0;
let startedUpload: string | null = null;
const unstoredFinishes = new Set<string>();
let nativeStopPending = false;
let nativeStopUnconfirmed = false;

export function forgetOpenMeeting(): void {
  setPrepared(null);
  rememberRecording(null);
}

export function logoutBlocked(): boolean {
  return uploads > 0 || closeState() !== "free";
}

export const startedUploadUndelivered = (): boolean =>
  !!pendingUploadFile && !!startedUpload && startedUpload === uploadFileKey && (uploads > 0 || pageAccountBlocked());

export function giveUpStartedUpload(): void {
  if (!startedUploadUndelivered()) return;
  void releaseNoteOf(`upload:${startedUpload}`);
  onFileChosen(null);
}

async function keepStoringUpload(up: OutJob): Promise<void> {
  while (startedUploadUndelivered() && up.key === `upload:${startedUpload}`) {
    if (pageAccountBlocked()) await saveJob(up);
    await sleep(2000);
  }
}

export type CloseState = "recording" | "unstored" | "free";

export function closeState(): CloseState {
  if (flowStore.get().isRecording || halting) return "recording";
  const inWindowOnly = !!starting || nativeStopPending || nativeStopUnconfirmed || unstoredFinishes.size > 0
    || damageRecovering.size > 0 || unsavedRecoveryStops.size > 0
    || startedUploadUndelivered()
    || savingAudio > 0 || storageFailures.size > 0 || [...unstored].some((key) => {
    const l = lanes.get(key);
    return !!l && (l.queue.length > 0 || l.busy > 0 || l.failed.length > 0);
  });
  return inWindowOnly ? "unstored" : "free";
}

export function unloadBlocked(): boolean {
  if (closeState() !== "free") return true;
  return [...lanes.values()].some((l) => l.queue.length > 0 || l.busy > 0);
}
let leaving = false;
export function allowUnload(): void {
  leaving = true;
}
const inDesktopApp = (): boolean => /\bElectron\//.test(navigator.userAgent);
function memoUnsaved(): boolean {
  const local = localNoteStore.get();
  return noteUnsaved().memo || (local.active && !local.stored);
}
export const leavingWarns = (): boolean => !leaving && (unloadBlocked() || (!inDesktopApp() && memoUnsaved()));
export function onBeforeUnload(e: { preventDefault(): void; returnValue?: unknown }) {
  if (!leavingWarns()) return;
  e.preventDefault();
  e.returnValue = "";
}
function releaseDesktopCapture() {
  if (starting?.job) starting.released = true;
  else if (starting) void cancelRecording();
  else if (flowStore.get().isRecording) void stopRecording();
  if (audioStream) stopCapture(audioStream);
}

export function installUnloadGuards() {
  if (unloadInstalled || !window.addEventListener) return;
  unloadInstalled = true;
  Object.assign(window, { realminuteCloseState: closeState });
  if (macSystemAudio()) window.realminuteDesktop?.onReleaseCapture?.(releaseDesktopCapture);
  else if (!window.realminuteDesktop && inDesktopApp() && /Macintosh/.test(navigator.userAgent)) {
    Object.assign(window, { realminuteReleaseCapture: releaseDesktopCapture });
  }
  window.addEventListener("beforeunload", onBeforeUnload);
  window.addEventListener("pagehide", persistRecordingJob);
}

function closeAnalyser() {
  analyser = null;
  micWatch.reset();
  micAlert = null;
  if (flowStore.get().micProblem) flowStore.set({ micProblem: null, micText: "" });
  if (audioCtx) {
    void audioCtx.close().catch(() => {});
    audioCtx = null;
  }
}

export function tickTimer(now = Date.now()) {
  if (recCtx && now >= (recCtx.nextFinishCheckAt ?? 0)) void reconcileRecordingFinish();
  // 화면이 꺼진 채 깨어난 타이머(iOS는 복귀 신호보다 타이머가 먼저 돌기도 한다): 잠듦·멈춤으로 판정하지 않는다.
  if (hiddenAt) lastTickAt = now;
  if (now - lastTickAt > SUSPEND_GAP_MS) noteWake(now);
  else lastTickAt = now;
  const wallSec = (now - startEpoch - pausedTotalMs - (pausedAt ? now - pausedAt : 0)) / 1000;  // the 4h server stop counts recorded time, not paused time
  // Time with no audio being produced does not count, so a stall freezes the display (#312).
  const stalled = chunkStalled(now);
  const elapsedSec = audioElapsed(now);
  const inputKind = recCtx?.inputKind;
  const problem = pausedAt || inputKind === "system" ? null : micProblemNow();
  const prev = flowStore.get().micProblem;
  if (inputKind === "mic" && problem !== prev && micEvents.length < 29 && (problem || prev)) {
    micEvents.push({ sec: Math.round(elapsedSec * 10) / 10, kind: problem ?? "sound" });
  }
  const micText = micProblemText(problem, micLabel, micOthers);
  flowStore.set({ elapsedSec, micProblem: problem, micText });
  micAlert = problem ? micAlert ?? { since: performance.now(), sent: false } : null;
  if (micAlert && !micAlert.sent && performance.now() - micAlert.since >= SILENCE_ALERT_MS) {
    micAlert.sent = true;
    notifyRecordingSilence(micText);
  }
  const warning = stallText(inputKind);
  if (recovering) {
    // The recovery loop owns the status line.
  } else if (stalled && !hiddenAt) {
    if (flowStore.get().stateText !== warning) setFloatState(warning, { tone: "warn" });
    if (now - lastChunkAt >= STALL_RECOVER_MS) void recoverRecorder("stalled");
  } else if (flowStore.get().stateText === warning) {
    setFloatState("녹음 중", { tone: "rec" });
  }
  if (wallSec >= RECORDING_AUTO_STOP_SEC && flowStore.get().isRecording) {
    autoStopRecording(flowStore.get().recordingSid ?? job?.key ?? "");
  }
  reportMicEvents(now);
}

/** 음량 표시용 Analyser와 트랙 상태로 마이크 이상을 가른다. Analyser가 없으면(만들기 실패) 트랙 상태만 본다. */
function micProblemNow(): MicProblem {
  const tracks = audioStream?.getAudioTracks?.() ?? [];
  const track = {
    muted: tracks.some((t) => t.muted || !t.enabled),
    ended: tracks.length > 0 && tracks.every((t) => t.readyState === "ended"),
  };
  if (!analyser) return track.ended ? "ended" : track.muted ? "muted" : null;
  if (!silenceBuf || silenceBuf.length !== analyser.fftSize) silenceBuf = new Float32Array(analyser.fftSize);
  if (typeof analyser.getFloatTimeDomainData === "function") analyser.getFloatTimeDomainData(silenceBuf);
  else {
    // 옛 사파리 등 float 판이 없는 브라우저: 바이트 판(128이 0)을 -1..1로 옮긴다.
    const bytes = new Uint8Array(analyser.fftSize);
    analyser.getByteTimeDomainData(bytes);
    for (let i = 0; i < bytes.length; i++) silenceBuf[i] = (bytes[i] - 128) / 128;
  }
  return micWatch.feed(peakOf(silenceBuf), Date.now(), track);
}

/* ---------------- 조각 전송(옛 화면의 pumpQueue) ---------------- */

/** 줄에 쌓인 조각을 CHUNK_PARALLEL개까지 함께 보낸다. 서버는 순서가 바뀌어 도착한 조각도 번호대로 조립한다. */
function pumpLane(sid: string, l: Lane) {
  if (l.sendBundle && !cloudBundleOff) return pumpBundles(sid, l);
  while (l.busy < CHUNK_PARALLEL && l.queue.length > 0) {
    const item = l.queue.shift()!;
    l.busy += 1;
    void sendChunk(sid, l, item).finally(() => {
      l.busy -= 1;
      pumpLane(sid, l);
    });
  }
}

/** 클라우드 줄: 10개가 차거나 가장 오래 기다린 조각이 10초 되거나 flush면 묶음으로 보낸다. 묶음도 CHUNK_PARALLEL개까지 함께. */
function pumpBundles(sid: string, l: Lane) {
  clearTimeout(l.timer);
  l.timer = undefined;
  while (l.busy < CHUNK_PARALLEL) {
    const items = takeBundle(l.queue, Date.now(), l.flush === true);
    if (items.length === 0) break;
    l.busy += 1;
    void sendBundle(sid, l, items).finally(() => {
      l.busy -= 1;
      pumpLane(sid, l);
    });
  }
  const wait = bundleWaitMs(l.queue, Date.now());
  if (wait !== null && l.busy < CHUNK_PARALLEL) l.timer = setTimeout(() => pumpLane(sid, l), wait + 20);
}

/** 옛 접수가 묶음을 모른다고 답하면(405/404) 이 창에서는 조각마다 보내는 방식으로 물러난다. */
let cloudBundleOff = false;

async function sendBundle(sid: string, l: Lane, items: Lane["queue"]): Promise<void> {
  try {
    if (l.deviceFirst) await Promise.all(items.map((item) => item.saved));
    await untilSent(() => l.sendBundle!(items), (err) => l.onWait(err));
  } catch (err: unknown) {
    if (bundleUnsupported(err)) cloudBundleOff = true;
    // 묶음 거절은 낱개로 다시 보내 낱개마다 정산한다: 확인된 조각만 기다림에서 빼고,
    // 거절된 조각은 낱개 거절에 남겨 중복 집계하지 않는다(묶음 단위로 뭉뚱그려 세지 않는다).
    // 독 표시는 낱개 정산마다 즉시 동기화된다.
    for (const item of items) await sendChunk(sid, l, item);
    return;
  }
  for (const item of items) trackAcked(sid, item.seq);
  for (const item of items) await item.saved;
  // Cloud acceptance is not server handoff: keep original chunks until confirmed done.
}

/** 거절된 조각을 사유별로 센다(session-completed·audio-damaged는 마침을 막지 않는다). */
function noteRejected(l: Lane, item: Lane["queue"][number], err: unknown, sid: string) {
  if (isGoneError(err)) l.gone = true;
  const block = apiBlock(err);
  if (block === "finish-cutoff" || (l.finishAt && block === "session-completed")) {
    (l.heldAfterFinish ??= new Set()).add(item.seq);
  } else if (block === "session-completed") {
    l.excluded.push({ seq: item.seq, size: item.blob?.size ?? 0 });
    trackAcked(sid, item.seq);
  } else if (apiBlock(err) === "audio-damaged") {
    // 오디오 손상(#96): 서버가 조각을 받았으나 붙이지 못했다. 다시 보내도
    // 같은 답이라 실패로 세지 않고, 마침은 있는 음성 그대로 진행한다.
    l.damaged.push({ seq: item.seq, reason: errMsg(err) });
    trackAcked(sid, item.seq);
  } else {
    // 거절(충돌·세션 없음 등): 다시 보내도 같은 답이다. 서버가 받지 않아 마침도
    // 막히므로, 기다림에 남겨 이 기기에만 남은 분량으로 계속 보인다.
    l.failed.push({ seq: item.seq, reason: errMsg(err) });
  }
}

async function sendChunk(sid: string, l: Lane, item: Lane["queue"][number]): Promise<void> {
  let done: Record<string, unknown> | null = null;
  const send = async () => {
    if (l.send) return l.send(item) as Promise<Record<string, unknown>>;
    const target = l.target ? await l.target() : sid;
    const ctrl = new AbortController();
    const timer = window.setTimeout(() => ctrl.abort(), CHUNK_FETCH_TIMEOUT_MS);
    const query = q({
      session_id: target, seq: item.seq,
      recording_finish_at: l.finishAt, captured_before: l.finishAt ? item.capturedBefore : undefined,
    });
    return postBinary(`/api/meetings/chunk?${query}`, item.blob, "올리기 실패", ctrl.signal)
      .finally(() => window.clearTimeout(timer));
  };
  const attemptedFinish = l.finishAt;
  if (l.deviceFirst) await item.saved;
  try {
    // 응답의 missing(빠진 번호)은 함께 보내는 동안 잠깐씩 늘 생기므로 보지 않는다. 진짜 빈틈은 마침(/stop)이 409로 거절한다.
    try {
      done = await untilSent(send, (err) => l.onWait(err));
    } catch (err: unknown) {
      if (l.send || attemptedFinish || apiBlock(err) !== "finish-cutoff") throw err;
      if (recCtx?.lane === l) await reconcileRecordingFinish();
      if (!l.finishAt) throw err;
      done = await untilSent(send, (next) => l.onWait(next));
    }
    l.heldAfterFinish?.delete(item.seq);
    trackAcked(sid, item.seq);
  } catch (err: unknown) {
    noteRejected(l, item, err, sid);
  }
  if (done && (done as { auto_stopped?: unknown }).auto_stopped) {
    autoStopRecording(sid);
  }
  await item.saved;
}

function chunkStopBlocked(err: unknown): boolean {
  const block = apiBlock(err);
  return (err as ApiErr)?.status === 409 && (block === "chunk-gap" || block === "chunk-unassembled");
}

function damagedChunkSeqs(err: unknown): number[] {
  const seqs = rangeSeqs((err as ApiErr)?.data?.damaged_ranges ?? []);
  return seqs === "malformed" ? [] : seqs;
}

function pendingChunkSeqs(err: unknown): number[] {
  const damaged = damagedChunkSeqs(err);
  if (damaged.length === 0) return undeliveredChunkSeqs(err);
  const missing = apiBlock(err) === "chunk-gap" ? undeliveredChunkSeqs(err) : [];
  return [...damaged, ...missing].sort((a, b) => a - b);
}

function undeliveredChunkSeqs(err: unknown): number[] {
  const ranges = (err as ApiErr)?.data?.missing_ranges;
  if (apiBlock(err) === "chunk-gap" && ranges !== undefined) {
    const seqs = rangeSeqs(ranges);
    return seqs === "malformed" ? [] : seqs;
  }
  const raw = (err as ApiErr)?.data?.[apiBlock(err) === "chunk-unassembled" ? "unassembled" : "missing"];
  return Array.isArray(raw) ? [...new Set(raw.filter((n): n is number => Number.isSafeInteger(n) && n >= 0))] : [];
}

type StopSender = <T = Record<string, any>>(extra?: Record<string, unknown>) => Promise<T>;

/** Direct stop recovery uses the same lane and transport retry as normal sends. */
async function stopWithChunkRecovery(
  j: OutJob, l: Lane, send: StopSender, wait: (err: unknown) => void,
  progress: (count: number) => void,
): Promise<Record<string, any>> {
  let previous: Set<number> | null = null;
  let previousBlock: string | undefined;
  for (let round = 0; ; round += 1) {
    try {
      return await untilSent(() => send(), wait);
    } catch (err: unknown) {
      if (j.origin !== "recording" || !j.sid || !chunkStopBlocked(err) || round >= 3) throw err;
      const block = apiBlock(err);
      const missing = new Set(pendingChunkSeqs(err));
      // A successful resend is not proof of recovery: the next stop must confirm progress.
      // Missing receipts becoming unassembled receipts is progress even for the same seqs.
      const received = previousBlock === "chunk-gap" && block === "chunk-unassembled";
      if (previous && !received && ![...previous].some((seq) => !missing.has(seq))) throw err;
      const retained = (await outbox.chunks(j.deviceStart ? j.key : j.sid)).filter((c) => missing.has(c.seq));
      if (retained.length === 0) throw err;
      progress(retained.length);
      previous = missing;
      previousBlock = block;
      for (const c of retained) {
        // 서버가 빠뜨렸다고 한 조각은 다시 기다림에 세어 마칠 때까지 분량에 보인다.
        // 이미 셌으면 그대로(다시 보내도 두 번 세지 않는다).
        trackRequeued(j.deviceStart ? j.key : j.sid, c.seq);
        l.queue.push({ ...c, saved: Promise.resolve() });
      }
      pumpLane(j.sid, l);
      while (l.queue.length > 0 || l.busy > 0) await sleep(200);
    }
  }
}

const gapPlaces = (err: unknown): string => gapPlacesText((err as ApiErr)?.data?.gap_times, pendingChunkSeqs(err));

const retriedByPerson = new Set<string>();

async function finishWithoutDamagedParts(
  j: OutJob, g: number, err: unknown, send: StopSender, wait: (err: unknown) => void,
  halt: (text: string, tone?: Tone, detail?: string) => Promise<void>,
): Promise<Record<string, any> | null> {
  const askable = retriedByPerson.has(j.key) || (front(g) && !resuming.has(j.key));
  if (!askable || !await askConfirm({
    title: "빠진 구간을 두고 녹음을 마칠까요?",
    description: `서버가 받은 녹음 일부가 손상됐고 이 기기에도 원본이 없습니다. 빠진 구간은 ${gapPlaces(err)}입니다. `
      + "마치면 이 구간은 회의록에 들어가지 않고, 회의에 빠진 구간이 표시됩니다. 받은 녹음은 지우지 않습니다.",
    confirmLabel: "남은 녹음으로 마치기", cancelLabel: "마치지 않기",
  })) {
    await halt(DAMAGED_PART_HEAD, "danger", `빠진 구간 ${gapPlaces(err)}`);
    return null;
  }
  const missing = apiBlock(err) === "chunk-gap" ? undeliveredChunkSeqs(err) : [];
  const stopped = await untilSent(() => send({
    ...gapEvidenceBody(j), ...(missing.length ? unrecoverableFields(missing) : {}),
    confirmed_damaged_ranges: (err as ApiErr).data?.damaged_ranges,
  }), wait);
  toast(DAMAGED_PART_FINISHED, "warn");
  return stopped;
}

function refusedForGood(err: unknown): boolean {
  const status = (err as ApiErr)?.status;
  return status === 403 || status === 404
    || (status === 409 && ["session-completed", "audio-damaged", "chunk-conflict"].includes(apiBlock(err) ?? ""));
}

async function resendDamagedParts<T extends { damaged_ranges?: number[][]; minutes?: string }>(
  j: OutJob, reply: T, send: StopSender, wait: (err: unknown) => void,
): Promise<T> {
  const seqs = rangeSeqs(reply.damaged_ranges ?? []);
  if (j.origin !== "recording" || !j.sid || seqs === "malformed") return reply;
  const damaged = new Set(seqs);
  const held = (await outbox.chunks(j.deviceStart ? j.key : j.sid)).filter((c) => damaged.has(c.seq));
  if (held.length === 0 && !reply.minutes) return reply;
  for (const c of held) {
    try {
      await untilSent(() => postBinary(
        `/api/meetings/chunk?session_id=${encodeURIComponent(j.sid!)}&seq=${c.seq}`, c.blob, "올리기 실패"), wait);
    } catch (err: unknown) {
      if (!refusedForGood(err)) throw err;
    }
  }
  return await untilSent(() => send<T>({ damaged_resent: true }), wait);
}

async function handoffChunkGap(
  j: OutJob, g: number, err: unknown, send: StopSender, wait: (err: unknown) => void,
  halt: (text: string, tone?: Tone, detail?: string) => Promise<void>,
): Promise<Record<string, any> | null> {
  const damaged = damagedChunkSeqs(err).length > 0;
  const missingSeqs = pendingChunkSeqs(err);
  if (j.origin === "recording" && !j.cloudStart && j.sid
      && (damaged || (apiBlock(err) === "chunk-gap" && (err as ApiErr)?.data?.gap_handoff === true))
      && missingSeqs.length > 0
      && missingSeqs.every((seq) => seq < j.produced && seq < 100000)) {
    const inventory = await outbox.chunkInventory(j.deviceStart ? j.key : j.sid);
    const retained = new Set((inventory ?? []).map((c) => c.seq));
    if (inventory && missingSeqs.every((seq) => !retained.has(seq))) {
      if (damaged) return await finishWithoutDamagedParts(j, g, err, send, wait, halt);
      return await untilSent(() => send({
        ...gapEvidenceBody(j), ...unrecoverableFields(missingSeqs),
      }), wait);
    }
  }
  const missing = pendingChunkSeqs(err).slice(0, 8).join(", ");
  const head = apiBlock(err) === "chunk-unassembled" ? CHUNK_UNASSEMBLED_HEAD : CHUNK_LOSS_HEAD;
  await halt(head, "danger", chunkLossDetail(`세션 ${j.sid ?? "없음"}`, `${missing}번`, errMsg(err)));
  return null;
}

const damageRecovering = new Map<string, Promise<void>>();
const unsavedRecoveryStops = new Map<string, {
  sourceSid: string; recoverySid: string; devicePrincipal?: string; pageAccount?: string; account?: string;
}>();

function sameRecoveryOwner(a: Pick<OutJob, "devicePrincipal" | "pageAccount" | "account">, b: OutJob) {
  return a.devicePrincipal === b.devicePrincipal && a.pageAccount === b.pageAccount && a.account === b.account;
}

async function reportAudioRecovery(j: OutJob, error?: string): Promise<void> {
  const receipt = pendingReceiptFor(j);
  const notice = deviceNotices.get().items[j.key];
  const retry = receipt || (notice?.meeting.sid === j.sid && notice.state.kind === "halted" && notice.state.retry);
  if (j.devicePrincipal && (retry || error)) {
    const stored = await outbox.readJob(j.key);
    if (stored.kind === "missing") {
      if (receipt && pendingReceipts.get(j.key) === receipt) pendingReceipts.delete(j.key);
      clearNotice(j.key);
      return;
    }
    const latest = stored.kind === "updated" ? stored.job : j;
    if (latest.sid !== j.sid || !sameRecoveryOwner(latest, j) || latest.step === "discard") return;
    if (retry && latest.submissionHeld && latest.step === "transcribe" && !latest.remoteFinishAt && !latest.remoteFinishHeld) {
      notify(latest, { kind: "halted", text: error ?? "녹음을 복구했습니다. 남은 참고 파일을 보내세요.",
        detail: error ? "참고 파일도 다시 보낼 수 있습니다." : undefined,
        tone: error ? "danger" : "warn", kept: true, retry: true });
      return;
    }
  }
  if (error) notify(j, { kind: "halted", text: error, tone: "danger", kept: true });
  else clearNotice(j.key);
}

function recoverDamagedAudio(source: OutJob): Promise<void> {
  const key = source.key;
  const running = damageRecovering.get(key);
  if (running) return running;
  const recovery = uploadDamagedAudio(source).finally(() => damageRecovering.delete(key));
  damageRecovering.set(key, recovery);
  return recovery;
}

async function uploadDamagedAudio(source: OutJob): Promise<void> {
  const key = source.key;
  try {
    const matches = (j: OutJob) => j.key === key && j.sid === source.sid && sameRecoveryOwner(source, j)
      && !!j.audioDamaged && j.step !== "discard" && !pageAccountBlocked();
    const current = (await outbox.jobs(key)).find(matches);
    if (!current?.sid) return;
    const fromSid = current.sid;
    const requireOwner = async (check = matches) => {
      if (!(await outbox.jobs(key)).some(check)) throw new Error("recovery owner unavailable");
    };
    const stored = await outbox.chunkInventory(current.deviceStart ? current.key : fromSid);
    if (!stored) {
      await reportAudioRecovery(current, "기기 저장소를 읽지 못해 복구 녹음을 올리지 못했습니다. 이 기기에서 다시 시도하세요.");
      return;
    }
    const kept = [...stored].sort((a, b) => a.seq - b.seq);
    if (!kept.length || kept.length !== current.produced || kept.some((chunk, seq) => chunk.seq !== seq)) {
      throw new Error("incomplete device recording");
    }
    const titleRaw = typeof current.stopBody.title === "string" ? current.stopBody.title.trim() : "";
    const rec = recSetupValues();
    const now = Date.now();
    const duration = current.elapsedSec;
    const startedAt = now - duration * 1000;
    if (!Number.isFinite(duration) || duration < 0 || !Number.isFinite(new Date(startedAt).getTime())) {
      throw new Error("invalid recovery duration");
    }
    const pending = current.pendingRecoveryStop;
    if (pending && (pending.sourceSid !== fromSid || !pending.recoverySid)) return;
    const unsaved = unsavedRecoveryStops.get(key);
    const retry = unsaved?.sourceSid === fromSid && sameRecoveryOwner(unsaved, current) ? unsaved : undefined;
    let recSid = pending?.recoverySid ?? retry?.recoverySid;
    if (!recSid) {
      await requireOwner();
      const created = await postJSON<{ session_id: string }>("/api/meetings/start", {
        ...recBody(startedAt),
        mime_type: kept[0].blob.type || "audio/webm",
        title: titleRaw ? `${titleRaw} (복구)` : "복구 녹음",
        title_ui_snapshot: titleRaw ? `${titleRaw} (복구)` : "복구 녹음",
        recording_started_at: zonedIso(startedAt, rec.timeZone),
      });
      const target = created.session_id;
      if (!target || target === fromSid) throw new Error("separate recovery session missing");
      for (const c of kept) {
        await untilSent(async () => {
          await requireOwner();
          return postBinary(`/api/meetings/chunk?session_id=${encodeURIComponent(target)}&seq=${c.seq}`, c.blob, "올리기 실패");
        }, () => {});
      }
      recSid = target;
    } else if (recSid === fromSid) {
      throw new Error("invalid recovery target");
    }
    const checkpoint = { sourceSid: fromSid, recoverySid: recSid };
    const syncTarget = (target?: OutJob["pendingRecoveryStop"]) => {
      for (const candidate of [source, job, attachmentsHold?.job, ...active]) {
        if (!candidate || !matches(candidate)) continue;
        if (target) candidate.pendingRecoveryStop = target;
        else delete candidate.pendingRecoveryStop;
      }
    };
    if (!pending) {
      const result = await outbox.updateJob(key, latest => {
        if (!matches(latest) || latest.pendingRecoveryStop) return false;
        latest.pendingRecoveryStop = checkpoint;
      });
      if (result.kind === "failed") {
        const { devicePrincipal, pageAccount, account } = current;
        unsavedRecoveryStops.set(key, { ...checkpoint, devicePrincipal, pageAccount, account });
        throw new Error("could not save recovery target");
      }
      unsavedRecoveryStops.delete(key);
      if (result.kind !== "updated") return;
    }
    const ownsTarget = (j: OutJob) => matches(j) && j.pendingRecoveryStop?.sourceSid === fromSid
      && j.pendingRecoveryStop.recoverySid === recSid;
    syncTarget(checkpoint);
    const invalidate = async () => {
      const result = await outbox.updateJob(key, latest => {
        if (!ownsTarget(latest)) return false;
        delete latest.pendingRecoveryStop;
      });
      if (result.kind !== "updated") throw new Error("could not retire damaged target");
      syncTarget();
    };
    const done = await untilSent(async () => {
      await requireOwner(ownsTarget);
      return postJSON("/api/meetings/stop", {
        session_id: recSid,
        duration_seconds: duration,
        chunk_total: kept.length,
        chunk_produced: kept.length,
        interrupted: true,
      });
    }, () => {}).catch(async err => {
      if (apiBlock(err) === "audio-damaged") await invalidate();
      throw err;
    });
    const confirmed = done?.session;
    if (done?.audio_damaged || (confirmed?.session_id === recSid && confirmed.audio_damaged)) await invalidate();
    if (!done?.ok || done.audio_damaged || confirmed?.session_id !== recSid
      || confirmed.status !== "completed" || confirmed.audio_damaged || confirmed.duration_seconds !== duration) {
      throw new Error("recovery audio timeline unconfirmed");
    }
    if (current.devicePrincipal && !await deviceCopyConfirmed(current, recSid, () => {}, done.device_receipts)) {
      throw new Error("recovery receipts unconfirmed");
    }
    if (!await outbox.clearRecording(key, "keep-submission", ownsTarget, current.deviceStart ? key : fromSid)) {
      throw new Error("could not save recovery confirmation");
    }
    clearDeletedPending(current.key, fromSid);
    for (const candidate of [source, job, attachmentsHold?.job, ...active]) {
      if (candidate?.key !== key || candidate.sid !== fromSid || !sameRecoveryOwner(current, candidate)) continue;
      delete candidate.audioDamaged;
      delete candidate.pendingRecoveryStop;
      candidate.deviceVerified = true;
    }
    if (!current.devicePrincipal) {
      const latest = (await outbox.jobs()).find(j => j.key === key);
      if (latest && (latest.sid !== fromSid || !sameRecoveryOwner(current, latest))) return;
    }
    await reportAudioRecovery(current);
  } catch {
    await reportAudioRecovery(source, "손상된 녹음의 복구본을 올리지 못했습니다. 기기에 남은 원본을 보관했습니다. 이 기기에서 다시 시도하세요.");
  }
}

function triggerDamageRecovery(j: OutJob | null, sid: string | null): void {
  if (j?.audioDamaged) {
    void recoverDamagedAudio(j);
    return;
  }
  if (!j && sid) {
    void (async () => {
      try {
        const found = (await outbox.jobs()).find((x) => x.sid === sid && x.audioDamaged);
        if (found) await recoverDamagedAudio(found);
      } catch {}
    })();
  }
}

/* ---------------- 중지 버튼 재사용형 재저장 게이트 ---------------- */

export function setRecStopFixup(on: boolean, label?: string) {
  if (on) {
    flowStore.set({
      recStopDisabled: false,
      recStopLabel: label || "입력 다시 저장하고 만들기",
      recStopTitle: "준비가 되면 눌러 계속합니다. 노트의 입력은 그대로 있습니다.",
      recStopFixup: on,
    });
  } else {
    flowStore.set({ recStopLabel: "마치기", recStopTitle: "", recStopFixup: on });
  }
}

async function resaveInputsAndMake(flow: "recording" | "upload", press?: Press, livePress = false, g = dockGen): Promise<void> {
  const sid = flowStore.get().recordingSid;
  const body: Record<string, unknown> = { session_id: sid };
  // Capture once before untilSent: a retry retains its opened incarnation.
  const headers = { "X-Meeting-Revision": sid ? noteRevisionFor(sid) : "" };
  const n = noteStore.get();
  if (sid && n.sid === sid) {
    if (fixupFields.includes("participants_text")) body.participants_text = n.info.participantsText.trim() || undefined;
  }
  if (sid && fixupFields.includes("memo_blocks")) await settleNoteMemo(sid, 5000);
  try {
    if (Object.keys(body).length > 1) {
      const note = waitNote("입력", g, `memo:${sid}`, () => sid);
      await untilSent(() => postJSON("/api/meetings/memo", body, { headers }), (err) => {
        press = undefined;
        livePress = false;
        note(err);
      });
    }
  } catch (err: unknown) {
    if (!front(g)) return;
    setFloatState(`입력 저장 실패: ${errMsg(err)} — 노트의 입력은 그대로 있습니다. 고친 뒤 다시 누르세요.`, { tone: "danger" });
    return;
  }
  if (!front(g) || flowStore.get().recordingSid !== sid) return;
  lastExtraPaths = recSetupValues().extraPaths;
  fixupFields = [];
  inputsFixupPending = false;
  uploadFixupPending = false;
  setRecStopFixup(false);
  resetUploadBtn();
  setFloatState("입력을 다시 저장했습니다. 회의록을 만듭니다.");
  if (flow === "upload") {
    await requestMinutes({ reuse_transcript: false, force_short: uploadForceShort, origin: "upload", press });
  } else {
    await requestMinutes({ reuse_transcript: true, force_short: false, origin: "recording", press, livePress }, null, g);
  }
}

export function holdForInputFixup(message: string) {
  setFloatState(message, { tone: "warn" });
  inputsFixupPending = true;
  setRecStopFixup(true);
  refreshFloat("error");
}

/* ---------------- 녹음 중지·마무리(옛 화면의 stopRecording) ---------------- */

let fixupSaving: { g: number; sid: string | null; saving: Promise<void> } | null = null;

export async function stopRecording(pressed = false): Promise<void> {
  const g = dockGen;
  const sid = flowStore.get().recordingSid;
  if (fixupSaving && fixupSaving.g === g && fixupSaving.sid === sid) return fixupSaving.saving;
  const livePress = pressed && navigator.onLine !== false;
  const press = livePress ? authorPress(recordingAuthorModel()) : undefined;
  if (inputsFixupPending) {
    flowStore.set({ recStopDisabled: true });
    const saving = resaveInputsAndMake("recording", press, livePress, g);
    fixupSaving = { g, sid, saving };
    try { await saving; } finally { if (fixupSaving?.saving === saving) fixupSaving = null; }
    if (front(g) && inputsFixupPending) setRecStopFixup(true);
    return;
  }
  if (attachmentsHold?.origin === "recording") {
    const held = attachmentsHold.job;
    attachmentsHold = null;
    setRecStopFixup(false);
    if (held) {
      const chosen = attachSnapshot(held.sid);
      const update = deviceSubmission(held);
      if (update) {
        const prior = new Set(held.attachments.map((a) => a.id));
        const selection = new Set(chosen.map((a) => a.id));
        const latest = await update((pending) => {
          const saved = new Map(pending.attachments.map((a) => [a.id, a]));
          pending.attachments = [
            ...chosen.filter((a) => saved.has(a.id) || !prior.has(a.id)).map((a) => saved.get(a.id) ?? a),
            ...pending.attachments.filter((a) => !prior.has(a.id) && !selection.has(a.id)),
          ];
        });
        if (latest.kind !== "updated") {
          await holdSubmission(held, "recording", g, latest.kind);
          return;
        }
      }
      held.attachments = chosen;
    }
    await requestMinutes({ reuse_transcript: true, force_short: false, origin: "recording", press, livePress }, held, g);
    return;
  }
  await finishRecording(g, press, livePress, pressed);
}

async function sealRecording(j: OutJob | null, wallSec: number, livePress = false, press?: Press): Promise<void> {
  await haltRecorder();
  if (!j) return;
  if (j.backupOf) {
    Object.assign(j, {
      step: "chunks", elapsedSec: Math.max(0, flowStore.get().elapsedSec),
      stopBody: { mic_events: [...micEvents, { sec: Math.round(wallSec * 10) / 10, kind: "end" }] },
    });
    if (await saveJob(j) === undefined) unstoredFinishes.add(j.key);
    flowStore.set({ recStartDisabled: false, recStartLabel: "새 녹음 시작", backupOf: null });
    return;
  }
  await refreshCloudSid(j);
  const handed = handedOf(j);
  const boundLater = !!(j.deviceStart || j.native);
  if (handed && flowStore.get().preparedSid === handed) setPrepared(null);
  const into = j.sid ?? (boundLater ? null : handed);
  const refused = !!(j.sid && handed && j.sid !== handed && !j.handedCarried);
  const carry = await carryNote(j.cloudStart ? "seal" : "stop", into, refused ? handed : null);
  holdLeftMemo(j, carry.leftMemo);
  holdDock(j, into);
  Object.assign(j, {
    step: "chunks",
    elapsedSec: Math.max(0, flowStore.get().elapsedSec),
    stopBody: {
      audience: recSetupValues().audience,
      ...carry.body,
      mic_events: [...micEvents, { sec: Math.round(wallSec * 10) / 10, kind: "end" }],
    },
    extraPaths: recSetupValues().extraPaths,
    attachments: attachSnapshot(),
  });
  j.finishDecision = !livePress ? { kind: "save" }
    : j.interrupted || j.elapsedSec < flowStore.get().shortConfirmSec
      ? { kind: "short", press } : { kind: "make", press };
  const committed = await saveJob(j);
  if (committed === undefined) unstoredFinishes.add(j.key);
  else carry.accepted(into);
  if (boundLater && into === null && j.noteKey === "local" && committed !== undefined) {
    takeLocalNote(null);
    if (temporaryId(j) === null && noteAuthorKnown()) openFollowUpNote(j.key);
    else closeRecordingNote();
    void bindLocal();
  } else if (recordingNoteOpen(j.key) && !readLocalNote()?.owner) {
    flushLocalNote();
    closeRecordingNote();
    await bindNote(null, projectOptions());
    void bindLocal();
  }
  void showOthers();
  if (j.devicePrincipal && temporaryId(j) === null) notify(j, { kind: storageFailures.has(j.key) ? "store-failed" : "retained" });
  if (refused) j.handedCarried = true;
  if (refused && pastStore.get().viewSid === handed && j.sid) void reg.past?.openDetail(j.sid);
  flowStore.set({ recStartDisabled: false, recStartLabel: "새 녹음 시작" });
}

async function finishRecording(g = dockGen, press?: Press, livePress = false, pressed = false): Promise<void> {
  if (!flowStore.get().isRecording || nativeStopPending) return;
  if (nativeRecordingActive) {
    nativeStopPending = true;
    nativeRecordingActive = false;
    resetNativeRecording();
    setNativeMicSilent(false);
    flowStore.set({ isRecording: false, recordingInputKind: null, recordingSourceSid: null, recStopDisabled: true, nativeSystemAudio: null });
    const j = currentNativeJob();
    try {
      const bridge = getNativeBridge();
      if (j) await bridge?.claimRecording(j.key).catch(() => { livePress = false; });
      const res = await bridge?.stopRecording().catch(() => null);
      nativeStopUnconfirmed = res?.saved !== true && res?.partial !== true
        && !(bridge?.localRecording && res?.error === "empty_recording");
      releaseNativePrepared();
      showNativeFinished(res ?? null);
    } finally {
      nativeStopPending = false;
    }
    if (nativeStopUnconfirmed) livePress = false;
    if (j) await finishNativeJob(j, pressed, livePress ? press : undefined, livePress, g);
    return;
  }
  const j = job;
  if (j) lane(j.key).onWait = () => { press = undefined; livePress = false; };
  flowStore.set({ isRecording: false, recordingInputKind: null, recordingSourceSid: null, recStopDisabled: true });
  flowStore.set({ audioSource: "recording" });
  refreshFloat("uploading");
  if (timerId) { window.clearInterval(timerId); timerId = null; }
  setFloatState("마지막 조각을 저장하는 중입니다. 잠시만 기다리세요.");
  // 일시정지만 뺀 벽시계 초. 녹음 길이(elapsedSec)는 끊긴 시간을 이미 빼므로, 서버는 이것과 받은 음성을 견줘 공백을 잰다(#554).
  const endAt = Date.now();
  const wallSec = (endAt - startEpoch - pausedTotalMs - (pausedAt ? endAt - pausedAt : 0)) / 1000;
  halting = true;
  try {
    await sealRecording(j, wallSec, livePress, press);
  } catch (err) {
    if (j) unstoredFinishes.add(j.key);
    throw err;
  } finally {
    halting = false;
  }
  if (!j) return;
  await finishJob(j, g, press, livePress);
}

/** 녹음기·마이크를 멈추고 마지막 조각까지 받는다. 그 뒤 늦게 오는 조각은 버린다(생성 수는 여기서 고정). */
async function haltRecorder(): Promise<void> {
  if (recCtx?.systemAudio) {
    window.clearInterval(recCtx.systemAudio.timer);
    recCtx.systemAudio = null;
  }
  if (flowStore.get().systemAudioFeedback?.kind !== "fault") flowStore.set({ systemAudioFeedback: null });
  captionResumePending.clear();
  recCtx?.captions.close();
  const rec = mediaRecorder;
  try {
    await (recCtx?.pendingStop ?? new Promise<void>((resolve) => {
      if (!rec || rec.state === "inactive") { resolve(); return; }
      const done = () => { window.clearTimeout(bound); resolve(); };
      const bound = window.setTimeout(done, 5000);
      rec.onstop = done;
      try { rec.stop(); } catch { done(); }
    }));
  } finally {
    if (rec) { rec.ondataavailable = null; rec.onerror = null; }
    pausedAt = 0;
    flowStore.set({ paused: false, pausedSince: null });
    disarmGuards();
    if (audioStream) stopCapture(audioStream);
    audioStream = null;
    closeAnalyser();
  }
}

export async function cancelRecording(): Promise<void> {
  ++recordingStartGeneration;
  if (starting) {
    const attempt = starting;
    starting = null;
    recordingJoinChoice.get().pending?.choose(null);
    closeStartingStream(attempt);
    flowStore.set({ isStarting: false, recStartLabel: "녹음 시작" });
    idleButtons();
    refreshFloat("idle");
    setFloatState("녹음 시작을 취소했습니다.");
    return;
  }
  if (!flowStore.get().isRecording) return;
  if (nativeRecordingActive) return cancelNativeRecording();
  flowStore.set({ isRecording: false, recordingInputKind: null, recordingSourceSid: null, recStopDisabled: true });
  if (timerId) { window.clearInterval(timerId); timerId = null; }
  setFloatState("녹음을 멈추는 중입니다.", { ring: "spin" });
  halting = true;
  let j: OutJob | null = null;
  try {
    await haltRecorder();
    j = job;
    if (j && await saveJob(Object.assign(j, { step: "discard" })) === undefined) unstoredFinishes.add(j.key);
  } finally {
    halting = false;
  }
  rememberRecording(null);
  flowStore.set({ hasRecorded: false, recStartLabel: "녹음 시작", backupOf: null });
  idleButtons();
  refreshFloat("idle");
  if (!j) { setFloatState("녹음을 취소했습니다."); return; }
  Object.assign(j, { step: "discard", elapsedSec: Math.max(0, flowStore.get().elapsedSec) });
  active.add(j);
  await saveJob(j);
  setFloatState("녹음을 취소했습니다. 휴지통으로 옮기는 중입니다.", { ring: "spin" });
  const g = dockGen;
  await holdNoteForStop(j);
  await finishJob(j, g);
}

/** 회의 없음(404) 때 브라우저 보관 정리 확인 문구. */
export const GONE_CONFIRM_TEXT = "이 기기에만 있는 녹음이 있습니다. 지울까요?";

/** 서버가 확인하지 않은 음성이 기기에 남았는지. 봉인 안 된 클라우드, 거절·대기 중인 직접 조각이 그 경우다.
 *  직접 녹음은 마침(/stop) 성공 전에는 조각 응답만으로 조립을 증명할 수 없으므로(step이 transcribe가 아니면
 *  produced>0이면 무조건 미확인), 빈 전송 줄을 확인 증거로 쓰지 않는다. */
function laneUnconfirmed(l: Lane | undefined): boolean {
  if (!l) return false;
  return !!(l.gone || l.failed.length > 0 || l.queue.length > 0 || l.busy > 0);
}

async function goneUnconfirmed(j: OutJob, l: Lane | undefined): Promise<boolean> {
  if (j.devicePrincipal && !j.deviceVerified) return true;
  if (j.cloudStart) return !j.cloudSealed;
  if ((j.sendFailures?.length ?? 0) > 0) return true;
  if (laneUnconfirmed(l)) return true;
  if (j.origin === "recording" && j.step !== "transcribe") {
    if ((j.produced ?? 0) > 0) return true;
    const keys = j.sid && j.sid !== j.key ? [j.sid, j.key] : [j.sid ?? j.key];
    for (const k of keys) {
      let inv: Awaited<ReturnType<typeof outbox.chunkInventory>>;
      try { inv = await outbox.chunkInventory(k); } catch { return true; }
      if (inv === undefined) return true;
      if (inv.length > 0) return true;
    }
    return false;
  }
  return false;
}

/** 회의 없음(404): 확인할 조각이 없으면 자동 정리, 있으면 물어보고 고른 뒤에만 지운다. */
async function handleGoneSession(j: OutJob, g: number): Promise<void> {
  const laneKey = j.cloudStart ? j.key : (j.sid ?? j.key);
  const l = lanes.get(laneKey);
  const unconfirmed = await goneUnconfirmed(j, l);
  if (!unconfirmed) {
    const cleaned = await dropJob(j);
    if (!cleaned) {
      notify(j, { kind: "gone", deleteFailed: true });
      if (!front(g)) return;
      idleButtons();
      setFloatState(GONE_DELETE_FAILED_TEXT, { tone: "danger" });
      refreshFloat("idle");
      return;
    }
    if (!front(g)) { endInNotice(j, { kind: "done", text: "회의가 이미 삭제되어 이 기기의 보관 작업을 정리했습니다." }); return; }
    idleButtons();
    rememberRecording(null);
    setFloatState("회의가 이미 삭제되어 이 기기의 보관 작업을 정리했습니다.");
    refreshFloat("idle");
    void reg.past?.refreshSessions(true);
    return;
  }
  let ok = false;
  if (front(g)) {
    ok = await askConfirm({ title: "이 기기의 녹음을 지울까요?", description: GONE_CONFIRM_TEXT, confirmLabel: "지우기", danger: true });
  }
  if (ok) {
    const deleted = await dropJob({ ...j, step: "discard" });
    if (!deleted) {
      notify(j, { kind: "gone", deleteFailed: true });
      if (!front(g)) return;
      idleButtons();
      setFloatState(GONE_DELETE_FAILED_TEXT, { tone: "danger" });
      refreshFloat("idle");
      return;
    }
    clearDeletedPending(j.key, j.sid);
    if (!front(g)) { endInNotice(j, { kind: "done", text: "이 기기에만 있던 녹음을 지웠습니다." }); return; }
    idleButtons();
    rememberRecording(null);
    setFloatState("이 기기에만 있던 녹음을 지웠습니다.");
    refreshFloat("idle");
    void reg.past?.refreshSessions(true);
  } else {
    await dropJob(j, true);
    notify(j, { kind: "gone" });
    if (!front(g)) return;
    idleButtons();
    setFloatState(IDLE_TEXT);
    refreshFloat("idle");
  }
}

export async function discardGoneRecording(
  key = Object.values(deviceNotices.get().items).find((x) => x.state.kind === "gone")?.key,
): Promise<void> {
  if (!key) return;
  stopCloudFollow(key);
  const n = deviceNotices.get().items[key];
  const found = (await outbox.jobs()).find((x) => x.key === key) ?? null;
  const sid = found?.sid ?? n?.meeting.sid ?? null;
  try {
    if (found) {
      const deleted = await dropJob({ ...found, step: "discard" });
      if (!deleted) {
        const base = n ?? noticeOf(found, { kind: "gone" });
        setNotice({ ...base, state: { kind: "gone", deleteFailed: true } });
        return;
      }
    } else {
      clearNotice(key);
      await releaseNoteOf(key);
      await outbox.delJob(key);
      if (sid) await outbox.delChunks(sid);
      await outbox.delChunks(key);
    }
  } catch (err) {
    if (n) setNotice(n);
    throw err;
  }
  clearDeletedPending(key, sid);
  if (flowStore.get().held?.key === key) {
    releaseDock(found);
    idleButtons();
    if (flowStore.get().recordingSid === sid) rememberRecording(null);
    if (n) setNotice({ ...n, state: { kind: "done", text: "이 기기에만 있던 녹음을 지웠습니다." } });
    setFloatState("이 기기에만 있던 녹음을 지웠습니다.");
    refreshFloat("idle");
    void reg.past?.refreshSessions(true);
    return;
  }
  if (n) setNotice({ ...n, state: { kind: "done", text: "이 기기에만 있던 녹음을 지웠습니다." } });
  void reg.past?.refreshSessions(true);
}

async function keepTemporary(j: OutJob, typed: string): Promise<void> {
  if (j.step === "discard") {
    await releaseNoteOf(j.key);
    await outbox.clearRecording(j.key);
  }
  await dropJob(j, true);
  releaseDock(j);
  idleButtons();
  refreshFloat("idle");
  setFloatState(j.step === "discard" ? "녹음을 취소했습니다."
    : `임시 녹음을 이 기기에 보관했습니다. 서버가 연결된 뒤 「${typed}」 계정으로 로그인해 확인하면 올립니다.`);
}

export async function showOthers(released?: string): Promise<void> {
  const others = await outbox.others();
  const names = offlineScreen() ? [] : [config.userEmail, session().userId].filter(Boolean).map((v) => v.toLowerCase());
  const claims = others.flatMap((j) => {
    const id = temporaryId(j);
    return id && !j.claimDeclined && !j.unfinishedIntakeSid && names.includes(id.toLowerCase()) ? [{ key: j.key, id }] : [];
  });
  const waiting = await outbox.ok() ? new Set([...await outbox.jobs(), ...others].filter((j) => !j.claimDeclined && j.key !== released).map((j) => j.key)) : "unreadable";
  const notTheirs = new Set(others.filter((j) => {
    const id = temporaryId(j);
    return id !== null && (!!j.unfinishedIntakeSid || !names.includes(id.toLowerCase()));
  }).map((j) => j.key));
  deviceNotices.set({
    claims, others: others.length > claims.length,
    leftNotes: leftNotes(waiting).filter(({ at }) => !notTheirs.has(temporaryRecordingOf(at) ?? "")).map(({ note: _, ...left }) => left),
  });
}

const wordsOf = ({ info, blocks }: LocalNote): string =>
  [info.title, info.projectEtc || info.projectValue, info.venue, info.agenda, info.participantsText,
    MEETING_PURPOSE_OPTIONS.find((p) => p.id === info.meetingPurpose && p.id !== "auto")?.label ?? "", ...blocks.map((b) => b.text)]
    .filter((text) => text.trim()).join("\n");

const askToCarry = (title: string, description: string) =>
  askConfirm({ title, description, confirmLabel: "담기", cancelLabel: "담지 않기" });

async function askToCarryNote(): Promise<boolean> {
  for (;;) {
    const note = readLocalNote();
    if (!note || !hasText(note)) return true;
    const carry = await askToCarry("이 메모를 이번 녹음에 담을까요?", `${wordsOf(note)}\n\n담지 않아도 글은 이 기기에 남습니다.`);
    if (reloadLocalNote() && carry) continue;
    if (carry) confirmNoteAuthor();
    return carry;
  }
}

async function askToCarryFiles(): Promise<void> {
  const files = attachmentsForNextRecording();
  if (!files.length) return;
  const carry = await askToCarry("이 첨부 파일을 이번 녹음에 담을까요?",
    `${files.map((p) => p.file.name).join("\n")}\n\n담지 않아도 파일은 첨부 목록에 남습니다.`);
  const asked = new Set(files.map((p) => p.id));
  attachStore.set({ items: attachStore.get().items.map((p) => asked.has(p.id) ? { ...p, excluded: !carry } : p) });
}

export async function reviewLeftNote(at: string): Promise<void> {
  const takeable = deviceNotices.get().leftNotes.find((x) => x.at === at)?.takeable;
  const left = leftNotes(new Set()).find((x) => x.at === at);
  const accepted = left && await askConfirm({
    title: left.fromRecording ? "녹음 중 적은 메모" : left.fromTab ? "두 탭에서 따로 적은 글" : "누가 적었는지 확인할 수 없는 글",
    description: `${wordsOf(left.note)}\n\n${takeable
      ? "내가 적은 글이면 내 노트로 가져오세요. 그대로 두어도 글은 이 기기에 남습니다."
      : left.fromRecording ? "이 메모의 녹음이 남아 있는지 확인하지 못했습니다. 녹음이 남아 있으면 녹음과 함께 올립니다."
      : "임시 녹음에 적은 글입니다. 녹음할 때 입력한 아이디로 로그인해 확인하면 녹음과 함께 올립니다."}`,
    confirmLabel: takeable ? "내 노트로 가져오기" : "확인",
  });
  if (accepted && takeable) {
    flushLocalNote();
    if (takeLeftNote(at)) {
      if (noteStore.get().mode === "local") await bindNote(null, projectOptions());
      await reg.past?.openLocal();
      await bindLocal();
    } else {
      toast("이 기기의 노트에 이미 적은 글이 있거나 저장할 수 없습니다. 그 노트를 올리거나 지운 뒤 다시 가져오세요.", "warn");
    }
  }
  await showOthers();
}

export async function answerClaim(key: string, mine: boolean): Promise<void> {
  const j = (await outbox.others()).find((x) => x.key === key);
  const typed = j ? temporaryId(j) : null;
  const me = await recordingPrincipal();
  if (!j?.deviceStart || j.unfinishedIntakeSid || !typed || !me) return;
  if (!mine) {
    await outbox.updateJob(key, (latest) => { latest.claimDeclined = true; });
  } else {
    const deviceStart = { ...j.deviceStart, device_principal: me, claimed_account: typed };
    try {
      const { session_id } = await postJSON<{ session_id: string }>("/api/meetings/start", deviceStart);
      await outbox.updateJob(key, (latest) => { Object.assign(latest, { devicePrincipal: me, deviceStart, sid: session_id }); });
    } catch (err) {
      toast(errMsg(err), "warn");
      return;
    }
  }
  await showOthers();
  if (mine) resumeDeviceJobs();
}

const GUEST_STOP_TEXT = {
  requested: "녹음을 저장했습니다. 회의록을 만들고 있습니다.",
  skipped: "녹음을 저장했습니다. 회의록은 만들지 않았습니다.",
  failed: "녹음을 저장했습니다. 회의록 만들기를 시작하지 못했습니다. 운영자에게 알려 주세요.",
};

function keepAttachmentsChosen(j: OutJob) {
  j.attachments = [];
}

export function recordingAuthorModel(): string {
  const note = noteStore.get();
  if (!job) return note.info.authorModel;
  if (note.sid === null || note.sid === job.sid || recordingNoteOpen(job.key)) return note.info.authorModel;
  const words = recordingNote(job.key);
  if (words) return words.info.authorModel;
  return pastStore.get().sessions.find((row) => row.session_id === job?.sid)?.author_model ?? "";
}

export const cloudRecording = (): boolean => !!job?.cloudStart;

async function persistShortConfirmGate(j: OutJob, g: number): Promise<void> {
  if (j.step !== "transcribe" || (j.attachments.length && !j.submissionHeld)) {
    j.step = "transcribe";
    if (j.attachments.length) j.submissionHeld = true;
    await saveJob(j);
  }
  if (j.audioDamaged) void recoverDamagedAudio(j);
  await dropJob(j, true, { keepAttachments: true });
  if (!front(g)) {
    endInNotice(j, { kind: "halted", text: "짧은 녹음이라 회의록은 만들지 않았습니다. 이 회의를 열어 확인하세요.", tone: "warn", kept: true, retry: true }, j.sid);
    return;
  }
  holdDock(j);
  showShortGate(j.elapsedSec);
}

/** 보관 작업을 끝까지 민다: (파일 올리기) → 남은 조각 → 마침 → 회의록 요청.
 *  연결 문제는 조용히 기다린다. 직접 녹음은 마침이 거절돼도 기기 보관을 남긴다.
 *  g는 이 작업이 쥔 도크 번호다. 새 녹음·올리기가 도크를 가져가면 묻지 않고 뒤에서 끝낸다 —
 *  사람이 판단할 일(짧은 녹음 확인·참고 파일 실패)이 생기면 거기서 멈추고 목록의 그 회의로 넘긴다. */
async function finishJob(j: OutJob, g = dockGen, press?: Press, livePress = false, resumed = false): Promise<void> {
  const typed = temporaryId(j);
  if (typed !== null) return keepTemporary(j, typed);
  active.add(j);
  const decision = j.finishDecision;
  const held = !!j.audioDamaged || !!j.submissionHeld || !!j.remoteFinishAt || !!j.remoteFinishHeld || !!j.cancelRefused;
  const canResumePress = j.step === "transcribe" || j.hadOffline
    || (!!j.cloudStart && (!j.cloudSealed || j.cloudAfter === "client"));
  if (resumed && decision?.kind === "make" && !held && canResumePress) {
    press = decision.press;
    livePress = true;
  }
  if (front(g)) lastExtraPaths = j.extraPaths;
  const what = whatOf(j);
  const waitNoteForJob = waitNote(what, g, j.key, () => j.sid);
  const wait = (err: unknown) => {
    if (err instanceof TypeError || (typeof navigator !== "undefined" && navigator.onLine === false)) j.hadOffline = true;
    press = undefined;
    livePress = false;
    waitNoteForJob(err);
  };
  let keepPending = !!j.intakeId || !!j.cloudStart || (j.origin === "recording" && j.step !== "transcribe");
  const halt = async (text: string, tone: Tone = "danger", detail?: string) => {
    await dropJob(j, keepPending);
    const state = { kind: "halted", text, tone: tone === "warn" ? "warn" : "danger", kept: keepPending, detail } as const;
    if (!front(g)) {
      if (!keepPending) releaseDock(j);
      endInNotice(j, state);
      return;
    }
    idleButtons();
    flowStore.set({ recStopDisabled: true });
    if (keepPending) {
      endInNotice(j, state);
      setFloatState(IDLE_TEXT);
      refreshFloat("idle");
      return;
    }
    setFloatState(text, { tone, detail });
    refreshFloat("error");
  };
  const savedRemotely = async (held: boolean, warning = "") => {
    await adoptKeptNote(j);
    if (held) {
      j.remoteFinishHeld = true;
      await saveJob(j);
      keepPending = true;
      await halt(REMOTE_FINISH_HELD, "warn");
      return;
    }
    if (!j.audioDamaged && !await verifyDeviceCopy(j, wait)) {
      await dropJob(j, true);
      notify(j, { kind: "retained" });
      return;
    }
    if (j.audioDamaged) void recoverDamagedAudio(j);
    await dropJob(j, !!j.audioDamaged || !!j.submissionHeld);
    releaseDock(j);
    const text = warning ? `${REMOTE_FINISH_SAVED} ${warning}` : REMOTE_FINISH_SAVED;
    if (!front(g)) { endInNotice(j, { kind: "done", text }); return; }
    idleButtons();
    setFloatState(text, warning ? { tone: "warn" } : {});
    refreshFloat("idle");
    void reg.past?.refreshSessions(true);
  };
  try {
    if (j.remoteFinishHeld) {
      await savedRemotely(true);
      return;
    }
    if (j.cloudStart) {
      await finishCloudRecording(j, g, wait, halt, savedRemotely, (short) =>
        short && j.finishDecision?.kind === "short"
          ? persistShortConfirmGate(j, g)
          : requestMinutes({ reuse_transcript: true, force_short: false, origin: "recording",
              press, livePress: livePress && !short, short }, j, g));
      return;
    }
    if (j.step === "upload") {
      const upload = () => postBinary(`/api/meetings/upload?${j.uploadQuery}`, j.file as Blob, "올리기 실패");
      let data: Record<string, any> | null = null;
      const cloudFirst = !j.intakeId && intakeEligible(j);
      if (cloudFirst) {
        j.intakeId = crypto.randomUUID();
        keepPending = true;
        await saveJob(j);
      }
      if (!j.intakeId) {
        try {
          data = await upload();
        } catch (err: unknown) {
          // 회의 서버에 닿지 않는다: 클라우드 접수를 쓸 수 있으면 그쪽으로 돌린다(같은 upload_key라 처음 시도가
          // 실제로는 도착했어도 서버가 같은 회의로 회수한다). 아니면 지금처럼 기다렸다 다시 보낸다.
          // 로그인 만료(401)는 연결 문제가 아니라 접수로 돌리지 않는다: 다시 로그인을 알리고 기다렸다 다시 보낸다.
          if (!retryable(err)) throw err;
          const login = err instanceof ApiError && err.status === 401;
          if (!login && intakeEligible(j)) {
            j.intakeId = crypto.randomUUID();
            keepPending = true;
            await saveJob(j);
          } else {
            wait(err);
            data = await untilSent(upload, wait);
          }
        }
      }
      if (j.intakeId) {
        await finishViaIntake(j, g, wait);
        return;
      }
      if (!data) throw new Error("올리기 응답이 없습니다.");
      if (typeof data.notice === "string" && data.notice) toast(data.notice, "warn");
      j.step = "stop";
      if (typeof data.session_id === "string" && data.session_id) await learnedSid(j, data.session_id);
      await saveJob(j);
      if (front(g)) {
        rememberRecording(j.sid);
        followDevice();
        if (pendingUploadFile === j.file) flowStore.set({ uploadDateLocked: true });
        flowStore.set({ uploadMode: true, hasRecorded: false });
        if (data?.dedup) setFloatState("같은 파일이 이미 올라 있어 중복 저장을 건너뛰었습니다.");
      }
    }
    if (j.deviceStart && !j.sid) {
      if (j.step === "discard") {
        await dropJob(j);
        releaseDock(j);
        return;
      }
      await untilSent(() => bindDeviceRecording(j), wait);
    }
    if (j.native && j.step === "chunks") {
      const up = await nativeUpload(j, g, wait);
      if (up.state !== "uploaded" || !up.sessionId) {
        const deviceName = getNativeBridge()?.isAndroid ? "이 기기" : "이 iPhone";
        await halt(up.message ?? `${deviceName}에서 녹음을 찾지 못해 회의록을 만들지 않았습니다.`, "warn");
        return;
      }
      j.produced = up.chunkTotal ?? 0;
      j.elapsedSec = up.durationSeconds ?? j.elapsedSec;
      if (j.finishDecision?.kind === "short" && j.elapsedSec >= flowStore.get().shortConfirmSec) {
        j.finishDecision = { kind: "make", press: j.finishDecision.press };
      }
      j.step = "stop";
      j.sid = up.sessionId;
      if (flowStore.get().held?.key === j.key) holdDock(j);
      if (front(g) && !j.backupOf) rememberRecording(j.sid);
      await saveJob(j);
    }
    const laneKey = j.deviceStart ? j.key : j.sid ?? "";
    const l = lane(laneKey);
    l.finishAt = j.remoteFinishAt;
    if (j.step === "discard") {
      l.onWait = wait;
      if (!navigator.onLine && (l.queue.length > 0 || l.busy > 0)) wait(new TypeError("offline"));
      while (l.queue.length > 0 || l.busy > 0) await sleep(200);
      // 서버가 받지 않은 조각이 있어도 버리는 녹음이라 그대로 옮긴다.
      try {
        await untilSent(() => postJSON("/api/meetings/discard", { session_id: j.sid }), wait);
      } catch (err: unknown) {
        if (apiBlock(err) === "discard-forbidden") {
          toast("녹음을 취소할 권한이 없어 마치고 저장합니다. 회의록은 만들지 않습니다.", "warn");
          Object.assign(j, { step: "chunks", cancelRefused: true });
          await saveJob(j);
          if (inputsBeforeCancel.has(j)) (await holdNoteForStop(j))?.accepted(j.sid);
          await finishJob(j, g);
          return;
        }
        if (isGoneError(err)) { await handleGoneSession(j, g); return; }
        throw err;
      }
      keepPending = false;
      const deleted = await dropJob(j);
      if (!deleted) {
        releaseDock(j);
        notify(j, { kind: "halted", text: GONE_DELETE_FAILED_TEXT, tone: "danger", kept: true, retry: false });
        if (!front(g)) return;
        idleButtons();
        setFloatState(GONE_DELETE_FAILED_TEXT, { tone: "danger" });
        refreshFloat("idle");
        return;
      }
      releaseDock(j);
      clearDeletedPending(j.key, j.sid);
      const done = j.backupOf ? "예비 녹음을 취소했습니다. 그 회의의 녹음은 그대로 계속됩니다."
        : trashPolicy.get().automaticPurge ? DISCARD_TRASH_TEXT : `녹음을 취소했습니다. ${TRASH_RESTORE_HINT}`;
      if (!front(g)) { endInNotice(j, { kind: "done", text: done }); return; }
      setFloatState(done);
      refreshFloat("idle");
      void reg.past?.refreshSessions(true);
      return;
    }
    if (j.step === "chunks") {
      l.onWait = wait;
      // 이미 끊겨 있으면 다음 재시도(최대 30초)를 기다리지 않고 바로 알린다.
      if (!navigator.onLine && (l.queue.length > 0 || l.busy > 0)) wait(new TypeError("offline"));
      if (l.queue.length > 0 || l.busy > 0) {
        const unhold = holdScreenWhileSending();
        if (front(g) && j.origin === "recording") setFloatState(SEND_KEEP_SCREEN_TEXT, { ring: "spin" });
        try { while (l.queue.length > 0 || l.busy > 0) await sleep(200); } finally { unhold(); }
      }
      if (l.failed.length > 0) {
        if (l.gone) { await handleGoneSession(j, g); return; }
        j.sendFailures = l.failed.map((item) => item.seq);
        await saveJob(j);
        const seqs = l.failed.map((f) => f.seq).slice(0, 8).join(", ");
        await halt(CHUNK_LOSS_HEAD, "danger", chunkLossDetail(`세션 ${j.sid ?? "없음"}`, `${l.failed.length}건(${seqs}번)`, l.failed[0].reason));
        return;
      }
      j.step = "stop";
      await saveJob(j);
    }
    let chunkNote = "";
    let chunkDetail: string | undefined;
    let damagedRecovery = false;
    if (j.step === "stop") {
      if (l.heldAfterFinish?.size && !j.remoteFinishAt) {
        await refreshJobFinish(j);
        if (j.remoteFinishAt) {
          await replayRecordingChunks(j, l, g);
          while (l.queue.length > 0 || l.busy > 0) await sleep(200);
          j.step = "stop";
        }
      }
      const body: Record<string, unknown> = { session_id: j.sid, ...heldFields(j), ...j.stopBody };
      if (j.origin === "recording") {
        const firstHeld = l.heldAfterFinish?.size ? Math.min(...l.heldAfterFinish) : j.produced;
        const chunkTotal = Math.max(0, Math.min(firstHeld, j.produced - l.excluded.length));
        Object.assign(body, { duration_seconds: j.elapsedSec, chunk_total: chunkTotal, chunk_produced: j.produced });
        if (j.remoteFinishAt) Object.assign(body, {
          recording_finish_at: j.remoteFinishAt,
          recording_finish_unverified: chunkTotal < j.produced,
          chunk_produced: chunkTotal,
          ...(chunkTotal < j.produced ? { duration_seconds: undefined } : {}),
        });
        if (l.heldAfterFinish?.size && !j.remoteFinishAt) {
          await halt(REMOTE_FINISH_HELD, "warn");
          return;
        }
      }
      if (j.interrupted || j.cancelRefused || j.native?.unpressed) body.interrupted = true;
      const sendStop: StopSender = (extra) => {
        const guestPress = config.guest && (j.origin === "upload" || (livePress && front(g) && navigator.onLine !== false));
        return postJSON("/api/meetings/stop", withPress({ ...body, ...extra }, guestPress ? press : undefined));
      };
      let stopped: {
        warnings?: string[]; warning_fields?: string[]; info_warnings?: string[]; info_epoch_refused?: string[]; audio_damaged?: string;
        minutes?: "requested" | "skipped" | "failed"; device_receipts?: DeviceProof; notice?: string; hand?: HandAccount[];
        damaged_ranges?: number[][];
      } | null = null;
      try {
        stopped = await stopWithChunkRecovery(j, l, sendStop, wait, (count) => {
          const text = `빠진 조각 ${count}개를 다시 보내는 중입니다.`;
          if (front(g)) setFloatState(text, { ring: "spin" });
          else notify(j, { kind: "sending", resending: count });
        });
        keepPending = false;
      } catch (err: unknown) {
        if (isGoneError(err)) { await handleGoneSession(j, g); return; }
        if (j.remoteFinishAt || apiBlock(err) === "finish-cutoff") {
          await refreshJobFinish(j);
          if (!body.recording_finish_at && j.remoteFinishAt) {
            j.step = "chunks";
            await saveJob(j);
            await replayRecordingChunks(j, l, g);
            await finishJob(j, g);
            return;
          }
          await savedRemotely(true);
          return;
        }
        if (chunkStopBlocked(err)) {
          try {
            stopped = await handoffChunkGap(j, g, err, sendStop, wait, halt);
          } catch (handoffErr: unknown) {
            if (isGoneError(handoffErr)) { await handleGoneSession(j, g); return; }
            throw handoffErr;
          }
          if (!stopped) return;
          keepPending = false;
        } else {
          throw err;
        }
      }
      if (stopped?.notice) toast(stopped.notice, "warn");
      if (stopped?.damaged_ranges?.length) {
        j.keepDeviceParts = true;
        keepPending = true;
        await saveJob(j);
        try {
          stopped = await resendDamagedParts(j, stopped, sendStop, wait);
        } catch (err: unknown) {
          if (isGoneError(err)) { await handleGoneSession(j, g); return; }
          throw err;
        }
        keepPending = false;
      }
      await adoptKeptNote(j);
      if (j.devicePrincipal && !j.keepDeviceParts && !stopped?.audio_damaged
          && !await verifyDeviceCopy(j, wait, stopped?.device_receipts)) {
        keepPending = true;
        await dropJob(j, true);
        notify(j, { kind: "retained" });
        if (front(g)) { idleButtons(); refreshFloat("idle"); }
        return;
      }
      const refused = Array.isArray(stopped?.info_epoch_refused) ? stopped.info_epoch_refused : [];
      if (refused.length > 0 && j.sid) {
        const submitted: Record<string, string> = {};
        for (const key of refused) {
          const value = j.stopBody[key];
          if (typeof value === "string") submitted[key] = value;
        }
        if (Object.keys(submitted).length) retainRefusedInfo(j.sid, submitted, stopInfo(j));
      }
      // 오디오 손상(#96)은 입력 미저장 경고가 아니다. 있는 음성 그대로
      // 마친 안내로만 남기고 회의록 만들기를 계속한다.
      const damageNotice = typeof stopped?.audio_damaged === "string" && stopped.audio_damaged
        ? stopped.audio_damaged
        : "";
      damagedRecovery = !!damageNotice && j.origin === "recording" && !j.cloudStart && !j.native && !!j.sid
        && (!j.submissionHeld || !!j.audioDamaged);
      keepPending = damagedRecovery || !!j.submissionHeld;
      if (damagedRecovery) {
        j.audioDamaged = damageNotice;
        if (!j.backupOf && !j.remoteFinishAt && j.attachments.length) j.submissionHeld = true;
        if (await saveJob(j) === undefined && resumed) {
          await dropJob(j, true);
          releaseDock(j);
          return;
        }
      }
      const warns = Array.isArray(stopped?.warnings) ? (stopped?.warnings as string[]) : [];
      const inputWarns = damageNotice
        ? warns.filter((w) => w !== damageNotice && !w.includes("손상"))
        : warns;
      const guestMinutes = j.backupOf ? undefined : stopped?.minutes;
      if ((guestMinutes || j.cancelRefused) && inputWarns.length > 0) {
        keepPending = true;
        await saveJob(j);
        await dropJob(j, keepPending);
        const text = "녹음은 저장했습니다. 적은 메모를 저장하지 못했습니다. 「다시 보내기」를 눌러 주세요.";
        endInNotice(j, { kind: "halted", text, tone: "warn", kept: true, retry: true });
        releaseDock(j);
        if (front(g)) { idleButtons(); setFloatState(text, { tone: "warn" }); refreshFloat("idle"); }
        return;
      }
      if (stopped?.hand && j.sid) offerHandover(j.sid, stopped.hand);
      if (guestMinutes) {
        const unsent = j.attachments.length > 0 ? " 참고 파일은 보내지 않았습니다." : "";
        keepAttachmentsChosen(j);
        const done = `${GUEST_STOP_TEXT[guestMinutes]}${unsent}${damageNotice ? ` ${damageNotice}` : ""}`;
        const tone = guestMinutes === "failed" || unsent || damageNotice ? "warn" : undefined;
        if (damagedRecovery) void recoverDamagedAudio(j);
        await dropJob(j, keepPending);
        releaseDock(j);
        if (!front(g)) { endInNotice(j, { kind: "done", text: done }); return; }
        if (j.origin === "upload") resetUploadBtn();
        idleButtons();
        setFloatState(done, tone ? { tone } : {});
        refreshFloat("idle");
        return;
      }
      if (j.remoteFinishAt) {
        await savedRemotely(l.heldAfterFinish?.size ? true : !!body.recording_finish_unverified, warns.join(" "));
        return;
      }
      if (inputWarns.length > 0 && !(front(g) && noteStore.get().sid === j.sid && noteStore.get().loaded)) {
        if (damagedRecovery) void recoverDamagedAudio(j);
        if (j.attachments.length > 0) {
          keepPending = true;
          j.submissionHeld = true;
          await saveJob(j);
        }
        await halt(`입력 ${inputWarns.length}건이 서버에 저장되지 않아 회의록은 만들지 않았습니다: ${inputWarns.join(" ")} 목록에서 이 회의를 열어 확인하세요.`, "warn");
        return;
      }
      if (inputWarns.length > 0) {
        const named = Array.isArray(stopped?.warning_fields) ? stopped!.warning_fields! : Object.keys(j.stopBody);
        fixupFields = (["memo_blocks", "participants_text"] as const).filter((k) => named.includes(k));
        const recordingSid = j.origin === "recording" ? j.sid : null;
        if (j.attachments.length > 0) {
          keepPending = true;
          j.submissionHeld = true;
          await saveJob(j);
        }
        if (damagedRecovery) void recoverDamagedAudio(j);
        await dropJob(j, keepPending, { keepAttachments: !!recordingSid });
        if (!front(g) || flowStore.get().recordingSid !== j.sid) return;
        if (j.origin === "recording") {
          holdForInputFixup(
            `녹음은 저장됐습니다. 회의록을 만들기 전에 입력 ${inputWarns.length}건을 다시 저장하세요: ${inputWarns.join(" ")} 노트에서 고친 뒤 「입력 다시 저장하고 만들기」를 누르세요.`,
          );
        } else {
          uploadFixupPending = true;
          flowStore.set({
            uploadDisabled: false, uploadLabel: "입력 다시 저장하고 만들기",
            uploadTitle: "서버에 덜 저장된 입력을 다시 저장한 뒤 회의록을 만듭니다.",
          });
          setFloatState(
            `파일은 보관됐습니다. 회의록을 만들기 전에 입력 ${inputWarns.length}건을 다시 저장하세요: ${inputWarns.join(" ")} 노트에서 고친 뒤 「입력 다시 저장하고 만들기」를 누르세요.`,
            { tone: "warn" },
          );
          refreshFloat("error");
        }
        return;
      }
      if (j.backupOf) {
        if (damagedRecovery) void recoverDamagedAudio(j);
        await dropJob(j, keepPending);
        releaseDock(j);
        const done = `예비 녹음을 저장했습니다. 회의록은 그 회의의 녹음으로 만듭니다.${damageNotice ? ` ${damageNotice}` : ""}`;
        if (!front(g)) { endInNotice(j, { kind: "done", text: done }); return; }
        idleButtons();
        setFloatState(done);
        refreshFloat("idle");
        return;
      }
      if (damageNotice) chunkNote += ` ${damageNotice}`;
      if (l.excluded.length > 0) {
        const exSeqs = l.excluded.map((f) => f.seq).slice(0, 8).join(", ");
        chunkNote += ` ${EXCLUDED_CHUNK_HEAD}`;
        chunkDetail = excludedChunkDetail(l.excluded.length, exSeqs);
      }
      if (j.cancelRefused) {
        if (damagedRecovery) void recoverDamagedAudio(j);
        await dropJob(j, keepPending);
        releaseDock(j);
        const text = `녹음을 취소할 권한이 없어 마치고 저장했습니다. 회의록은 만들지 않았습니다. 목록에서 이 회의를 열어 만들 수 있습니다.${chunkNote}`;
        const detail = chunkDetail;
        if (!front(g)) { endInNotice(j, { kind: "halted", text, tone: "warn", kept: keepPending, detail }); return; }
        idleButtons();
        setFloatState(text, { tone: "warn", detail });
        refreshFloat("idle");
        void reg.past?.refreshSessions(true);
        return;
      }
    }
    if (j.finishDecision?.kind === "short" && !j.remoteFinishAt) return await persistShortConfirmGate(j, g);
    let short = false;
    if (j.step === "stop") {
      short = j.finishDecision?.kind !== "make" && j.origin === "recording" && !j.native?.unpressed
        && (!!j.interrupted || j.elapsedSec < flowStore.get().shortConfirmSec);
      if (!front(g)) {
        if (short && !j.attachments.length) {
          if (damagedRecovery) void recoverDamagedAudio(j);
          await halt(`${j.interrupted ? "창이 닫혀 중단된" : "짧은"} 녹음이라 회의록은 만들지 않고 보관만 했습니다. 목록에서 이 회의를 열어 만들 수 있습니다.${chunkNote}`, "warn", chunkDetail ?? undefined);
          return;
        }
      } else if (j.origin === "upload") {
        resetUploadBtn();
        setFloatState("올리기가 끝났습니다. 회의록을 만듭니다.");
      } else {
        setRecStopFixup(false);
        setFloatState(`녹음 ${fmtShort(j.elapsedSec)} 저장됨.`);
        if (short && !j.attachments.length) {
          if (damagedRecovery) void recoverDamagedAudio(j);
          await dropJob(j, keepPending);
          idleButtons();
          showShortGate(j.elapsedSec, j.interrupted
            ? `${chunkNote} 창이 닫혀 중단된 녹음입니다. 저장된 부분까지 보관했습니다.`
            : chunkNote || undefined, chunkDetail);
          return;
        }
        if (livePress && !short) setFloatState(`녹음이 끝났습니다. 회의록을 만듭니다.${chunkNote}`, chunkDetail ? { detail: chunkDetail } : undefined);
      }
      j.step = "transcribe";
      await saveJob(j);
    }
    if (j.remoteFinishAt) {
      await savedRemotely(j.step !== "transcribe");
      return;
    }
    await requestMinutes({
      reuse_transcript: j.origin === "recording", force_short: j.forceShort, origin: j.origin,
      press, livePress: livePress && !short, chunkNote, chunkDetail, short,
    }, j, g);
  } catch (err: unknown) {
    await dropJob(j, keepPending);
    // Intake and upload refusals do not establish that a meeting session is gone.
    if (j.intakeId || j.cloudStart) {
      if (lostCloud(err) && j.step === "discard") {
        notify(j, { kind: "cancelled-lost" });
      } else if (lostCloud(err)) {
        notify(j, { kind: "cloud-lost", server: "checking" });
        void checkServerCopy(j.key);
      } else {
        notify(j, { kind: "cloud-refused", reason: errMsg(err) });
      }
      if (front(g)) { idleButtons(); setFloatState(IDLE_TEXT); refreshFloat("idle"); }
      return;
    }
    if (!front(g)) {
      if (!keepPending) releaseDock(j);
      endInNotice(j, { kind: "failed", reason: errMsg(err), kept: keepPending });
      return;
    }
    idleButtons();
    if (j.origin === "upload" && j.step === "upload") {
      const recoveredSid = (err as ApiErr)?.data?.session_id;
      if (typeof recoveredSid === "string" && recoveredSid) {
        const heard = (err as ApiErr)?.data?.audio_received as { bytes?: number } | undefined;
        const kept = typeof heard?.bytes === "number" ? heard.bytes > 0 : true;
        rememberRecording(recoveredSid);
        setFloatState(
          kept
            ? `음성은 보관됐습니다(목록에서 이 회의를 열어 이어가세요). ${errMsg(err)} 같은 파일을 다시 올리지 마세요.`
            : `음성이 저장되지 않았습니다(회의 예약만 남음). ${errMsg(err)}`,
          { tone: "warn" },
        );
        refreshFloat("error");
      } else {
        setFloatState(`올리기에 실패했습니다: ${errMsg(err)} 노트의 입력은 그대로 있습니다.`, { tone: "danger" });
        refreshFloat("error");
      }
    } else {
      setFloatState(`${what} 마무리에 실패했습니다: ${errMsg(err)}`, { tone: "danger" });
      flowStore.set({ recStopDisabled: true });
      refreshFloat("error");
    }
  }
}

/** 클라우드 접수로 돌릴 수 있는 파일 작업: 접수 열쇠가 있고, 서버에 따로 올려야 하는 참고 파일·서버 경로가 없다. */
function intakeEligible(j: OutJob): boolean {
  return !!cachedIntake() && !!j.file && j.attachments.length === 0 && j.extraPaths.length === 0;
}

const lostCloud = (err: unknown) => err instanceof ApiError && apiBlock(err) === "intake-lost";

function checkCloudKnown(st: Awaited<ReturnType<typeof recordingStatus>>): void {
  if (intakeForgotten(st)) throw new ApiError("클라우드에 이 녹음이 남아 있지 않습니다.", 404, { block: "intake-lost" });
}

const SAME_START_MS = 60000;
const SESSION_PAGE_MAX = 200;
const LOOKUP_MS = 15000;

class NoAnswer extends Error {}

async function lookup<T = Record<string, any>>(url: string): Promise<T> {
  const ctl = new AbortController();
  const timer = sleepTimers(() => ctl.abort(), LOOKUP_MS);
  try {
    return await getJSON<T>(url, ctl.signal);
  } catch (err) {
    throw ctl.signal.aborted && (typeof navigator === "undefined" || navigator.onLine !== false) ? new NoAnswer() : err;
  } finally {
    clearSleepTimer(timer);
  }
}

async function hasEveryPiece(j: OutJob, s: Session): Promise<boolean> {
  if (s.chunk_index_partial !== false) return false;
  try {
    const local = await outbox.chunkInventory(j.key) ?? [];
    for (const c of local) {
      const r = s.chunk_index?.[String(c.seq)];
      if (r?.len !== c.blob.size || r.sha !== await sha256Hex(c.blob)) return false;
    }
    return local.length > 0;
  } catch {
    return false;
  }
}

async function sessionCopy(j: OutJob, s: Session): Promise<ServerCopy> {
  const whole = await hasEveryPiece(j, s);
  const ref = { sid: s.session_id, title: s.title ?? "" };
  return whole || s.session_id === j.sid ? { match: "session", ...ref, hasEveryPiece: whole } : { match: "candidate", ...ref };
}

const lookupFailed = (err: unknown): ServerCopy => err instanceof NoAnswer ? "no-answer"
  : ({ offline: "offline", "key-wait": "undecidable", login: "login", server: "server-busy", busy: "undecidable" } as const)[waitReason(err)];

async function serverCopy(j: OutJob): Promise<ServerCopy> {
  try {
    for (const sid of [j.sid, handedOf(j)]) {
      if (!sid) continue;
      const data = await lookup(`/api/meetings/session?${q({ id: sid })}`).catch((err: unknown) => {
        if (isGoneError(err)) return null;
        throw err;
      });
      const s = data?.session as Session | undefined;
      if (s && s.status !== "preparing") return await sessionCopy(j, s);
    }
    const start = Date.parse(String(j.cloudStart?.recording_started_at ?? ""));
    const day = str(j.cloudStart?.meeting_date);
    if (!Number.isFinite(start) || !day) return "undecidable";
    const data = await lookup<{ sessions?: Session[] }>(`/api/meetings/sessions?${q({ since: day, sort: "date_asc", limit: SESSION_PAGE_MAX })}`);
    const rows = data?.sessions ?? [];
    const near = rows.filter((r) => Math.abs(Date.parse(r.recording_started_at ?? "") - start) <= SAME_START_MS);
    const title = (str(j.cloudStart?.title) ?? str(j.stopBody.title) ?? "").trim();
    const titledAsThis = (r: Session) => !!title && (r.title ?? "").trim() === title;
    if (near.length === 1 && titledAsThis(near[0])) return { match: "candidate", sid: near[0].session_id, title: near[0].title ?? "" };
    if (near.length > 0) return "ambiguous";
    return rows.length < SESSION_PAGE_MAX ? "absent" : "undecidable";
  } catch (err) {
    return lookupFailed(err);
  }
}

async function checkServerCopy(key: string): Promise<void> {
  const j = (await outbox.jobs()).find((x) => x.key === key);
  const n = deviceNotices.get().items[key];
  if (!j || n?.state.kind !== "cloud-lost") return;
  setNotice({ ...n, state: { kind: "cloud-lost", server: "checking" } });
  const server = await serverCopy(j);
  const cur = deviceNotices.get().items[key];
  if (cur?.state.kind === "cloud-lost") setNotice({ ...cur, state: { kind: "cloud-lost", server } });
}

async function discardDeviceCopy(n: DeviceNotice): Promise<void> {
  stopCloudFollow(n.key);
  const j = (await outbox.jobs()).find((x) => x.key === n.key);
  if (!j) { clearNotice(n.key); return; }
  const deleted = await dropJob({ ...j, step: "discard" });
  if (!deleted) {
    const retry = noticeView(n).actions.includes("retry");
    setNotice({ ...n, state: { kind: "halted", text: GONE_DELETE_FAILED_TEXT, tone: "danger", kept: true, retry } });
    return;
  }
  clearDeletedPending(j.key, j.sid);
  releaseDock(j);
  void reg.past?.refreshSessions(true);
}

export async function noticeAudio(key: string): Promise<File | null> {
  const j = (await outbox.jobs()).find((x) => x.key === key);
  if (!j) return null;
  const n = deviceNotices.get().items[key];
  const name = (n?.meeting.label || "녹음").replace(/[\\/:*?"<>|]/g, "_");
  if (j.file) return j.file instanceof File ? j.file : new File([j.file], `${name}.webm`, { type: j.file.type });
  const parts = (await outbox.chunks(j.key)).sort((a, b) => a.seq - b.seq).map((c) => c.blob);
  if (parts.length === 0) return null;
  const type = str(j.cloudStart?.mime_type) ?? str(j.deviceStart?.mime_type) ?? (parts[0].type || "audio/webm");
  return recordingExport(parts, name, type);
}

const resuming = new Set<string>();
const inFlight = (key: string) => resuming.has(key) || [job, ...active].some((x) => x?.key === key);

export async function noticeAction(key: string, action: Exclude<NoticeAction, "save">): Promise<void> {
  const n = deviceNotices.get().items[key];
  if (!n) return;
  const s = n.state;
  if (action === "open") {
    const sid = s.kind === "cloud-lost" && typeof s.server === "object" ? s.server.sid : n.meeting.sid;
    if (!sid) return;
    const kept = (await outbox.jobs()).some((x) => x.key === key);
    if (!kept && (s.kind === "halted" || s.kind === "done" || s.kind === "failed")) clearNotice(key);
    await reg.past?.openDetail(sid);
    return;
  }
  if (action === "discard") {
    const discard = async () => {
      const ok = await askConfirm({ title: "이 기기의 음성을 지울까요?", description: discardConfirmText(n), confirmLabel: "지우기", danger: true });
      if (!ok) return;
      if (s.kind === "gone") await discardGoneRecording(key);
      else await discardDeviceCopy(n);
    };
    if (inFlight(key)) { toast(discardBusyText(n), "warn"); return; }
    if (!navigator.locks) { await discard(); return; }
    await navigator.locks.request(`enp-outbox:${key}`, { ifAvailable: true }, (lock) =>
      lock ? discard() : void toast(discardElsewhereText(n), "warn"));
    return;
  }
  if (s.kind === "cloud-lost") { await checkServerCopy(key); return; }
  if (inFlight(key)) return;
  const j = (await outbox.jobs()).find((x) => x.key === key);
  if (!j) return;
  retriedByPerson.add(key);
  try { await resumeJob(j, -1); } finally { retriedByPerson.delete(key); }
}

async function waitCloudHandoff(j: OutJob, send: IntakeSender, id: string, g: number, wait?: (err: unknown) => void): Promise<"done" | "remote"> {
  if (!wait) notify(j, { kind: "cloud-wait", minutes: cloudWrites() && j.cloudAfter !== "stop" && j.cloudAfter !== "discard" });
  const followFinish = j.origin === "recording" && j.cloudAfter !== "discard" && j.step !== "discard";
  const check = async (): Promise<"done" | "remote" | "pending"> => {
    if (followFinish && j.remoteFinishAt) return "remote";
    let status;
    try {
      status = await recordingStatus(send, id);
    } catch (err) {
      if (followFinish && retryable(err)) {
        await refreshJobFinish(j);
        if (j.remoteFinishAt) return "remote";
      }
      throw err;
    }
    checkCloudKnown(status);
    if (status.sessionId) {
      await learnedSid(j, status.sessionId);
      const n = deviceNotices.get().items[j.key];
      if (n?.state.kind === "cloud-wait" && n.meeting.sid !== status.sessionId) notify(j, n.state);
    }
    if (followFinish) {
      await refreshJobFinish(j, j.cloudAfter === "client" ? wait : undefined);
      if (j.remoteFinishAt) return "remote";
    }
    return status.done ? "done" : "pending";
  };
  let decision;
  for (let i = 0; ; i++) {
    decision = await untilSent(check, wait ?? (() => {}));
    if (decision !== "pending") break;
    await waitForRetry(i < 40 ? 2000 : 15000);
  }
  if (decision === "done" && !wait) {
    if (front(g)) {
      if (cloudWrites() && j.cloudAfter === "transcribe" && j.sid && pastStore.get().viewSid === j.sid) {
        setNotice({ ...noticeOf(j, { kind: "minutes-requested" }), wholeAudio: null });
      } else clearNotice(j.key);
      followDevice();
    } else notify(j, { kind: "sending" });
  }
  return decision;
}

const cloudWrites = () => !optionsStore.get().authorListing?.require_press;

async function finishViaIntake(j: OutJob, g: number, wait: (err: unknown) => void): Promise<void> {
  const cfg = cachedIntake(0) ?? await untilSent(answeredIntake, wait);
  if (!cfg) throw new Error("클라우드 설정이 없어 보내지 못했습니다.");
  const meta: IntakeMeta = {
    kind: "upload",
    upload_query: j.uploadQuery ?? "",
    mime_type: (j.file as Blob).type || "application/octet-stream",
    steps: [
      { path: "/api/meetings/stop", body: { ...j.stopBody } },
      { path: "/api/meetings/transcribe", body: {
        dry_run: false, reuse_transcript: false, force_short: j.forceShort, audience: j.stopBody.audience } },
    ],
  };
  if (front(g)) setFloatState("서버에 연결되지 않아 클라우드로 보냅니다.", { ring: "spin" });
  await sendViaIntake(cfg, j.intakeId as string, j.file as Blob, meta, (fn) => untilSent(fn, wait), (sent, total) => {
    if (front(g)) setFloatState(`클라우드로 보내는 중입니다 (${sent}/${total}).`, { ring: "fill", ratio: sent / total });
  });
  if (front(g)) { idleButtons(); setFloatState(IDLE_TEXT); refreshFloat("idle"); }
  await waitCloudHandoff(j, intakeSender(async (fn) => fn()), j.intakeId as string, g);
  await dropJob(j);
  releaseDock(j);
  const listing = optionsStore.get().authorListing;
  const done = !cloudWrites() ? "서버가 파일을 받았습니다. 목록에서 이 회의를 열어 회의록을 만들어 주세요."
    : (listing?.reference_consent_writers ?? listing?.mcp_writers)?.length
      ? "서버가 파일을 받았습니다. 목록에서 이 회의를 열어 진행 상태를 확인해 주세요."
      : "서버가 파일을 받았습니다. 회의록을 만드는 중입니다.";
  // 맡긴 파일의 선택을 비운다(남아 있으면 같은 파일을 또 올리게 된다). 회의록 요청이 접수될 때와 같다.
  if (pendingUploadFile === j.file) {
    pendingUploadFile = null;
    flowStore.set({ fileName: null, selectedFile: null, uploadDate: "", uploadDateLocked: false });
  }
  if (!front(g)) { endInNotice(j, { kind: "done", text: done }); return; }
  resetUploadBtn();
  idleButtons();
  setFloatState(done);
  refreshFloat("idle");
}

/* ---------------- 클라우드 녹음 ---------------- */
// 조각은 클라우드 접수로 가고, 서버(가져오기)가 녹음하는 동안 받아 세션에 넣는다. 그래서 이 기기는 서버가
// 꺼져 있어도 녹음을 시작하고 마칠 수 있다. 서버 쪽 마침·회의록 요청·휴지통 이동은 가져오기만 한다(이 기기가
// 같은 세션에 /stop·/discard를 보내면 가져오기의 단계와 겹친다). 기기는 봉인할 때 할 일(after)만 정한다.

/** 연결 문제는 기다렸다 다시 보낸다. 기다림 안내는 그 녹음 줄의 onWait(녹음 중·마무리 중에 따라 바뀐다)로 간다. */
const cloudSenders = new Map<string, IntakeSender>();
const jobSender = (j: OutJob, retry: RetryPolicy = async (fn) => fn()) =>
  intakeSender(retry, j.startedWithoutKey === true || !cachedIntake(0));
function cloudSender(j: OutJob): IntakeSender {
  let s = cloudSenders.get(j.key);
  if (!s) cloudSenders.set(j.key, s = jobSender(j, (fn) => untilSent(fn, (err) => lane(j.key).onWait(err))));
  return s;
}

async function sentWithRecordKey(j: OutJob): Promise<void> {
  if (!j.startedWithoutKey) return;
  delete j.startedWithoutKey;
  await saveJob(j);
}

/** 클라우드 녹음의 조각 줄. 첫 조각 전에 시작 정보를 한 번 보낸다(같은 내용이라 다시 보내도 된다). */
function cloudLane(j: OutJob): Lane {
  const l = lane(j.key);
  if (!l.send) {
    const send = cloudSender(j);
    let started: ReturnType<typeof startRecordingItem> | null = null;
    const ensureStarted = () => {
      started ??= startRecordingItem(send, j.key, j.cloudStart ?? {}).then(async (reply) => {
        await sentWithRecordKey(j);
        return reply;
      })
        .catch((err) => { started = null; throw err; });
      return started;
    };
    l.start = ensureStarted;
    l.send = async (item) => {
      await ensureStarted();
      return putRecordingPart(send, j.key, item.seq, item.blob);
    };
    l.sendBundle = async (items) => {
      await ensureStarted();
      return putRecordingParts(send, j.key, items);
    };
  }
  return l;
}

/** 마침 직전에 서버 회의 번호를 한 번만 직접 확인한다(#304). 녹음이 이미 멈췄으므로
 *  방을 옮기지 않고 번호만 알아둔다: 번호가 같으면(넘겨받음) 붙은 방이 이미 서버에
 *  있으므로 마침이 메모를 싣지 않고, 다르면(새 회의) 마침이 지금 메모를 싣는다.
 *  묻지 못하면 기존처럼 넘겨받은 회의로 맞춘다. */
export async function refreshCloudSid(j: OutJob): Promise<void> {
  if (!j.cloudStart || j.sid) return;
  try {
    const st = await recordingStatus(jobSender(j), j.key);
    if (st.sessionId && !j.sid) await learnedSid(j, st.sessionId);
  } catch { /* 연결 문제: 기존처럼 넘겨받은 회의로 맞춘다 */ }
}

/** 서버가 이 녹음의 세션을 열면 번호를 받아 둔다. 그 뒤로는 메모 자동 저장·진행 표시가 평소처럼 된다. */
async function watchCloudSession(j: OutJob, started: ReturnType<typeof startRecordingItem>): Promise<void> {
  const reply = await started.catch(() => null);
  const watching = () => !j.sid && (job === j || active.has(j));
  if (!watching()) return;
  const sid = reply?.session_id;
  if (typeof sid === "string" && sid) {
    await learnedSid(j, sid);
    return;
  }
  const send = jobSender(j);
  let delay = 1500;
  while (watching()) {
    try {
      const st = await recordingStatus(send, j.key);
      if (!watching()) return;
      if (st.sessionId) {
        await learnedSid(j, st.sessionId);
        return;
      }
    } catch (err) {
      if (!watching()) return;
      if (j.backupOf && err instanceof ApiError && err.data.block === "intake-failed") { await backupNotJoined(j); return; }
    }
    await sleep(delay);
    delay = Math.min(delay * 2, 15000);
  }
}

async function backupNotJoined(j: OutJob): Promise<void> {
  const of = j.backupOf!;
  const target = await backupTarget(of);
  const code = !target ? "no-meeting" : joinBlock(target) ?? "unverified";
  const reason = `${joinReason(code)} 이 기기의 함께 녹음은 멈췄습니다.`;
  refuseJoin(of, reason, false, liveStore.get().sessions[of]);
  if (job === j && flowStore.get().isRecording) await cancelRecording();
  setFloatState(reason, { tone: "danger" });
  refreshFloat("error");
}

/** The cloud done marker confirms audio handoff, not completion of backend /stop. */
async function waitForBackendStop(sid: string, wait: (err: unknown) => void, backup = false, onUnreachable = () => {}): Promise<boolean> {
  for (let attempt = 0; attempt < 12; attempt++) {
    const session = backup ? await deviceReceipts(sid).catch(() => null) : await fetchSession(sid);
    if (session?.status === "completed") { wait(null); return true; }
    if (!session) onUnreachable();
    wait(new ApiError("서버가 녹음을 마치는 중입니다.", 0, {}));
    if (attempt < 11) await sleep(5000);
  }
  return false;
}

async function retainBackendStop(j: OutJob | null, g: number, origin: string, key: string, sid: string) {
  if (j && !hasDeviceRecoverySubmission(j)) await saveJob(j);
  const text = BACKEND_STOP_RETAIN_TEXT;
  if (!front(g)) {
    if (!j) { notify(key, { kind: "halted", text, tone: "warn", kept: false }, sid); return; }
    await dropJob(j, true);
    notify(j, { kind: "stop-unconfirmed" });
    return;
  }
  attachmentsHold = { origin, job: j };
  idleButtons();
  if (origin === "recording") setRecStopFixup(true, REC_STOP_FIXUP_LABEL);
  setFloatState(text, { tone: "warn" });
  refreshFloat("error");
}

const sealAlreadyHandled = (err: unknown) => err instanceof ApiError && err.status === 409 && apiBlock(err) === "done";
const sealPartsMissing = (err: unknown) => err instanceof ApiError && err.status === 409 && apiBlock(err) === "parts-missing";

async function sealCloudRecording(
  j: OutJob, send: IntakeSender, l: Lane, meta: Omit<RecordingSealMeta, "produced">,
): Promise<void> {
  let lost: number[] = [];
  for (let round = 0; ; round += 1) {
    const held = await cloudParts(send, j.key);
    if (held && (held.top >= j.produced || lost.length > 0)) {
      j.produced = Math.max(j.produced, held.top);
      j.bytes = held.bytes;
      await saveJob(j);
    }
    try {
      await sealRecordingItem(send, j.key, j.bytes ?? 0, { ...meta, produced: j.produced }, lost);
      return;
    } catch (err) {
      if (sealAlreadyHandled(err)) return;
      if (!sealPartsMissing(err) || !held || lost.length > 0 || round >= 3) throw err;
      const missing = Array.from({ length: j.produced }, (_, seq) => seq).filter((seq) => !held.seqs.has(seq));
      const inventory = await outbox.chunkInventory(j.key);
      if (!inventory || missing.length === 0) throw err;
      const wanted = new Set(missing);
      const retained = inventory.filter((c) => wanted.has(c.seq));
      if (retained.length === 0) {
        lost = missing;
        continue;
      }
      for (const c of retained) l.queue.push({ seq: c.seq, blob: c.blob, saved: Promise.resolve() });
      pumpLane(j.key, l);
      while (l.queue.length > 0 || l.busy > 0) await sleep(200);
      if (l.failed.length > 0) throw err;
    }
  }
}

async function cloudFinishProof(j: OutJob): Promise<Record<string, unknown>> {
  const at = j.remoteFinishAt;
  if (!at) return {};
  const cutoff = Date.parse(at);
  const kept = (await outbox.chunks(j.key)).toSorted((a, b) => a.seq - b.seq);
  let count = 0;
  let before = -Infinity;
  for (const part of kept) {
    const upper = Date.parse(part.capturedBefore ?? "");
    if (part.seq !== count || !Number.isFinite(upper) || upper > cutoff) break;
    count++;
    before = Math.max(before, upper);
  }
  return {
    recording_finish_at: at,
    ...(count > 0 ? { recording_finish_prefix: count, recording_finish_captured_before: new Date(before).toISOString() } : {}),
    recording_finish_unverified: count < j.produced,
  };
}

/** 클라우드 녹음을 마친다: 남은 조각 → 봉인. */
async function finishCloudRecording(
  j: OutJob, g: number, wait: (err: unknown) => void, halt: (text: string, tone?: Tone, detail?: string) => Promise<void>,
  savedRemotely: (held: boolean) => Promise<void>, request: (short: boolean) => Promise<void>,
): Promise<void> {
  const send = cloudSender(j);
  lane(j.key).onWait = wait;
  const decision = j.finishDecision;
  const discard = j.cloudAfter === "discard" || j.step === "discard";
  const short = decision?.kind === "short" || (decision?.kind !== "make"
    && (j.cloudAfter ? j.cloudAfter === "stop" : !discard && (!!j.interrupted || j.elapsedSec < flowStore.get().shortConfirmSec)));
  const byDevice = !discard && (j.attachments.length > 0 || j.extraPaths.length > 0);
  let after = j.cloudAfter ?? (discard ? "discard" : short || j.backupOf || decision?.kind !== "make"
    ? (byDevice ? "client" : "stop") : "client");
  if (j.paused && !j.cloudSealed) {
    // Paused when it ended (or the window closed): clear the Worker's pause mark before sealing, so the server
    // does not keep showing the finished recording as paused while it catches up. A refusal (old Worker, already sealed) is fine.
    await pauseSigs.get(j.key)?.pump;
    try { await setRecordingPause(send, j.key, false); } catch { /* the seal ends it anyway */ }
    j.paused = false;
    await saveJob(j);
  }
  if (!j.cloudSealed && (j.step === "chunks" || j.step === "discard" || j.step === "recording")) {
    if (j.startedWithoutKey) await recordingStatus(send, j.key);
    if (!discard) {
      const submitted: Record<string, string> = {};
      for (const key of ["title", "project", "project_source", "project_id", "venue", "agenda", "meeting_purpose", "author_model", "participants_text"]) {
        const value = j.stopBody[key];
        if (typeof value === "string") submitted[key] = value;
      }
      const sealSid = j.sid ?? handedOf(j);
      if (sealSid && Object.keys(submitted).length) retainRefusedInfo(sealSid, submitted, stopInfo(j));
    }
    const unhold = holdScreenWhileSending();
    try {
      const l = cloudLane(j);
      l.flush = true;  // 남은 조각은 묶음을 채우려 기다리지 않고 바로 보낸다
      pumpLane(j.key, l);
      if (front(g) && !discard) setFloatState(SEND_KEEP_SCREEN_TEXT, { ring: "spin" });
      if (!navigator.onLine && (l.queue.length > 0 || l.busy > 0)) wait(new TypeError("offline"));
      while (l.queue.length > 0 || l.busy > 0) await sleep(200);
      if (l.failed.length > 0) {
        const seqs = l.failed.map((f) => f.seq).slice(0, 8).join(", ");
        await halt(CLOUD_CHUNK_LOSS_HEAD, "danger", chunkLossDetail(`녹음 번호 ${j.key}`, `${l.failed.length}건(${seqs}번)`, l.failed[0].reason));
        return;
      }
      if (!discard) {
        await refreshJobFinish(j, after === "client" ? wait : undefined);
        if (j.remoteFinishAt) after = "stop";
      }
      const finish = j.remoteFinishAt && !discard ? await cloudFinishProof(j) : {};
      await sealCloudRecording(j, send, l, {
        after, duration_seconds: j.elapsedSec, start: j.cloudStart ?? {},
        ...(discard ? {} : { stop: { ...j.stopBody, ...finish } }),
        ...(after === "transcribe"
          ? { transcribe: { dry_run: false, force_short: j.forceShort, audience: j.stopBody.audience } } : {}),
      });
    } finally {
      unhold();
    }
    j.cloudSealed = true;
    j.cloudAfter = after;
    await saveJob(j);
  }
  const checkStatus = jobSender(j);
  const recoverFinish = async () => {
    notify(j, { kind: "cloud-wait", minutes: false });
    for (let attempt = 0; attempt < 12; attempt++) {
      try {
        const status = await recordingStatus(checkStatus, j.key);
        if (status.sessionId) await learnedSid(j, status.sessionId);
        checkCloudKnown(status);
        if (status.done) { await savedRemotely(false); return; }
      } catch { break; }
      if (attempt < 11) await sleep(5000);
    }
    await savedRemotely(true);
  };
  if (j.remoteFinishAt && !discard) return recoverFinish();
  const awaitingConfirmation = after === "stop" && decision?.kind === "short" && !discard && !j.backupOf;
  if (after !== "client" && !awaitingConfirmation) {
    if (front(g)) { idleButtons(); setFloatState(IDLE_TEXT); refreshFloat("idle"); }
    if (await waitCloudHandoff(j, checkStatus, j.key, g) === "remote") return recoverFinish();
    if (j.remoteFinishAt && !discard) return savedRemotely(true);
    if (!discard && j.devicePrincipal && j.sid && !await waitForBackendStop(j.sid, wait, !!j.backupOf)) {
      await dropJob(j, true);
      notify(j, { kind: "retained" });
      return;
    }
    if (!discard && !await verifyDeviceCopy(j, wait)) {
      await dropJob(j, true);
      notify(j, { kind: "retained" });
      return;
    }
    await dropJob(j);
    const done = discard
      ? j.backupOf ? "예비 녹음을 취소했습니다. 그 회의의 녹음은 그대로 계속됩니다."
        : trashPolicy.get().automaticPurge ? DISCARD_SEALED_TRASH_TEXT
          : `녹음을 취소했습니다. 서버가 받으면 목록의 「휴지통」으로 옮깁니다. ${TRASH_RESTORE_HINT}`
      : j.backupOf
        ? "예비 녹음을 보냈습니다. 서버가 그 회의에 붙입니다. 회의록은 그 회의의 녹음으로 만듭니다."
      : short
        ? `${j.interrupted ? "창이 닫혀 중단된" : "짧은"} 녹음이라 회의록은 만들지 않고 보관만 합니다. 서버가 받으면 목록에서 이 회의를 열어 만들 수 있습니다.`
        : after === "transcribe" && cloudWrites() ? "녹음을 보냈습니다. 서버가 받아 회의록을 만듭니다."
          : "녹음을 보냈습니다. 서버가 받으면 목록에서 이 회의를 열어 회의록을 만들어 주세요.";
    releaseDock(j);
    if (!front(g)) {
      endInNotice(j, short && !j.backupOf ? { kind: "halted", text: done, tone: "warn", kept: false } : { kind: "done", text: done });
      return;
    }
    idleButtons();
    setFloatState(after === "transcribe" && cloudWrites() ? IDLE_TEXT : done, short && !j.backupOf ? { tone: "warn" } : {});
    refreshFloat("idle");
    if (after === "transcribe") {
      void followCloudMinutes(j, g).finally(() => {
        if (deviceNotices.get().items[j.key]?.state.kind === "minutes-requested") clearNotice(j.key);
      });
    }
    return;
  }
  j.step = "transcribe";
  await saveJob(j);
  if (front(g)) setFloatState("녹음을 보냈습니다. 서버에서 저장을 마칠 때까지 기다려 주세요.", { ring: "spin" });
  if (await waitCloudHandoff(j, checkStatus, j.key, g, wait) === "remote") return recoverFinish();
  await saveJob(j);
  if (front(g) && j.sid) rememberRecording(j.sid);
  const stopped = !j.sid || await waitForBackendStop(j.sid, waitNote("녹음", g, j.key, () => j.sid),
    false, () => wait(new TypeError("offline")));
  await refreshJobFinish(j, wait);
  if (j.remoteFinishAt) return savedRemotely(true);
  if (!stopped && j.sid) {
    await retainBackendStop(j, g, "recording", j.key, j.sid);
    return;
  }
  if (!await verifyDeviceCopy(j, wait)) {
    await dropJob(j, true);
    notify(j, { kind: "retained" });
    return;
  }
  await request(short);
}

/** 봉인한 녹음의 회의록 작업을 찾아 진행을 보여 준다. 서버가 꺼져 있으면 조용히 그만둔다(결과는 목록에서 본다). */
async function followCloudMinutes(j: OutJob, g: number, signal: AbortSignal = trackCloudFollow(j.key)): Promise<void> {
  try {
    let sid = j.sid;
    const startedAt = Date.now();
    for (let attempt = 0; ; attempt++) {
      if (!front(g) || signal.aborted || typeof window === "undefined" || Date.now() - startedAt >= 10 * 60_000) return;
      if (attempt) await sleep(Date.now() - startedAt < 60_000 ? 2000 : 15000, signal);
      if (!front(g) || signal.aborted || typeof window === "undefined") return;
      try {
        sid ??= (await recordingStatus(jobSender(j), j.key)).sessionId;
        if (!sid) continue;
        const currentView = detailViewCurrent();
        const started = await findStartedJob(sid);
        if (!front(g) || signal.aborted) return;
        // 클라우드 접수는 몇 분 뒤에 끝나기도 한다. 그사이 다음 회의를 적고 있을 수 있으니 화면은 옮기지 않는다.
        if (started?.job_id) {
          adoptJob(sid, started.job_id, false);
          const ws = reg.wsPast;
          const view = pastStore.get();
          if (started.phase && currentView() && view.viewSid === sid && view.trashedSid !== sid && ws?.sid() === sid) {
            ws.onStageChange(started.phase);
            ws.reveal();
          }
          return;
        }
        if (started?.done === false && ["failed", "cancelled", "unclear_retry_needed"].includes(started.phase ?? "")) {
          void reg.past?.refreshSessions(true);
          return;
        }
        if (started?.done) {
          rememberRecording(sid);
          void reg.past?.refreshSessions(true);
          refreshFloat("done");
          return;
        }
      } catch (err) {
        if (isGoneError(err)) return;
      }
    }
  } finally {
    if (cloudFollowCtls.get(j.key)?.signal === signal) cloudFollowCtls.delete(j.key);
  }
}

/* ---------------- 짧은 녹음 확인 게이트 ---------------- */

export function hideShortGate() {
  // 게이트 종료: 핸들러를 기본(녹음 분기)으로 되돌린다. mode는 호출자가 정한다.
  flowStore.set({ shortOrigin: "recording" });
}

export function showShortGate(durationSec: number, note?: string, detail?: string | null) {
  flowStore.set({ shortDurationSec: durationSec, shortOrigin: "recording" });
  setFloatState(`녹음 ${fmtShort(durationSec)} · 회의록을 만들까요?${note ?? ""}`, { tone: "warn", detail: detail ?? null });
  refreshFloat("short-gate");
}

const shortGateSubmissions = new Set<string>();

export async function onShortGateMake(): Promise<void> {
  const s = flowStore.get();
  if (s.mode !== "short-gate") return;
  const pending = shortRecordingChoice.get().pending;
  const sid = s.shortOrigin === "upload" ? null : s.recordingSid;
  const key = s.shortOrigin === "upload" ? `upload:${uploadFileKey}` : `recording:${sid}`;
  if (shortGateSubmissions.has(key)) return;
  if (pending) {
    if (pending.sessionId === sid) pending.choose(true);
    return;
  }
  if (sid && pastStore.get().viewSid === sid && pastStore.get().retrying) return;
  shortGateSubmissions.add(key);
  try {
    if (s.shortOrigin === "upload") await uploadAndMake({ force_short: true, shortConfirmed: true });
    else await onShortMake(true);
  } finally {
    shortGateSubmissions.delete(key);
  }
}

function declineShortGateChoice() {
  const s = flowStore.get();
  const pending = shortRecordingChoice.get().pending;
  if (s.mode === "short-gate" && pending?.sessionId === (s.shortOrigin === "upload" ? null : s.recordingSid)) {
    pending?.choose(false);
  }
}

async function decideShortRecording(sid: string, choice: "save" | "make"): Promise<JobUpdate | null> {
  const key = flowStore.get().held?.key;
  const held = (await outbox.jobs()).find((j) => j.key === key && j.sid === sid && j.finishDecision?.kind === "short");
  if (!held) return null;
  return outbox.updateJob(held.key, (latest) => {
    if (latest.sid !== sid || latest.step !== "transcribe" || latest.finishDecision?.kind !== "short"
      || latest.devicePrincipal !== held.devicePrincipal || latest.pageAccount !== held.pageAccount
      || latest.account !== held.account || latest.remoteFinishAt || latest.remoteFinishHeld) return false;
    latest.finishDecision = choice === "save" ? { kind: "save" } : { kind: "make", press: latest.finishDecision.press };
    latest.forceShort = choice === "make";
  });
}

export async function onShortMake(shortConfirmed = false): Promise<void> {
  const g = dockGen;
  const sid = flowStore.get().recordingSid;
  const current = () => front(g) && flowStore.get().mode === "short-gate"
    && flowStore.get().shortOrigin === "recording" && flowStore.get().recordingSid === sid;
  if (!sid || !current()) return;
  const connected = () => navigator.onLine !== false && !serverDown();
  if (connected() && !shortConfirmed && isShortConfirmUiAvailable()
    && !(await confirmShortRecording(current, sid))) return;
  if (!current()) return;
  if (!connected()) {
    setFloatState("서버에 연결되면 만들기 버튼을 다시 누르세요.", { tone: "warn" });
    return;
  }
  const decision = await decideShortRecording(sid, "make");
  if (!current()) return;
  if (decision && decision.kind !== "updated") {
    setFloatState("선택을 저장하지 못했습니다. 이 회의를 다시 열어 확인하세요.", { tone: "warn" });
    return;
  }
  const held = decision?.job
    ?? (attachmentsHold?.retryHeldJob && attachmentsHold.origin === "short" && attachmentsHold.job?.sid === sid
      ? attachmentsHold.job : null);
  const press = held?.finishDecision?.kind === "make" ? held.finishDecision.press : authorPress(recordingAuthorModel());
  const s = flowStore.get();
  setFloatState(`녹음 ${fmtShort(s.shortDurationSec)} · 회의록을 만듭니다.`);
  await requestMinutes({ reuse_transcript: true, force_short: true, origin: "short", press, livePress: true }, held, g);
}

export async function onShortKeep() {
  const g = dockGen;
  const s = flowStore.get();
  if (s.mode !== "short-gate" || s.shortOrigin !== "recording") return;
  declineShortGateChoice();
  if (shortGateSubmissions.has(`recording:${s.recordingSid}`)) return;
  if (s.recordingSid && s.held) {
    const decision = await decideShortRecording(s.recordingSid, "save");
    if (!front(g) || flowStore.get().recordingSid !== s.recordingSid || flowStore.get().mode !== "short-gate") return;
    if (decision && decision.kind !== "updated") {
      setFloatState("선택을 저장하지 못했습니다. 이 회의를 다시 열어 확인하세요.", { tone: "warn" });
      return;
    }
  }
  hideShortGate();
  releaseDock(null);
  setFloatState(`녹음 ${fmtShort(s.shortDurationSec)}만 보관했습니다. 목록에서 이 회의를 열어 나중에 회의록을 만들 수 있습니다.`);
  refreshFloat("idle");
  void reg.past?.refreshSessions(true);
}

export function onShortDiscard() {
  declineShortGateChoice();
  hideShortGate();
  releaseDock(null);
  const sid = flowStore.get().recordingSid;
  if (!sid) return;
  reg.dialogs?.openDelete(sid, () => {
    setFloatState("녹음을 버렸습니다.");
    rememberRecording(null);
    refreshFloat("idle");
  });
}

/* ---------------- 음성 파일 선택·길이 검사 ---------------- */

export function onFileChosen(file: File | null) {
  if (file) {
    const error = audioFileError(file, has("upload-90mb") ? ATTACH_MAX_BYTES : Infinity);
    if (error) { setFloatState(error, { tone: "warn" }); return; }
  }
  pendingUploadFile = file;
  try {
    uploadFileKey = window.crypto?.randomUUID
      ? window.crypto.randomUUID()
      : `up-${Date.now()}-${Math.floor(Math.random() * 1e9)}`;
  } catch {
    uploadFileKey = `up-${Date.now()}-0`;
  }
  if (file) {
    resetUploadBtn();
  }
  flowStore.set({
    fileName: file ? `${file.name} (${Math.round(file.size / 1024)}KB)` : null,
    selectedFile: file,
    uploadDate: file ? dateInZone(file.lastModified || Date.now(), recSetupValues().timeZone) : "",
    uploadDateLocked: false,
    uploadDisabled: !file || flowStore.get().isRecording,
  });
  if (!flowStore.get().jobActive && !flowStore.get().isRecording) {
    refreshFloat(file ? "file-ready" : "idle");
    setFloatState(file ? `선택됨: ${file.name} — 「회의록 만들기」를 누르면 시작합니다.` : "녹음을 시작하거나 녹음 파일을 선택하세요.");
  }
}

export function probeAudioDuration(file: File): Promise<number | null> {
  return new Promise((resolve) => {
    let settled = false;
    const audio = new Audio();
    const url = URL.createObjectURL(file);
    const finish = (sec: number | null) => {
      if (settled) return;
      settled = true;
      URL.revokeObjectURL(url);
      resolve(sec);
    };
    audio.addEventListener("loadedmetadata", () => {
      const d = audio.duration;
      finish(Number.isFinite(d) ? d : null);
    });
    audio.addEventListener("error", () => finish(null));
    window.setTimeout(() => finish(null), 4000);
    audio.src = url;
  });
}

/* ---------------- 음성 파일 올리기(옛 화면의 uploadAndMake) ---------------- */

export async function uploadAndMake(opts?: { force_short?: boolean; shortConfirmed?: boolean }): Promise<void> {
  uploads++;
  try {
    await runUpload(opts);
  } finally {
    uploads--;
    if (!uploads && !pageAccountBlocked()) startedUpload = null;
  }
}

async function runUpload(opts?: { force_short?: boolean; shortConfirmed?: boolean }): Promise<void> {
  if (starting) return;
  const force_short = opts?.force_short ?? false;
  const file = pendingUploadFile;
  const fileKey = uploadFileKey;
  const uploadDate = flowStore.get().uploadDate;
  if (!file || flowStore.get().isRecording || flowStore.get().uploadDisabled) return;
  const press = authorPress(recordingAuthorModel());
  if (force_short && !opts?.shortConfirmed && isShortConfirmUiAvailable()) {
    const g = dockGen;
    const current = () => front(g) && flowStore.get().mode === "short-gate"
      && flowStore.get().shortOrigin === "upload" && pendingUploadFile === file && uploadFileKey === fileKey;
    if (!(await confirmShortRecording(current))) return;
  }
  if (has("upload-90mb") && file.size > ATTACH_MAX_BYTES) {
    setFloatState("음성 파일은 90MB 이하만 올릴 수 있습니다.", { tone: "warn" });
    return;
  }
  uploadForceShort = force_short;
  if (uploadFixupPending) {
    await resaveInputsAndMake("upload", press);
    return;
  }
  if (attachmentsHold?.origin === "upload") {
    const held = attachmentsHold.job;
    attachmentsHold = null;
    resetUploadBtn();
    if (held) held.attachments = attachSnapshot();  // 목록에서 빼거나 다시 고른 대로
    await requestMinutes({ reuse_transcript: false, force_short: uploadForceShort, origin: "upload", press }, held);
    return;
  }
  const mime = audioMime(file.name);
  if (!mime || !validMeetingDate(uploadDate)) {
    setFloatState(!mime ? "지원하는 음성 파일을 선택하세요." : "실제로 회의한 날짜를 입력하세요.", { tone: "warn" });
    return;
  }
  // Prevent a second click from starting another upload while metadata is probed.
  flowStore.set({ uploadDisabled: true });
  startedUpload = fileKey;
  if (!force_short) {
    const duration = await probeAudioDuration(file);
    if (pendingUploadFile !== file || uploadFileKey !== fileKey || flowStore.get().isRecording) return;
    if (duration === null) {
      setFloatState("길이를 확인하지 못했습니다. 그대로 진행합니다.");
    } else if (duration < flowStore.get().shortConfirmSec) {
      startedUpload = null;
      flowStore.set({ uploadDisabled: false });
      showUploadShortGate(duration);
      return;
    }
  }
  await numberMainVersionNote();
  const adoptSid = await preparedSettled();
  if (adoptSid) setPrepared(null);
  leaveEarlierNote(`upload:${fileKey}`, await interruptedRecordings());
  const carry = await carryNote("upload", adoptSid);
  const rec = recSetupValues();
  const title = typeof carry.full.title === "string" ? carry.full.title : "";
  const info = (key: string) => (typeof carry.full[key] === "string" ? carry.full[key] as string : undefined);
  const params = `title=${encodeURIComponent(title)}&` + q({
    prepared_session_id: adoptSid ?? undefined,
    title_ui_snapshot: title || undefined,
    project: info("project"),
    project_source: info("project_source"),
    project_id: info("project_id"),
    agenda: info("agenda"),
    meeting_purpose: info("meeting_purpose"),
    venue: info("venue"),
    author_model: info("author_model"),
    speech_language: rec.speechLanguage,
    audience: rec.audience,
    meeting_date: uploadDate,
    time_zone: rec.timeZone,
    mime_type: mime,
    upload_key: fileKey ?? undefined,
    file_modified_at: file.lastModified ? new Date(file.lastModified).toISOString() : undefined,
  });
  const signedOut = has("accounts") && await recordingGate() === "signed-out";
  const account = pageAccountBlocked() ? rememberedRecordingOwner() : signedOut ? undefined : await recordingPrincipal() ?? undefined;
  if (!account && (signedOut || jobsNeedOwner() || needsTemporaryId())) {
    flowStore.set({ uploadDisabled: false });
    setFloatState("로그인한 뒤 파일을 올릴 수 있습니다. 새로 고쳐 로그인하세요.", { tone: "danger" });
    refreshFloat("error");
    return;
  }
  takeDock();
  flowStore.set({ uploadDisabled: true, audioSource: "upload" });
  setFloatState("음성 파일을 올리는 중입니다.");
  refreshFloat("uploading");
  const { participants_text, memo_blocks } = carry.body;
  const up: OutJob = job = {
    key: `upload:${fileKey}`, origin: "upload", sid: null, step: "upload", produced: 0, elapsedSec: 0,
    stopBody: {
      audience: rec.audience,
      ...Object.fromEntries(Object.entries({ participants_text, memo_blocks }).filter(([, v]) => v !== undefined)),
    },
    forceShort: force_short, extraPaths: rec.extraPaths, file, account,
    uploadQuery: account ? `${params}&device_principal=${account}` : params,
    attachments: attachSnapshot(), updatedAt: 0, noteKey: adoptSid ? "meeting" : "local",
    unsentNote: heldNoteFor(adoptSid),
  };
  rememberRecording(adoptSid);
  holdDock(up, adoptSid);
  holdLock(up.key);
  const storedOnDevice = await saveJob(up) !== undefined;
  if (!storedOnDevice) void keepStoringUpload(up);
  carry.accepted(adoptSid);
  if (up.noteKey === "local" && readLocalNote()) claimLocalNote(up.key);
  await finishJob(up, dockGen, signedOut ? undefined : press);
}

export function resetUploadBtn() {
  const s = flowStore.get();
  flowStore.set({
    uploadDisabled: false,
    uploadLabel: s.uploadLabel !== UPLOAD_BTN_LABEL ? UPLOAD_BTN_LABEL : s.uploadLabel,
    uploadTitle: "",
  });
}

export function showUploadShortGate(duration: number) {
  flowStore.set({ shortDurationSec: duration, shortOrigin: "upload" });
  setFloatState(`선택한 파일 길이 ${fmtShort(duration)} · 회의록을 만들까요?`, { tone: "warn" });
  refreshFloat("short-gate");
}

export function restoreShortGateDefaultHandlers() {
  flowStore.set({ shortOrigin: "recording" });
}

/** 업로드용 게이트에서 "나중에 만들기" 성격: 파일은 선택된 채로 둔다. */
export function keepUploadFile() {
  declineShortGateChoice();
  hideShortGate();
  setFloatState("파일을 선택해 두었습니다. 준비되면 「회의록 만들기」를 누르세요.");
  refreshFloat("file-ready");
  restoreShortGateDefaultHandlers();
}

/** 업로드용 게이트에서 "삭제" 성격: 파일 선택을 비운다. */
export function discardUploadFile() {
  declineShortGateChoice();
  hideShortGate();
  pendingUploadFile = null;
  flowStore.set({ fileName: null });
  onFileChosen(null);
  restoreShortGateDefaultHandlers();
}

/* ---------------- 참고 파일 ---------------- */

export interface PendingFile {
  id: string;
  file: File;
  status: "pending" | "uploading" | "done" | "failed";
  error: string;
  attachmentId: string;
  recordingSid?: string;
  excluded?: boolean;
}

export const attachStore = createStore<{ items: PendingFile[] }>({ items: [] });

// 같은 항목 행 갈아끼우기 3곳(uploading/done/failed)의 공용 뼈대.
function patchAttach(id: string, p: Partial<PendingFile>) {
  attachStore.set({
    items: attachStore.get().items.map((x) => x.id === id ? { ...x, ...p } : x),
  });
}

let attachSeq = 0;

/** 참고 파일을 올린다. 보관 작업(j)이 있으면 마침 때 잡아 둔 목록을 올린다 — 화면 목록이 다음 회의로
 *  넘어가도 이 작업 몫은 그대로다. 화면에 같은 항목이 있으면 상태 표시만 따라 바꾼다. */
export async function uploadAttachments(
  sid: string | null, j: OutJob | null = null,
  onWait: (err: unknown) => void = waitNote("참고 파일", dockGen, `attach:${sid}`, () => sid),
): Promise<{ ids: string[]; failed: { name: string; reason: string }[]; storage?: "failed" | "missing" | "inactive" }> {
  if (j && j.sid !== sid) return { ids: [], failed: [], storage: "inactive" };
  let list = j ? j.attachments : attachSnapshot(sid);
  const idsOf = () => list.filter((a) => a.attachmentId).map((a) => a.attachmentId);
  if (!sid) return { ids: idsOf(), failed: [] };
  const access = deviceSubmission(j);
  const failed: { name: string; reason: string }[] = [];
  const attempted = new Set<string>();
  const sendNext = async () => {
    if (j && access) {
      const receipt = pendingReceiptFor(j);
      let latest: JobUpdate;
      if (receipt) {
        const save = () => access((pending) => {
          const item = pending.attachments.find((a) => a.id === receipt.id);
          if (item && !item.attachmentId) item.attachmentId = receipt.attachmentId;
        });
        latest = await save();
        if (latest.kind === "failed") latest = await save();
      } else {
        latest = await access();
      }
      if (receipt && latest.kind !== "failed" && pendingReceipts.get(j.key) === receipt) pendingReceipts.delete(j.key);
      if (latest.kind !== "updated") {
        if (receipt && latest.kind === "failed") patchAttach(receipt.id, { status: "pending", attachmentId: receipt.attachmentId });
        return { ids: [], failed, storage: latest.kind };
      }
      list = latest.job.attachments;
      if (receipt) {
        const saved = list.find((a) => a.id === receipt.id);
        if (saved) patchAttach(saved.id, { status: "done", error: "", attachmentId: saved.attachmentId });
      }
    }
    const a = list.find((item) => !item.attachmentId && !attempted.has(item.id));
    if (!a) return { ids: idsOf(), failed };
    patchAttach(a.id, { status: "uploading", error: "" });
    try {
      const data = await postBinary(
        `/api/meetings/attachment?session_id=${encodeURIComponent(sid)}&filename=${encodeURIComponent(a.name)}`,
        a.blob, "참고 파일 올리기 실패",
      );
      if (typeof data.attachment_id !== "string" || !data.attachment_id) throw new Error("서버에서 참고 파일 번호를 받지 못했습니다.");
      a.attachmentId = data.attachment_id;
      if (j && access) {
        pendingReceipts.set(j.key, { sid, devicePrincipal: j.devicePrincipal, id: a.id, attachmentId: a.attachmentId });
      } else {
        patchAttach(a.id, { status: "done", error: "", attachmentId: a.attachmentId });
        if (j) void saveJob(j);
      }
    } catch (err: unknown) {
      if (retryable(err)) throw err;
      const reason = errMsg(err);
      patchAttach(a.id, { status: "failed", error: reason });
      failed.push({ name: a.name, reason });
    }
    attempted.add(a.id);
  };
  for (;;) {
    const result = await untilSent(sendNext, onWait);
    if (result) return result;
  }
}

async function holdSubmission(j: OutJob, origin: string, g: number, reason: "failed" | "missing" | "inactive" | "changed") {
  const kept = reason === "failed" || reason === "changed";
  if (!kept) pendingReceipts.delete(j.key);
  const text = {
    failed: "이 기기에 참고 파일 정보를 저장하지 못했습니다. 잠시 뒤 다시 시도하세요.",
    missing: "이 기기의 대기 작업을 찾지 못했습니다. 목록에서 회의를 확인하세요.",
    inactive: "이 회의의 이전 제출 작업이 종료되었습니다. 목록에서 회의를 확인하세요.",
    changed: "참고 파일 목록이 바뀌었습니다. 최신 목록으로 다시 시도하세요.",
  }[reason];
  if (!front(g) || !kept) {
    await dropJob(j, true);
    releaseDock(j);
  }
  if (!front(g)) {
    notify(j, { kind: "halted", text, tone: "warn", kept, retry: kept });
    return;
  }
  attachmentsHold = kept ? { origin, job: j, retryHeldJob: true } : null;
  if (origin === "recording") setRecStopFixup(kept, SELECTIVE_MAKE_LABEL);
  setFloatState(text, { tone: "warn" });
  refreshFloat(kept && origin === "short" ? "short-gate" : "error");
}

type MinutesReceipt = { job_id?: string; done?: boolean };

async function sendDeviceMinutes(
  j: OutJob, access: SubmissionAccess, request: Record<string, unknown>, ids: string[], origin: string, g: number, forceShort: boolean,
  canSend: () => boolean, send: (body: Record<string, unknown>) => Promise<MinutesReceipt>,
): Promise<MinutesReceipt | null> {
  let checked = false;
  let previous = null;
  for (;;) {
    let changed = false;
    let tried = false;
    const saved = await access(latest => {
      changed = latest.sid !== request.session_id || latest.attachments.length !== ids.length
        || latest.attachments.some((a, i) => !a.attachmentId || a.attachmentId !== ids[i]);
      tried = !!latest.transcribeTried;
      if (!changed && canSend()) latest.transcribeTried = true;
    });
    if (saved.kind !== "updated" || changed) {
      await holdSubmission(j, origin, g, saved.kind === "updated" ? "changed" : saved.kind);
      return null;
    }
    if (checked || !tried || !saved.job.sid) break;
    previous = await findStartedJob(saved.job.sid);
    checked = true;
  }
  if (previous) return previous;
  if (!front(g) && request.acknowledged_missing_attachment_ids) throw new AttachmentSubmissionCancelled();
  if (!front(g) && request.force_short && !forceShort) throw new ShortRecordingCancelled();
  if (j.remoteFinishAt) throw new ApiError(REMOTE_FINISH_SAVED, 409, {});
  return send(request);
}

export function onAttachmentsChosen(files: File[]) {
  // 선택 후 input을 비워 같은 파일 재선택 가능 — input 비움은 컴포넌트가 한다.
  if (files.length === 0) return;
  for (const file of files) {
    if (attachStore.get().items.length >= ATTACH_MAX_COUNT) {
      setFloatState(`참고 파일은 최대 ${ATTACH_MAX_COUNT}개까지 고를 수 있습니다.`, { tone: "warn" });
      break;
    }
    if (file.size > ATTACH_MAX_BYTES) {
      setFloatState(`"${file.name}"은 개당 상한(${attachMaxMb()}MB)을 넘습니다.`, { tone: "warn" });
      continue;
    }
    attachSeq += 1;
    const item: PendingFile = {
      id: `a${Date.now().toString(36)}-${attachSeq}`,
      file, status: "pending", error: "", attachmentId: "",
    };
    attachStore.set({ items: [...attachStore.get().items, item] });
  }
}

/* ---------------- 전사·작성 접수(옛 화면의 requestMinutes) ---------------- */

export async function requestMinutes(
  opts?: {
    reuse_transcript?: boolean; force_short?: boolean; origin?: string; press?: Press; livePress?: boolean;
    chunkNote?: string; chunkDetail?: string; short?: boolean;
  }, j: OutJob | null = null, g = dockGen,
): Promise<void> {
  const reuse_transcript = opts?.reuse_transcript ?? false;
  const force_short = opts?.force_short ?? false;
  const origin = opts?.origin ?? j?.origin ?? "";
  const sid = j?.sid ?? flowStore.get().recordingSid;
  if (!j && sid && (origin === "short" || origin === "recording")) {
    j = (await outbox.jobs()).find((saved) => saved.sid === sid && saved.submissionHeld) ?? null;
    if (!front(g) || flowStore.get().recordingSid !== sid) return;
  }
  let press = opts?.press;
  let livePress = opts?.livePress ?? false;
  const canSend = () => origin === "upload" || (livePress && front(g) && navigator.onLine !== false);
  const pressExpired = new Error("recording press expired");
  const send = async (request: Record<string, unknown>) => {
    if (!canSend()) throw pressExpired;
    try {
      return await postJSON<MinutesReceipt>("/api/meetings/transcribe", request);
    } catch (err) {
      if (origin !== "upload" && err instanceof ApiError && err.status >= 200 && err.status < 300) {
        throw new ApiError(err.message, 0, err.data);
      }
      throw err;
    }
  };
  const expirePress = () => { press = undefined; livePress = false; };
  const access = deviceSubmission(j);
  const what = origin === "upload" ? "파일" : "녹음";
  const key = j?.key ?? `req:${sid}`;
  const quietEnd = async (state: NoticeState) => {
    const keepAudio = !!j?.audioDamaged || !!j?.submissionHeld;
    triggerDamageRecovery(j, sid);
    await dropJob(j, keepAudio);
    releaseDock(j);
    endInNotice(j ?? key, state, sid);
  };
  const remoteStopped = async () => {
    if (!j?.remoteFinishAt) return false;
    const held = !!j.cloudStart;
    if (held) { j.remoteFinishHeld = true; await saveJob(j); }
    if (j.audioDamaged && !held) void recoverDamagedAudio(j);
    await dropJob(j, held || !!j.audioDamaged || !!j.submissionHeld);
    releaseDock(j);
    if (held) notify(j, { kind: "halted", text: REMOTE_FINISH_HELD, tone: "warn", kept: true });
    if (front(g)) {
      idleButtons();
      setFloatState(held ? REMOTE_FINISH_HELD : REMOTE_FINISH_SAVED, held ? { tone: "warn" } : {});
      refreshFloat("idle");
    }
    return true;
  };
  if (j?.remoteFinishAt && await remoteStopped()) return;
  let attachmentIds: string[] = [];
  try {
    const note = waitNote("참고 파일", g, key, () => sid);
    const up = await uploadAttachments(sid, j, (err) => { expirePress(); note(err); });
    if (up.storage && j) {
      await holdSubmission(j, origin, g, up.storage);
      return;
    }
    attachmentIds = up.ids;
    if (up.failed.length > 0) {
      if (j?.audioDamaged) {
        const held = await updateSubmission(j, access, (pending) => {
          if (pending.audioDamaged) pending.submissionHeld = true;
        });
        if (held.kind !== "updated") return holdSubmission(j, origin, g, held.kind);
      }
      const names = up.failed.map((f) => f.name || "이름 없음").slice(0, 3).join(", ");
      if (!front(g)) {
        await quietEnd({ kind: "halted", tone: "warn", kept: false, text: `참고 파일 ${up.failed.length}건(${names})을 올리지 못했습니다: ${up.failed[0].reason} — 회의록은 만들지 않았습니다. 회의를 열어 이어가세요.` });
        return;
      }
      attachmentsHold = { origin, job: j };
      const cont = attachmentsHoldContinue(origin);
      setFloatState(
        `참고 파일 ${up.failed.length}건 실패(${names}): ${up.failed[0].reason} — 성공분만으로 자동 진행하지 않습니다. 목록에서 파일을 빼거나 다시 올린 뒤 ${cont}.`,
        { tone: "warn" },
      );
      if (origin === "recording") {
        setRecStopFixup(true, SELECTIVE_MAKE_LABEL);
      }
      if (origin === "upload") {
        flowStore.set({
          uploadDisabled: false, uploadLabel: SELECTIVE_MAKE_LABEL,
          uploadTitle: "준비가 되면 눌러 계속합니다.",
        });
      }
      triggerDamageRecovery(j, sid);
      refreshFloat(origin === "short" ? "short-gate" : "error");
      return;
    }
  } catch (err: unknown) {
    if (!front(g)) { await quietEnd({ kind: "halted", tone: "danger", kept: false, text: `참고 파일을 올리지 못했습니다: ${errMsg(err)}` }); return; }
    triggerDamageRecovery(j, sid);
    await dropJob(j, !!j?.audioDamaged || !!j?.submissionHeld);
    idleButtons();
    setFloatState(`참고 파일을 올리지 못했습니다: ${errMsg(err)}`, { tone: "danger" });
    return;
  }
  if (canSend() && mustAskExcerpts(press)) press = await askToSendExcerpts(press);
  const payload = withPress({
    session_id: sid,
    dry_run: false,
    reuse_transcript,
    audience: (j?.stopBody.audience as string | undefined) ?? recSetupValues().audience,
  }, press);
  if (force_short) payload.force_short = true;
  if (attachmentIds.length > 0) payload.attachment_ids = attachmentIds;
  const paths = j ? j.extraPaths : lastExtraPaths;
  if (paths.length > 0) payload.extra_paths = paths;
  let accepted: MinutesReceipt | null = null;
  let savedOnly = false;
  let tried = !!j?.transcribeTried;
  for (;;) {
  const note = waitNote(what, g, key, () => sid);
  const dropPress = () => { expirePress(); delete payload.author_choice; };
  try {
    accepted = await untilSent(async () => {
      if (j && access) {
        const pending = j;
        return postTranscribe(payload, () => front(g),
          request => sendDeviceMinutes(pending, access, request, attachmentIds, origin, g, force_short, canSend, send));
      }
      if (tried && sid) {
        const previous = await findStartedJob(sid);
        if (previous) return previous;
      }
      if (canSend()) {
        tried = true;
        if (j) { j.transcribeTried = true; await saveJob(j); }
      }
      if (j?.remoteFinishAt) throw new ApiError(REMOTE_FINISH_SAVED, 409, {});
      return postTranscribe(payload, () => front(g), send);
    }, (err) => {
      dropPress();
      note(err);
    });
    if (!accepted) return;
    break;
  } catch (err: unknown) {
    if (j?.remoteFinishAt && await remoteStopped()) return;
    if (err === pressExpired) {
      savedOnly = true;
      break;
    }
    if ((err as ApiErr)?.status === 409 && apiBlock(err) === "recording-open" && sid) {
      if (j && !access) await saveJob(j);
      if (await waitForBackendStop(sid, note, false, dropPress)) continue;
      triggerDamageRecovery(j, sid);
      await retainBackendStop(j, g, origin, key, sid);
      return;
    }
    if (err instanceof ReferenceConsentCancelled) {
      if (origin === "recording" && sid) {
        let receiptUnconfirmed = false;
        try {
          accepted = await untilSent(() => receiptUnconfirmed ? findStartedJob(sid) : postTranscribe(
            withPress({ session_id: sid, dry_run: false, operation: "transcript_only" }, press), () => front(g), send,
          ), (err) => {
            if (err) {
              receiptUnconfirmed = true;
              dropPress();
            }
            note(err);
          });
          if (accepted) break;
        } catch {
        }
      }
      if (j) {
        const held = await updateSubmission(j, access, (pending) => {
          pending.transcribeTried = false;
          if (pending.audioDamaged) pending.submissionHeld = true;
        });
        if (held.kind !== "updated") return holdSubmission(j, origin, g, held.kind);
      }
      if (!front(g)) {
        triggerDamageRecovery(j, sid);
        if (j) await dropJob(j, true);
        notify(j ?? key, { kind: "halted", text: err.message, tone: "warn", kept: !!j }, sid);
        return;
      }
      attachmentsHold = { origin, job: j };
      triggerDamageRecovery(j, sid);
      idleButtons();
      if (origin === "recording") setRecStopFixup(true, SELECTIVE_MAKE_LABEL);
      setFloatState(err.message, { tone: "warn" });
      refreshFloat("error");
      return;
    }
    if (err instanceof AttachmentSubmissionCancelled || err instanceof ShortRecordingCancelled) {
      if (j) {
        const held = await updateSubmission(j, access, (pending) => {
          pending.transcribeTried = false;
          if (pending.audioDamaged) pending.submissionHeld = true;
        });
        if (held.kind !== "updated") return holdSubmission(j, origin, g, held.kind);
      }
      if (!front(g)) {
        triggerDamageRecovery(j, sid);
        if (j) await dropJob(j, true);
        notify(j ?? key, { kind: "halted", text: err.message, tone: "warn", kept: !!j }, sid);
        return;
      }
      attachmentsHold = { origin, job: j };
      triggerDamageRecovery(j, sid);
      idleButtons();
      if (origin === "recording") setRecStopFixup(true, SELECTIVE_MAKE_LABEL);
      setFloatState(err.message, { tone: "warn" });
      refreshFloat("error");
      return;
    }
    if (!front(g)) { await quietEnd({ kind: "halted", tone: "danger", kept: false, text: `회의록 작업을 시작하지 못했습니다: ${errMsg(err)}` }); return; }
    triggerDamageRecovery(j, sid);
    await dropJob(j, !!j?.audioDamaged || !!j?.submissionHeld);
    idleButtons();
    if ((err as ApiErr)?.status === 422) {
      setFloatState(`너무 짧은 녹음입니다: ${errMsg(err)}`, { tone: "warn" });
    } else {
      setFloatState(`작업을 시작하지 못했습니다: ${errMsg(err)}`, { tone: "danger" });
    }
    refreshFloat("error");
    return;
  }
  }
  if (j?.submissionHeld) {
    const saved = await updateSubmission(j, access, (pending) => { delete pending.submissionHeld; });
    if (saved.kind !== "updated") return holdSubmission(j, origin, g, saved.kind);
  }
  if (savedOnly) {
    const saved = j?.native?.unpressed ? "앱이 녹음을 끝내 저장했습니다." : "녹음을 저장했습니다.";
    const text = `${saved} 회의록은 만들지 않았습니다. 목록에서 이 회의를 열어 만들 수 있습니다.${opts?.chunkNote ?? ""}`;
    releaseDock(j);
    triggerDamageRecovery(j, sid);
    await dropJob(j, !!j?.audioDamaged);
    if (!front(g)) endInNotice(j ?? key, { kind: "done", text }, sid);
    else {
      idleButtons();
      if (opts?.short && j) showShortGate(j.elapsedSec, text, opts.chunkDetail);
      else {
        if (origin === "short") hideShortGate();
        setFloatState(text, { detail: opts?.chunkDetail });
        refreshFloat("idle");
      }
      void reg.past?.refreshSessions(true);
    }
    return;
  }
  if (!front(g)) {
    await quietEnd({ kind: "done", text: "회의록을 만들기 시작했습니다. 회의를 열어 확인하세요." });
    if (accepted?.job_id) void pollJob(accepted.job_id, -1);
    return;
  }
  const acceptedSelection = j
    ? j.origin === "upload" && pendingUploadFile === j.file
    : origin === "upload" && flowStore.get().uploadDateLocked;
  if (acceptedSelection) {
    pendingUploadFile = null;
    flowStore.set({ fileName: null, selectedFile: null, uploadDate: "", uploadDateLocked: false });
  }
  const keepAudio = !!j?.audioDamaged;
  releaseDock(j);
  triggerDamageRecovery(j, sid);
  await dropJob(j, keepAudio);
  if (!front(g)) {
    endInNotice(j ?? key, { kind: "done", text: "회의록을 만들기 시작했습니다. 회의를 열어 확인하세요." }, sid);
    if (accepted?.job_id) void pollJob(accepted.job_id, -1);
    return;
  }
  idleButtons();
  attachmentsHold = null;
  setRecStopFixup(false);
  if (origin === "short") hideShortGate();
  if (!accepted?.job_id) {
    flowStore.set({ jobActive: false });
    await reg.past?.refreshSessions(true);
    if (!front(g)) return;
    if (sid) showMeeting(sid);
    if (accepted?.done) {
      refreshFloat("done");
    } else {
      setFloatState("이 회의는 이미 접수됐습니다. 목록에서 이 회의를 열어 결과를 확인하세요.");
      refreshFloat("idle");
    }
    return;
  }
  flowStore.set({ jobActive: true, jobStartedAt: Date.now() });
  refreshFloat("working");
  if (sid) showMeeting(sid);
  await pollJob(accepted.job_id, g);
}

/** 앞서 보낸 전사 요청이 이미 받아졌는지(응답만 못 받은 경우) 서버에 묻는다.
 *  진행 중이면 { job_id }, 이미 끝났으면 { done: 회의록이 있는지 }, 받아진 적 없으면 null. */
async function findStartedJob(sid: string): Promise<{ job_id?: string; done?: boolean; phase?: string } | null> {
  const rec = await getJSON(`/api/meetings/recovery/status?session_id=${encodeURIComponent(sid)}&version=current`);
  if (rec?.reason_code === "active_job" && typeof rec.job_id === "string" && rec.job_id) {
    return { job_id: rec.job_id, phase: typeof rec.phase === "string" ? rec.phase : undefined };
  }
  const data = await getJSON(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
  const s = data?.session as { transcribe_status?: string; minutes_current_version?: number } | undefined;
  if ((s?.transcribe_status && s.transcribe_status !== "idle") || s?.minutes_current_version) {
    return { done: !!s?.minutes_current_version, phase: s.transcribe_status };
  }
  return null;
}

/* ---------------- 작업 진행 조회(옛 화면의 pollJob·applyStageToFloat) ---------------- */

interface JobShape {
  stage?: string;
  phase?: string;
  session_id?: string;
  error?: string;
  created_at?: string;
  queue_lane?: string;
  queue_position?: number;
  queue_depth?: number;
  queue_ahead?: number | null;
  queue_running?: boolean | null;
  stages?: { stage?: string; at?: string }[];
  request?: { kind?: string; operation?: string; first_transcript?: boolean; base_version?: number } | null;
  result?: {
    minutes_version?: number;
    minutes_current_version?: number;
    questions?: unknown[];
    transcribe_progress?: { done?: number; total?: number };
    progress_text?: string;
  };
}

/** 작업마다 하나만 따라간다. 뒤에서 따라가던 작업을 도크가 넘겨받으면 번호만 바꾼다. */
interface PollEntry {
  g: number;
  done: Promise<void>;
  /** 마지막으로 받은 단계·진행. 회의를 다시 열어 같은 작업에 붙으면 다음 확인을 기다리지 않고 바로 보인다. */
  last?: { sid: string | null; stage: string; info: WorkInfo };
  /** 지금 기다리는 확인 간격을 끊고 바로 다시 묻는다. */
  kick?: () => void;
}
const polls = new Map<string, PollEntry>();
/** 이만큼 지나도 안 끝나면 따라가기를 멈춘다(서버 쪽 작업은 계속된다). */
const POLL_GIVE_UP_MS = 6 * 60 * 60 * 1000;
/** 확인 간격: 첫 확인은 바로(답변·수정 요청 직후 도크·머리글이 곧 바뀌게), 2분까지 2초, 10분까지 5초, 그 뒤 10초.
 *  짧은 작업은 빨리 보이고 긴 작업은 서버를 덜 부른다. */
const pollDelay = (i: number) => (i === 0 ? 500 : i < 60 ? 2000 : i < 150 ? 5000 : 10000);

/** 작업 진행을 끝날 때까지 따라간다. g는 도크 번호 — 녹음 중에 시작됐거나 새 녹음·올리기가 도크를 가져가면
 *  도크는 건드리지 않고 작업공간 단계·회의 목록만 새로 고친다(-1 = 처음부터 뒤에서).
 *  예전에는 2초×240회(8분)에서 멈춰, 그보다 긴 음성 정리·작성에서는 진행 표시가 굳었다. */
export function pollJob(jobId: string, g = flowStore.get().isRecording ? -1 : dockGen): Promise<void> {
  const cur = polls.get(jobId);
  if (cur) {
    if (cur.g === -1 && g !== -1) cur.g = g;
    // 목록에 나갔다 돌아와 같은 작업에 다시 붙었다: 늘어난 간격(최대 10초)을 기다리지 않는다.
    const last = cur.last;
    const ws = reg.wsPast;
    try {
      if (last && ws && (!last.sid || ws.sid() === last.sid)) ws.onStageChange(last.stage, last.info);
    } catch { /* 작업공간 미탑재 시 무시 */ }
    cur.kick?.();
    return cur.done;
  }
  const entry: PollEntry = { g, done: Promise.resolve() };
  entry.done = followJob(jobId, entry).finally(() => polls.delete(jobId));
  polls.set(jobId, entry);
  return entry.done;
}

async function followJob(jobId: string, entry: PollEntry): Promise<void> {
  const began = Date.now();
  for (let i = 0; Date.now() - began < POLL_GIVE_UP_MS; i++) {
    await new Promise<void>((resolve) => {
      const timer = sleepTimers(resolve, pollDelay(i));
      entry.kick = () => { clearSleepTimer(timer); resolve(); };
    });
    entry.kick = undefined;
    const g = entry.g;
    let payload: { job?: JobShape; session?: { session_id?: string }; now?: string } | null = null;
    try {
      payload = await untilSent(
        () => getJSON(`/api/meetings/job?job_id=${encodeURIComponent(jobId)}`),
        (err) => {
          if (err === null || !front(g)) return;
          setFloatState("연결이 끊겨 진행 상황을 확인하지 못하고 있습니다. 회의록은 서버에서 계속 만들어집니다.");
        },
      );
    } catch (err: unknown) {
      if (!front(g)) return;
      setFloatState(`상태를 묻지 못했습니다: ${errMsg(err)}`, { tone: "danger" });
      flowStore.set({ jobActive: false });
      refreshFloat("error");
      return;
    }
    const job = payload?.job ?? {};
    const stage = job.stage ?? "queued";
    // 취소가 막 성공했는데 취소 전에 받은 늦은 "일하는 중" 응답이면 이번 확인은 건너뛴다(다음 확인이 cancelled를 본다).
    if (cancelGuard.shouldIgnoreStage(stage)) continue;
    const info: WorkInfo = workInfo(job, payload?.now, Date.now());
    const jobSid = job.session_id ?? payload?.session?.session_id ?? null;
    const operation = job.request?.operation;
    const firstTranscript = !!job.request?.first_transcript;
    const rebuild = !firstTranscript && (operation === "transcript_only" || operation === "author_only") ? operation : undefined;
    if (rebuild && jobSid && !currentRebuildJob(jobSid, jobId)) return;
    entry.last = { sid: jobSid, stage, info };
    // 줄 서 있는 동안 순번이 바뀌므로 목록 행·머리글에도 바로 반영한다 (#187).
    // 세션 단계는 그대로라 이 값이 없으면 순번 표시가 굳는다.
    // 끝난 작업에는 순번이 없으므로 그때는 손대지 않는다(찍힌 순번을 지우지 않게).
    if (job.queue_lane != null || job.queue_position != null || job.queue_depth != null
      || job.queue_ahead != null || job.queue_running != null) {
      applyJobQueue(jobSid, {
        job_id: jobId, phase: job.phase, stage,
        lane: job.queue_lane,
        position: job.queue_position ?? null,
        depth: job.queue_depth ?? null,
        ahead: job.queue_ahead ?? null,
        running: job.queue_running ?? null,
      });
    }
    if (front(g)) {
      const queued = stage === "queued"
        ? queueText({ lane: job.queue_lane, position: job.queue_position, depth: job.queue_depth, ahead: job.queue_ahead, running: job.queue_running })
        : "";
      flowStore.set({
        stage, stageText: queued || (firstTranscript && stage === "transcript_completed" ? "녹취록을 만들었습니다" : STAGE_META[stage]?.text ?? "진행 중"), jobStartedAt: info.startedAt,
        jobProgress: stage === "running" ? info.progress : null,
      });
      applyStageToFloat(stage, job);
      // 답변을 보내 다시 일하기 시작하면 도크도 「답변하기」에서 진행 중으로 바꾼다.
      if (WORKING_STAGES.has(stage) && flowStore.get().mode === "need-answer") {
        flowStore.set({ jobActive: true });
        refreshFloat("working");
      }
    }
    if (rebuild !== "transcript_only" || stage === "transcript_completed") {
      notifyJobStage(jobId, stage, () => { window.focus(); if (jobSid) void reg.past?.openDetail(jobSid); }, firstTranscript, jobSid ?? undefined);
    }
    const ws = reg.wsPast;
    try {
      if (ws && (!jobSid || ws.sid() === jobSid)) ws.onStageChange(stage, info);
    } catch { /* 작업공간 미탑재 시 무시 */ }
    if (stage === "awaiting_answer") {
      if (jobSid) void finishRebuild(jobSid, jobId, rebuild, stage, "");
      await reg.past?.refreshSessions(true);
      // 끝난 회의록·질문이 열린 회의 노트에 바로 보이게, 같은 회의가 열려 있을 때만 문서를 새로 읽는다.
      try {
        if (ws && (!jobSid || ws.sid() === jobSid)) await ws.refreshDoc();
      } catch { /* 문서 새로고침 실패는 다음 열기에 맡긴다 */ }
      if (front(g)) {
        idleButtons();
        refreshFloat("need-answer");
      }
      return;
    }
    if (TERMINAL_STAGES.has(stage)) {
      if (jobSid) void finishRebuild(jobSid, jobId, rebuild, stage, job.error ?? "");
      await reg.past?.refreshSessions(true);
      if (jobSid && stage === "review_pending" && job.request?.kind !== "review_only" && rebuild !== "transcript_only") {
        const detail = pastStore.get().sessions.find((row) => row.session_id === jobSid)?.title
          || liveStore.get().sessions[jobSid]?.title || "제목 없는 회의";
        toast("회의록 작성 완료", "meeting", { sid: jobSid, detail, open: () => { void reg.past?.openDetail(jobSid); } });
      }
      const doneRes = job.result ?? {};
      if (job.request?.kind !== "review_only" && (doneRes.minutes_version || doneRes.minutes_current_version
        || stage === "review_pending" || stage === "validation_failed")) {
        try {
          if (ws && (!jobSid || ws.sid() === jobSid)) await ws.refreshDoc();
        } catch { /* 문서 새로고침 실패는 다음 열기에 맡긴다 */ }
      }
      if (!front(g)) return;
      flowStore.set({ jobActive: false });
      const res = job.result ?? {};
      if (res.minutes_version || stage === "review_pending" || stage === "validation_failed") {
        refreshFloat("done");
      } else if (stage === "transcript_low") {
        // 전사 분량 미달로 작성 전에 멈췄다. 회의 화면의 안내에서 고른다.
        setFloatState("전사 분량이 적어 작성 전에 멈췄습니다. 회의 화면의 안내에서 그대로 작성하거나 다시 전사하세요.", { tone: "warn" });
        refreshFloat("need-answer");
      } else if (stage === "failed" || stage === "unclear_retry_needed") {
        let detail = "";
        try {
          const rec = await getJSON(
            `/api/meetings/recovery/status?session_id=${encodeURIComponent(jobSid ?? flowStore.get().recordingSid ?? "")}&version=current`,
          );
          if (rec?.action_detail) detail = ` ${cleanUserError(rec.action_detail as string)}`;
        } catch { /* 분류 조회 실패분은 기존 표시 유지 */ }
        if (!detail && job.error) detail = ` · 사유: ${cleanUserError(job.error)}`;
        if (!front(g)) return;
        const next = " 목록에서 이 회의를 열어 다시 시도하세요.";
        setFloatState(`${STAGE_META[stage]?.text ?? "상태 확인 필요"}: 작업이 끝나지 못했습니다.${detail}${next}`, { tone: "danger" });
        refreshFloat("error");
      } else {
        refreshFloat("idle");
      }
      return;
    }
  }
  if (front(entry.g)) setFloatState("6시간 넘게 끝나지 않아 진행 확인을 멈췄습니다. 목록에서 이 회의를 열어 결과를 확인하세요.");
  await reg.past?.refreshSessions(true);
}

export function applyStageToFloat(stage: string, job: JobShape) {
  const meta = STAGE_META[stage] ?? { text: "진행 중입니다.", ring: "spin" as const, tone: null };
  let text = meta.text;
  const queued = stage === "queued"
    ? queueText({ lane: job?.queue_lane, position: job?.queue_position, depth: job?.queue_depth, ahead: job?.queue_ahead, running: job?.queue_running })
    : "";
  if (queued) text = queued;
  const progress = job?.result?.transcribe_progress;
  let ringMode: "spin" | "fill" | null = meta.ring;
  let fillRatio: number | undefined;
  if (stage === "running" && progress && Number(progress.total) > 0) {
    ringMode = "fill";
    fillRatio = Number(progress.done || 0) / Number(progress.total);
    text = `전사 중 · ${progress.done}/${progress.total} 구간`;
  }
  if (stage === "awaiting_answer") {
    const res = job?.result ?? {};
    const n = Array.isArray(res.questions) ? res.questions.length : 0;
    const v = res.minutes_version ?? res.minutes_current_version ?? null;
    if (typeof v === "number" && v) {
      text = `v${v} 작성 완료 · 확인 질문 ${n}건`;
    } else {
      text = n > 0 ? `확인 질문 ${n}건` : "확인 질문이 있습니다";
    }
  }
  if (job?.error) text += ` · 사유: ${cleanUserError(job.error)}`;
  const progressText = job?.result?.progress_text;
  if (progressText) text += ` · ${cleanNoticeText(progressText)}`;
  flowStore.set({ stageText: text });
  setFloatState(text, { ring: ringMode, tone: meta.tone, ratio: fillRatio });
}

/* ---------------- 복구·넘겨받기(옛 화면의 recoverAfterReload 중 새 회의 부분·retryDetail 후반) ---------------- */

async function fetchSession(sid: string): Promise<Record<string, unknown> | null> {
  try {
    const data = await getJSON(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
    return (data?.session as Record<string, unknown>) ?? null;
  } catch {
    return null;
  }
}

async function replayRecordingChunks(j: OutJob, l: Lane, g: number): Promise<void> {
  const key = j.cloudStart || j.deviceStart ? j.key : j.sid;
  if (!key || j.cloudSealed) return;
  if (j.deviceStart) l.target = () => bindDeviceRecording(j);
  const left = (await outbox.chunks(key)).toSorted((a, b) => a.seq - b.seq);
  const top = left.reduce((max, c) => Number.isSafeInteger(c.seq) ? Math.max(max, c.seq + 1) : max, 0);
  if (top > j.produced) {
    j.produced = top;
    await saveJob(j);
  }
  if (j.step !== "chunks" && j.step !== "discard" && !(j.remoteFinishAt && j.step === "stop")) return;
  if (j.remoteFinishAt && j.step === "stop") j.step = "chunks";
  l.finishAt = j.remoteFinishAt;
  if (j.cloudStart) l.flush = true;
  const rest = pendingByLane.get(key) ?? new Set<number>();
  const sid = j.sid;
  const received = !j.cloudStart && j.devicePrincipal && sid
    ? await untilSent(() => {
      if (navigator.onLine === false) throw new TypeError("offline");
      return deviceReceipts(sid);
    }, waitNote("녹음", g, j.key, () => sid)).catch(() => null) : null;
  for (const c of left) {
    if (received?.receipts && await matchingReceipt(c, received.receipts[String(c.seq)])) {
      rest.delete(c.seq);
      continue;
    }
    l.queue.push({ ...c, saved: Promise.resolve() });
    rest.add(c.seq);
  }
  producedByLane.set(key, Math.max(producedByLane.get(key) ?? 0, j.produced));
  pendingByLane.set(key, rest);
  if (front(g)) ownPending(key);
  pumpLane(key, l);
}

/** 이 기기에 남은 보관 작업(창이 닫혀 멈춘 녹음·올리기)을 이어 보낸다. g = 쥔 도크 번호(-1 = 뒤에서). */
async function resumeJob(saved: OutJob, g: number): Promise<void> {
  if (inFlight(saved.key) || (saved.remoteFinishAt && damageRecovering.has(saved.key))) return;
  resuming.add(saved.key);
  try {
    const run = async (j: OutJob) => {
      if (j.native && j.step === "recording") {
        const bridge = getNativeBridge();
        await bridge?.syncAccount();
        if ((await bridge?.claimRecording(j.key))?.state === "recording") return;
      }
      if (j.step === "kept") {
        notify(j, { kind: "kept-parts" });
        return;
      }
      await numberMainVersionNote();
      if (j.devicePrincipal && j.step !== "discard") notify(j, { kind: "retained" });
      if (j.remoteFinishHeld) {
        await finishJob(j, g);
        return;
      }
      if (j.remoteFinishAt && j.audioDamaged && j.step === "stop") {
        void recoverDamagedAudio(j);
        return;
      }
      if (!j.cloudSealed) await refreshJobFinish(j);
      if (j.cloudStart && !j.cloudSealed) {
        try {
          const send = jobSender(j, (fn) => untilSent(fn, waitNote("녹음", g, j.key, () => j.sid)));
          const status = await send("GET", j.key);
          if (typeof status.failure === "string" && status.failure) throw new ApiError(status.failure, 422, {});
          if (typeof status.session_id === "string") j.sid = status.session_id;
          if (status.sealed === true || status.done === true) { j.cloudSealed = true; await saveJob(j); }
          if (!j.backupOf) await refreshJobFinish(j);
        } catch (err) {
          notify(j, { kind: "cloud-refused", reason: errMsg(err) });
          await dropJob(j, true);
          return;
        }
      }
      if (j.sid && front(g) && j.step !== "discard") rememberRecording(j.sid);
      if (front(g) && j.step !== "transcribe" && j.step !== "discard") {
        holdDock(j, j.sid ?? handedOf(j));
        followDevice();
      }
      if (j.step === "recording" && !j.cloudSealed) {
        const rec = recSetupValues();
        const route = j.cloudStart ? "seal" : "stop";
        const local = j.noteKey === "local";
        const into = j.sid ?? handedOf(j);
        const carry = j.backupOf ? null : local ? carryRecordingNote(route, j.key) : await carryNote(route, into);
        holdLeftMemo(j, carry?.leftMemo);
        Object.assign(j, j.backupOf ? { step: "chunks", interrupted: true, stopBody: {} } : {
          step: "chunks", interrupted: true,
          stopBody: { audience: rec.audience, ...carry?.body },
          extraPaths: rec.extraPaths, attachments: attachSnapshot(),
        });
        const saved = await saveJob(j) !== undefined;
        if (saved || !local) carry?.accepted(local ? null : into);
        if (saved && local) await showOthers();
      }
      if (j.deviceStart && !j.sid && j.step !== "discard") {
        const wait = waitNote("녹음", g, j.key, () => j.sid);
        try { await untilSent(() => bindDeviceRecording(j), wait); }
        catch { await finishJob(j, g); return; }
      }
      const laneKey = j.cloudStart || j.deviceStart ? j.key : j.sid;
      if (laneKey && !j.cloudSealed && !j.native) await replayRecordingChunks(j, j.cloudStart ? cloudLane(j) : lane(laneKey), g);
      if (!front(g)) {
        notify(j, { kind: "sending" });
      } else {
        if (j.attachments.length > 0 && attachStore.get().items.length === 0) {
          attachStore.set({ items: j.attachments.map((a) => ({
            id: a.id, file: a.blob instanceof File ? a.blob : new File([a.blob], a.name),
            recordingSid: j.origin === "recording" ? j.sid ?? j.key : undefined,
            status: a.attachmentId ? "done" as const : "pending" as const, error: "", attachmentId: a.attachmentId,
          })) });
        }
        if (j.step === "discard") {
          setFloatState("취소한 녹음을 휴지통으로 옮기는 중입니다.", { ring: "spin" });
          refreshFloat("idle");
        } else {
          flowStore.set({ audioSource: j.origin === "upload" ? "upload" : "recording" });
          setFloatState(j.origin === "upload" ? "이전에 올리던 파일을 이어서 보냅니다." : "이전 녹음을 이어서 보냅니다.", { ring: "spin" });
          refreshFloat("uploading");
        }
      }
      await finishJob(j, g, undefined, false, true);
    };
    if (navigator.locks) {
      // 막 닫힌 창이 아직 잠금을 쥐고 있을 수 있어 기다린다. 받은 뒤에는 보관이 남아 있을 때만 그 최신본으로 잇는다
      // (다른 창이 쥐고 끝냈으면 보관이 지워져 있다).
      await new Promise<void>((resolve, reject) => {
        navigator.locks.request(`enp-outbox:${saved.key}`, async () => {
          const cur = (await outbox.jobs()).find(x => x.key === saved.key && sameRecoveryOwner(saved, x));
          if (cur) await run(cur);
          resolve();
          await damageRecovering.get(saved.key);
        }).catch(reject);
      });
    } else if (saved.step !== "recording" || Date.now() - saved.updatedAt > 60000) {
      await run(saved);
    } else {
      // Another window may still be recording; look again once its last write is stale, so the recording is sealed either way.
      window.setTimeout(async () => {
        const cur = (await outbox.jobs()).find((x) => x.key === saved.key);
        if (cur && job?.key !== cur.key) await resumeJob(cur, -1);
      }, 61000 - (Date.now() - saved.updatedAt));
    }
  } finally {
    resuming.delete(saved.key);
  }
}

export function resumeDeviceJobs(): void {
  if (navigator.onLine === false) return;
  void outbox.jobs().then((jobs) => {
    for (const saved of jobs) {
      const notice = deviceNotices.get().items[saved.key]?.state;
      const retry = saved.submissionHeld && saved.step === "transcribe" && (
        (notice?.kind === "halted" && notice.retry) || (pendingReceiptFor(saved) && attachmentsHold?.job?.key !== saved.key)
      );
      if ((saved.devicePrincipal || saved.native) && !saved.remoteFinishHeld && (!saved.audioDamaged || retry)) void resumeJob(saved, -1);
    }
  });
}

export async function recoverLast(skipLast = false): Promise<void> {
  await numberMainVersionNote();
  await showOthers();
  const saved = (await outbox.jobs()).filter((j) => !inFlight(j.key));
  for (const j of saved) if (j.step === "kept") notify(j, { kind: "kept-parts" });
  const pending = saved.filter((j) => j.step !== "kept").sort((a, b) =>
    Number(b.step === "recording") - Number(a.step === "recording") || a.updatedAt - b.updatedAt);
  if (pending.length > 0) {
    // 첫 작업만 도크에 보이고 나머지는 뒤에서 함께 보낸다. 어느 쪽도 새 녹음을 막지 않는다.
    takeDock();
    const g = dockGen;
    await Promise.all(pending.map((j, i) => resumeJob(j, i === 0 ? g : -1)));
    return;
  }
  let last: string | null = null;
  try { last = localStorage.getItem(LAST_KEY); } catch { last = null; }
  if (!last) return;
  // 해시로 다른 회의를 열었으면 그 회의를 둔다. 이 기기가 맡은 바로 그 회의를 열었으면 진행을 다시 따라간다.
  if (skipLast && location.hash !== `#past-${encodeURIComponent(last)}`) return;
  rememberRecording(last);
  try {
    const s = await fetchSession(last);
    if (!s) return;
    if (s.status === "recording") {
      setFloatState("이전에 녹음 중이던 회의가 있습니다. 새 녹음을 시작하면 새로 접수됩니다. 마이크 녹음은 자동 복구되지 않습니다.");
      refreshFloat("idle");
      return;
    }
    const rec = await getJSON(`/api/meetings/recovery/status?session_id=${encodeURIComponent(last)}&version=current`).catch(() => null);
    if (typeof rec?.job_id === "string" && rec.job_id && rec.reason_code === "active_job") {
      if (rec.phase === "awaiting_answer") {
        showMeeting(last); refreshFloat("need-answer");
      } else {
        adoptJob(last, rec.job_id);
      }
      return;
    }
    if (s.minutes_current_version || s.review_stage) {
      if (!skipLast) refreshFloat("done");  // 그 회의 노트가 이미 열려 있으면 결과가 거기 있다
    } else if (s.status === "completed") {
      setFloatState("녹음은 끝났으나 회의록이 없습니다. 목록에서 이 회의를 열어 다시 만들 수 있습니다.");
    }
  } catch { /* 복구 실패는 목록 상태로 둔다 */ }
}

/** 작업을 넘겨받는다: 목록에서 고른 회의의 "다시 작성"(옛 화면의 retryDetail), 새로 고침 뒤 복구, 클라우드 접수.
 *  진행은 그 회의 노트에서 보인다. 녹음 중이면 도크·녹음 세션을 가져가지 않고 진행만 따라간다. */
export function adoptJob(sid: string, jobId: string, show = true) {
  if (flowStore.get().isRecording) {
    void pollJob(jobId, -1);
    return;
  }
  takeDock();
  rememberRecording(sid);
  if (show) showMeeting(sid);
  refreshFloat("working");
  flowStore.set({ jobActive: true, jobStartedAt: null });
  void pollJob(jobId);
}

reg.flow = { newMeeting: () => newMeeting(), openDevice, device, clock, pollJob: (jobId, background) => pollJob(jobId, background ? -1 : undefined), adoptJob, recoverLast };
