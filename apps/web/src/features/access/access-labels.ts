import { NAMELESS } from "./projects-api.ts";
import { formatAuditAction, roleLabel, type AccessRole, type AuditEvent } from "./access-store.ts";

export interface AccessNames {
  readable: ReadonlyMap<string, { title: string; date: string }>;
  allRows: ReadonlyMap<string, { date: string; recorder: string }>;
  people: ReadonlyMap<string, string>;
  projects: ReadonlyMap<string, string>;
}

export const NAMELESS_ACCOUNT = "이름 없는 계정";

export function accountHint(id: string): string {
  return id.startsWith("local:") ? id.slice(-6) : id;
}

export function personName(id: string | null | undefined, name: string | null | undefined, developer: boolean): string {
  const shown = (name ?? "").trim();
  if (shown && shown !== id && shown !== NAMELESS) return shown;
  if (!id) return "-";
  return developer ? id : `${NAMELESS_ACCOUNT} (${accountHint(id)})`;
}

export function meetingLine(sid: string, names: AccessNames): string {
  const open = names.readable.get(sid);
  if (open) return [open.title || "제목 없는 회의", open.date].filter(Boolean).join(" · ");
  const row = names.allRows.get(sid);
  if (row) return ["제목을 볼 수 없는 회의", row.date, `녹음 ${row.recorder}`].filter(Boolean).join(" · ");
  return "삭제되었거나 찾을 수 없는 회의";
}

export function auditLine(event: AuditEvent, names: AccessNames, developer: boolean) {
  const action = event.action ?? "";
  const sid = event.session_id ?? "";
  const user = event.subject?.user;
  const account = action.startsWith("auth/");
  let target = "";
  if (account) target = names.people.get(sid) ?? "";
  else if (action.startsWith("unassigned/")) target = "관리자가 접수한 임시 녹음";
  else if (sid) target = meetingLine(sid, names);
  else if (event.project) target = names.projects.get(event.project) ?? "이름을 알 수 없는 프로젝트";
  const detail: string[] = [];
  if (user) detail.push(personName(user, event.subject?.name || names.people.get(user), false));
  if (event.subject?.group) detail.push(`그룹 ${event.subject.group}`);
  if (event.role !== undefined) detail.push(roleLabel(event.role as AccessRole | null));
  if (/^\d+$/.test(String(event.version ?? ""))) detail.push(`판본 ${event.version}`);
  return {
    who: personName(event.actor, event.actor_name || names.people.get(event.actor ?? ""), false),
    action: formatAuditAction(action),
    target,
    detail,
    ids: developer
      ? [event.actor, action, sid, user, event.project, event.sha256?.slice(0, 8)].filter(Boolean).join(" · ")
      : "",
  };
}
