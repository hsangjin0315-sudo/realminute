import type { LinkState, LiveSummary } from "../../lib/live-core.ts";
import type { Session } from "../../types.ts";

interface FinishSource {
  id: string;
  name: string;
  state: string;
  affected: boolean;
}

type Scope = "device" | "backup" | "meeting";
type Recorder = { id: string | null; backup: boolean; paused: boolean };

const UNKNOWN = "기기 상태 미확인";
const WAITING = "기기 종료·음성 보관 확인 대기";
const SAVED = "음성 보관 완료";

export function recordingSources(
  meeting: LiveSummary | Session | null | undefined,
  current: Recorder | null,
  link: LinkState,
) {
  const connected = link === "up" || link === "poll";
  const scope: Scope = current?.backup ? "backup" : current && (!meeting || !connected) ? "device" : "meeting";
  const mainId = meeting?.session_id ?? current?.id ?? "local";
  const mainIsHere = !!current && !current.backup;
  const localState = current?.paused ? "이 기기 · 일시정지 중" : "이 기기 · 녹음 중";
  function state(source: {
    status?: string | null;
    saved?: boolean;
    pending?: boolean;
    unverified?: boolean;
    acknowledged?: boolean;
    stalled?: boolean;
    sealed?: boolean;
    paused?: boolean;
  }): string {
    if (source.saved) return source.unverified ? "확인된 구간 보관 · 나머지 원본 확인 필요" : SAVED;
    if (source.acknowledged) return "기기 종료 확인 · 음성 원본 확인 필요";
    if (source.pending) return !connected || source.stalled ? `연결 확인 필요 · ${WAITING}` : WAITING;
    if (!connected || !source.status) return UNKNOWN;
    if (source.stalled) return "음성 수신 끊김 · 기기 상태 미확인";
    if (source.sealed) return "녹음 종료 · 음성 보관 확인 대기";
    if (source.paused) return "일시정지로 확인됨";
    if (source.status === "recording") return "종료 확인 전";
    return "녹음 종료 · 음성 보관 미확인";
  }
  const named = (role: string, owner?: string | null) => owner?.trim() ? `${role} · ${owner.trim()}` : role;
  const main: FinishSource = {
    id: mainId,
    name: named("본 녹음", meeting?.owner_name),
    state: mainIsHere ? localState : state({
      status: meeting?.status,
      saved: meeting?.recording_upload_complete,
      acknowledged: meeting?.recording_finish_acknowledged,
      pending: meeting?.recording_finish_pending,
      unverified: meeting?.recording_finish_main_unverified
        ?? (meeting?.recording_finish_unverified && !meeting.backup_sources?.some((source) => source.recording_finish_unverified)),
      stalled: meeting?.recording_stalled,
      sealed: meeting?.relay_sealed,
      paused: meeting?.paused,
    }),
    affected: mainIsHere || (!current && meeting?.status === "recording"),
  };
  const backups: FinishSource[] = (meeting?.backup_sources ?? []).map((backup) => {
    const here = !!current?.backup && backup.session_id === current.id;
    return {
      id: backup.session_id,
      name: named("예비 녹음", backup.owner_name),
      state: here ? localState : state({
        status: backup.status,
        saved: backup.upload_complete,
        acknowledged: backup.recording_finish_acknowledged,
        pending: backup.finish_pending,
        unverified: backup.recording_finish_unverified,
        stalled: backup.recording_stalled,
        sealed: backup.relay_sealed,
        paused: backup.paused,
      }),
      affected: here || (scope === "meeting" && backup.status === "recording"),
    };
  });
  if (current?.backup && !backups.some((backup) => backup.id === current.id)) {
    backups.push({ id: current.id ?? "local-backup", name: "예비 녹음", state: localState, affected: true });
  }
  const sources = [main, ...backups];
  return {
    scope,
    requested: !!meeting?.recording_finish_requested,
    pending: !!meeting?.recording_finish_pending || (meeting?.backup_sources ?? []).some((source) => source.finish_pending),
    partial: !!meeting?.recording_finish_unverified || (meeting?.backup_sources ?? []).some((source) => source.recording_finish_unverified),
    affected: sources.filter((source) => source.affected),
    others: sources.filter((source) => !source.affected),
    sources,
  };
}

export function recordingFinishReady(s: Session): boolean {
  return !s.recording_finish_requested || (
    s.recording_upload_complete === true && s.recording_finish_pending === false
    && !(s.backup_sources ?? []).some((source) => source.finish_pending)
  );
}
