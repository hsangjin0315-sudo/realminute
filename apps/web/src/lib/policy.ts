// 진행 단계·상태 표시 규칙. 옛 화면의 표시 규칙을 옮겼다.
// 판정 정본은 서버이고, 여기는 서버가 준 값을 사람 말로 바꾸기만 한다.
import type { Bucket, Session } from "../types.ts";
import type { Tone } from "../ui/status.tsx";
import { fmtKoDuration, fmtShort } from "./format.ts";
import { formatMeetingWhen } from "./when-format.ts";

export const TERMINAL_STAGES = new Set<string>([
  "review_pending", "validation_failed", "failed", "unclear_retry_needed",
  "author_skipped", "simulated", "cancelled", "transcript_low", "transcript_completed",
]);

/** 작업공간 "작업 취소" 버튼이 보이는 단계. 보류(transcript_low)도 여기서 풀 수 있다. */
export const CANCELLABLE_STAGES = new Set<string>(["queued", "running", "transcribed", "authoring", "awaiting_answer", "transcript_low"]);

/** 도크 상태 표. ring=진행 링 종류, tone=상태 점 색. */
export const STAGE_META: Record<string, { text: string; ring: "spin" | null; tone: Tone | null }> = {
  queued: { text: "접수됨 · 순서 대기", ring: "spin", tone: null },
  running: { text: "전사 중", ring: "spin", tone: null },
  transcribed: { text: "회의록 작성·검토 중", ring: "spin", tone: null },
  authoring: { text: "회의록 작성·검토 중", ring: "spin", tone: null },
  awaiting_answer: { text: "확인 질문", ring: null, tone: "warn" },
  transcript_low: { text: "전사 분량 확인 필요", ring: null, tone: "warn" },
  transcript_completed: { text: "녹취록을 만들었습니다", ring: null, tone: "brand" },
  review_pending: { text: "작성 완료", ring: null, tone: "brand" },
  validation_failed: { text: "작성됐으나 양식 확인 필요", ring: null, tone: "warn" },
  failed: { text: "문제 발생", ring: null, tone: "danger" },
  unclear_retry_needed: { text: "중단 후 확인 필요", ring: null, tone: "danger" },
  author_skipped: { text: "작성 대기 중", ring: null, tone: null },
  simulated: { text: "미리보기 완료", ring: null, tone: null },
  cancelled: { text: "취소됨", ring: null, tone: null },
};

/** 작업이 일하고 있는 단계. 진행 카드·경과 시간·대화 진행 줄을 이때만 보인다. */
export const WORKING_STAGES = new Set<string>(["queued", "running", "transcribed", "authoring"]);

/** 지금 진행의 종류와 시작 시각. 화면이 "언제부터 무엇을 하는 중인지"를 보이는 데 쓴다. */
export interface WorkInfo {
  /** 이번 진행이 시작된 시각(이 기기 시계 기준 ms). 모르면 null. */
  startedAt: number | null;
  /** new = 처음 작성(또는 다시 작성), answer = 확인 질문 답변 반영, revise = 수정 요청 반영. */
  kind: "new" | "answer" | "revise" | "transcript" | "author";
  progress: { done: number; total: number } | null;
  text: string;
  reviewVersion?: number;
}

/** workInfo가 읽는 잡 기록 필드(/api/meetings/job의 job). */
interface WorkJob {
  created_at?: string;
  stages?: { stage?: string; at?: string }[];
  request?: { kind?: string; operation?: string; first_transcript?: boolean; base_version?: number } | null;
  result?: { transcribe_progress?: { done?: number; total?: number }; progress_text?: string } | null;
}

/** 서버 시각 문자열(현지 시각, 시간대 없음)을 같은 기준의 ms로. 소수점 6자리는 3자리로 자른다. */
const serverMs = (iso: string | undefined) => (iso ? Date.parse(iso.replace(/(\.\d{3})\d+/, "$1")) : NaN);

/** 잡 기록에서 진행 정보를 뽑는다. serverNow는 같은 응답의 서버 현재 시각, clientNow는 받은 순간의 이 기기 시각이다.
 *  두 서버 시각의 차이만 쓰므로 기기 시계가 틀리거나 시간대가 달라도 경과 시간이 맞다. */
