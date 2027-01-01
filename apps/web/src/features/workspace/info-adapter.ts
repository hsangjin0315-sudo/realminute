// 회의 정보 줄의 편집 모드와 AI가 바꾼 정보의 되돌리기: 서버와 주고받는 요청 모양을 한 곳에 모은다.
// 서버 쪽이 확정되면 이 파일만 맞추면 된다.
//
//  저장(본문과 함께):  POST /api/meetings/minutes/edit
//    { session_id, base_version, minutes, hwpx_template, shared_edit,
//      info?: { title, meeting_date, meeting_time, venue, participants_text, agenda, project } }
//    - info는 정보 줄에서 고친 칸만 보낸다. 고치지 않은 칸은 다른 사람이 저장한 최신 값을 유지한다.
//    - meeting_date: "YYYY-MM-DD".  meeting_time: "14:00~15:00" · "14:00~"(끝 시각 없음) · ""(없음), 회의 시간대 기준.
//    - project: 사업·과제 이름 글자(목록에서 골랐으면 그 이름, 기타면 직접 쓴 글, 없음이면 "").
//    - 본문만 그대로여도(minutes가 base와 같아도) info가 있으면 새 판본을 만든다.
//
//  AI가 바꾼 정보 되돌리기:  POST /api/meetings/info/undo
//    { session_id, change_id, direction: "undo" | "redo" }
//    세션의 info_changes: [{ id, field, before, after, by: "ai", version, state: "applied" | "undone" }]
//    field는 title · meeting_date · meeting_time · venue · participants_text · agenda · project 중 하나다.
import { postJSON } from "../../lib/api.ts";
import { confirmNewViewers, isNewViewersError } from "../../lib/new-viewers.ts";
import type { InfoChange, ProjectOption, Session } from "../../types.ts";
import { clockRange } from "../../lib/when-format.ts";
import { isEmptyProjectText, type NoteInfo } from "../note/note-store.ts";

/** 편집 모드에서 고치는 정보 줄 값. */
export interface InfoDraft {
  title: string;
  date: string;
  timeStart: string;
  timeEnd: string;
  venue: string;
  participantsText: string;
  agenda: string;
  projectValue: string;
  projectEtc: string;
}

export interface EditInfoPayload {
  title: string; meeting_date: string; meeting_time: string;
  venue: string; participants_text: string; agenda: string; project: string;
}

export const PROJECT_ETC_VALUE = "__etc__";

/** 편집을 열 때의 값: 노트 정보(서버 저장본)에 일시를 더한다. */
export function infoDraftFrom(session: Session | null | undefined, info: NoteInfo): InfoDraft {
  const range = clockRange(
    (session as { recording_started_at?: string } | null | undefined)?.recording_started_at,
    session?.duration_seconds,
    session?.time_zone,
  );
  return {
    title: info.title,
    date: (session?.meeting_date ?? "").slice(0, 10),
    timeStart: typeof session?.meeting_time === "string" ? session.meeting_time.split("~")[0] : range.start,
    timeEnd: typeof session?.meeting_time === "string" ? session.meeting_time.split("~")[1] ?? "" : range.end,
    venue: info.venue,
    participantsText: info.participantsText,
    agenda: info.agenda,
    projectValue: info.projectValue,
    projectEtc: info.projectEtc,
  };
}

/** Current server info travels with the saved minutes used by reset/recovery. */
export function savedInfoDraft(info: unknown): InfoDraft | null {
  if (!info || typeof info !== "object") return null;
  const d = info as Record<string, unknown>;
  const fields = ["title", "meeting_date", "meeting_time", "venue", "participants_text", "agenda", "project"] as const;
  if (fields.some((key) => typeof d[key] !== "string")) return null;
  const v = d as unknown as EditInfoPayload;
  const [timeStart, timeEnd = ""] = v.meeting_time.split("~");
  return { title: v.title, date: v.meeting_date, timeStart, timeEnd, venue: v.venue,
    participantsText: v.participants_text, agenda: v.agenda,
    projectValue: isEmptyProjectText(v.project) ? "" : PROJECT_ETC_VALUE,
    projectEtc: isEmptyProjectText(v.project) ? "" : v.project };
}

export function infoDirty(a: InfoDraft | null, b: InfoDraft | null): boolean {
  if (!a || !b) return false;
  return (Object.keys(a) as (keyof InfoDraft)[]).some((k) => a[k].trim() !== b[k].trim());
}

/** 서버로 보낼 모양. 사업은 이름 글자로 바꾼다. */
export function buildInfoPayload(d: InfoDraft, options: ProjectOption[]): EditInfoPayload {
  const etc = d.projectEtc.trim();
  const project = d.projectValue === PROJECT_ETC_VALUE ? (isEmptyProjectText(etc) ? "" : etc)
    : options.find((p) => p.id === d.projectValue)?.label ?? (d.projectValue ? d.projectEtc.trim() : "");
  const start = d.timeStart.trim();
  const end = d.timeEnd.trim();
  return {
    title: d.title.trim(),
    meeting_date: d.date.trim(),
    meeting_time: start ? `${start}~${end}` : "",
    venue: d.venue.trim(),
    participants_text: d.participantsText.trim(),
    agenda: d.agenda.trim(),
    project,
  };
}

/** Keep untouched canonical fields when a peer save advanced the live base. */
export function buildChangedInfoPayload(d: InfoDraft, base: InfoDraft, options: ProjectOption[]): Partial<EditInfoPayload> {
  const next = buildInfoPayload(d, options), previous = buildInfoPayload(base, options);
  return Object.fromEntries(Object.entries(next).filter(([key, value]) => value !== previous[key as keyof EditInfoPayload]));
}

export type InfoRowId = "when" | "venue" | "participants" | "agenda" | "project" | "title";
const ROW_OF: Record<string, InfoRowId> = {
  title: "title", meeting_date: "when", meeting_time: "when", venue: "venue",
  participants_text: "participants", agenda: "agenda", project: "project",
};

/** 줄마다 가장 최근 AI 변경(버전이 큰 것, 같으면 뒤의 것). 사람이 바꾼 것은 오지 않는다. */
export function latestChangeByRow(changes: InfoChange[] | undefined): Partial<Record<InfoRowId, InfoChange>> {
  const out: Partial<Record<InfoRowId, InfoChange>> = {};
  for (const c of changes ?? []) {
    if (c.by !== "ai") continue;
    const row = ROW_OF[c.field];
    if (!row) continue;
    const prev = out[row];
    if (!prev || Number(c.version) >= Number(prev.version)) out[row] = c;
  }
  return out;
}

export async function undoInfoChange(sessionId: string, changeId: string, direction: "undo" | "redo"): Promise<void> {
  const body = { session_id: sessionId, change_id: changeId, direction };
  await postJSON("/api/meetings/info/undo", body).catch(async (err: unknown) => {
    if (!isNewViewersError(err)) throw err;
    if (await confirmNewViewers("move")) await postJSON("/api/meetings/info/undo", { ...body, confirm_viewers: true });
  });
}
