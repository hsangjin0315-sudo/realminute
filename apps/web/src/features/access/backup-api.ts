import { getJSON, postJSON } from "../../lib/api.ts";

const BACKUP_API = "/api/backup";

export interface BackupStatus {
  available: boolean;
  source: string;
  configured: boolean;
  dest: string;
  daily_at: string;
  last_success: string | null;
  last_error: string | null;
  pending_delete: string;
}

export interface Snapshot { id: string; day: string; time: string }

export interface DeletedMeeting { id: string; title: string; deleted_at: string | null; in_trash: boolean }

export type BackupAction =
  | { action: "setup"; dest: string; daily_at: string; key: string }
  | { action: "run" }
  | { action: "restore"; snapshot: string; target: string }
  | { action: "purge"; meeting_id: string; confirm: string };

export const loadBackup = () => getJSON<{ status: BackupStatus }>(BACKUP_API).then((r) => r.status);
export const loadSnapshots = () => getJSON<{ snapshots: Snapshot[] }>(`${BACKUP_API}?view=snapshots`).then((r) => r.snapshots);
export const loadDeletedMeetings = () => getJSON<{ meetings: DeletedMeeting[] }>(`${BACKUP_API}?view=meetings`).then((r) => r.meetings);
export const sendBackup = (body: BackupAction) => postJSON<{ outcome: string; status: BackupStatus }>(BACKUP_API, body);

export const RUN_RESULTS: Record<string, string> = {
  completed: "백업을 마쳤습니다.",
  "already-completed": "이번 회차 백업은 이미 마쳤습니다.",
  empty: "백업할 자료가 아직 없습니다.",
  deferred: "자료를 사용 중이라 백업을 미뤘습니다. 잠시 뒤 다시 시도하세요.",
};

export const meetingName = (meeting: DeletedMeeting) => meeting.title || `제목 비공개 회의 (${meeting.id})`;

export async function eraseMeeting(meeting: DeletedMeeting, ask: (name: string) => Promise<boolean>) {
  if (!(await ask(meetingName(meeting)))) return null;
  return sendBackup({ action: "purge", meeting_id: meeting.id, confirm: meeting.id });
}