export function workInfo(job: WorkJob | null | undefined, serverNow: string | undefined, clientNow: number): WorkInfo {
  const stages = Array.isArray(job?.stages) ? job.stages : [];
  let lastWait = -1;
  stages.forEach((s, i) => { if (s?.stage === "awaiting_answer") lastWait = i; });
  const from = lastWait >= 0 ? stages[lastWait + 1] : stages[0];
  const at = serverMs(from?.at ?? (lastWait < 0 ? job?.created_at : undefined));
  const now = serverMs(serverNow);
  const startedAt = Number.isNaN(at) ? null : Number.isNaN(now) ? at : clientNow - Math.max(0, now - at);
  const prog = job?.result?.transcribe_progress;
  const operation = job?.request?.operation;
  const kind = operation === "transcript_only" ? "transcript"
    : job?.request?.kind === "revise" ? "revise"
    : lastWait >= 0 ? "answer"
    : operation === "author_only" ? "author" : "new";
  return {
    startedAt,
    ...(job?.request?.kind === "review_only" && typeof job.request.base_version === "number"
      ? { reviewVersion: job.request.base_version } : {}),
    kind,
    progress: prog && Number(prog.total) > 0 ? { done: Number(prog.done) || 0, total: Number(prog.total) } : null,
    text: typeof job?.result?.progress_text === "string" ? job.result.progress_text : "",
  };
}

/** 진행 카드·대화 진행 줄의 한 줄 제목. */
export function workTitle(kind: WorkInfo["kind"], hasDoc: boolean): string {
  if (kind === "transcript") return "녹취록을 다시 전사하는 중입니다";
  if (kind === "author") return "회의록을 다시 작성하는 중입니다";
  if (kind === "revise") return "수정 요청을 반영하는 중입니다";
  if (kind === "answer") return hasDoc ? "답변을 반영해 회의록을 고치는 중입니다" : "답변을 반영해 회의록을 쓰는 중입니다";
  return hasDoc ? "새 판본을 만드는 중입니다" : "회의록을 만드는 중입니다";
}

/** 지금 단계에서 일어나는 일(사람 말). */
export function workNow(stage: string): string {
  switch (stage) {
    case "queued": return "접수됐습니다. 앞선 작업이 끝나면 바로 시작합니다.";
    case "running": return "녹음을 글로 옮기는 중입니다(전사).";
    default: return "회의록을 쓰고 검토하는 중입니다.";
  }
}

/** Transfer precedes a queued transcription; only a successful result reaches completion. */
export function audioStepIndex(stage: string): number {
  switch (stage) {
    case "uploading": return 0;
    case "queued": case "running": case "transcript_low": return 1;
    case "transcribed": case "authoring": case "awaiting_answer": case "validation_failed": return 2;
    case "review_pending": case "done": return 3;
    default: return -1;
  }
}

export const STATUS_TEXT: Record<string, string> = {
  active: "진행 중",
  awaiting: "답변 필요",
  done: "작성 완료",
  failed: "문제 발생",
  deleted: "삭제됨",
};

export const BUCKET_TONE: Record<string, Tone> = {
  active: "progress",
  awaiting: "warn",
  done: "brand",
  failed: "danger",
  deleted: "neutral",
};

export const LANG_LABEL: Record<string, string> = { ko: "한국어" };

export function bucketOf(s: Session | null | undefined): Bucket {
  return s?.status_bucket ?? (s?.status === "deleted" ? "deleted" : "active");
}

/** 대기 위치(서버 SingleJobRunner.queue_info). 화면은 사람 말로만 바꾼다. */
export interface QueueInfo {
  lane?: string;
  /** 1부터(대기 줄 순서). 0·없음은 실행 중이거나 끝남. */
  position?: number | null;
  /** 같은 차선 대기자 수. */
  depth?: number | null;
  /** 앞선 작업 수(실행 중인 것 포함). 서버가 주면 그대로 쓴다. */
  ahead?: number | null;
  /** 차선에서 실제로 실행 중인 작업이 있는지. */
  running?: boolean | null;
  /** 붙어 온 실행 중 작업의 단계(서버 job stage). 세션 단계보다 먼저 바뀐다. */
  stage?: string;
}

