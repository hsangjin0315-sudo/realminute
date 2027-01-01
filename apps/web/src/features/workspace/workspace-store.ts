// 대화·회의록 작업공간의 상태와 동작. 화면에는 고른 회의 노트(past) 한 벌만 그린다(2026-10-13 B2). 상태도 한 벌이다.
// 옛 화면의 세션·판본 헬퍼와 createWorkspace 전체·위키 대화상자를 React 바깥의 평범한 TS 모듈로 옮겼다. DOM 조작 대신
// createStore 상태를 갱신하고 화면이 그 상태를 그린다. 함수 이름은 추적용으로 옛 화면과 같게 둔다.
// 아래 두 가지는 다른 묶음이 쓰므로 유지한다:
//  - wsStore().get().visible : 보일지 말지(<Workspace>를 항상 그리고 visible로 가린다).
//  - 모듈 최상위에서 reg.wsPast 등록.
import { createStore, meetingScope } from "../../lib/store.ts";
import { ApiError, errMsg, getJSON, postJSON, q, retryable } from "../../lib/api.ts";
import { config, has, WIKI_FEATURES } from "../../lib/config.ts";
import { cancelGuard } from "../../lib/cancel-guard.ts";
import { CANCELLABLE_STAGES, WORKING_STAGES, queueText, viewOnly, workInfo, type QueueInfo, type WorkInfo } from "../../lib/policy.ts";
import { reg, type WorkspaceCtl } from "../../registry.ts";
import { onLive } from "../../lib/live.ts";
import { announceNote } from "../past/note-announce.ts";
import { authorPress, askToSendExcerpts, mustAskExcerpts, withPress } from "../note/press.ts";
import { withReferenceConsent } from "../../lib/reference-consent.ts";
import { applyJobQueue, meetingAuthorModel, pastStore, requestTranscribe, type TranscribeOptions } from "../past/past-store.ts";
import { flowStore } from "../new/flow-store.ts";
import { wikiPrivateRead } from "./wiki-private.ts";
import { docCache } from "../past/prefetch.ts";
import type { ChatMessage, Question, Recovery, Session, VersionIndex } from "../../types.ts";
import { transcriptionRejectionHint } from "./review-gate.ts";
import { failureText } from "../../lib/fail-cause.ts";
import { cleanUserError } from "../../lib/user-copy.ts";
import { cleanHighlights, loadSegmentPages, toggleHighlight, type TranscriptSegment } from "./transcript.ts";
import { isApprovalRequiredError } from "../access/access-store.ts";
import { toast } from "../../lib/toast.ts";
import { questionAnswer } from "./question-answer.ts";

const unreadable = (sid: string): boolean => {
  const lost = pastStore.get().accessLost;
  return lost?.sid === sid && lost.left === "none";
};

/** 채팅 폴링 간격. 옛 화면의 CHAT_POLL_MS 값을 그대로 쓴다. */
const CHAT_POLL_MS = 10000;
/** 복사 버튼 되돌림. 옛 화면의 flash 기본값을 그대로 쓴다. */
const COPY_FLASH_MS = 2000;

export const HWPX_TEMPLATES = [
  { value: "meeting_public_kr_v3", label: "공공 회의록 표준", title: "공공기관 배포용 회의록 서식" },
  { value: "meeting_agenda_kr_v1", label: "회의 안건", title: "회의 전 배포하는 사전 안건 서식" },
  { value: "internal_report_kr_v1", label: "내부 보고", title: "내부 결재·보고용 문서 서식" },
] as const;

export const WIKI_STATUS_TEXT: Record<string, string> = {
  none: "아직 위키에 반영하지 않은 판본입니다.",
  pending: "위키 반영 대기 중입니다. 이 화면은 계속 쓸 수 있습니다.",
  running: "위키에 반영하는 중입니다.",
  done: "위키 반영 완료",
  existing: "같은 회의의 기존 위키 문서 확인됨 (현재 판본을 새로 반영한 기록은 없음)",
  needs_confirm: "확인 필요",
  failed: "위키 반영 실패",
};

/** 결과물이 생겨 열린 회의 노트의 문서·판본을 새로 읽어야 하는 단계. */
const DOC_REFRESH_STAGES = new Set(["awaiting_answer", "review_pending", "validation_failed"]);

export const FALLBACK_QUESTION_TEXT = "확인해 주세요";
export const REVISION_INPUT_HINT = "이 회의록의 수정을 요청할 수 있습니다.";
const NO_REVISION_HINT = "이 설치에서는 대화로 수정을 요청할 수 없습니다. 회의록의 편집 버튼에서 수정하세요.";

export function roleName(role: string): string {
  return role === "agent" ? "회의록 도우미" : role === "user" ? "나" : "시스템";
}

/** 복구 안내 한 줄이 보이는 단계. 옛 화면의 RECOVERY_LINE_PHASES 그대로(17개). */
export const RECOVERY_LINE_PHASES = new Set([
  "transcript_low",
  "review_missing", "validation_failed", "minutes_failed",
  "transcribe_unclear", "trim-broken", "chunk-total-missing",
  "chunk-gap", "input-unsaved", "blocked",
  "auto-stop-uncertain", "ingest_unknown", "ingest_failed",
  "ingest_needs_confirm", "ingest_stalled", "ingest_none",
  "version_changed", "version_missing",
]);

function recoveryReadError(err: unknown): string {
  if (err instanceof ApiError && err.status === 401) return "로그인이 만료됐습니다. 다시 로그인해 주세요.";
  if (typeof navigator !== "undefined" && navigator.onLine === false) return "인터넷 연결을 확인해 주세요.";
  if ((err instanceof Error && err.name === "TimeoutError") || (err instanceof ApiError && err.status === 408)) {
    return "응답이 지연되고 있습니다. 새로 고쳐 주세요.";
  }
  if (err instanceof TypeError || (err instanceof ApiError && err.status === 0)) {
    return "서버에 연결할 수 없습니다. 잠시 뒤 다시 확인해 주세요.";
  }
  if (err instanceof ApiError && err.status >= 500) return "서버 응답에 문제가 있습니다. 잠시 뒤 다시 확인해 주세요.";
  return errMsg(err);
}

const OPERATOR_ASSISTANCE = "운영자에게 문의해 주세요.";
const SEND_REMAINING_AUDIO = "녹음한 기기에서 이 회의를 다시 열어 남은 음성을 보내 주세요.";
const RECOVERY_AUDIO_TITLES: Record<string, string> = {
  "trim-missing": "회의록에 사용할 음성을 확인하지 못했습니다.",
  "trim-changed": "회의록에 사용할 음성을 확인하지 못했습니다.",
  "gap-unverified": "회의록에 사용할 음성을 확인하지 못했습니다.",
  "chunk-total-missing": "이 녹음이 제대로 끝났는지 확인할 수 없습니다.",
  "chunk-unassembled": "받은 음성을 처리하지 못했습니다.",
};

function chatBusy(s: WorkspaceState): boolean {
  return s.inputModeError || !!s.sending || WORKING_STAGES.has(s.lastJobStage) || WORKING_STAGES.has(s.lastFetchStage)
    || s.lastJobStage === "awaiting_answer" || s.lastFetchStage === "awaiting_answer";
}

function canResendRevision(recovery: Recovery): boolean {
  const s = store.get();
  const selected = pastStore.get().selected;
  const version = recovery.target_version;
  return recovery.action === "revise" && typeof version === "number" && version > 0 && version === s.currentVersion
    && (s.revisionVersion === undefined || s.revisionVersion === version)
    && has("review") && !(selected?.session_id === s.sid && viewOnly(selected)) && !chatBusy(s);
}

function revisionDetail(recovery: Recovery): string {
  if (!canResendRevision(recovery)) return "";
  return cleanUserError(recovery.action_detail ?? "") ||
    `${cleanUserError(recovery.fail_cause ?? "")} 기존 회의록 v${recovery.target_version}은 그대로 보존돼 있습니다. 수정 대화에서 같은 요청을 다시 보내 주세요.`;
}

function failureChatHint(recovery: Recovery | null): string {
  if (!recovery || !failureText(recovery)) return "";
  const cause = cleanUserError(recovery.fail_cause ?? "");
  if (recovery.action === "revise") {
    return revisionDetail(recovery) || (has("review") ? cause : NO_REVISION_HINT);
  }
  const operator = transcriptionRejectionHint(recovery);
  if (operator) return operator;
  const detail = cleanUserError(recovery.action_detail ?? "");
  if (detail) return detail;
  if (recovery.action === "ops") return `${cause} ${OPERATOR_ASSISTANCE}`;
  if (recovery.action === "retranscribe") return `${cause} 「녹취록 다시 전사」로 다시 시도해 주세요.`;
  if (recovery.action === "retry_rewrite") return `${cause} 회의록 탭의 「다시 작성」을 눌러 주세요.`;
  return [cause, cleanUserError(recovery.fail_hint ?? "")].filter(Boolean).join(" ");
}

export function recoveryNotice(recovery: Recovery | null): { title: string; detail: string } | null {
  if (!recovery || recovery.action === "review_resume") return null;
  const { phase, reason_code: reason, action, fail_code: fail, action_detail: source } = recovery;
  const audioTitle = reason && RECOVERY_AUDIO_TITLES[reason];
  if (audioTitle) return {
    title: audioTitle,
    detail: reason === "chunk-total-missing" && recovery.session_id
      ? config.developer ? `회의 ID ${recovery.session_id}를 운영자에게 전달해 주세요.` : "회의 제목과 날짜를 운영자에게 알려 주세요." : OPERATOR_ASSISTANCE,
  };
  if (phase === "chunk-gap" || phase === "auto-stop-uncertain") return {
    title: SEND_REMAINING_AUDIO,
    detail: "",
  };
  if (phase === "version_missing") return { title: "선택한 판본을 불러오지 못했습니다.", detail: "다른 판본을 선택해 주세요." };
  if (phase === "version_changed") return { title: "판본이 바뀌었습니다.", detail: "최신 판본을 확인해 주세요." };
  if (phase === "validation_failed") return {
    title: "회의록 양식을 확인해 주세요.",
    detail: source ? source.replace(/^양식 오류가 있습니다: /, "").replace(/ — 수정 대화에서 새 판본을 만드세요\.$/, " · 대화 탭에서 수정을 요청해 주세요.") : "대화 탭에서 수정을 요청해 주세요.",
  };
  if (reason === "author_interrupted" || phase === "transcribe_unclear") {
    if (action === "revise") return {
      title: "수정 요청이 중단됐습니다.",
      detail: canResendRevision(recovery) ? "대화 탭에서 같은 요청을 다시 보내 주세요." : "",
    };
    if (action === "retry_rewrite") return { title: "회의록 작성이 중단됐습니다.", detail: "저장된 녹취로 다시 작성합니다." };
    if (action === "transcribe") return {
      title: phase === "transcribe_unclear" ? "전사가 중단됐습니다." : "회의록 작성이 중단됐습니다.",
      detail: "다시 작성하면 음성을 다시 글로 옮깁니다.",
    };
  }
  if (phase === "minutes_failed" && fail) {
    if (action === "retranscribe" || reason === "retranscribe_failed" || reason === "retranscribe_interrupted") {
      if (reason === "retranscribe_interrupted" || fail === "restart") {
        return { title: "녹취록 다시 전사가 중단됐습니다.", detail: "「녹취록 다시 전사」로 다시 시도해 주세요." };
      }
      const titles: Record<string, string> = {
        cancelled: "녹취록 다시 전사를 취소했습니다.",
        timeout: "녹취록 다시 전사가 시간 안에 끝나지 않았습니다.",
        silent: "녹음에서 말소리를 찾지 못했습니다.",
        audio_decode: "저장된 음성을 읽지 못했습니다.",
        executor_missing: "녹취록 다시 전사를 시작하지 못했습니다.",
        output_truncated: "녹취록이 끝까지 만들어지지 않았습니다.",
        quota: "사용 한도에 도달했습니다.",
        transcribe: "음성을 글로 옮기지 못했습니다.",
      };
      const operator = action === "ops" || fail === "audio_decode" || fail === "executor_missing";
      return {
        title: titles[fail] ?? "녹취록 다시 전사를 마치지 못했습니다.",
        detail: operator ? OPERATOR_ASSISTANCE
          : fail === "silent" || fail === "cancelled" ? ""
          : fail === "quota" ? "잠시 뒤 「녹취록 다시 전사」로 다시 시도해 주세요." : "「녹취록 다시 전사」로 다시 시도해 주세요.",
      };
    }
    const titles: Record<string, string> = {
      cancelled: "작업을 취소했습니다.",
      restart: "회의록 작업이 중단됐습니다.",
      timeout: "회의록 작성이 시간 안에 끝나지 않았습니다.",
      silent: "녹음에서 말소리를 찾지 못했습니다.",
      audio_decode: "저장된 음성을 읽지 못했습니다.",
      executor_missing: "회의록 작성을 시작하지 못했습니다.",
      output_truncated: "회의록이 끝까지 만들어지지 않았습니다.",
      quota: "사용 한도에 도달했습니다.",
      transcribe: "음성을 글로 옮기지 못했습니다.",
    };
    if (action === "revise") {
      return {
        title: recovery.fail_cause?.trim() || titles[fail] || "회의록 작업을 완료하지 못했습니다.",
        detail: revisionDetail(recovery),
      };
    }
    const operator = action === "ops" || fail === "audio_decode" || fail === "executor_missing";
    const cause = typeof recovery.fail_cause === "string" ? recovery.fail_cause.trim() : "";
    const hint = typeof recovery.fail_hint === "string" ? recovery.fail_hint.trim() : "";
    if (!titles[fail] && (cause || hint)) {
      return {
        title: cause || "회의록 작업을 완료하지 못했습니다.",
        detail: hint || (operator ? OPERATOR_ASSISTANCE : action === "retry_rewrite" ? "다시 작성해 주세요." : ""),
      };
    }
    return {
      title: titles[fail] ?? "회의록 작업을 완료하지 못했습니다.",
      detail: operator ? OPERATOR_ASSISTANCE : action === "retry_rewrite" && fail !== "silent" && fail !== "cancelled"
        ? (fail === "quota" ? "잠시 뒤 다시 작성해 주세요." : "다시 작성해 주세요.") : "",
    };
  }
  if (phase?.startsWith("ingest_")) {
    if (phase === "ingest_unknown") return { title: "위키에 반영할 수 없습니다.", detail: "회의록을 내려받거나 복사할 수 있습니다." };
    if (phase === "ingest_stalled") return { title: "위키 반영이 멈췄습니다.", detail: "「반영 이어하기」를 눌러 주세요." };
    if (action === "wiki_approve") return { title: "위키 반영 전에 확인할 내용이 있습니다.", detail: "확인 질문에 답해 주세요." };
    if (action === "wiki_resume") return { title: "위키 반영을 마치지 못했습니다.", detail: "「반영 이어하기」를 눌러 주세요." };
    if (action === "ops") return {
      title: "위키 반영에 운영자 확인이 필요합니다.",
      detail: recovery.request_id ? `요청 식별자 ${recovery.request_id}를 운영자에게 전달해 주세요.` : OPERATOR_ASSISTANCE,
    };
    if (action === "wiki_request" && phase !== "ingest_none") return {
      title: "위키 반영을 다시 요청해 주세요.",
      detail: reason === "ingest_version_changed" || reason === "ingest_eligibility_failed"
        ? "최신 판본에서 「위키에 반영」을 눌러 주세요." : "",
    };
  }
  return null;
}

