import type { BackupSource, LiveSummary, RecordingFinishRequest } from "./live-core.ts";
import { formatMeetingWhen } from "./when-format.ts";
import { createStore } from "./store.ts";
export function sameProjectRecordings(sessions: LiveSummary[], project: { project: string; projectId?: string; projectSource?: string }, exclude?: string | null): LiveSummary[] {
  return sessions.filter((s) => s.session_id !== exclude && s.status === "recording"
    && s.recording_source === "portal_recording" && (project.projectId
      ? s.project_id === project.projectId && (s.project_source ?? "") === (project.projectSource ?? "")
      : !!project.project.trim() && !s.project_id && s.project?.trim() === project.project.trim()));
}
/** The backup recording this meeting now. One at a time (server recording/backups.py). */
export function activeBackup(s: { backup_sources?: BackupSource[] | null }): BackupSource | undefined {
  return (s.backup_sources ?? []).find((b) => b.status === "recording");
}
type JoinSubject = {
  status?: string | null; recording_source?: string | null;
  backup_sources?: BackupSource[] | null; relay_sealed?: boolean | null;
  recording_finish_requested?: RecordingFinishRequest | null;
};
export type MeetingJoinBlock = "ended" | "not-portal" | "sealed" | "backup-taken";
export type JoinBlock = MeetingJoinBlock | "no-meeting" | "invalid-backup" | "unverified" | "busy" | "offline";
export const JOIN_REASONS: Record<JoinBlock, string> = {
  "no-meeting": "함께 녹음할 회의를 찾을 수 없습니다. 목록에서 그 회의를 다시 열어 보세요.",
  "not-portal": "이 회의는 함께 녹음을 지원하지 않는 방식으로 녹음 중입니다.",
  "ended": "이미 마친 회의라 함께 녹음할 수 없습니다. 메모는 이 노트에 쓰세요.",
  "sealed": "마치는 중이라 함께 녹음할 수 없습니다. 메모는 이 노트에 쓰세요.",
  "backup-taken": "이미 다른 기기가 함께 녹음하고 있어 하나만 붙일 수 있습니다.",
  "invalid-backup": "함께 녹음 요청이 올바르지 않습니다. 목록에서 그 회의를 다시 열어 시도하세요.",
  "unverified": "함께 녹음할 회의를 확인하지 못했습니다. 연결을 확인하고 다시 시도하세요.",
  "busy": "이 기기는 다른 녹음을 하고 있습니다. 그 녹음을 마친 뒤 함께 녹음하세요.",
  "offline": "서버에 연결되면 함께 녹음할 수 있습니다.",
};
export function joinReason(code: string, fallback = ""): string {
  return Object.hasOwn(JOIN_REASONS, code) ? JOIN_REASONS[code as JoinBlock] : fallback;
}
export function joinBlock(s: JoinSubject): MeetingJoinBlock | null {
  if (s.status !== "recording") return "ended";
  if (s.recording_source !== "portal_recording") return "not-portal";
  if (s.relay_sealed || s.recording_finish_requested) return "sealed";
  if (activeBackup(s)) return "backup-taken";
  return null;
}
export function backupReady(s: JoinSubject | undefined | null): boolean {
  return !!s && joinBlock(s) === null;
}
export function backupText(sources: BackupSource[] | null | undefined): string {
  const names = (sources ?? []).map((b) => `${b.owner_name || "다른 기기"}${
    b.upload_complete ? " (음성 보관 완료)" : b.status === "recording" ? " (종료 확인 전)" : " (음성 보관 미확인)"}`);
  return names.length ? `예비 녹음: ${names.join(", ")}` : "";
}

export interface JoinDevice {
  recordsAny: boolean;
  recordsSid: string | null;
  link: string;
}
export type JoinOffer =
  | { kind: "hidden" }
  | { kind: "ready" }
  | { kind: "blocked"; reason: string };