const LANE_LABEL: Record<string, string> = { transcribe: "전사", author: "작성", publish: "반영" };

/** 이 작업보다 앞선 작업 수: (순번 − 1) + 차선에서 실행 중인 것 1건. */
export function queueAhead(q: QueueInfo | null | undefined): number {
  const pos = typeof q?.position === "number" ? q.position : 0;
  if (!pos || pos < 1) return 0;
  if (typeof q?.ahead === "number" && q.ahead >= 0) return q.ahead;
  return pos - 1 + (q?.running ? 1 : 0);
}

/** 대기 중이면 "대기 2번째 · 앞: 전사 1건"(앞선 작업이 없으면 "대기 1번째"), 아니면 "". */
export function queueText(q: QueueInfo | null | undefined): string {
  const pos = typeof q?.position === "number" ? q.position : 0;
  if (!pos || pos < 1) return "";
  const ahead = queueAhead(q);
  if (ahead < 1) return `대기 ${pos}번째`;
  const label = LANE_LABEL[q?.lane ?? ""] ?? "작업";
  return `대기 ${pos}번째 · 앞: ${label} ${ahead}건`;
}

/** 붙어 온 실행 중 작업 단계(서버 job stage). 세션 단계가 아직 갱신되지 않은
 *  틈(작성 진입 직후)에도 행이 진행 중으로 보인다. 줄 서 있는 동안(순번>0)은
 *  대기 표시를 두므로 실행 중(순번 없음)일 때만 쓴다. */
function runningQueueStage(s: Session | null | undefined): string {
  const q = s?.queue;
  const pos = typeof q?.position === "number" ? q.position : 0;
  if (q?.stage && (!pos || pos < 1)) return q.stage;
  return "";
}

/** 세션 단계가 idle인데 실행 중 작업이 붙어 있으면 그 단계를 쓴다.
 *  취소·실패 표시가 남은 채 새 작업이 뛰고 있어도(#571) 붙어 온
 *  일하는 단계로 행을 진행 중으로 보인다. */
function effStage(s: Session | null | undefined, stage: string): string {
  const q = runningQueueStage(s);
  if (!q) return stage;
  if (stage === "idle" || stage === "") return q;
  if ((stage === "cancelled" || stage === "failed") && WORKING_STAGES.has(q)) return q;
  return stage;
}

/** 줄을 서서 기다리는 작업이 있으면 true(순번 1부터). 이 동안에는 끝난
 *  표시(취소됨·실패·전사 실패) 대신 대기 중으로 보인다(#571). */
function queueWaiting(s: Session | null | undefined): boolean {
  const pos = typeof s?.queue?.position === "number" ? s.queue.position : 0;
  return pos >= 1;
}

/** 세션 단계가 idle인데 일하는 중 작업이 붙어 있으면 true. */
export function isQueueWorking(s: Session | null | undefined): boolean {
  return WORKING_STAGES.has(runningQueueStage(s));
}

/** Finished audio-only session: completed with nothing running (no minutes, no transcription work, review idle). */
export function badgeOf(s: Session | null | undefined): { text: string; tone: Tone } {
  // 새 회의록 작업이 줄 서 있거나 뛰고 있으면(#571) 끝난 표시와 무관하게
  // 진행 중으로 보인다. 서버는 접수 때 review_stage만 idle로 되돌리고
  // transcribe_status·status_bucket은 옛 실패·취소 그대로 둘 수 있다.
  // 단계 없는 빈 대기 자리(458 stageless)는 예전대로 둔다.
  if (s?.status_bucket !== "deleted" && s?.status !== "deleted" && (queueWaiting(s) || isQueueWorking(s))) {
    return { text: "진행 중", tone: "progress" };
  }
  if (s?.status === "recording" && s.review_stage === "cancelled") {
    return { text: "회의록 작성 취소", tone: "neutral" };
  }
  const stage = s?.review_stage ?? "idle";
  if (canFinalizeReceived(s)) return { text: "음성 확인 필요", tone: "warn" };
  if (stage === "transcript_low") return { text: "전사 확인 필요", tone: "warn" };
  if (s?.status === "completed" && stage === "cancelled" && !s.minutes_current_version && s.status_bucket !== "deleted") {
    return { text: "회의록 작성 취소", tone: "neutral" };
  }
  if (
    s?.status === "completed" &&
    !s?.minutes_current_version &&
    s?.transcribe_status !== "transcribing" &&
    s?.transcribe_status !== "failed" &&
    s?.transcribe_status !== "unclear_retry_needed" &&
    (stage === "idle" || stage === "") &&
    !isQueueWorking(s)
  ) {
    return { text: "녹음만", tone: "neutral" };
  }
  const bucket = bucketOf(s);
  return { text: STATUS_TEXT[bucket] ?? "진행 중", tone: BUCKET_TONE[bucket] ?? "neutral" };
}