export function reviewWork(s: WorkspaceState) {
  const job = s.recovery?.review_job;
  const version = s.currentVersion;
  if (!version || s.currentVariant !== "main") return null;
  if (s.reviewRequestVersion === version) return { stage: "submitting", startedAt: null };
  if (!job || (version !== job.base_version && version !== job.result_version)) return null;
  if (job.result_version && job.result_version !== job.base_version && ["review_pending", "done"].includes(job.stage)) {
    return { stage: "completed", startedAt: null };
  }
  if (!WORKING_STAGES.has(job.stage)) return null;
  return { stage: job.stage, startedAt: workInfo(job, job.now, s.reviewObservedAt).startedAt };
}

export interface WikiPreview {
  version?: number | null;
  title?: string;
  store_path?: string;
  meeting_date?: string;
  project?: string;
}
/** 한 회의에서 최종본으로 확정한 판본(`minutes/confirmed.json`). intact = 그 판본이 지금도 그대로인가. */
export interface Confirmation {
  version: number;
  sha256?: string;
  meeting_date?: string | null;
  project?: string;
  confirmed_at?: string;
  intact?: boolean;
}
export interface WikiNeed {
  label?: string;
}

export interface TranscriptState {
  status: "idle" | "loading" | "ready" | "empty" | "error";
  segments: TranscriptSegment[];
  revision?: string;
  highlights: number[];
  error: string;
}

interface ReviewQuestions {
  version: number;
  questions: Question[];
}

export interface WorkspaceState {
  visible: boolean;
  sid: string | null;
  chatMessages: ChatMessage[];
  chatAutoScroll: boolean;
  lastFetchStage: string;
  lastJobStage: string;
  currentVersion: number | null;
  currentVariant: string;
  versionIndex: VersionIndex | null;
  currentMinutesRaw: string;
  savedMeetingInfo: unknown;
  lastAwaitingJobId: string | null;
  confirmVersion: number | null;
  confirmQuestions: Question[];
  reviewQuestions: ReviewQuestions | null;
  recovery: Recovery | null;
  // 화면 상태(옛 화면의 data-view·스크롤·입력·대화상자 대응)
  view: "doc" | "chat";
  viewTouched: boolean;
  unreadDoc: boolean;
  unreadChat: boolean;
  docHtml: string;
  docFailed: boolean;
  docRaw: string;
  docIssuer: string;
  /** Minutes document load failure reason (empty when loaded or genuinely empty). Retry clears it. */
  docError: string;
  attachmentLoadFailure: { reason: string; retry: () => void } | null;
  /** Requested version/variant whose load failed (DocPane retries exactly this). Null when no failure. */
  docErrorVersion: string | null;
  docErrorVariant: string;
  mdHref: string;
  transcriptTxtHref: string;
  transcriptSrtHref: string;
  chatDraft: string;
  answerDrafts: Record<string, string>;
  reviewAnswerDrafts: Record<string, string>;
  wikiDrafts: Record<string, string>;
  chatHint: string;
  emptyAnswerArmed: boolean;
  /** Conversation load failure reason (empty when loaded). Retry clears it. */
  chatError: string;
  chatSendLabel: string;
  chatDisabled: boolean;
  chatSettled: boolean;
  revisionVersion: number | null | undefined;
  sendDisabled: boolean;
  cancelVisible: boolean;
  /** 취소 요청을 보내는 중 — 버튼을 잠가 연타를 막는다. */
  cancelBusy: boolean;
  jumpVisible: boolean;
  hwpxTemplate: string;
  /** 내보내기 › HWPX에서 고른 결과 종류. 화면에 보이는 회의록(currentVariant)과는 따로 둔다. 서버가 variant를 받을 때까지 external은 요청에 실리기만 한다. */
  hwpxVariant: "main" | "external";
  hwpxStatus: string;
  hwpxHref: string | null;
  hwpxBusy: boolean;
  /** HWPX 상태 조회 실패(준비된 내려받기는 그대로, 다시 확인으로 복구). */
  hwpxStatusError: boolean;
  copyMsg: string;
  copied: boolean;
  copyFailed: boolean;
  wikiLine: string;
  wikiStatusError: boolean;
  wikiErrorRetry: "status" | "approve" | "reflect" | null;
  wikiDirections: WikiDirections | null;
  wikiBlocked: boolean;
  inputModeError: boolean;
  contextStatus: Session["context_status"];
  wikiUrl: string | null;
  wikiApproveQs: Question[];
  wikiRequestId: string | null;
  /** needs_confirm holds can be approved even with no questions. */
  wikiApprovable: boolean;
  wikiBusy: boolean;
  recoveryLine: string;
  /** Technical detail behind a failure cause (shown under 자세히). */
  recoveryDetail: string;
  /** Recovery-status read failed; guidance on screen is stale. Retry clears it. */
  recoveryStatusError: boolean;
  recoveryStatusMessage: string;
  reviewResume: boolean;
  reviewRequestVersion: number | null;
  reviewRequestError: { version: number; previousJobId?: string; line: string } | null;
  reviewObservedAt: number;
  /** 전사 분량 미달로 작성 전에 멈춤(phase=transcript_low). */
  transcriptCheck: boolean;
  transcriptBusy: boolean;
  wikiBtnLabel: string;
  wikiBtnDisabled: boolean;
  wikiBtnTitle: string;
  /** 시간대별 녹취. status로 「아직 없음」과 「불러오지 못함」을 구분한다. */
  transcript: TranscriptState;
  wikiOpen: boolean;
  wikiHead: string;
  wikiPreview: WikiPreview;
  wikiNeeds: WikiNeed[];
  wikiDate: string;
  wikiProject: string;
  wikiDlgStatus: string;
  wikiConfirmBusy: boolean;
  /** 대화상자가 위키 반영 요청인지 회의록 확정인지. */
  wikiDlgMode: "wiki" | "confirm";
  confirmed: Confirmation | null;
  /** 이 계정이 이 회의를 확정할 수 있는지(서버 판정). */
  mayConfirm: boolean;
  /** 확정하면 위키 등록까지 자동으로 요청하는 서버인가. */
  autoPublish: boolean;
  confirmLine: string;
  confirmFailed: boolean;
  /** Version list fetch failure reason (empty when loaded). Keeps the last good list. Retry clears it. */
  versionError: string;
  dismissBusy: boolean;
  /** 진행 중인 작업의 시작 시각·종류·구간 진행률(작업 폴링이 채운다). 일하지 않을 때 null. */
  work: WorkInfo | null;
  /** 답변·수정 요청을 보내는 중(버튼을 잠그고 "보내는 중"을 보인다). */
  sending: "answer" | "revise" | null;
  /** 서버 기록이 오기 전 먼저 보이는 내 메시지. base = 보낼 때의 대화 길이(그 뒤에 내 메시지가 오면 지운다). */
  echo: { text: string; base: number } | null;
}

const initial = (): WorkspaceState => ({
  visible: false,
  sid: null,
  chatMessages: [],
  chatAutoScroll: true,
  lastFetchStage: "",
  lastJobStage: "",
  currentVersion: null,
  currentVariant: "main",
  versionIndex: null,
  currentMinutesRaw: "",
  savedMeetingInfo: null,
  lastAwaitingJobId: null,
  confirmVersion: null,
  confirmQuestions: [],
  reviewQuestions: null,
  recovery: null,
  view: "chat",
  viewTouched: false,
  unreadDoc: false,
  unreadChat: false,
  docHtml: "",
  docFailed: false,
  docRaw: "",
  docIssuer: "",
  docError: "",
  attachmentLoadFailure: null,
  docErrorVersion: null,
  docErrorVariant: "main",
  mdHref: "#",
  transcriptTxtHref: "#",
  transcriptSrtHref: "#",
  chatDraft: "",
  answerDrafts: {},
  reviewAnswerDrafts: {},
  wikiDrafts: {},
  chatHint: "진행 중인 대화가 없습니다.",
  emptyAnswerArmed: false,
  chatError: "",
  chatSendLabel: "보내기",
  chatDisabled: true,
  chatSettled: false,
  revisionVersion: undefined,
  sendDisabled: true,
  cancelVisible: false,
  cancelBusy: false,
  jumpVisible: false,
  hwpxTemplate: "meeting_public_kr_v3",
  hwpxVariant: "main",
  hwpxStatus: "",
  hwpxHref: null,
  hwpxBusy: false,
  hwpxStatusError: false,
  copyMsg: "",
  copied: false,
  copyFailed: false,
  wikiLine: "",
  wikiStatusError: false,
  wikiErrorRetry: null,
  wikiDirections: null,
  wikiBlocked: false,
  inputModeError: false,
  contextStatus: null,
  wikiUrl: null,
  wikiApproveQs: [],
  wikiRequestId: null,
  wikiApprovable: false,
  wikiBusy: false,
  recoveryLine: "",
  recoveryDetail: "",
  recoveryStatusError: false,
  recoveryStatusMessage: "",
  reviewResume: false,
  reviewRequestVersion: null,
  reviewRequestError: null,
  reviewObservedAt: 0,
  transcriptCheck: false,
  transcriptBusy: false,
  wikiBtnLabel: "위키에 반영",
  wikiBtnDisabled: false,
  wikiBtnTitle: "",
  transcript: { status: "idle", segments: [], highlights: [], error: "" },
  wikiOpen: false,
  wikiHead: "내용을 확인하고 확정하면 원본 보관과 위키 반영을 함께 요청합니다.",
  wikiPreview: {},
  wikiNeeds: [],
  wikiDate: "",
  wikiProject: "",
  wikiDlgStatus: "",
  wikiConfirmBusy: false,
  wikiDlgMode: "wiki",
  confirmed: null,
  mayConfirm: false,
  autoPublish: false,
  confirmLine: "",
  confirmFailed: false,
  versionError: "",
  dismissBusy: false,
  work: null,
  sending: null,
  echo: null,
});

const store = createStore<WorkspaceState>(initial());
let bindingSeq = 0;
let wikiRead = 0;
let chatRead = 0;
let recoveryRead = 0;
let transcriptRead = 0;
type HighlightWrite = {
  highlight: boolean;
  revision?: string;
  result?: "saved" | { error: string };
};
const highlightWrites = new Map<number, HighlightWrite>();

function forgetTranscriptRequests() {
  transcriptRead++;
  highlightWrites.clear();
}

globalThis.addEventListener?.("minutes-logout", forgetTranscriptRequests);

function reconcileHighlights(transcript: TranscriptState): TranscriptState {
  if (transcript.status === "loading") return transcript;
  let { highlights } = transcript;
  for (const [index, write] of highlightWrites) {
    if (transcript.status !== "ready" || write.revision !== transcript.revision) {
      highlightWrites.delete(index);
      continue;
    }
    if (!write.result) continue;
    highlightWrites.delete(index);
    if (write.result !== "saved") {
      toast(write.result.error, "warn");
    } else if (!transcript.error && highlights.includes(index) !== write.highlight) {
      highlights = toggleHighlight(highlights, index).highlights;
    }
  }
  return highlights === transcript.highlights ? transcript : { ...transcript, highlights };
}

/** 입력 모드 조회 세대. 같은 회의의 겹친 조회 중 낡은 응답이 새 단계·질문을 덮지 않게 한다. */
let inputRead = 0;
let hwpxRenderSeq = 0;
/** HWPX 상태 조회 세대. 같은 선택의 겹친 조회 중 낡은 응답이 새 상태를 덮지 않게 한다. */
let hwpxStatusRead = 0;
/** 위키 승인 요청 세대. 같은 회의의 판본을 바꾸면 낡은 응답의 본문은 버리되, 그 요청이
 *  켠 busy는 같은 회의에 남았으면 끈다(다른 회의의 새 요청이 켠 것은 건드리지 않는다). */
let wikiApproveSeq = 0;
let wikiReflectSeq = 0;
let wikiReflectPending: { sid: string; version: number | null } | null = null;
let wikiApprovePending: { sid: string; version: number | null; requestId: string } | null = null;
/** 확정 대화상자 확인 요청 세대. 늦은 응답이 다른 회의의 대화상자·busy를 건드리지 않게 한다. */
let wikiConfirmSeq = 0;
let confirmOpenSeq = 0;
let boundSid = store.get().sid;
store.subscribe(() => {
  if (store.get().sid === boundSid) return;
  boundSid = store.get().sid;
  highlightWrites.clear();
  bindingSeq += 1;
});

export const wsStore = () => store;

let chatTimer: number | null = null;
let wikiCtx: { preview: WikiPreview; needs: WikiNeed[]; sha256?: string } | null = null;
/** 문서 읽기 세대. bind·문서 읽기마다 올리고, 낡은 세대의 늦은 응답은 버린다. */
let docSeq = 0;
/** 판본 목록 읽기 세대. 겹친 조회 중 낡은 응답이 새 목록·사유를 덮지 않게 한다. */
let versionRead = 0;

export function answerEntryOf(
  messages: ChatMessage[],
  lastFetchStage: string,
  confirmVersion: number | null,
  confirmQuestions: Question[],
): "confirm" | "inline" | null {
  if (lastFetchStage !== "awaiting_answer") return null;
  if (confirmVersion != null) {
    return confirmQuestions.some((q) => q && String(q?.question ?? "").trim()) ? "confirm" : null;
  }
  return messages.some((m) => m?.kind === "question") ? "inline" : null;
}

