import type { Session } from "../../types.ts";
import type { Tone } from "../../ui/status.tsx";
import { badgeOf, isStalled } from "../../lib/policy.ts";
import { isSilentAudio } from "./audio-check.ts";

export const STALL_BADGE = "업로드 끊김";

export function renderedRowBadge(s: Session): { text: string; tone: Tone } {
  if (s.recording_finish_pending) return { text: "보관 확인 중", tone: "progress" };
  if (isStalled(s)) return { text: STALL_BADGE, tone: "warn" };
  if (isSilentAudio(s)) return { text: "소리 없음", tone: "danger" };
  if (s.status === "preparing") return { text: "준비 중", tone: "neutral" };
  return badgeOf(s);
}