/** 클라우드 녹음의 서버 도착이 이만큼 늦으면 알린다(가져오기 주기 15초의 여러 배). */
const CLOUD_LATE_SEC = 120;
/** 클라우드에 남은 1초 조각이 이만큼(1분) 쌓이면 녹음 중 표시에 밀림을 알린다. */
const RELAY_BEHIND_PARTS = 60;

export function unconfirmedRecorder(s: Session | null | undefined): string {
  if (s?.status !== "recording" || s.recording_source === "portal_recording" || s.recording_started_at) return "";
  if (s.paused || s.relay_sealed || s.recording_relay === "cloud" || s.recording_stalled || typeof s.audio_silence_sec === "number") return "";
  const time = s.last_chunk_at?.match(/T(\d{2}:\d{2})/u)?.[1];
  return time ? `기기 상태 미확인 · 마지막 음성 수신 ${time}` : "기기 상태 미확인";
}

export function describeSession(s: Session | null | undefined, shortConfirmSec = 60): string {
  const base = describeSessionBase(s, shortConfirmSec);
  const q = queueText(s?.queue);
  return q ? `${q} · ${base}` : base;
}

function describeSessionBase(s: Session | null | undefined, shortConfirmSec = 60): string {
  if (!s) return "확인 필요";
  if (s.metadata_damaged) return "정보 손상 · 복구 필요";
  const bucket = bucketOf(s);
  // 「+ 새 회의」로 만들어 녹음·파일을 기다리는 회의(#228 C).
  if (s.status === "preparing") return "준비 중";
  if (s.recording_finish_pending) return "기기별 음성 보관 확인 중";
  if (s.status === "recording") {
    const uncertain = unconfirmedRecorder(s);
    if (uncertain) return uncertain;
    if (s.paused) return "일시정지 중";
    // 클라우드 녹음: 휴대폰은 이미 마쳤는데 서버가 아직 조각을 다 받지 못했다(약 N분 분량 = 남은 1초 조각 / 60, 올림).
    const behind = s.relay_behind_parts ?? 0;
    const left = behind > 0 ? ` (약 ${Math.ceil(behind / 60)}분 분량 남음)` : "";
    if (s.relay_sealed) return `마치는 중 · 서버로 옮기는 중${left}`;
    if (behind >= RELAY_BEHIND_PARTS) return `녹음 중 · 서버로 옮기는 중 (약 ${Math.ceil(behind / 60)}분 분량 밀림)`;
    if (s.recording_stalled) return `녹음 업로드 끊김 · ${fmtKoDuration(s.audio_silence_sec ?? 0)}째`;
    // 클라우드 녹음은 가져오기가 밀리면 서버 도착이 늦을 뿐 녹음은 기기에서 계속된다.
    if (s.recording_relay === "cloud" && (s.audio_silence_sec ?? 0) >= CLOUD_LATE_SEC) {
      return `녹음 중 · 서버 도착 ${fmtKoDuration(s.audio_silence_sec ?? 0)} 늦음`;
    }
    return "녹음 중";
  }
  if (s.transcribe_status === "transcribing") return "전사 중";
  // 취소·실패 뒤 새 작업이 줄 서 있거나 뛰고 있으면(#571) 옛 전사 실패를 가린다.
  if (s.transcribe_status === "failed" && !queueWaiting(s) && !isQueueWorking(s)) return "전사 실패";
  // 재시작으로 끊긴 전사(#508): 끝난 표시가 아니라 다시 시도 안내다.
  if (s.transcribe_status === "unclear_retry_needed" && !queueWaiting(s) && !isQueueWorking(s)) {
    return s.minutes_current_version
      ? `전사 중단 · 다시 시도 (기존 판본 v${s.minutes_current_version} 보존)`
      : "전사 중단 · 다시 시도";
  }
  const stage = s.review_stage ?? "idle";
  // 작성 진입 직후 세션 단계가 아직 idle인 틈에도 붙어 온 실행 중 작업 단계로
  // 행을 진행 중으로 보인다(#458). 줄 서 있는 동안(순번>0)은 대기 표시를 둔다.
  const eff = effStage(s, stage);
  const waiting = queueWaiting(s);
  const preserved = s.minutes_current_version ? ` (기존 판본 v${s.minutes_current_version} 보존)` : "";
  if (eff === "failed" && !waiting) return `문제 발생${preserved}`;
  if (stage === "unclear_retry_needed") return `확인 필요${preserved}`;
  if (stage === "awaiting_answer") return `답변 필요${preserved}`;
  if (stage === "author_skipped") return `작성 대기${preserved}`;
  if (eff === "authoring" || eff === "transcribed") return `회의록 작성·검토 중${preserved}`;
  // 취소·실패 표시가 남은 채 새 전사 작업이 뛰는 틈(#571).
  if (eff === "queued" || eff === "running") return `전사 중${preserved}`;
  if (stage === "transcript_low") {
    return s.minutes_current_version
      ? `전사 분량 확인 필요 (기존 판본 v${s.minutes_current_version} 보존)`
      : "전사 분량 확인 필요";
  }
  if (s.minutes_current_version) return `작성 완료 (판본 v${s.minutes_current_version})`;
  if (stage === "review_pending") return "작성 완료";
  if (stage === "validation_failed") return "작성됐으나 양식 확인 필요";
  if (stage === "simulated") return "미리보기 완료";
  if (eff === "cancelled" && !waiting) return "취소됨";
  if (s.status === "completed" && !s.minutes_current_version && (s.duration_seconds ?? 0) < shortConfirmSec) {
    return `녹음만 보관 · ${fmtShort(s.duration_seconds ?? 0)}`;
  }
  if (s.status === "completed") return "녹음 완료";
  return STATUS_TEXT[bucket] ?? "상태 확인 필요";
}

