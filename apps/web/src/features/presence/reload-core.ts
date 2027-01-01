export interface ReloadState {
  recording: boolean;
  outboxChunks: boolean;
  composing: boolean;
  unsavedInfo: boolean;
  unsavedMemo: boolean;
  minutesEdit: boolean;
  dialogOpen: boolean;
  lastInputAt: number | null;
  now: number;
}

export const QUIET_MS = 3000;
export const RECHECK_MS = 2000;

export type ReloadBlocker = "recording" | "outboxChunks" | "composing" | "unsavedInfo" | "unsavedMemo" | "minutesEdit" | "dialogOpen" | "typing";

export function reloadBlockers(s: ReloadState): ReloadBlocker[] {
  const out: ReloadBlocker[] = [];
  if (s.recording) out.push("recording");
  if (s.outboxChunks) out.push("outboxChunks");
  if (s.composing) out.push("composing");
  if (s.unsavedInfo) out.push("unsavedInfo");
  if (s.unsavedMemo) out.push("unsavedMemo");
  if (s.minutesEdit) out.push("minutesEdit");
  if (s.dialogOpen) out.push("dialogOpen");
  if (s.lastInputAt !== null && s.now - s.lastInputAt < QUIET_MS) out.push("typing");
  return out;
}

export const canReload = (s: ReloadState): boolean => reloadBlockers(s).length === 0;

export type Staleness = "fresh" | "auto" | "manual";

export function staleness(serverScreen: unknown, ownScreen: number, reloadedFor: string | null | undefined): Staleness {
  if (typeof serverScreen !== "number" || !Number.isFinite(serverScreen) || serverScreen <= ownScreen) return "fresh";
  if (reloadedFor === undefined || reloadedFor === String(serverScreen)) return "manual";
  return "auto";
}
