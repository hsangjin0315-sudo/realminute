import { fmtKoDuration } from "../../lib/format.ts";
import type { Session } from "../../types.ts";

const UNCOVERED_MIN_SEC = 60;
// Counted chunks are about a second each, not exactly: a backup of a long meeting can read a few percent short.
const UNCOVERED_SHARE = 0.05;

export function backupCoverageText(s: Session, backupId: string): string {
  if (s.status !== "completed") return "";
  const source = (s.backup_sources ?? []).find((b) => b.session_id === backupId);
  if (!source?.upload_complete) return "";
  const length = s.merge_info?.sources?.find((m) => m.label === backupId)?.duration_sec ?? source.received_chunks;
  const main = s.duration_seconds;
  if (typeof length !== "number" || !main) return "";
  const offset = (Date.parse(source.recording_started_at ?? "") - Date.parse(s.recording_started_at ?? "")) / 1000;
  const covered = Number.isFinite(offset)
    ? Math.min(main, Math.max(0, Math.min(main + (s.paused_total_sec ?? 0), offset + length) - Math.max(0, offset)))
    : Math.min(main, length);
  if (main - covered <= Math.min(main / 2, Math.max(UNCOVERED_MIN_SEC, main * UNCOVERED_SHARE))) return "";
  const heard = covered < 1 ? "1초 미만" : fmtKoDuration(covered);
  return `본 녹음 ${fmtKoDuration(main)} 중 ${heard}만 녹음`;
}

export function backupMissedRemainingSilence(s: Session): boolean {
  return !!s.merge_info?.sources?.some((m) => s.backup_sources?.some((b) => b.session_id === m.label));
}