/** 목록·상세의 회의일: 회의일이 없으면 생성일 + "(생성일 기준)". */
export function sessionDate(s: Session): { date: string; fromCreated: boolean } {
  const day = (s.meeting_date ?? "").slice(0, 10);
  return day ? { date: day, fromCreated: false } : { date: (s.created_at ?? "").slice(0, 10), fromCreated: true };
}

export function formatSessionWhen(s: Session, now?: Date): string {
  const { date, fromCreated } = sessionDate(s);
  const when = formatMeetingWhen({
    meetingDate: date,
    startedAt: fromCreated ? null : s.recording_started_at,
    timeZone: s.time_zone,
  }, now);
  return when && fromCreated ? `${when} (생성일 기준)` : when;
}

/** 구분: 사업 회의면 사업명(없으면 "사업"), 아니면 "운영회의". */
export function sessionKind(s: Session): string {
  return s.index?.meeting_kind === "project" ? s.project || "사업" : "운영회의";
}

/** 녹음·올린 사람의 표시 이름. 모르면 "". 계정 식별자는 화면에 내지 않는다. */
export function sessionOwner(s: Session): string {
  return (s.owner_name ?? "").trim();
}

export function recordingElapsedSec(
  startedAt: string | null | undefined,
  nowMs: number = Date.now(),
  pause?: { paused?: boolean | null; paused_since?: string | null; paused_total_sec?: number | null } | null,
): number | null {
  if (!startedAt) return null;
  const start = Date.parse(startedAt);
  if (Number.isNaN(start)) return null;
  const total = pause && typeof pause.paused_total_sec === "number" && Number.isFinite(pause.paused_total_sec) && pause.paused_total_sec > 0
    ? pause.paused_total_sec
    : 0;
  if (pause?.paused) {
    const since = pause.paused_since ? Date.parse(pause.paused_since) : NaN;
    if (!Number.isNaN(since)) return Math.max(0, Math.floor((since - start) / 1000 - total));
  }
  return Math.max(0, Math.floor((nowMs - start) / 1000 - total));
}