export function reviewAnswerEntry(s: WorkspaceState): ReviewQuestions | null {
  if (s.lastFetchStage !== "review_pending" || s.chatDisabled || s.inputModeError ||
      WORKING_STAGES.has(s.lastJobStage) ||
      s.currentVariant !== "main" || s.currentVersion !== s.reviewQuestions?.version) return null;
  return s.reviewQuestions;
}

export function copyButtonLabel(s: Pick<WorkspaceState, "copied" | "copyFailed">): string {
  if (s.copied) return "복사됨";
  if (s.copyFailed) return "복사 실패 · 다시 시도";
  return "회의록 복사";
}

/** 같은 모양의 세션 조회 3형제의 공용 뼈대. URL·실패 시 null 그대로. */
async function getField<T>(url: string, key: string): Promise<T | null> {
  try {
    const data = await getJSON(url);
    return (data[key] as T | undefined) ?? null;
  } catch {
    return null;
  }
}

/** 옛 화면의 fetchSession. 실패하면 null. */
export async function fetchSession(sid: string): Promise<Session | null> {
  return getField<Session>(`/api/meetings/session?id=${encodeURIComponent(sid)}`, "session");
}

/** 옛 화면의 loadVersionOptions. 판본 목록(화면이 option을 그린다)과 확정 상태를 돌려준다. */
export async function loadVersionOptions(
  sid: string,
): Promise<{ index: VersionIndex | null; confirmed: Confirmation | null; mayConfirm: boolean; autoPublish: boolean; error: string; absent: boolean }> {
  try {
    const data = await getJSON(`/api/meetings/minutes/versions?session_id=${encodeURIComponent(sid)}`);
    return {
      index: (data.index as VersionIndex | undefined) ?? null,
      confirmed: (data.confirmed as Confirmation | undefined) ?? null,
      mayConfirm: data.can_confirm !== false,
      autoPublish: data.auto_publish === true,
      error: "",
      absent: false,
    };
  } catch (err) {
    return { index: null, confirmed: null, mayConfirm: false, autoPublish: false, error: errMsg(err), absent: isAbsentMinutesError(err) };
  }
}

/** 확정 줄: "v2 확정됨 · 2026-10-13" (확정 뒤 그 판본이 바뀌었으면 알린다). */
export function confirmLineFor(c: Confirmation | null): string {
  if (!c) return "";
  const at = typeof c.confirmed_at === "string" ? c.confirmed_at.slice(0, 10) : "";
  const head = at ? `v${c.version} 확정됨 · ${at}` : `v${c.version} 확정됨`;
  return c.intact === false ? `${head} — 확정한 판본 파일이 바뀌었습니다.` : head;
}

const WIKI_WITHDRAWN_TEXT = "위키에는 다시 올라가지 않았습니다. 올리려면 「위키에 반영」을 누르세요.";

export function wikiLineFor(
  req: { status?: string; version?: number; error?: string } | null | undefined,
  overview: { reflected_version?: number | null } | null | undefined,
  currentVersion: number | null,
  queue?: QueueInfo | null,
): string {
  const q = queueText(queue);
  const withQueue = (line: string) => (q ? `${line} · ${q}` : line);
  const reflected = overview?.reflected_version ?? null;
  if (!req) {
    if (typeof reflected === "number" && reflected !== currentVersion) {
      return `v${reflected} 반영됨 · v${currentVersion} 미반영`;
    }
    return WIKI_STATUS_TEXT.none;
  }
  const base = WIKI_STATUS_TEXT[req.status ?? ""] ?? "위키 반영 상태를 확인하고 있습니다.";
  if (req.status === "done") return `${base} (v${req.version})`;
  if ((req.status === "needs_confirm" || req.status === "failed") && req.error) {
    return `${base}: ${req.error}`;
  }
  if (req.status === "pending" || req.status === "running") return withQueue(base);
  return base;
}

export type WikiErrorRetry = "status" | "approve" | "reflect";

export interface WikiDirections {
  reference: { connected: boolean };
  publish: { connected: boolean; state: "connected" | "off" | "unconnected"; reason?: string };
}

export function wikiNotice(s: Pick<WorkspaceState, "wikiLine" | "wikiStatusError" | "wikiErrorRetry">
  & Partial<Pick<WorkspaceState, "wikiBlocked">>): {
  line: string; retry: WikiErrorRetry | null; alert: boolean;
} | null {
  if (!s.wikiLine) return null;
  const retry = s.wikiErrorRetry ?? (s.wikiStatusError ? "status" : null);
  return { line: s.wikiLine, retry, alert: retry != null || !!s.wikiBlocked };
}

export interface WorkspaceOps extends WorkspaceCtl {
  setView(view: "doc" | "chat"): void;
  setChatDraft(text: string): void;
  setAnswerDraft(qid: string, text: string): void;
  setReviewAnswerDraft(qid: string, text: string): void;
  setWikiDraft(qid: string, text: string): void;
  setWikiDate(text: string): void;
  setWikiProject(text: string): void;
  setWikiOpen(open: boolean): void;
  setAutoScroll(near: boolean): void;
  jumpToBottom(): void;
  submitAnswer(jobId: string | null, items: { id: string; answer: string }[]): Promise<void>;
  submitConfirm(): Promise<void>;
  submitDismiss(forRevision: boolean): Promise<void>;
  submitRevise(source?: string | { kind: "question_answers" }): Promise<void>;
  onChatSend(): void;
  onWorkspaceCancel(): Promise<void>;
  refreshInputMode(): Promise<void>;
  refreshDoc(version?: string | number | null, variant?: string): Promise<void>;
  renderFallback(version?: string | number | null, variant?: string): Promise<void>;
  afterDocLoaded(variant?: string): Promise<void>;
  /** Version list only (keeps the last good list on failure). Retry clears versionError. */
  refreshVersions(): Promise<void>;
  refreshHwpxStatus(): Promise<void>;
  onHwpxRender(): Promise<void>;
  onHwpxTemplateChange(value: string): void;
  onHwpxVariantChange(value: "main" | "external"): void;
  onVersionChange(value: string): void;
  onVariant(variant: "main" | "external"): void;
  onCopy(): Promise<void>;
  onWikiApprove(): Promise<void>;
  onWikiReflect(): Promise<void>;
  openWikiDialog(preview: WikiPreview, needs: WikiNeed[], mode?: "wiki" | "confirm", sha256?: string): void;
  onWikiConfirm(): Promise<void>;
  onConfirmOpen(): Promise<void>;
  refreshRecoveryStatus(): Promise<void>;
  onReviewResume(): Promise<void>;
  onTranscriptDecision(opts: TranscribeOptions): Promise<void>;
  /** 시간대별 녹취 줄을 읽는다(회의를 열 때·재전사가 끝났을 때). 실패는 error로 남긴다. */
  loadTranscript(): Promise<void>;
  /** 사람이 직접 누른 문장 하나의 하이라이트를 서버에 저장한다. */
  toggleTranscriptHighlight(index: number): Promise<void>;
}

/** HWPX 내려받기 주소가 지금 고른 회의·판본·서식·결과 종류의 것인가. 선택이 바뀌고 조회가
 *  실패했을 때 이전 선택의 주소를 그대로 두면 다른 문서를 받게 되므로, 일치할 때만 유지한다. */
export function hwpxHrefMatchesSelection(
  href: string | null, sid: string | null, version: number | null, template: string, variant: string,
): boolean {
  if (!href || !sid || version == null) return false;
  let params: URLSearchParams;
  try {
    params = new URL(href, "http://localhost").searchParams;
  } catch {
    return false;
  }
  return params.get("session_id") === sid
    && params.get("version") === String(version)
    && params.get("template") === template
    && (params.get("variant") ?? "main") === variant;
}

let opsCache: WorkspaceOps | null = null;

/** 서버가 회의록 없음을 확인한 404(작성된 회의록이 아직 없습니다). 빈 회의와 읽기 실패를 가른다. */
function isAbsentMinutesError(err: unknown): boolean {
  if (!(err instanceof ApiError) || err.status !== 404) return false;
  const reason = typeof err.data?.error === "string" && err.data.error ? err.data.error : err.message;
  return reason.includes("작성된 회의록이 아직 없습니다.");
}

/** 판본·문서를 한 번이라도 읽은 회의인가. 아무것도 읽은 적 없는 회의의 판본 404는
 *  「아직 없음」 확정이지 읽기 실패가 아니다(재시도는 같은 404만 되돌린다). */
function hasLoadedMinutes(s: WorkspaceState): boolean {
  return (
    s.versionIndex != null
    || s.currentVersion != null
    || s.confirmed != null
    || s.docHtml !== ""
    || s.docRaw !== ""
    || s.currentMinutesRaw !== ""
  );
}

/** 판본 목록 조회 실패를 화면 상태에 옮긴다. 「아직 없음」 404인데 읽은 판본·문서가
 *  하나도 없으면 빈 회의이므로 목록·확정을 비우고 사유를 남기지 않는다. 그 외의
 *  실패는 마지막 목록·확정 줄을 지키고 사유만 남긴다(재시도가 복구한다). */
function applyVersionOptions(
  loaded: Awaited<ReturnType<typeof loadVersionOptions>>,
): void {
  if (loaded.error) {
    if (loaded.absent && !hasLoadedMinutes(store.get())) {
      store.set({ versionIndex: null, confirmed: null, autoPublish: false, confirmLine: "", confirmFailed: false, versionError: "" });
    } else {
      store.set({ versionError: loaded.error });
    }
    return;
  }
  store.set({
    versionIndex: loaded.index,
    confirmed: loaded.confirmed,
    mayConfirm: loaded.mayConfirm,
    autoPublish: loaded.autoPublish,
    confirmLine: confirmLineFor(loaded.confirmed),
    confirmFailed: false,
    versionError: "",
  });
}