export function joinOffer(s: LiveSummary | undefined | null, device: JoinDevice): JoinOffer {
  if (!s || s.status !== "recording") return { kind: "hidden" };
  const sid = s.session_id;
  if (sid && device.recordsSid === sid) return { kind: "hidden" };
  const code: JoinBlock | null = device.link === "down" || device.link === "net" ? "offline"
    : joinBlock(s) ?? (device.recordsAny ? "busy" : null);
  return code ? { kind: "blocked", reason: JOIN_REASONS[code] } : { kind: "ready" };
}
export interface DockJoin { sid: string; status: string; }
export function dockJoin(row: LiveSummary | undefined | null, device: JoinDevice, refusal: { again: boolean } | null): DockJoin | null {
  if (!row?.session_id || joinOffer(row, device).kind !== "ready") return null;
  if (refusal && !refusal.again) return null;
  const name = (row.owner_name ?? "").trim();
  return { sid: row.session_id, status: `${name ? `${name}님이` : "다른 기기에서"} 녹음 중 · ${refusal ? "다시 함께 녹음할 수 있습니다" : "함께 녹음할 수 있습니다"}` };
}
export function recordingStateLabel(o: { paused: boolean; backupOf: string | null; ownerName?: string | null }): string {
  if (o.paused) return "일시정지 중";
  if (!o.backupOf) return "녹음 중";
  const name = (o.ownerName ?? "").trim();
  return name ? `함께 녹음 중 · ${name}의 녹음` : "함께 녹음 중";
}
export function joinableRecordings(sessions: LiveSummary[], exclude?: string | null): LiveSummary[] {
  return sessions.filter((s) => s.session_id !== exclude && s.status === "recording");
}
export function recordingPresenceText(summary: {
  status?: string | null; owner_name?: string | null;
  paused?: boolean | null; recording_stalled?: boolean | null; relay_sealed?: boolean | null;
  recording_finish_requested?: RecordingFinishRequest | null;
} | undefined | null): string {
  if (summary?.status !== "recording") return "";
  if (summary.paused || summary.recording_stalled || summary.relay_sealed || summary.recording_finish_requested) return "";
  const name = (summary.owner_name ?? "").trim();
  return name ? `녹음 중 · ${name}` : "녹음 중";
}
export function listRecordingText(summary: LiveSummary | undefined | null): string {
  const text = recordingPresenceText(summary);
  const backup = text && summary ? activeBackup(summary) : undefined;
  return backup ? `${text} · 함께 ${backup.owner_name?.trim() || "다른 기기"}` : text;
}

export function joinRowLabel(meeting: LiveSummary, seconds = false): string {
  const title = meeting.title?.trim();
  const recorder = meeting.owner_name?.trim();
  const owner = recorder ? ` · 녹음: ${recorder}` : "";
  if (title) return title + owner;
  const start = /^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})/.exec(meeting.session_id);
  const day = formatMeetingWhen({ meetingDate: meeting.meeting_date || (start && `${start[1]}-${start[2]}-${start[3]}`) });
  const time = start ? `${start[4]}:${start[5]}${seconds ? ":" + start[6] : ""}` : meeting.meeting_time;
  return [[day, time].filter(Boolean).join(" "), "녹음 중인 회의"].filter(Boolean).join(" · ") + owner;
}

export function joinRowLabels(meetings: LiveSummary[]): string[] {
  const labels = meetings.map((meeting) => joinRowLabel(meeting));
  const duplicate = (rows: string[], label: string) => rows.indexOf(label) !== rows.lastIndexOf(label);
  const fine = labels.map((label, i) => duplicate(labels, label) ? joinRowLabel(meetings[i], true) : label);
  const detailed = fine.map((label, i) => {
    if (meetings[i].title?.trim() || !duplicate(fine, label)) return label;
    const sid = meetings[i].session_id;
    const tail = sid.replace(/^\d{8}_\d{6}_/, "");
    return `${label} · ${tail || sid}`;
  });
  return detailed.map((label, i) => !meetings[i].title?.trim() && duplicate(detailed, label)
    ? `${label} · ${meetings[i].session_id}` : label);
}

function blockSignature(row: LiveSummary | undefined): string {
  return row ? JSON.stringify([row.status, row.recording_source, !!row.relay_sealed, activeBackup(row)?.session_id ?? ""]) : "";
}
type Refusal = { sid: string; reason: string; again: boolean; signature: string };
export const joinRefusal = createStore<Refusal>({ sid: "", reason: "", again: false, signature: "" });
export const refuseJoin = (sid: string, reason: string, again = false, against?: LiveSummary) =>
  joinRefusal.set({ sid, reason, again, signature: blockSignature(against) });
export const clearJoinRefusal = () => joinRefusal.set({ sid: "", reason: "", again: false, signature: "" });
export function standingRefusal(refusal: Refusal, sid: string, row: LiveSummary | undefined): Refusal | null {
  return refusal.sid === sid && refusal.reason && refusal.signature === blockSignature(row) ? refusal : null;
}

/** What the person chose: a meeting's sid to write memos in, { record } to record along with it, "separate", or null (back). */
export type JoinChoice = string | { record: string } | null;
type Choice = { meetings: LiveSummary[]; choose: (choice: JoinChoice) => void };
export const recordingJoinChoice = createStore<{ pending: Choice | null }>({ pending: null });
export function chooseRecording(meetings: LiveSummary[]): Promise<JoinChoice> {
  return new Promise((resolve) => recordingJoinChoice.set({ pending: { meetings, choose: (choice) => {
    recordingJoinChoice.set({ pending: null }); resolve(choice);
  } } }));
}
