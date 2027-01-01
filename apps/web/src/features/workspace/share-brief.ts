export class BriefRequestTracker {
  private seq = 0;

  next(): number {
    this.seq += 1;
    return this.seq;
  }

  current(): number {
    return this.seq;
  }

  isCurrent(id: number): boolean {
    return id === this.seq;
  }
}

export type ShareBriefStatus = "ready" | "missing" | "stale";
export type ShareBriefSource = "ai" | "manual" | "none";

export interface ShareBriefState {
  status: ShareBriefStatus;
  source: ShareBriefSource;
  stale: boolean;
  brief: string;
  html: string;
  sourceSha256: string;
}

export type ShareBriefStateOutcome =
  | { ok: true; state: ShareBriefState; keepDraft?: boolean }
  | { ok: false; error: string; conflict?: boolean };

export interface ShareBriefStateHandlers {
  setState: (state: ShareBriefState) => void;
  setDraft: (draft: string) => void;
  setEditing: (editing: boolean) => void;
  setMessage: (msg: string) => void;
  setConflict: (conflict: boolean) => void;
  setBusy: (busy: boolean) => void;
}

export function shareBriefContextKey(
  sid: string | null | undefined,
  version: number | null | undefined,
  account: { id?: string | null; who?: string | null; screen?: string | null } | null | undefined,
): string {
  const accountKey = account ? `${account.id ?? ""}:${account.who ?? ""}` : "";
  return `${sid ?? ""}::${version ?? ""}::${accountKey}`;
}

export function canShareBrief(state: ShareBriefState | null): boolean {
  return !!state && state.status === "ready" && !state.stale && state.brief.trim().length > 0;
}

export function shareBriefSourceLabel(source: ShareBriefSource): string {
  if (source === "ai") return "AI 작성";
  if (source === "manual") return "직접 입력";
  return "";
}

export function shareBriefStatusMessage(state: ShareBriefState): string {
  if (state.status === "stale") {
    return "회의록이 수정되어 이전 공유 요약은 공유할 수 없습니다. 새 공유문을 직접 입력해 저장하세요.";
  }
  if (state.status === "missing") {
    return "이 판본의 공유 요약이 없습니다. 회의록 본문은 그대로 유지되며 아래에서 직접 입력할 수 있습니다.";
  }
  return "";
}

export function parseShareBriefPayload(data: Record<string, unknown>): ShareBriefState {
  const rawStatus = data.status;
  const rawSource = data.source;
  const status: ShareBriefStatus =
    rawStatus === "ready" || rawStatus === "stale" || rawStatus === "missing"
      ? rawStatus
      : "missing";
  const source: ShareBriefSource =
    rawSource === "ai" || rawSource === "manual" || rawSource === "none"
      ? rawSource
      : "none";
  const stale = data.stale === true || status === "stale";
  const brief = !stale && typeof data.brief === "string" ? data.brief : "";
  const html = !stale && typeof data.brief_html === "string" ? data.brief_html : "";
  const sourceSha256 = typeof data.source_sha256 === "string" ? data.source_sha256 : "";
  return {
    status: stale ? "stale" : (brief ? status : "missing"),
    source,
    stale,
    brief,
    html,
    sourceSha256,
  };
}

export function settleShareBriefState(
  tracker: BriefRequestTracker,
  id: number,
  outcome: ShareBriefStateOutcome,
  handlers: ShareBriefStateHandlers,
): void {
  if (!tracker.isCurrent(id)) return;
  if (outcome.ok) {
    handlers.setState(outcome.state);
    handlers.setConflict(false);
    if (outcome.keepDraft) {
      handlers.setEditing(true);
      handlers.setMessage("최신 판본을 불러왔습니다. 입력한 내용을 확인한 뒤 저장하세요.");
    } else {
      handlers.setDraft(outcome.state.brief);
      handlers.setEditing(!canShareBrief(outcome.state));
      handlers.setMessage(shareBriefStatusMessage(outcome.state));
    }
  } else {
    handlers.setConflict(outcome.conflict === true);
    handlers.setMessage(outcome.error);
  }
  handlers.setBusy(false);
}