export function wsOp(): WorkspaceOps {
  const cached = opsCache;
  if (cached) return cached;
  let explicitVersionRead: { sid: string } | null = null;

  function ensureChatTimer() {
    if (chatTimer !== null) {
      window.clearInterval(chatTimer);
      chatTimer = null;
    }
    const st = store.get();
    if (st.visible && st.sid) {
      chatTimer = window.setInterval(() => {
        const cur = store.get();
        if (cur.visible && cur.sid) void ops.refreshChat();
      }, CHAT_POLL_MS);
    }
  }

  function updateCancelVisibility(sessionStage: string) {
    const st = store.get();
    const stage = st.lastJobStage || sessionStage || st.lastFetchStage || "";
    if (st.cancelVisible !== CANCELLABLE_STAGES.has(stage)) {
      store.set({ cancelVisible: CANCELLABLE_STAGES.has(stage) });
    }
  }

  const textField = (k: "chatDraft" | "wikiDate" | "wikiProject") =>
    (text: string) => store.set({ [k]: text } as Partial<WorkspaceState>);

  // 접수 단계 공통 꼬리: 단계 표시→대화 새로고침→작업 흐름 폴링→문서 새로고침 순서 그대로.
  // 답변은 서버가 이미 작성 단계로 바꿔 두므로 그 단계로 표시한다.
  async function afterQueued(jobId: string | null | undefined, stage: string, sid: string | null) {
    if (store.get().sid === sid) {
      ops.onStageChange(stage);
      await ops.refreshChat();
    }
    if (jobId) {
      try {
        // 이 기기가 맡은 회의면 도크도 함께 바꾼다(답변을 보내면 도크의 「답변하기」가 진행 중으로).
        await reg.flow?.pollJob(jobId, sid !== flowStore.get().recordingSid);
      } catch {
        /* 작업 흐름 미등록이면 건너뛴다 */
      }
    }
    if (store.get().sid === sid) await ops.refreshDoc("current", store.get().currentVariant);
  }

  /** 연결이 끊겨 응답을 못 받았을 때: 서버가 이미 답변을 받아 작성 중인지 묻는다(다시 보내기 전에). */
  async function answerLanded(jobId: string, answers: { id: string; answer: string }[]): Promise<boolean> {
    try {
      const data = await getJSON(`/api/meetings/job?job_id=${encodeURIComponent(jobId)}`);
      const job = data.job as { stage?: string; accepted_answers?: unknown } | undefined;
      return !!job?.stage && job.stage !== "awaiting_answer"
        && JSON.stringify(job.accepted_answers) === JSON.stringify(answers);
    } catch {
      return false;
    }
  }

  /** 이 회의에 진행 중인 작업이 있으면 그 작업 id. 없거나 모르면 null. */
  async function activeJobOf(sid: string): Promise<string | null> {
    try {
      const rec = await getJSON(`/api/meetings/recovery/status?${q({ session_id: sid, version: "current" })}`);
      return rec?.reason_code === "active_job" && typeof rec.job_id === "string" && rec.job_id ? rec.job_id : null;
    } catch {
      return null;
    }
  }

  // 목록에서 고른 회의처럼 아무도 따라가지 않는 작업도 진행 카드·경과 시간이 보이게, 도크를 건드리지 않고 따라간다.
  let following: string | null = null;
  /** 회의별 마지막 진행(일하는 중일 때만). 목록에 나갔다 돌아와도 다음 확인까지 진행 카드가 비지 않게 한다. */
  const lastWork = new Map<string, { stage: string; work: WorkInfo | null; at: number }>();
  const LAST_WORK_KEEP_MS = 30 * 60 * 1000;
  async function followActiveJob(knownJobId?: string) {
    const sid = store.get().sid;
    if (!sid || following === sid) return;
    following = sid;
    try {
      const jobId = knownJobId ?? await activeJobOf(sid);
      if (jobId && store.get().sid === sid) await reg.flow?.pollJob(jobId, true);
    } finally {
      if (following === sid) following = null;
    }
  }

  /** 문서 대체 표시(HTML 실패 시 원문). 요청 때의 회의·세대가 아니면 아무것도 고치지 않는다. */
  async function renderFallbackInner(reqVersion: string, v: string, mySid: string, myReq: number, htmlErr: unknown = null) {
    let raw = "";
    let issuer = "";
    let ver: number | null = null;
    let rawErr: unknown = null;
    try {
      if (v === "external") {
        const data = await getJSON(
          `/api/meetings/compare?${q({ session_id: mySid, version: reqVersion, view: "1" })}`,
        );
        raw = typeof data.external === "string" ? data.external : "";
        issuer = typeof data.external_issuer === "string" ? data.external_issuer : "";
        if (typeof data.version === "number") ver = data.version;
      } else {
        const data = await getJSON(
          `/api/meetings/minutes?${q({ session_id: mySid, version: reqVersion, view: "1" })}`,
        );
        raw = typeof data.minutes === "string" ? data.minutes : "";
        issuer = typeof data.issuer === "string" ? data.issuer : "";
        if (typeof data.version === "number") ver = data.version;
      }
    } catch (err) {
      raw = "";
      rawErr = err;
    }
    if (myReq !== docSeq || store.get().sid !== mySid) return;
    if (ver !== null) store.set({ currentVersion: ver });
    if (raw) {
      store.set({
        docHtml: "",
        docFailed: true,
        docRaw: raw,
        docIssuer: issuer,
        docError: htmlErr ? errMsg(htmlErr) : "",
        docErrorVersion: htmlErr ? reqVersion : null,
        docErrorVariant: v,
      });
    } else if (rawErr) {
      // 두 조회가 모두 「아직 없음」 404면 빈 회의이므로 실패가 아니다(만들기 동작을 살린다).
      if (htmlErr && isAbsentMinutesError(htmlErr) && isAbsentMinutesError(rawErr)) {
        store.set({ docHtml: "", docFailed: false, docRaw: "", docIssuer: "", docError: "", docErrorVersion: null });
      } else {
        // 한쪽만 「아직 없음」이면 다른 쪽의 서버·전송 실패가 진짜 원인이다. 그 사유를 남긴다.
        const cause = !isAbsentMinutesError(rawErr) ? rawErr : (htmlErr ?? rawErr);
        store.set({ docHtml: "", docFailed: false, docRaw: "", docIssuer: "", docError: errMsg(cause), docErrorVersion: reqVersion, docErrorVariant: v });
      }
    } else {
      store.set({ docHtml: "", docFailed: false, docRaw: "", docIssuer: "", docError: "", docErrorVersion: null });
    }
  }

  /** 문서 뒤처리(원문·판본 목록·제목·내려받기 주소). 각 조회 뒤에 회의·세대가 바뀌었으면 멈춘다. */
  async function afterDocLoadedInner(v: string, mySid: string, myReq: number) {
    const stale = () => myReq !== docSeq || store.get().sid !== mySid;
    const reqVersion = String(store.get().currentVersion ?? "current");
    let minutesData: Record<string, unknown> | null = null;
    try {
      minutesData = await getJSON(
        `/api/meetings/minutes?${q({ session_id: mySid, version: reqVersion, view: "1" })}`,
      );
    } catch {
      minutesData = null;
    }
    if (stale()) return;
    if (minutesData) {
      store.set({
        currentMinutesRaw: typeof minutesData.minutes === "string" ? minutesData.minutes : "",
        savedMeetingInfo: minutesData.info,
        currentVersion: typeof minutesData.version === "number" ? minutesData.version : store.get().currentVersion,
      });
    }
    const myVersion = ++versionRead;
    const loaded = await loadVersionOptions(mySid);
    if (stale()) return;
    // 판본 목록 조회가 실패하면 이전 목록·확정 줄을 지우지 않고 사유만 남긴다(문서 읽기 실패를 빈 목록으로 착각하지 않게).
    // 아직 회의록이 없는 빈 회의의 404는 실패가 아니라 비움이다.
    if (myVersion === versionRead) {
      applyVersionOptions(loaded);
    }
    const variantQ = v === "external" ? "&variant=external" : "";
    const version = store.get().currentVersion;
    store.set({
      mdHref: `/api/meetings/minutes/download?session_id=${encodeURIComponent(mySid)}&version=${version ?? ""}${variantQ}`,
      transcriptTxtHref: `/api/meetings/transcript/download?${q({ session_id: mySid, format: "txt" })}`,
      transcriptSrtHref: `/api/meetings/transcript/download?${q({ session_id: mySid, format: "srt" })}`,
    });
    if (stale()) return;
    const after = store.get();
    if (after.currentVersion != null && !after.viewTouched) {
      store.set({ view: "doc", unreadDoc: false });
    } else if (after.currentVersion != null && after.view === "chat") {
      store.set({ unreadDoc: true });
    }
    await ops.refreshHwpxStatus();
    if (stale()) return;
    await ops.refreshWikiStatus();
    if (stale()) return;
    await ops.refreshRecoveryStatus();
  }

  const ops: WorkspaceOps = {
    sid: () => store.get().sid,

    reveal() {
      store.set({ visible: true });
      ensureChatTimer();
      if (store.get().sid) void ops.refreshChat();
    },

    hide() {
      store.set({ visible: false });
      if (chatTimer !== null) {
        window.clearInterval(chatTimer);
        chatTimer = null;
      }
    },

    bind(sid) {
      const st = store.get();
      if (st.sid === sid) return;
      const kept = sid ? lastWork.get(sid) : undefined;
      const fresh = kept && Date.now() - kept.at < LAST_WORK_KEEP_MS ? kept : undefined;
      store.set({
        ...initial(),
        visible: st.visible,
        sid,
        hwpxTemplate: st.hwpxTemplate,
        // 마지막으로 본 진행을 먼저 보이고, 아래 읽기·작업 확인이 바로 바꾼다.
        ...(fresh ? { lastJobStage: fresh.stage, work: fresh.work } : {}),
      });
      // 이전 회의의 문서 읽기가 늦게 도착해도 버리게 세대를 올린다.
      docSeq += 1;
      ensureChatTimer();
      if (sid) {
        // 목록에서 미리 읽어 둔 회의록이 있으면 먼저 보이고, 아래 refreshDoc이 새로 읽어 바꾼다.
        const pre = docCache.take(sid);
        if (pre) {
          store.set({
            docHtml: pre.html,
            docFailed: false,
            docRaw: "",
            docIssuer: pre.issuer,
            docError: "",
            docErrorVersion: null,
            currentVersion: pre.version ?? store.get().currentVersion,
          });
        }
        void ops.refreshChat();
        void ops.refreshDoc("current", "main");
        void ops.loadTranscript();
      }
    },

    async refreshChat() {
      const sid = store.get().sid;
      if (!sid || unreadable(sid)) return;
      const myChat = ++chatRead;
      const myBinding = bindingSeq;
      let data: Record<string, unknown>;
      try {
        data = await getJSON(`/api/meetings/chat?session_id=${encodeURIComponent(sid)}`);
      } catch (err) {
        if (myChat !== chatRead || myBinding !== bindingSeq) return;
        const reason = cleanUserError(errMsg(err));
        store.set({
          chatError: reason,
          chatHint: `대화를 불러오지 못했습니다: ${reason} 다시 불러오기를 눌러 주세요.`,
        });
        return;
      }
      if (myChat !== chatRead || myBinding !== bindingSeq) return;
      const messages = Array.isArray(data.messages) ? (data.messages as ChatMessage[]) : [];
      const cur = store.get();
      const changed = messages.length !== cur.chatMessages.length
        || messages.at(-1)?.id !== cur.chatMessages.at(-1)?.id;
      // 회의를 처음 열어 대화 기록이 한꺼번에 오는 것은 「새 대화」가 아니다.
      const firstLoad = cur.chatMessages.length === 0;
      if (cur.chatError) store.set({ chatError: "" });
      if (changed) {
        const echo = cur.echo && messages.slice(cur.echo.base).some((m) => m?.role === "user") ? null : cur.echo;
        store.set({
          chatMessages: messages,
          echo,
          jumpVisible: !store.get().chatAutoScroll,
          unreadChat: !firstLoad && store.get().view !== "chat" ? true : store.get().unreadChat,
        });
      }
      const stageBefore = store.get().lastFetchStage;
      await ops.refreshInputMode();
      if (myChat !== chatRead || myBinding !== bindingSeq) return;
      const after = store.get();
      if (stageBefore !== "" && after.lastFetchStage !== stageBefore && after.view !== "chat") store.set({ unreadChat: true });
    },

    async refreshInputMode() {
      const sid = store.get().sid;
      if (!sid) return;
      const myInput = ++inputRead;
      const myBinding = bindingSeq;
      const stale = () => myInput !== inputRead || myBinding !== bindingSeq || store.get().sid !== sid;
      let session: Session | null = null;
      let sessionErr: unknown = null;
      try {
        const data = await getJSON(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
        session = (data.session as Session | undefined) ?? null;
      } catch (err) {
        sessionErr = err;
      }
      if (stale()) return;
      if (!session) {
        const reason = sessionErr ? cleanUserError(errMsg(sessionErr)) : "";
        store.set({ inputModeError: true, chatHint: reason
          ? `대화 상태를 확인하지 못했습니다: ${reason} 입력은 보관됩니다. 다시 확인해 주세요.`
          : "대화 상태를 확인하지 못했습니다. 입력은 보관됩니다. 다시 확인해 주세요." });
        return;
      }
      store.set({ inputModeError: false, contextStatus: session.context_status ?? null });
      const queue = session.queue;
      const minutesJob = queue?.phase === "minutes" && queue.job_id && WORKING_STAGES.has(queue.stage ?? "")
        && !cancelGuard.shouldIgnoreStage(queue.stage) ? queue : null;
      const stage = minutesJob?.stage ?? session.review_stage ?? "idle";
      const takesRevision = has("review");
      const current = store.get();
      const version = session.pending_questions_version;
      const queries = Array.isArray(session.pending_questions)
        ? session.pending_questions.filter((q) => typeof q?.id === "string" && q.id && typeof q.question === "string" && q.question.trim())
        : [];
      const previous = current.reviewQuestions;
      const reviewQuestions = stage !== "review_pending" ? previous
        : typeof version === "number" && version > 0 && version === session.minutes_current_version && queries.length
          ? { version, questions: queries } : null;
      const sameQuestions = previous && reviewQuestions && previous.version === reviewQuestions.version &&
        previous.questions.length === reviewQuestions.questions.length &&
        previous.questions.every((q, i) => q.id === reviewQuestions.questions[i].id && q.question === reviewQuestions.questions[i].question);
      const transcribing = session.transcribe_status === "transcribing";
      store.set({
        lastFetchStage: stage, reviewQuestions,
        revisionVersion: transcribing || viewOnly(session) ? null : session.minutes_current_version ?? null,
        ...(sameQuestions || (!previous && !reviewQuestions) ? {} : { reviewAnswerDrafts: {} }),
      });
      // 작업 폴링이 일하는 중이라고 알려 주면 세션 단계(직전 판본의 review_pending 등)보다 그것을 따른다.
      // 안 그러면 수정 요청 직후 입력칸이 다시 열려 또 보내게 되고 서버가 409로 거절했다.
      const jobWorking = WORKING_STAGES.has(store.get().lastJobStage);
      if (stage === "awaiting_answer" && !jobWorking && !transcribing) {
        let jobId: string | null = null;
        let jobQuestions: Question[] = [];
        let confirmVersion: number | null = null;
        try {
          const pending = await getJSON(`/api/meetings/pending?session_id=${encodeURIComponent(sid)}`);
          jobId = (pending.job_id as string | undefined) ?? null;
          if (Array.isArray(pending.questions)) jobQuestions = pending.questions as Question[];
        } catch {
          jobId = null;
        }
        if (jobId) {
          try {
            const { job } = await getJSON(`/api/meetings/job?job_id=${encodeURIComponent(jobId)}`);
            const version = job?.result?.minutes_version;
            // Only this attempt's registered output enables question dismissal.
            if (job?.session_id === sid && job.stage === "awaiting_answer"
              && typeof version === "number" && version > 0
              && Array.isArray(job.result.minutes_versions) && job.result.minutes_versions.includes(version)) {
              confirmVersion = version;
            }
          } catch { /* Keep answers available; unverified output cannot enable dismissal. */ }
        }
        if (stale()) return;
        const sessQuestions = Array.isArray(session?.pending_questions) ? session.pending_questions : [];
        store.set({
          lastAwaitingJobId: jobId,
          confirmVersion,
          confirmQuestions: sessQuestions.length > 0 ? sessQuestions : jobQuestions,
          chatDisabled: false,
          chatSettled: false,
          sendDisabled: false,
          chatSendLabel: "답변 보내기",
          chatHint: "위 답변 입력에서 질문에 답해 보내세요. 여기에 적으면 덧붙임으로 함께 갑니다.",
        });
        updateCancelVisibility(stage);
      } else if (!jobWorking && !transcribing && (stage === "review_pending" || stage === "validation_failed"
        || (stage === "cancelled" && (session?.minutes_current_version ?? null)))) {
        let peerJobId: string | null = null;
        let peerStage = "";
        try {
          const rec = await getJSON(`/api/meetings/recovery/status?${q({ session_id: sid, version: "current" })}`);
          if (rec?.reason_code === "active_job" && typeof rec?.job_id === "string" && rec.job_id) {
            peerJobId = rec.job_id;
            peerStage = typeof rec.phase === "string" ? rec.phase : "";
          }
        } catch { peerJobId = null; }
        if (stale()) return;
        if (peerJobId && WORKING_STAGES.has(peerStage)) {
          store.set({
            lastAwaitingJobId: null,
            confirmVersion: null,
            confirmQuestions: [],
            lastJobStage: peerStage,
            work: store.get().work ?? { startedAt: Date.now(), kind: "revise", progress: null, text: "" },
            chatDisabled: true,
            chatSettled: false,
            sendDisabled: true,
            chatSendLabel: "보내기",
            chatHint: "작업이 진행 중입니다. 끝나면 여기서 답하거나 수정을 요청할 수 있습니다. 지금 멈추려면 「작업 취소」를 누르세요.",
          });
          updateCancelVisibility(stage);
          void reg.flow?.pollJob(peerJobId, true);
          return;
        }
        store.set({
          confirmVersion: null,
          confirmQuestions: [],
          chatDisabled: !takesRevision,
          chatSettled: !takesRevision,
          sendDisabled: !takesRevision,
          chatSendLabel: "보내기",
          chatHint: failureChatHint(store.get().recovery) ||
            (!takesRevision ? NO_REVISION_HINT : stage === "cancelled" ? "취소된 작업입니다." : REVISION_INPUT_HINT),
        });
        updateCancelVisibility(stage);
      } else {
        // 전사 중에는 세션 단계가 idle이고 전사 상태만 바뀐다. 작업 폴링이 알려 준 단계도 함께 본다.
        const working = WORKING_STAGES.has(stage) || WORKING_STAGES.has(store.get().lastJobStage)
          || transcribing;
        if (working) void followActiveJob(minutesJob?.job_id);
        const hasVersion = (session?.minutes_current_version ?? null) != null;
        const revisable = hasVersion && !working && takesRevision;
        store.set({
          lastAwaitingJobId: null,
          confirmVersion: null,
          confirmQuestions: [],
          chatDisabled: !revisable,
          chatSettled: !working && !revisable,
          sendDisabled: !revisable,
          // 답변 대기에서 넘어오면 "답변 보내기"가 잠긴 채 남아 아직 답할 것이 있는 것처럼 보였다.
          chatSendLabel: "보내기",
          chatHint: working
            ? "작업이 진행 중입니다. 끝나면 여기서 답하거나 수정을 요청할 수 있습니다. 지금 멈추려면 「작업 취소」를 누르세요."
            : failureChatHint(store.get().recovery) || (revisable
              ? REVISION_INPUT_HINT
              : hasVersion ? NO_REVISION_HINT
              : "끝난 회의입니다. 회의록의 편집 버튼에서 수정하세요. 회의록이 없으면 메모만으로 작성에서 다시 시도하세요."),
        });
        updateCancelVisibility(stage);
      }
    },

    onStageChange(stage, info) {
      // 취소가 막 성공했는데 취소 전에 보낸 늦은 "일하는 중" 응답이 도착한 경우: 화면을 되돌리지 않는다.
      if (cancelGuard.shouldIgnoreStage(stage)) return;
      const working = WORKING_STAGES.has(stage ?? "");
      const wasWorking = WORKING_STAGES.has(store.get().lastJobStage);
      const prev = store.get().work;
      store.set({
        lastJobStage: stage ?? "",
        // 진행 정보가 없으면(접수 직후) 보낸 순간부터 센다. 일이 끝나면 지운다.
        work: working ? (info ?? prev ?? { startedAt: Date.now(), kind: "new", progress: null, text: "" }) : null,
      });
      const boundSid = store.get().sid;
      if (boundSid) {
        if (working) lastWork.set(boundSid, { stage: stage ?? "", work: store.get().work, at: Date.now() });
        else lastWork.delete(boundSid);
      }
      updateCancelVisibility(store.get().lastFetchStage);
      void ops.refreshRecoveryStatus();
      // 일이 끝났다: 다시 전사했을 수 있으니 녹취 줄을 새로 읽는다.
      if (stage === "transcript_completed" || (wasWorking && !working && info?.kind !== "transcript")) void ops.loadTranscript();
      // 결과물이 생기는 단계(답변 대기·완성·양식 확인)는 열린 회의 노트의 문서·판본도 새로 읽는다.
      // 처음에는 작성 중이라 빈 문서를 읽었어도, 끝난 회의록이 그 노트에 바로 보인다.
      const viewing = store.get();
      const needDoc = DOC_REFRESH_STAGES.has(stage ?? "") &&
        (info?.reviewVersion == null || (explicitVersionRead?.sid !== viewing.sid &&
          viewing.currentVariant === "main" && viewing.currentVersion === info.reviewVersion));
      if (store.get().lastFetchStage === stage) {
        if (needDoc) void ops.refreshDoc("current", store.get().currentVariant);
        return;
      }
      void ops.refreshChat();
      if (needDoc) void ops.refreshDoc("current", store.get().currentVariant);
    },

    async submitAnswer(jobId, items) {
      if (!jobId) return;
      const st = store.get();
      if (st.sending) return;
      const isConfirmPanel = st.confirmVersion != null;
      // 질문 번호는 거르기 전 순서로 매긴다(서버 대화 기록과 같은 "1. 답" 모양).
      const numbered = items.map((a, i) => ({ ...a, n: i + 1 }));
      const picked = isConfirmPanel ? numbered.filter((a) => a.answer) : numbered.filter((a) => a.id);
      const answers = picked.map(({ id, answer }) => ({ id, answer }));
      const note = st.chatDraft.trim();
      if (note) answers.push({ id: "note", answer: note });
      if (answers.length === 0) {
        store.set({ chatHint: "답변을 한 건 이상 입력해야 이어쓸 수 있습니다." });
        return;
      }
      if (!note && picked.every((a) => !a.answer)) {
        if (!st.emptyAnswerArmed) {
          store.set({
            emptyAnswerArmed: true,
            chatHint: "답하지 않고 미확인으로 진행할까요? 그대로 다시 보내면 빈 항목은 미확인으로 처리됩니다.",
          });
          return;
        }
      }
      const echoText = [
        ...picked.map((a) => `${a.n}. ${a.answer || "(미확인으로 진행)"}`),
        ...(note ? [`덧붙임: ${note}`] : []),
      ].join("\n");
      // 누르는 즉시 버튼을 잠그고 내 답을 먼저 띄운다(예전에는 작성이 끝날 때까지 아무 변화가 없어 다시 눌렀다).
      const press = authorPress(meetingAuthorModel(st.sid ?? ""), { voice: false });
      store.set({ sending: "answer", echo: { text: echoText, base: st.chatMessages.length } });
      try {
        const agreed = mustAskExcerpts(press) ? await askToSendExcerpts(press) : press;
        await withReferenceConsent(
          (consent) => postJSON("/api/meetings/answer", withPress(
            consent ? { job_id: jobId, answers, reference_consent: consent } : { job_id: jobId, answers },
            agreed,
          )),
          () => store.get().sid === st.sid,
        );
      } catch (err) {
        if (store.get().sid !== st.sid) return;
        // 연결·중계 오류는 서버가 이미 받았을 수 있다. 다시 보내게 하기 전에 물어본다.
        const landed = retryable(err) && await answerLanded(jobId, answers);
        if (store.get().sid !== st.sid) return;
        if (!landed) {
          store.set({ sending: null, echo: null, emptyAnswerArmed: false, chatHint: `답변을 보내지 못했습니다: ${cleanUserError(errMsg(err))} 입력은 그대로 있으니 다시 보내 주세요.` });
          return;
        }
      }
      if (store.get().sid !== st.sid) {
        await afterQueued(jobId, "authoring", st.sid);
        return;
      }
      store.set({
        sending: null, chatDraft: "", answerDrafts: {}, emptyAnswerArmed: false,
        // 서버는 이미 작성 단계로 바꿨다. 다음 조회 전까지 질문 패널을 닫아 둔다.
        lastFetchStage: "authoring", confirmVersion: null, confirmQuestions: [],
        work: { startedAt: Date.now(), kind: "answer", progress: null, text: "" },
      });
      await afterQueued(jobId, "authoring", st.sid);
    },

    async submitConfirm() {
      const st = store.get();
      const items = st.confirmQuestions.map((q) => ({
        id: String(q?.id ?? ""),
        answer: questionAnswer(q, st.answerDrafts),
      }));
      await ops.submitAnswer(st.lastAwaitingJobId, items);
    },

    async submitDismiss(forRevision) {
      const st = store.get();
      const review = forRevision ? reviewAnswerEntry(st) : null;
      const sid = st.sid;
      if (!sid || st.sending || st.dismissBusy || (forRevision && !review)) return;
      const myBinding = bindingSeq;
      const stale = () => myBinding !== bindingSeq || store.get().sid !== sid;
      store.set({ dismissBusy: true });
      try {
        await postJSON("/api/meetings/questions/dismiss", {
          session_id: sid,
          ...(review ? { base_version: review.version } : {}),
        });
        if (stale()) return;
        if (review) {
          store.set({ reviewQuestions: null, reviewAnswerDrafts: {}, chatAutoScroll: true, jumpVisible: false });
        } else {
          store.set({ confirmVersion: null, confirmQuestions: [] });
        }
        await ops.refreshChat();
        if (!stale() && !review) await ops.refreshDoc("current", store.get().currentVariant);
      } catch (err) {
        if (!stale()) store.set({ chatHint: `질문을 닫지 못했습니다: ${errMsg(err)}` });
      } finally {
        if (!stale()) store.set({ dismissBusy: false });
      }
    },

    async submitRevise(source) {
      const st = store.get();
      const answering = typeof source === "object";
      const review = answering ? reviewAnswerEntry(st) : null;
      if (answering && (!review || st.sendDisabled)) return;
      const answers = review?.questions.map((q) => ({
        id: q.id, question: q.question?.trim() ?? "", answer: questionAnswer(q, st.reviewAnswerDrafts),
      })).filter((item) => item.answer) ?? [];
      const text = answering ? answers.map((item) => `질문: ${item.question}\n답변: ${item.answer}`).join("\n\n")
        : source === undefined ? st.chatDraft.trim()
          : "회의 성격에 맞춰 강조점과 순서를 다시 정리해주세요. 기준 판본의 직접 수정한 내용과 사실은 보존하고 실제 대화도 참고해 새 판본으로 만들어주세요.";
      if (!text || !st.sid || st.sending) return;
      if (answering && text.length > 4000) {
        store.set({ chatHint: "질문과 답변을 합쳐 4,000자 안으로 줄여 주세요. 입력 내용은 그대로 있습니다." });
        return;
      }
      const sid = st.sid;
      const press = authorPress(meetingAuthorModel(sid), { voice: false });
      store.set({ sendDisabled: true, sending: "revise", echo: { text, base: st.chatMessages.length } });
      let failedMsg = "";
      let jobId: string | null = null;
      try {
        const agreed = mustAskExcerpts(press) ? await askToSendExcerpts(press) : press;
        const data = await withReferenceConsent(
          (consent) => postJSON("/api/meetings/revise", withPress({
            session_id: sid,
            ...(answering
              ? { question_answers: answers }
              : { request_text: text, ...(source === undefined ? {} : { meeting_purpose: source }) }),
            base_version: st.currentVersion,
            ...(consent ? { reference_consent: consent } : {}),
          }, agreed)),
          () => store.get().sid === sid,
        );
        jobId = (data as { job_id?: string }).job_id ?? null;
      } catch (err) {
        // 연결·중계 오류는 서버가 이미 받았을 수 있다. 진행 중인 작업이 생겼으면 그것을 따라간다.
        if (retryable(err)) {
          const active = await activeJobOf(sid);
          if (!answering) jobId = active;
          else if (active) {
            try {
              const { job } = await getJSON(`/api/meetings/job?${q({ job_id: active })}`);
              if (job?.session_id === sid && job.request?.question_answer_revision === true &&
                  job.request.base_version === st.currentVersion && job.request.request_text === text) jobId = active;
            } catch {}
          }
        }
        // 옛 화면의 finally는 버튼만 복원하고 실패 안내는 남긴다. 입력 모드 갱신이
        // 힌트를 덮으므로 실패 문구를 다시 입힌다.
        if (!jobId) {
          if (err instanceof ApiError && err.status === 409) {
            const plain = cleanUserError(errMsg(err).replace(/\s*\(현재:[^)]*\)/g, "").trim());
            const guided = /끝난 뒤|다시 보내|다시 시도/.test(plain)
              ? plain
              : `${plain} 작업이 끝난 뒤 다시 보내주세요. 입력 내용은 그대로 있습니다.`;
            failedMsg = `지금은 수정을 보낼 수 없습니다: ${guided}`;
          } else {
            failedMsg = `수정 요청을 보내지 못했습니다: ${cleanUserError(errMsg(err))}`;
          }
        }
      }
      try {
        if (store.get().sid !== sid) {
          await afterQueued(jobId, "queued", sid);
          return;
        }
        if (jobId) {
          store.set({
            sending: null,
            ...(source === undefined ? { chatDraft: "" } : {}),
            work: { startedAt: Date.now(), kind: "revise", progress: null, text: "" },
          });
          await afterQueued(jobId, "queued", sid);
        } else {
          store.set({ sending: null, echo: null });
        }
      } finally {
        if (store.get().sid === sid) {
          await ops.refreshInputMode();
          if (failedMsg) store.set({ chatHint: failedMsg });
        }
      }
    },

    onChatSend() {
      const st = store.get();
      if (st.chatDisabled || st.sendDisabled || st.sending) return;
      const s = st.lastFetchStage;
      if (s === "awaiting_answer") {
        if (st.confirmVersion != null) {
          void ops.submitConfirm();
          return;
        }
        const latestQuestion = st.chatMessages.findLast((m) => m?.kind === "question");
        const qs = Array.isArray(latestQuestion?.questions) && latestQuestion.questions.length > 0
          ? latestQuestion.questions
          : (latestQuestion?.question_ids ?? []).map((id) => ({ id, question: FALLBACK_QUESTION_TEXT }));
        const items = qs.map((q) => ({
          id: String(q?.id ?? ""),
          answer: questionAnswer(q, st.answerDrafts),
        }));
        void ops.submitAnswer(st.lastAwaitingJobId, items);
      } else if (s === "review_pending" || s === "validation_failed"
        || (s === "cancelled" && st.currentVersion)
        || (st.currentVersion != null && !WORKING_STAGES.has(s) && !WORKING_STAGES.has(st.lastJobStage))) {
        void ops.submitRevise();
      }
    },

    async onWorkspaceCancel() {
      const sid = store.get().sid;
      if (!sid) return;
      const myBinding = bindingSeq;
      const stale = () => myBinding !== bindingSeq || store.get().sid !== sid;
      // 연타 방어: 이미 보내는 중이면 두 번째 요청을 보내지 않는다(서버의 409 문구가 성공 안내를 덮던 문제).
      if (!cancelGuard.begin()) return;
      store.set({ cancelBusy: true });
      let message = "취소했습니다. 작업 기록에 남습니다.";
      let ok = true;
      try {
        await postJSON("/api/meetings/cancel", { session_id: sid });
      } catch (err) {
        ok = false;
        message = err instanceof ApiError && err.status === 409
          ? "이미 끝났거나 취소된 작업입니다."
          : errMsg(err) || "취소하지 못했습니다.";
      } finally {
        cancelGuard.end(ok && !stale());
      }
      try {
        if (stale()) return;
        store.set({ lastJobStage: "", work: null });
        lastWork.delete(sid);
        if (ok) {
          await ops.refreshRecoveryStatus();
          if (stale()) return;
        }
        await ops.refreshChat();
        if (stale()) return;
        await ops.refreshInputMode();
        if (stale()) return;
        store.set({ chatHint: message });
      } finally {
        if (!stale()) store.set({ cancelBusy: false });
      }
    },

    async refreshDoc(version = "current", variant) {
      const st = store.get();
      if (!st.sid || unreadable(st.sid)) return;
      const v = variant ?? st.currentVariant;
      if (v !== st.currentVariant) store.set({ currentVariant: v });
      const mySid = st.sid;
      const myReq = ++docSeq;
      const reqVersion = String(version ?? "current");
      let data: Record<string, unknown> | null = null;
      let failed = false;
      let htmlErr: unknown = null;
      try {
        const loaded = await getJSON(
          `/api/meetings/minutes/html?${q({ session_id: mySid, version: reqVersion, variant: v })}`,
        );
        data = loaded;
        if (loaded.html === undefined) failed = true;
      } catch (err) {
        failed = true;
        htmlErr = err;
      }
      if (myReq !== docSeq || store.get().sid !== mySid) return;
      if (!failed && data) {
        store.set({
          docHtml: String(data.html ?? ""),
          docFailed: false,
          docRaw: "",
          docIssuer: typeof data.issuer === "string" ? data.issuer : "",
          docError: "",
          docErrorVersion: null,
          currentVersion: typeof data.version === "number" ? data.version : store.get().currentVersion,
        });
      } else {
        await renderFallbackInner(reqVersion, v, mySid, myReq, htmlErr);
        if (myReq !== docSeq || store.get().sid !== mySid) return;
      }
      await afterDocLoadedInner(v, mySid, myReq);
    },

    async renderFallback(version = "current", variant) {
      const st = store.get();
      if (!st.sid) return;
      const v = variant ?? st.currentVariant;
      await renderFallbackInner(String(version ?? "current"), v, st.sid, ++docSeq);
    },

    async afterDocLoaded(variant) {
      const st = store.get();
      if (!st.sid) return;
      await afterDocLoadedInner(variant ?? st.currentVariant, st.sid, ++docSeq);
    },

    async refreshVersions() {
      const mySid = store.get().sid;
      if (!mySid) return;
      const myVersion = ++versionRead;
      const loaded = await loadVersionOptions(mySid);
      if (myVersion !== versionRead || store.get().sid !== mySid) return;
      applyVersionOptions(loaded);
    },

    async refreshHwpxStatus() {
      const st = store.get();
      const myStatus = ++hwpxStatusRead;
      const myBinding = bindingSeq;
      const template = st.hwpxTemplate;
      const variant = st.hwpxVariant;
      const variantQ = variant === "external" ? { variant } : {};
      if (!st.sid || !st.currentVersion) {
        store.set({ hwpxStatus: "", hwpxHref: null, hwpxStatusError: false });
        return;
      }
      interface HwpxRender { template?: string; variant?: string; exists?: boolean; verified?: boolean; plan_status?: string | null; error?: string | null; log?: string }
      let hit: HwpxRender | null = null;
      let statusErr: unknown = null;
      try {
        const data = await getJSON(
          `/api/meetings/hwpx/status?${q({ session_id: st.sid, version: String(st.currentVersion), ...variantQ })}`,
        );
        const renders = Array.isArray(data.renders) ? data.renders as HwpxRender[] : [];
        hit = renders.find((r) => r?.template === template && (r?.variant ?? "main") === variant) ?? null;
      } catch (err) {
        statusErr = err;
      }
      if (myStatus !== hwpxStatusRead || myBinding !== bindingSeq || store.get().sid !== st.sid
        || store.get().currentVersion !== st.currentVersion
        || store.get().hwpxTemplate !== template || store.get().hwpxVariant !== variant) return;
      if (statusErr) {
        // 같은 선택의 준비된 내려받기만 유지한다: 서식·결과 종류·판본이 바뀐 뒤 실패하면
        // 이전 선택의 주소는 지워 다른 문서를 받지 않게 한다.
        const keep = hwpxHrefMatchesSelection(store.get().hwpxHref, st.sid, st.currentVersion, template, variant);
        store.set({
          hwpxStatus: `HWPX 상태를 확인하지 못했습니다: ${errMsg(statusErr)}`,
          hwpxStatusError: true,
          ...(keep ? {} : { hwpxHref: null }),
        });
        return;
      }
      if (hit?.exists && hit?.verified) {
        store.set({
          hwpxHref: `/api/meetings/hwpx/download?${q({ session_id: st.sid, version: String(st.currentVersion), template, ...variantQ })}`,
          hwpxStatus: "HWPX 준비됨. 내려받기로 저장하세요.",
          hwpxStatusError: false,
        });
      } else if (hit && !hit.verified && (hit.exists || hit.error || hit.log || hit.plan_status)) {
        const reason = hit.error
          ?? (hit.plan_status === "blocked" ? "HWPX 렌더 계획을 세우지 못했습니다." : "HWPX 검증에 실패했습니다.");
        const lines = String(hit.log ?? "").split("\n").map((s) => s.trim()).filter(Boolean);
        const tail = lines.length ? lines[lines.length - 1].slice(0, 200) : "";
        store.set({ hwpxHref: null, hwpxStatus: `HWPX 만들기 실패: ${reason}${tail ? ` — ${tail}` : ""} 다시 만들기를 누르세요.`, hwpxStatusError: false });
      } else {
        store.set({ hwpxHref: null, hwpxStatus: "", hwpxStatusError: false });
      }
    },

    async onHwpxRender() {
      const st = store.get();
      if (!st.sid || !st.currentVersion) return;
      const template = st.hwpxTemplate;
      const variant = st.hwpxVariant;
      const myBinding = bindingSeq;
      const myRender = ++hwpxRenderSeq;
      const stale = () => myBinding !== bindingSeq || myRender !== hwpxRenderSeq || store.get().currentVersion !== st.currentVersion
        || store.get().hwpxTemplate !== template || store.get().hwpxVariant !== variant;
      store.set({ hwpxBusy: true, hwpxStatus: "HWPX 만드는 중입니다.", hwpxHref: null });
      try {
        await postJSON("/api/meetings/hwpx/render", {
          session_id: st.sid,
          version: st.currentVersion,
          template,
          ...(variant === "external" ? { variant } : {}),
        });
        if (stale()) return;
        await ops.refreshHwpxStatus();
      } catch (err) {
        if (stale()) return;
        const reason = (err as ApiError)?.data?.error ?? errMsg(err) ?? "알 수 없는 오류";
        // 렌더러 로그는 응답에 함께 오지만 지금까지 화면에 보이지 않았다(#189).
        // 마지막 줄(대개 실패 원인 한 줄)을 상태에 붙인다.
        const lines = String((err as ApiError)?.data?.log ?? "")
          .split("\n").map((s) => s.trim()).filter(Boolean);
        const tail = lines.length ? lines[lines.length - 1].slice(0, 200) : "";
        store.set({ hwpxStatus: `HWPX 만들기 실패: ${reason}${tail ? ` — ${tail}` : ""}` });
      } finally {
        if (myBinding === bindingSeq && myRender === hwpxRenderSeq) store.set({ hwpxBusy: false });
      }
    },

    onHwpxTemplateChange(value) {
      // 서식이 바뀌면 이전 서식의 내려받기를 즉시 치운다: 조회가 실패해도 남지 않게.
      const changed = value !== store.get().hwpxTemplate;
      store.set({ hwpxTemplate: value, hwpxBusy: false, ...(changed ? { hwpxHref: null, hwpxStatus: "", hwpxStatusError: false } : {}) });
      void ops.refreshHwpxStatus();
    },

    onHwpxVariantChange(value) {
      // 결과 종류가 바뀌면 이전 종류의 내려받기를 즉시 치운다: 조회가 실패해도 남지 않게.
      const changed = value !== store.get().hwpxVariant;
      store.set({ hwpxVariant: value, hwpxBusy: false, ...(changed ? { hwpxHref: null, hwpxStatus: "", hwpxStatusError: false } : {}) });
      void ops.refreshHwpxStatus();
    },

    onVersionChange(value) {
      const { sid, currentVariant } = store.get();
      if (!value || !sid) return;
      const read = { sid };
      explicitVersionRead = read;
      void ops.refreshDoc(value, currentVariant).finally(() => {
        if (explicitVersionRead === read) explicitVersionRead = null;
      });
    },

    onVariant(variant: "main" | "external") {
      void ops.refreshDoc(store.get().currentVersion ?? "current", variant);
    },

    async onCopy() {
      const mySid = store.get().sid;
      const myBinding = bindingSeq;
      const scoped = () => myBinding === bindingSeq && store.get().sid === mySid;
      const raw = store.get().currentMinutesRaw;
      if (!raw) {
        store.set({ copied: false, copyFailed: true, copyMsg: "복사할 회의록 내용이 없습니다. 내려받기를 이용하세요." });
        window.setTimeout(() => {
          if (!scoped()) return;
          const cur = store.get();
          if (cur.copyFailed) store.set({ copied: false, copyFailed: false, copyMsg: "" });
        }, COPY_FLASH_MS);
        return;
      }
      if (!navigator?.clipboard?.writeText) {
        store.set({ copyMsg: "이 브라우저에서는 복사를 지원하지 않습니다. 내려받기를 이용하세요." });
        return;
      }
      try {
        await navigator.clipboard.writeText(raw);
        if (!scoped()) return;
        store.set({ copied: true, copyFailed: false, copyMsg: "" });
      } catch (err) {
        if (!scoped()) return;
        const detail = err instanceof Error && err.message ? err.message : errMsg(err);
        store.set({ copied: false, copyFailed: true, copyMsg: `복사하지 못했습니다: ${detail} 화면에 보이는 회의록을 직접 선택해 복사하거나 내려받기를 이용하세요.` });
      }
      window.setTimeout(() => {
        if (!scoped()) return;
        const cur = store.get();
        if (cur.copied || cur.copyFailed) store.set({ copied: false, copyFailed: false, copyMsg: cur.copyFailed ? "" : cur.copyMsg });
      }, COPY_FLASH_MS);
    },

    async refreshWikiStatus() {
      const st = store.get();
      const read = ++wikiRead;
      const reflect = wikiReflectSeq;
      const myBinding = bindingSeq;
      const stale = () => read !== wikiRead || myBinding !== bindingSeq || store.get().sid !== st.sid
        || store.get().currentVersion !== st.currentVersion;
      if (!st.sid || !st.currentVersion) {
        store.set({ wikiLine: "", wikiStatusError: false, wikiErrorRetry: null, wikiDirections: null, wikiBlocked: false, wikiUrl: null, wikiApproveQs: [], wikiRequestId: null, wikiApprovable: false });
        return;
      }
      let data: Record<string, unknown>;
      try {
        data = await getJSON(
          `/api/meetings/wiki/status?${q({ session_id: st.sid, version: String(st.currentVersion) })}`,
        );
      } catch (err) {
        if (stale()) return;
        const unconnected = err instanceof ApiError && err.data?.block === "wiki-unconnected";
        if (unconnected) wikiPrivateRead(st.sid, err.data);
        if (reflect !== wikiReflectSeq) return;
        if (unconnected) {
          store.set({ wikiLine: "", wikiStatusError: false, wikiErrorRetry: null,
            wikiDirections: (err.data?.wiki_directions ?? null) as WikiDirections | null, wikiBlocked: false });
          return;
        }
        store.set({ wikiLine: `위키 반영 상태를 묻지 못했습니다: ${errMsg(err)}`, wikiStatusError: true, wikiErrorRetry: "status" });
        return;
      }
      if (stale()) return;
      wikiPrivateRead(st.sid, data);
      if (reflect !== wikiReflectSeq) return;
      const req = (data.request ?? null) as { status?: string; version?: number; request_id?: string; wiki_url?: string; questions?: Question[]; error?: string; block?: string } | null;
      const overview = (data.overview ?? null) as { reflected_version?: number | null } | null;
      const queue = (data.queue ?? null) as QueueInfo | null;
      applyJobQueue(st.sid, queue, "publish");
      const version = typeof data.version === "number" ? data.version : st.currentVersion;
      const url = req && (req.status === "done" || req.status === "existing") && typeof req.wiki_url === "string" && req.wiki_url
        ? req.wiki_url
        : null;
      const approveQs = req?.status === "needs_confirm" && Array.isArray(req.questions) && req.questions.length > 0
        ? req.questions
        : [];
      store.set({
        wikiLine: !req && data.withdrawn === true ? WIKI_WITHDRAWN_TEXT : wikiLineFor(req, overview, version, queue),
        wikiStatusError: false,
        wikiErrorRetry: null,
        wikiDirections: (data.wiki_directions ?? null) as WikiDirections | null,
        wikiBlocked: false,
        wikiUrl: url,
        wikiApproveQs: approveQs,
        wikiRequestId: req?.request_id ?? null,
        wikiApprovable: req?.status === "needs_confirm" && typeof req?.request_id === "string" && req?.block !== "resume_limit",
      });
    },

    async onWikiApprove() {
      const st = store.get();
      const answers = Object.entries(st.wikiDrafts)
        .map(([id, answer]) => ({ id, answer: answer.trim() }))
        .filter((a) => a.id && a.answer);
      if (answers.length === 0 && st.wikiApproveQs.length > 0) {
        store.set({ wikiLine: "답변을 한 건 이상 입력해야 이어집니다.", wikiErrorRetry: null });
        return;
      }
      if (!st.sid || !st.wikiRequestId) return;
      const mySid = st.sid;
      const myRequestId = st.wikiRequestId;
      const myVersion = st.currentVersion;
      const dup = wikiApprovePending;
      if (dup && dup.sid === mySid && dup.version === myVersion && dup.requestId === myRequestId) return;
      wikiApprovePending = { sid: mySid, version: myVersion, requestId: myRequestId };
      const myBinding = bindingSeq;
      const myApprove = ++wikiApproveSeq;
      const stale = () => myBinding !== bindingSeq || store.get().sid !== mySid
        || store.get().currentVersion !== myVersion;
      store.set({ wikiBusy: true, wikiLine: "승인 요청을 보내는 중입니다.", wikiStatusError: false, wikiErrorRetry: null });
      try {
        const data = await postJSON("/api/meetings/wiki/approve", {
          session_id: mySid,
          request_id: myRequestId,
          answers,
        });
        if (stale()) return;
        store.set({ wikiDrafts: {} });
        await ops.refreshWikiStatus();
        if (stale()) return;
        await ops.refreshRecoveryStatus();
        if (stale()) return;
        const rid = (data.request as { request_id?: string } | undefined)?.request_id;
        if (rid) void opsPollWiki(rid, store.get().currentVersion);
      } catch (err) {
        if (stale() || myApprove !== wikiApproveSeq) return;
        store.set({ wikiLine: `승인하지 못했습니다: ${errMsg(err)}`, wikiErrorRetry: "approve" });
      } finally {
        // 본문(초안·상태·폴링)은 stale이면 버리되, busy는 같은 회의에 머물렀으면
        // 판본이 바뀌었어도 이 요청이 켠 것이므로 끈다. 다른 회의로 옮겼으면 그
        // 회의의 새 요청이 켠 것일 수 있어 건드리지 않는다(옮기면 bind가 이미 껐다).
        // 겹친 새 승인이 있으면 세대(myApprove)로 가려 최신 것만 끈다.
        if (myApprove === wikiApproveSeq) {
          wikiApprovePending = null;
          if (store.get().sid === mySid) store.set({ wikiBusy: false });
        }
      }
    },

    async onWikiReflect() {
      const st = store.get();
      if (!st.sid || !st.currentVersion) return;
      const myBinding = bindingSeq;
      const stale = () => myBinding !== bindingSeq || store.get().sid !== st.sid
        || store.get().currentVersion !== st.currentVersion;
      const rec = st.recovery;
      if ((rec?.action === "wiki_approve" || st.wikiApprovable) && st.wikiRequestId) {
        store.set({ wikiLine: "보류 중인 요청이 있습니다. 아래 승인 버튼으로 이어가세요. 새 요청을 만들지 않았습니다.", wikiErrorRetry: null });
        await ops.refreshWikiStatus();
        await ops.refreshRecoveryStatus();
        return;
      }
      if (rec?.action === "wiki_resume" && rec?.request_id) {
        const dupResume = wikiReflectPending;
        if (dupResume && dupResume.sid === st.sid && dupResume.version === st.currentVersion) return;
        wikiReflectPending = { sid: st.sid, version: st.currentVersion };
        const myReflect = ++wikiReflectSeq;
        const reflectStale = () => stale() || myReflect !== wikiReflectSeq;
        store.set({ wikiBtnDisabled: true, wikiLine: "반영 이어하기를 요청하는 중입니다.", wikiStatusError: false, wikiErrorRetry: null });
        try {
          const data = await postJSON("/api/meetings/wiki/resume", {
            session_id: st.sid,
            request_id: rec.request_id,
          });
          if (reflectStale()) return;
          store.set({ wikiLine: "반영을 이어합니다.", wikiErrorRetry: null });
          await ops.refreshWikiStatus();
          if (reflectStale()) return;
          await ops.refreshRecoveryStatus();
          if (reflectStale()) return;
          const rid = (data.request as { request_id?: string } | undefined)?.request_id;
          if (rid) void opsPollWiki(rid, store.get().currentVersion);
        } catch (err) {
          if (reflectStale()) return;
          store.set({ wikiLine: `등재 이어하기 실패: ${errMsg(err)}`, wikiErrorRetry: "reflect" });
        } finally {
          if (myReflect === wikiReflectSeq) wikiReflectPending = null;
          if (!stale()) store.set({ wikiBtnDisabled: store.get().recovery?.action === "ops" });
        }
        return;
      }
      const dupRequest = wikiReflectPending;
      if (dupRequest && dupRequest.sid === st.sid && dupRequest.version === st.currentVersion) return;
      wikiReflectPending = { sid: st.sid, version: st.currentVersion };
      const myReflect = ++wikiReflectSeq;
      const reflectStale = () => stale() || myReflect !== wikiReflectSeq;
      try {
        store.set({ wikiBtnDisabled: true, wikiLine: "위키 반영을 준비하는 중입니다.", wikiStatusError: false, wikiErrorRetry: null, wikiBlocked: false });
        let data: Record<string, unknown>;
        try {
          data = await postJSON("/api/meetings/wiki/request", {
            session_id: st.sid,
            version: st.currentVersion,
          });
        } catch (err) {
          if (reflectStale()) return;
          const blocked = err instanceof ApiError && (err.data?.block === "wiki-publish-off" || err.data?.block === "wiki-publish-unconnected");
          store.set({ wikiLine: blocked ? errMsg(err) : `위키 반영 요청 실패: ${errMsg(err)}`,
            wikiBtnDisabled: false, wikiErrorRetry: blocked ? null : "reflect",
            wikiDirections: err instanceof ApiError ? (err.data?.wiki_directions ?? store.get().wikiDirections) as WikiDirections | null : store.get().wikiDirections,
            wikiBlocked: !!blocked });
          return;
        }
        if (reflectStale()) return;
        if (Array.isArray(data.needs_confirm)) {
          ops.openWikiDialog((data.preview ?? {}) as WikiPreview, (data.needs_confirm ?? []) as WikiNeed[]);
          store.set({ wikiLine: "확인할 항목이 있습니다. 내용을 확인하고 확정하세요.", wikiBtnDisabled: false, wikiErrorRetry: null, wikiBlocked: false });
          return;
        }
        store.set({
          wikiLine: data.reused
            ? "이미 반영 요청된 판본입니다. 상태를 확인합니다."
            : "반영 요청을 받았습니다. 반영 대기 중입니다.",
          wikiErrorRetry: null,
          wikiBlocked: false,
        });
        await ops.refreshWikiStatus();
        if (reflectStale()) return;
        await ops.refreshRecoveryStatus();
        if (reflectStale()) return;
        store.set({ wikiBtnDisabled: false });
        const rid = (data.request as { request_id?: string } | undefined)?.request_id;
        if (rid) void opsPollWiki(rid, store.get().currentVersion);
      } finally {
        if (myReflect === wikiReflectSeq) wikiReflectPending = null;
      }
    },

    openWikiDialog(preview, needs, dlgMode = "wiki", sha256) {
      wikiCtx = { preview: preview ?? {}, needs: needs ?? [], sha256 };
      const labels = (needs ?? []).map((n) => n?.label).filter(Boolean) as string[];
      const effect = dlgMode === "confirm"
        ? (store.get().autoPublish
          ? "확정하면 이 판본을 최종본으로 표시하고 위키 등록을 함께 요청합니다. 확정은 회의당 한 번이며, 이후 판본은 위키에 반영 버튼으로 올립니다."
          : "확정하면 이 판본을 최종본으로 표시합니다. 확정은 회의당 한 번입니다.")
        : "확정하면 원본 보관과 위키 반영을 함께 요청합니다.";
      store.set({
        wikiDlgMode: dlgMode,
        wikiHead: labels.length > 0
          ? `다음을 확인해 주세요: ${labels.join(", ")} — ${effect}`
          : `내용을 확인하고 확정하세요. ${effect}`,
        wikiPreview: preview ?? {},
        wikiNeeds: needs ?? [],
        wikiDate: preview?.meeting_date ?? "",
        wikiProject: preview?.project && preview.project !== "일반 회의" ? preview.project : "",
        wikiDlgStatus: "",
        wikiOpen: true,
      });
    },

    async onConfirmOpen() {
      const st = store.get();
      if (!st.sid || !st.currentVersion) return;
      const mySid = st.sid;
      const myVersion = st.currentVersion;
      const myBinding = bindingSeq;
      const myOpen = ++confirmOpenSeq;
      const stale = () => myBinding !== bindingSeq || store.get().sid !== mySid
        || store.get().currentVersion !== myVersion || myOpen !== confirmOpenSeq;
      store.set({ confirmLine: "확정할 내용을 확인하는 중입니다.", confirmFailed: false });
      try {
        const data = await postJSON("/api/meetings/minutes/confirm", {
          session_id: mySid,
          version: myVersion,
        });
        if (stale()) return;
        store.set({ autoPublish: data.auto_publish === true, confirmLine: "", confirmFailed: false });
        ops.openWikiDialog(
          (data.preview ?? {}) as WikiPreview,
          (data.needs_confirm ?? []) as WikiNeed[],
          "confirm",
          typeof data.sha256 === "string" ? data.sha256 : undefined,
        );
      } catch (err) {
        if (stale()) return;
        const confirmed = err instanceof ApiError ? (err.data?.confirmed as Confirmation | undefined) : undefined;
        if (confirmed) store.set({ confirmed });
        const noRetryHint = isApprovalRequiredError(err) || (err instanceof ApiError && err.status === 403);
        store.set(confirmed
          ? { confirmLine: confirmLineFor(confirmed), confirmFailed: false }
          : noRetryHint
            ? { confirmLine: errMsg(err), confirmFailed: true }
            : { confirmLine: `확정하지 못했습니다: ${errMsg(err)} 다시 확정해 주세요.`, confirmFailed: true });
      }
    },

    async onWikiConfirm() {
      const ctx = wikiCtx;
      const inst = ctx ? { sid: store.get().sid, version: store.get().currentVersion } : null;
      if (!ctx || !inst?.sid) return;
      const mySid = inst.sid;
      const myVersion = inst.version;
      const myBinding = bindingSeq;
      const myCtx = ctx;
      const myConfirm = ++wikiConfirmSeq;
      const stale = () => myBinding !== bindingSeq || store.get().sid !== mySid
        || store.get().currentVersion !== myVersion;
      const releaseBusy = () => {
        if (store.get().sid === mySid && myConfirm === wikiConfirmSeq) store.set({ wikiConfirmBusy: false });
      };
      if (store.get().wikiDlgMode === "confirm") {
        store.set({ wikiConfirmBusy: true });
        try {
          const data = await postJSON("/api/meetings/minutes/confirm", {
            session_id: inst.sid,
            version: ctx.preview?.version ?? inst.version,
            sha256: ctx.sha256,
            confirmed: true,
            meeting_date: store.get().wikiDate,
            project: store.get().wikiProject,
          });
          if (stale()) return;
          if (Array.isArray(data.needs_confirm)) {
            ops.openWikiDialog((data.preview ?? {}) as WikiPreview, (data.needs_confirm ?? []) as WikiNeed[], "confirm", ctx.sha256);
            store.set({ wikiDlgStatus: "아직 확인할 항목이 있습니다. 입력 후 다시 확정하세요." });
            return;
          }
          const confirmed = (data.confirmed ?? null) as Confirmation | null;
          if (wikiCtx === myCtx) wikiCtx = null;
          store.set({ wikiOpen: false, confirmed, confirmLine: confirmLineFor(confirmed), confirmFailed: false });
          const pub = (data.publish ?? null) as { ok?: boolean; error?: string; reused?: boolean; request?: { request_id?: string } } | null;
          if (pub && pub.ok === false) {
            store.set({ wikiLine: `확정했지만 위키 등록을 요청하지 못했습니다: ${pub.error ?? "사유 미상"} — 위키에 반영 버튼으로 다시 요청하세요.`, wikiErrorRetry: "reflect" });
            await ops.refreshRecoveryStatus();
          } else if (pub) {
            await ops.refreshWikiStatus();
            if (stale()) return;
            if (pub.reused) store.set({ wikiLine: "이미 반영 요청된 판본입니다. 상태를 확인합니다.", wikiErrorRetry: null });
            await ops.refreshRecoveryStatus();
            if (stale()) return;
            const rid = pub.request?.request_id;
            if (rid) void opsPollWiki(rid, myVersion);
          }
        } catch (err) {
          if (stale()) return;
          store.set({ wikiDlgStatus: `확정하지 못했습니다: ${errMsg(err)}` });
        } finally {
          releaseBusy();
        }
        return;
      }
      store.set({ wikiConfirmBusy: true });
      try {
        const data = await postJSON("/api/meetings/wiki/request", {
          session_id: inst.sid,
          version: ctx.preview?.version ?? inst.version,
          confirmed: true,
          meeting_date: store.get().wikiDate,
          project: store.get().wikiProject,
        });
        if (stale()) return;
        if (Array.isArray(data.needs_confirm)) {
          store.set({ wikiDlgStatus: "아직 확인할 항목이 있습니다. 입력 후 다시 확정하세요." });
          ops.openWikiDialog((data.preview ?? {}) as WikiPreview, (data.needs_confirm ?? []) as WikiNeed[]);
          store.set({ wikiDlgStatus: "아직 확인할 항목이 있습니다. 입력 후 다시 확정하세요." });
          return;
        }
        if (wikiCtx === myCtx) wikiCtx = null;
        store.set({
          wikiOpen: false,
          wikiLine: data.reused
            ? "이미 반영 요청된 판본입니다. 상태를 확인합니다."
            : "반영 요청을 받았습니다. 반영 대기 중입니다.",
          wikiErrorRetry: null,
        });
        await ops.refreshWikiStatus();
        if (stale()) return;
        const rid = (data.request as { request_id?: string } | undefined)?.request_id;
        if (rid) void opsPollWiki(rid, myVersion);
      } catch (err) {
        if (stale()) return;
        store.set({ wikiDlgStatus: `확정하지 못했습니다: ${errMsg(err)}` });
      } finally {
        releaseBusy();
      }
    },

    async refreshRecoveryStatus() {
      const st = store.get();
      const myRecovery = ++recoveryRead;
      const myBinding = bindingSeq;
      const version = st.currentVersion ?? "current";
      const stale = () => myRecovery !== recoveryRead || myBinding !== bindingSeq ||
        store.get().sid !== st.sid || store.get().currentVersion !== st.currentVersion;
      if (!st.sid) {
        store.set({ recovery: null, recoveryLine: "", recoveryDetail: "", recoveryStatusError: false, recoveryStatusMessage: "", reviewResume: false, transcriptCheck: false, wikiBtnLabel: "위키에 반영", wikiBtnDisabled: false, wikiBtnTitle: "", wikiDirections: null, wikiBlocked: false });
        return;
      }
      let data: Recovery | null = null;
      try {
        data = await getJSON(
          `/api/meetings/recovery/status?${q({ session_id: st.sid, version: String(version) })}`,
          AbortSignal.timeout(12000),
        ) as Recovery;
      } catch (err) {
        if (stale()) return;
        store.set({ recoveryDetail: errMsg(err), recoveryStatusMessage: recoveryReadError(err), recoveryStatusError: true });
        return;
      }
      if (stale()) return;
      const failure = failureText(data);
      const directions = (data?.wiki_directions ?? null) as WikiDirections | null;
      const publishOff = !!directions && !directions.publish.connected;
      const noPublisherHere = publishOff
        ? data?.reason_code === "ingest_backend_missing" || !!data?.phase?.startsWith("ingest_")
        : !has("wiki-menu") && data?.reason_code === "ingest_backend_missing";
      let recoveryLine = failure ? failure.line
        : data && data.phase && RECOVERY_LINE_PHASES.has(data.phase)
            && !noPublisherHere
            && (WIKI_FEATURES || !data.phase.startsWith("ingest_")) && data.action_detail
          ? data.action_detail
          : "";
      let recoveryDetail = failure ? failure.detail : "";
      if (failure && data) {
        const jid = typeof data.job_id === "string" ? data.job_id : "";
        if (data.recoverability === "ops" && jid && !recoveryLine.includes(jid)) {
          recoveryLine = `${recoveryLine} (작업 식별자 ${jid})`;
        }
        const extra = typeof data.action_detail === "string" ? data.action_detail.trim() : "";
        if (extra && extra !== recoveryLine && !recoveryDetail.includes(extra)) {
          recoveryDetail = [recoveryDetail, extra].filter(Boolean).join(" ");
        }
      }
      const reviewResume = !!data && data.action === "review_resume";
      let wikiBtnLabel = "위키에 반영";
      let wikiBtnDisabled = false;
      let wikiBtnTitle = "";
      if (data?.reason_code === "existing_wiki") {
        wikiBtnDisabled = true;
        wikiBtnLabel = "기존 위키 문서 확인됨";
        wikiBtnTitle = "같은 회의의 기존 위키 문서가 연결돼 있습니다.";
      } else if (data?.action === "wiki_resume") {
        wikiBtnDisabled = false;
        wikiBtnLabel = "반영 이어하기";
        wikiBtnTitle = "멈춘 곳부터 반영을 이어합니다.";
      } else if (data?.action === "wiki_approve") {
        wikiBtnDisabled = true;
        wikiBtnTitle = "확인 질문에 답하고 아래 승인 버튼을 누르세요. 위키에 반영 버튼은 보류 중인 동안 새 요청을 만들지 않습니다.";
      } else if (data?.action === "ops") {
        wikiBtnDisabled = true;
        wikiBtnTitle = "운영자 확인을 기다리는 중입니다. 확인이 끝나면 반영이 이어집니다.";
      }
      const reflectPending = wikiReflectPending;
      if (reflectPending && reflectPending.sid === st.sid && reflectPending.version === st.currentVersion) wikiBtnDisabled = true;
      const transcriptCheck = !!data && data.action === "transcript_check";
      const reviewJob = data?.review_job;
      const submissionError = store.get().reviewRequestError;
      const clearReviewError = reviewJob && submissionError && reviewJob.base_version === submissionError.version &&
        reviewJob.job_id !== submissionError.previousJobId;
      const current = store.get();
      const waiting = current.lastFetchStage && current.chatDisabled && !current.chatSettled;
      const failureHint = waiting || chatBusy(current) ? "" : failureChatHint(data);
      store.set({ recovery: data, recoveryLine, recoveryDetail, recoveryStatusError: false, recoveryStatusMessage: "", reviewResume, reviewObservedAt: Date.now(), transcriptCheck, wikiBtnLabel, wikiBtnDisabled, wikiBtnTitle, wikiDirections: directions,
        ...(failureHint ? { chatHint: failureHint } : {}),
        ...(clearReviewError ? { reviewRequestError: null } : {}),
      });
      if (data?.review_job?.job_id && WORKING_STAGES.has(data.review_job.stage) && following !== st.sid) {
        void followActiveJob(data.review_job.job_id);
      }
    },

    /** 분량 미달 안내의 두 버튼: 그대로 작성 / 대화 언어 바꿔 다시 전사. */
    async onTranscriptDecision(opts: TranscribeOptions) {
      const sid = store.get().sid;
      if (!sid) return;
      const scope = meetingScope(store, sid);
      store.set({ transcriptBusy: true });
      try {
        await requestTranscribe(sid, opts);
        scope.set({ transcriptCheck: false, recoveryLine: "요청을 접수했습니다. 진행 상황은 화면 아래에서 확인하세요." });
      } catch (err) {
        scope.set({ recoveryLine: `요청을 보내지 못했습니다: ${errMsg(err)}` });
      } finally {
        scope.set({ transcriptBusy: false });
      }
    },

    async onReviewResume() {
      const st = store.get();
      const version = st.currentVersion;
      if (!st.sid || !version || !st.reviewResume || st.reviewRequestVersion === version) return;
      const binding = bindingSeq;
      const sameMeeting = () => binding === bindingSeq && store.get().sid === st.sid;
      const stale = () => !sameMeeting() || store.get().currentVersion !== version;
      const clearRequest = () => {
        if (sameMeeting() && store.get().reviewRequestVersion === version) store.set({ reviewRequestVersion: null });
      };
      const press = authorPress(meetingAuthorModel(st.sid), { voice: false });
      store.set({ reviewRequestVersion: version, reviewRequestError: null });
      try {
        const agreed = mustAskExcerpts(press) ? await askToSendExcerpts(press) : press;
        const data = await withReferenceConsent(
          (consent) => postJSON<{ job_id: string; status: string }>("/api/meetings/review/resume", withPress({
            session_id: st.sid,
            version,
            ...(consent ? { reference_consent: consent } : {}),
          }, agreed)),
          () => !stale(),
        );
        if (stale()) { clearRequest(); return; }
        store.set({ reviewRequestVersion: null, reviewResume: false, recoveryLine: "", recoveryDetail: "",
          recovery: { ...store.get().recovery, review_job: {
            job_id: data.job_id, stage: data.status || "queued", base_version: version,
          } },
        });
        void reg.flow?.pollJob(data.job_id, true);
      } catch (err) {
        if (stale()) { clearRequest(); return; }
        store.set({ reviewRequestVersion: null, reviewRequestError: { version, previousJobId: st.recovery?.review_job?.job_id, line: recoveryReadError(err) } });
        await ops.refreshRecoveryStatus();
      }
    },

    async loadTranscript() {
      const sid = store.get().sid;
      if (!sid) return;
      const read = ++transcriptRead;
      const binding = bindingSeq;
      const mine = () => read === transcriptRead && binding === bindingSeq && store.get().sid === sid;
      store.set({ transcript: { status: "loading", segments: [], highlights: [], error: "" } });
      let rawHighlights: unknown = [];
      let revision: string | undefined;
      try {
        const segments = await loadSegmentPages(
          (offset) => getJSON<{ segments?: unknown; next_offset?: unknown; highlights?: unknown; transcript_revision?: string }>(
            `/api/meetings/transcript/segments?session_id=${encodeURIComponent(sid)}&offset=${offset}`,
          ).then((page) => {
            if (offset === 0) {
              rawHighlights = page.highlights;
              revision = page.transcript_revision;
            } else if (revision !== page.transcript_revision) {
              throw new ApiError("녹취가 바뀌었습니다. 다시 불러오세요.", 409, {});
            }
            return page;
          }),
          mine,
        );
        if (segments === null || !mine()) return;
        const highlights = cleanHighlights(rawHighlights, segments.length);
        const error = rawHighlights === null ? "하이라이트를 읽지 못했습니다. 잠시 뒤 다시 불러오세요." : "";
        store.set({ transcript: reconcileHighlights({
          status: segments.length > 0 ? "ready" : "empty", segments, revision, highlights, error,
        }) });
      } catch (err) {
        if (!mine()) return;
        highlightWrites.clear();
        // 서버는 시간 정보가 있는 녹취가 아직 없으면 404로 답한다: 오류가 아니라 「아직 없음」이다.
        const notYet = err instanceof ApiError && err.status === 404;
        store.set({ transcript: { status: notYet ? "empty" : "error", segments: [], highlights: [], error: notYet ? "" : errMsg(err) } });
      }
    },

    async toggleTranscriptHighlight(index) {
      const st = store.get();
      const sid = st.sid;
      if (!sid || st.transcript.status !== "ready" || st.transcript.error) return;
      if (!Number.isInteger(index) || index < 0 || index >= st.transcript.segments.length) return;
      const scope = meetingScope(store, sid);
      const on = !st.transcript.highlights.includes(index);
      if (highlightWrites.get(index)?.highlight === on) return;
      const write: HighlightWrite = { highlight: on, revision: st.transcript.revision };
      highlightWrites.set(index, write);
      const current = () => scope.active() && highlightWrites.get(index) === write;
      try {
        const data = await postJSON<{ highlights?: unknown }>("/api/meetings/transcript/highlight", {
          session_id: sid, index, highlight: on, transcript_revision: write.revision,
        });
        if (!current()) return;
        const cur = store.get().transcript;
        if (cur === st.transcript) {
          highlightWrites.delete(index);
          scope.set({ transcript: { ...cur, highlights: cleanHighlights(data.highlights, cur.segments.length) } });
          return;
        }
        write.result = "saved";
      } catch (err) {
        if (!current()) return;
        write.result = { error: errMsg(err) };
      }
      scope.set({ transcript: reconcileHighlights(store.get().transcript) });
    },

    setView(view) {
      store.set({
        view,
        viewTouched: true,
        unreadDoc: view === "doc" ? false : store.get().unreadDoc,
        unreadChat: view === "chat" ? false : store.get().unreadChat,
      });
    },

    setChatDraft(text) {
      store.set({ chatDraft: text, emptyAnswerArmed: false });
    },

    setAnswerDraft(qid, text) {
      store.set({ answerDrafts: { ...store.get().answerDrafts, [qid]: text }, emptyAnswerArmed: false });
    },

    setReviewAnswerDraft(qid, text) {
      store.set({ reviewAnswerDrafts: { ...store.get().reviewAnswerDrafts, [qid]: text } });
    },

    setWikiDraft(qid, text) {
      store.set({ wikiDrafts: { ...store.get().wikiDrafts, [qid]: text } });
    },

    setWikiDate: textField("wikiDate"),

    setWikiProject: textField("wikiProject"),

    setWikiOpen(open) {
      if (!open) wikiCtx = null;
      store.set({ wikiOpen: open });
    },

    setAutoScroll(near) {
      const cur = store.get();
      if (cur.chatAutoScroll === near && (near || cur.jumpVisible)) {
        if (!near && !cur.jumpVisible) store.set({ jumpVisible: true });
        return;
      }
      store.set({ chatAutoScroll: near, jumpVisible: !near });
    },

    jumpToBottom() {
      store.set({ chatAutoScroll: true, jumpVisible: false });
    },
  };

  async function opsPollWiki(requestId: string, version: number | null, tries = 1200) {
    const sid = store.get().sid;
    const stale = () => store.get().sid !== sid || store.get().currentVersion !== version;
    if (!sid || stale()) return;
    for (let i = 0; i < tries; i++) {
      await new Promise((r) => window.setTimeout(r, 3000));
      if (stale()) return;
      let data: Record<string, unknown>;
      try {
        data = await getJSON(
          `/api/meetings/wiki/status?${q({ session_id: sid, version: String(version) })}`,
        );
      } catch (err) {
        if (stale()) return;
        store.set({ wikiLine: `위키 반영 상태를 묻지 못했습니다: ${errMsg(err)}`, wikiStatusError: true, wikiErrorRetry: "status" });
        continue;
      }
      if (stale()) return;
      applyJobQueue(sid, (data.queue ?? null) as QueueInfo | null, "publish");
      const req = (data.request ?? null) as { status?: string; request_id?: string } | null;
      if (!req || req.request_id !== requestId) {
        await ops.refreshWikiStatus();
        return;
      }
      if (req.status === "done" || req.status === "needs_confirm" || req.status === "failed") {
        await ops.refreshWikiStatus();
        return;
      }
      // 대기 중에도 따라가기를 멈추지 않고 순번을 보여준다(옛 2분 중단을 60분까지).
      // 순번이 풀리면(실행 시작) 기본 상태로 되돌린다 — 옛 문구가 굳지 않게 매번 갱신한다.
      if (req.status === "pending" || req.status === "running") {
        const base = WIKI_STATUS_TEXT[req.status] ?? "위키 반영 중";
        const line = queueText((data.queue ?? null) as QueueInfo | null);
        store.set({ wikiLine: line ? `${base} · ${line}` : base, wikiStatusError: false, wikiErrorRetry: null });
      }
      if (i === tries - 1) {
        await ops.refreshWikiStatus();
        if (stale()) return;
        const line = store.get().wikiLine;
        store.set({ wikiLine: `${line} (60분이 지나도 진행 중입니다. 실패가 아닙니다. 새로 고치거나 목록에서 이 회의를 다시 열어 확인하세요.)` });
      }
    }
  }

  opsCache = ops;
  return ops;
}

