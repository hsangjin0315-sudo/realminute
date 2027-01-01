// 녹음 문제 기록 표시(#217). 서버의 recording_issues를 목록 배지와 상세 목록으로 보인다.
import type { RecordingIssue, Session } from "../../types.ts";

export function recordingIssues(s: Session): RecordingIssue[] {
  const issues = s.recording_issues;
  if (!Array.isArray(issues)) return [];
  const shown = issues.filter((i) =>
    i && typeof i.label === "string" && i.label.trim() && typeof i.detail === "string" && i.detail.trim()
    && displayEligible(s, i));
  if (shown.some((i) => i.kind === "language_mismatch")) return shown.filter((i) => i.kind !== "transcript_low");
  return shown;
}

function transcriptHealthy(s: Session): boolean {
  return s.transcript_check?.low === false;
}

function displayEligible(s: Session, i: RecordingIssue): boolean {
  if (i.kind === "audio_gap") return i.outcome !== "fixed";
  if (i.kind === "language_mismatch") {
    return i.outcome === "unresolved" && !transcriptHealthy(s)
      && (!s.minutes_current_version || s.review_stage === "transcript_low");
  }
  if (i.kind === "transcript_low") {
    if (i.outcome !== "unresolved" && i.outcome !== "partial") return false;
    return !transcriptHealthy(s);
  }
  if (i.kind === "quiet_audio" || i.kind === "noisy_audio" || i.kind === "long_silence") return false;
  return true;
}

export function languageCoversLow(s: Session): boolean {
  const issues = s.recording_issues;
  if (!Array.isArray(issues)) return false;
  const low = issues.some((i) => i && i.kind === "transcript_low"
    && (i.outcome === "unresolved" || i.outcome === "partial") && !transcriptHealthy(s));
  return low && recordingIssues(s).some((i) => i.kind === "language_mismatch");
}

/** 목록 행 경고 배지: 첫 문제 라벨에 나머지는 "+N". 없으면 null. */
export function issueBadgeText(s: Session): string | null {
  const issues = recordingIssues(s);
  if (issues.length === 0) return null;
  const first = issues[0].label.trim();
  return issues.length > 1 ? `${first} +${issues.length - 1}` : first;
}

/** 문제의 빠진 구간 문구(「00:00:10–00:00:16」 나열). 없으면 빈 문자열. */
export function issueRangeText(issue: RecordingIssue): string {
  if (!Array.isArray(issue.ranges)) return "";
  return issue.ranges
    .filter((r) => Array.isArray(r) && r.length === 2 && typeof r[0] === "string" && typeof r[1] === "string")
    .map(([a, b]) => `${a}–${b}`)
    .join(", ");
}

const KIND_GUIDANCE: Record<string, string> = {
  audio_gap: "빠진 구간은 회의록에 없습니다.",
  transcript_low: "전사 품질이 낮습니다. 운영자에게 문의하세요.",
  language_mismatch: "대화 언어 설정을 확인한 뒤 다시 전사하세요.",
  long_silence: "말소리가 감지되지 않았습니다. 해당 구간을 들어 녹음 상태를 확인해 주세요.",
};

const LANGUAGE_WITH_LOW = "대화 언어 설정을 확인한 뒤 다시 전사하세요. 개선되지 않으면 운영자에게 문의하세요.";

export function issueGuidance(issue: RecordingIssue, combined = false): string {
  if (issue.outcome === "fixed") return "자동 처리를 마쳤습니다. 녹취에서 이름·수치를 확인해 주세요.";
  if (issue.kind === "audio_gap" && issue.outcome === "unresolved") return "남은 녹음에서 소리를 읽지 못했습니다.";
  if (combined && issue.kind === "language_mismatch") return LANGUAGE_WITH_LOW;
  return KIND_GUIDANCE[issue.kind] ?? "전사된 이름·수치가 맞는지 확인해 주세요.";
}

export function issueDetailText(issue: RecordingIssue): string {
  const range = issueRangeText(issue);
  const fallback = issue.fallback.trim();
  return [issue.detail.trim(), range ? `확인 구간: ${range}` : "", fallback ? `대처 기록: ${fallback}` : ""]
    .filter(Boolean).join(" ");
}