export function followerRecordingLabel(s: Session | null | undefined): string {
  if (!s) return "확인 필요";
  const owner = sessionOwner(s);
  const who = owner ? `${owner}님이 ` : "";
  if (s.status !== "recording") return describeSession(s);
  if (s.paused) return `${who}일시정지 중`;
  const behind = typeof s.relay_behind_parts === "number" ? s.relay_behind_parts : 0;
  const left = behind > 0 ? ` (약 ${Math.ceil(behind / 60)}분 분량 남음)` : "";
  if (s.relay_sealed) return `${who}마치는 중 · 서버로 옮기는 중${left}`;
  if (behind >= RELAY_BEHIND_PARTS) return `${who}녹음 중 · 서버로 옮기는 중 (약 ${Math.ceil(behind / 60)}분 분량 밀림)`;
  if (s.recording_stalled) return `${who}녹음 중 · 업로드 끊김 (${fmtKoDuration(s.audio_silence_sec ?? 0)}째)`;
  if (s.recording_relay === "cloud" && (s.audio_silence_sec ?? 0) >= CLOUD_LATE_SEC) {
    return `${who}녹음 중 · 서버 도착 ${fmtKoDuration(s.audio_silence_sec ?? 0)} 늦음`;
  }
  return `${who}녹음 중`;
}

export function captionPlaceholder(
  selected: Session | null | undefined,
  opts: { recordingHere: boolean; trashed: boolean },
): "ready" | "connecting" | null {
  if (!selected || opts.trashed) return null;
  if (selected.status === "completed" || selected.status === "deleted") return null;
  if (opts.recordingHere && (selected.status === "preparing" || selected.status === "recording")) return "connecting";
  if (selected.status === "preparing") return "ready";
  return null;
}

export function withoutBadgeRepeat(badge: string, describe: string): string {
  const word = badge.trim();
  if (!word) return describe;
  const prefix = describe.startsWith(`녹음 ${word} · `) ? `녹음 ${word}` : word;
  if (describe === prefix) return "";
  if (describe.startsWith(prefix)) {
    const rest = describe.slice(prefix.length).replace(/^[\s·-]+/, "");
    if (rest) return rest;
  }
  return describe;
}

export function sessionOwnerShort(s: Session): string {
  const who = sessionOwner(s);
  if (!who) return "";
  if (s.status === "preparing") return `준비 ${who}`;
  return s.recording_source === "upload" ? `올림 ${who}` : who;
}

/** 끊겨 끝난 녹음을 누가 끝냈는지 한 줄. 끝낸 사람 기록이 없으면 "". */
export function stoppedByText(s: Session): string {
  const by = s.stopped_by;
  const name = (by?.name ?? "").trim();
  if (!name && !by?.id) return "";
  if (s.stopped_by_owner) return "녹음 기기에서 음성이 끊겨 녹음한 사람이 직접 끝냈습니다.";
  return `녹음 기기와 연결이 끊겨 ${name ? `${name}님이` : "다른 사람이"} 녹음을 끝냈습니다.`;
}

/** 끊겨 끝난 녹음을 녹음 기기 없이 받은 음성으로 마무리할 수 있는가(서버 판정). */
export function canFinalizeReceived(s: Session | null | undefined): boolean {
  return s?.status === "completed" && s.finalize_received_open === true && !s.recording_finish_requested;
}

/** 녹음 기기와 연결이 끊긴 녹음(서버 판정). */
export function isStalled(s: Session | null | undefined): boolean {
  return s?.status === "recording" && !!s.recording_stalled;
}

export function canEndPausedRecording(s: Session | null | undefined): boolean {
  return s?.status === "recording" && s.paused_end_allowed === true && !s.recording_finish_requested;
}

export function sessionParticipants(s: Session): string {
  const project = s.project || "";
  const dropProject = s.index?.meeting_kind === "project" && project !== "";
  return (s.index?.participants ?? [])
    .map((p) => p?.org)
    .filter(Boolean)
    .filter((org) => !(dropProject && org === project))
    .join(", ");
}

export const viewOnly = (s: Session | null | undefined): boolean => s?.can_edit === false;