/** 열린 회의록이 보는 동안 다른 화면이 새 판본을 저장하면 따라간다. 버전 목록이 가리키는
 *  최신판보다 새 판본이 오면 본문을 새로 읽는다. 옛 판본을 골라 보고 있으면 목록만
 *  고쳐 「현재」 표시가 낡은 판본에 남지 않게 한다. */
export async function followLiveVersion(
  session: { session_id?: unknown; minutes_current_version?: unknown } | null | undefined,
): Promise<boolean> {
  const sid = typeof session?.session_id === "string" ? session.session_id : "";
  const v = session?.minutes_current_version;
  if (!sid || typeof v !== "number" || !Number.isInteger(v) || v <= 0) return false;
  const st = store.get();
  if (st.sid !== sid) return false;
  const known = st.versionIndex?.current_version ?? st.currentVersion;
  if (known != null && v <= known) return false;
  if (st.currentVersion != null && v <= st.currentVersion) return false;
  const following =
    st.versionIndex == null || st.currentVersion == null || st.currentVersion === st.versionIndex.current_version;
  if (following) {
    const before = st.currentVersion;
    await wsOp().refreshDoc("current", st.currentVariant);
    const shown = store.get();
    if (shown.sid === sid && shown.currentVersion != null && (before == null || shown.currentVersion > before)) {
      announceNote(`새 판본 v${shown.currentVersion}를 표시합니다.`);
    }
    return true;
  }
  const myVersion = ++versionRead;
  const loaded = await loadVersionOptions(sid);
  if (store.get().sid !== sid || myVersion !== versionRead) return false;
  if (loaded.error) {
    applyVersionOptions(loaded);
    return false;
  }
  store.set({ versionIndex: loaded.index, confirmed: loaded.confirmed, mayConfirm: loaded.mayConfirm, autoPublish: loaded.autoPublish, confirmLine: confirmLineFor(loaded.confirmed), confirmFailed: false, versionError: "" });
  return true;
}

onLive((msg) => {
  if (msg.t === "signed-out") forgetTranscriptRequests();
  if (msg.t === "minutes.accepted" && msg.session_id === store.get().sid) void wsOp().refreshInputMode();
  if (msg?.t === "session" && msg.session && typeof msg.session.session_id === "string") {
    void followLiveVersion(msg.session);
  }
});

function createWorkspace(): WorkspaceCtl {
  const ops = wsOp();
  return {
    sid: ops.sid,
    bind: ops.bind,
    reveal: ops.reveal,
    hide: ops.hide,
    onStageChange: ops.onStageChange,
    refreshChat: ops.refreshChat,
    refreshDoc: ops.refreshDoc,
    refreshWikiStatus: ops.refreshWikiStatus,
  };
}

reg.wsPast = createWorkspace();
