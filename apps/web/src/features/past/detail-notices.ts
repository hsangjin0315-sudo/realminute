import type { Session } from "../../types.ts";
import { bucketOf, canEndPausedRecording, canFinalizeReceived, isStalled } from "../../lib/policy.ts";
import { dropoutText, isMemoOnly, isSilentAudio } from "./audio-check.ts";
import { recordingIssues } from "./recording-issues.ts";

export type DetailNoticeKey =
  | "deleted"
  | "stalled"
  | "backup"
  | "finalize"
  | "unsafe"
  | "hold"
  | "issues"
  | "dropout"
  | "silent";

const PRIORITY: DetailNoticeKey[] = [
  "deleted",
  "stalled",
  "backup",
  "finalize",
  "unsafe",
  "hold",
  "issues",
  "dropout",
  "silent",
];

export function visibleDetailNotices(s: Session | null | undefined): DetailNoticeKey[] {
  if (!s) return [];
  const deleted = s.status === "deleted" || bucketOf(s) === "deleted";
  const stalled = !s.recording_finish_requested && isStalled(s);
  const backup = !stalled && canEndPausedRecording(s);
  const finalize = !deleted && canFinalizeReceived(s);
  const silent = isSilentAudio(s);
  const unsafe = silent && !isMemoOnly(s);
  const hold = !deleted && !silent && s.review_stage === "transcript_low";
  const issues = recordingIssues(s).length > 0;
  const dropout = !silent && dropoutText(s) !== "";
  const silentInfo = silent && !unsafe;
  const shown = new Set<DetailNoticeKey>();
  if (deleted) shown.add("deleted");
  if (stalled) shown.add("stalled");
  if (backup) shown.add("backup");
  if (finalize) shown.add("finalize");
  if (unsafe) shown.add("unsafe");
  if (hold) shown.add("hold");
  if (issues) shown.add("issues");
  if (dropout) shown.add("dropout");
  if (silentInfo) shown.add("silent");
  return PRIORITY.filter((key) => shown.has(key));
}
