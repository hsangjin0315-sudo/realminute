// 선택한 회의 화면의 동작 가능 여부. 머리글 메뉴와 문서 칸이 같은 판단을 쓰도록 한곳에 둔다.
import { failureText } from "../../lib/fail-cause.ts";
import { WORKING_STAGES } from "../../lib/policy.ts";
import type { Recovery, VersionRecord } from "../../types.ts";

/** 이 단계에서는 작업이 판본을 쓰는 중이라 직접 편집을 열지 않는다(답변 대기는 열어 둔다). */
export const WRITING_STAGES = new Set(["queued", "running", "transcribed", "authoring"]);

export interface GateInput {
  currentVariant: string;
  currentVersion: number | null;
  latestVersion: number | null | undefined;
  stage: string;
  coEditors?: string[];
}

export function coEditBlockReason(names: string[] | undefined): string {
  const list = (names ?? []).filter((n) => !!n);
  if (!list.length) return "";
  return `${list.map((n) => `${n}님`).join(", ")}이 회의록을 고치는 중입니다. 끝난 뒤에 열어 주세요.`;
}

/** 고칠 수 없는 이유 한 줄. 고칠 수 있으면 "". */
export function editBlockReason(g: GateInput): string {
  if (g.currentVariant === "external") return "기록용에서만 고칠 수 있습니다.";
  if (g.latestVersion != null && g.currentVersion !== g.latestVersion) return `현재 판본(v${g.latestVersion})에서만 고칠 수 있습니다.`;
  if (WRITING_STAGES.has(g.stage)) return "작업이 끝난 뒤 고칠 수 있습니다.";
  return coEditBlockReason(g.coEditors);
}

export function oldVersionNotice(
  currentVersion: number | null,
  latestVersion: number | null | undefined,
): string {
  if (currentVersion == null || latestVersion == null) return "";
  if (currentVersion === latestVersion) return "";
  return `이전 판본(v${currentVersion})을 보고 있습니다. 최신 판본은 v${latestVersion}입니다.`;
}

/** 일하는 중이거나 확인 질문을 기다리는 중인가(PC 오른쪽 칸의 기본을 대화로 둘 때). */
export function needsChat(stage: string): boolean {
  return WORKING_STAGES.has(stage) || stage === "awaiting_answer";
}

/** 빈 열린 노트의 안내 문구와 「회의록 만들기」 단추 여부. 판본 없이 취소된 회의는 idle처럼 다시 만들 수 있다. */
export function emptyNote(stage: string, transcriptCheck: boolean, silentAudio: boolean): {
  body: string;
  offerMake: boolean;
  failed: boolean;
} {
  if (stage === "awaiting_answer") {
    return { body: "확인 질문에 답하면 작성합니다.", offerMake: false, failed: false };
  }
  if (stage === "failed" || stage === "unclear_retry_needed") {
    return { body: "작업이 끝나지 못했습니다.", offerMake: !transcriptCheck, failed: true };
  }
  if (stage === "transcript_low") {
    return { body: "전사된 내용이 적어 회의록 작성을 멈췄습니다.", offerMake: false, failed: false };
  }
  if (stage === "idle" || stage === "cancelled" || stage === "transcript_completed" || stage === "simulated" || !stage) {
    return {
      body: silentAudio ? "소리가 없는 녹음입니다." : "아직 회의록이 없습니다.",
      offerMake: !transcriptCheck,
      failed: false,
    };
  }
  return { body: "작성 중입니다.", offerMake: false, failed: false };
}

export function docEmptyTitleHidden(stage: string, failureCalloutShown: boolean): boolean {
  return emptyNote(stage, false, false).failed && failureCalloutShown;
}

export function effectiveEmptyStage(stage: string, recoveryPhase?: string): string {
  if (recoveryPhase === "minutes_failed" && stage !== "awaiting_answer" && !WRITING_STAGES.has(stage)) {
    return "failed";
  }
  return stage;
}

export const AUDIO_ARRIVAL_PHASES = new Set(["auto-stop-uncertain", "chunk-gap"]);

export function transcriptionRejectionHint(recovery?: Recovery | null): string {
  if (recovery?.phase !== "minutes_failed" || recovery.action !== "ops" || recovery.fail_code !== "transcribe") return "";
  if (recovery.fail_transcription_rejected !== true) return "";
  return "음성 인식 서비스가 요청을 거부했습니다. 회의 제목과 날짜를 운영자에게 알려 주세요.";
}

export function transcriptFailureCTA(
  recoveryPhase: string | undefined,
  recoveryLine: string,
  recovery?: Recovery | null,
): { line: string; showDocRetry: boolean } | null {
  if (!recoveryLine || AUDIO_ARRIVAL_PHASES.has(recoveryPhase ?? "")) return null;
  const operator = transcriptionRejectionHint(recovery);
  if (operator) return { line: operator, showDocRetry: false };
  const line = recovery?.recoverability === "ops" ? failureText(recovery)?.line ?? recoveryLine : recoveryLine;
  return { line, showDocRetry: recoveryPhase === "minutes_failed" };
}

/** 실행 기록(작성·검토 md)이 있는 종류. 내부판의 「자세히」 메뉴가 링크로 보인다. */
export function traceKinds(record: VersionRecord | undefined): { kind: "author" | "review"; label: string }[] {
  const trace = record?.trace ?? {};
  const items: { kind: "author" | "review"; label: string }[] = [];
  const author = trace.actual_author as { md_path?: string; md?: string } | undefined;
  const review = trace.actual_review as { md_path?: string; md?: string } | undefined;
  if (author?.md_path || author?.md) items.push({ kind: "author", label: "작성 실행 기록" });
  if (review?.md_path || review?.md) items.push({ kind: "review", label: "검토 실행 기록" });
  return items;
}

export function generationComplete(stage: string, doc: {
  loaded: boolean;
  variant: string;
  viewedVersion: number | null;
  latestVersion: number | null | undefined;
}): boolean {
  return stage === "review_pending" && doc.loaded && doc.variant === "main"
    && doc.viewedVersion != null && doc.viewedVersion === doc.latestVersion;
}
