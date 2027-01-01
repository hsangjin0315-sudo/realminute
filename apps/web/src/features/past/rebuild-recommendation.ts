import { canFinalizeReceived } from "../../lib/policy.ts";
import type { RebuildRecommendations, Session } from "../../types.ts";
import { isSilentAudio } from "./audio-check.ts";

export function rebuildRecommendation(reasons: RebuildRecommendations, canTranscribe: boolean, canWrite: boolean) {
  const transcribe = canTranscribe && reasons.speech_language_changed === true;
  const transcript = canWrite && reasons.transcript_changed === true;
  const info = canWrite && reasons.meeting_info_changed === true;
  const write = transcript || info;
  let text = "";
  if (transcribe && write) {
    const change = info ? "대화 언어 설정과 회의 정보가 바뀌" : "대화 언어 설정이 바뀌";
    text = `${change}${transcript ? "었고 새 녹취록이 저장됐습니다." : "었습니다."} 녹취록을 먼저 다시 전사하는 것을 추천합니다.`;
  } else if (transcribe) {
    text = "대화 언어 설정이 바뀌어 녹취록 다시 전사를 추천합니다.";
  } else if (transcript && info) {
    text = "새 녹취록과 변경한 회의 정보를 반영하려면 회의록 다시 작성을 추천합니다.";
  } else if (transcript) {
    text = "새 녹취록을 반영하려면 회의록 다시 작성을 추천합니다.";
  } else if (info) {
    text = "회의 정보가 바뀌어 회의록 다시 작성을 추천합니다.";
  }
  return { transcribe, write, text };
}

export function rebuildChoices(selected: Session, o: { deleted: boolean; confirmed: boolean }) {
  const reasons = selected.rebuild_recommendations;
  const available = !!reasons && !o.deleted && selected.status !== "preparing" && selected.status !== "recording"
    && !canFinalizeReceived(selected) && !o.confirmed;
  const canTranscribe = available && !isSilentAudio(selected) && (reasons.can_retranscribe ?? true);
  const canWrite = available && (reasons.can_rewrite ?? (!!selected.minutes_current_version && selected.transcribe_status === "completed"));
  return { canTranscribe, canWrite, recommended: reasons ? rebuildRecommendation(reasons, canTranscribe, canWrite) : null };
}
