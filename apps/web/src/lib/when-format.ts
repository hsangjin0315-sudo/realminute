// 회의 일시 한 줄(「9월 30일 (화) 14:00」). 날짜는 회의일(meeting_date, 회의 시간대의 현지 날짜) 그대로 쓰므로
// 요일은 브라우저 시간대와 무관하다. 시각은 녹음 시작 시각(recording_started_at)을 회의 시간대로 바꿔 쓴다.
// 시작 시각이 없으면(파일 올리기 등) 날짜만 보인다. 올해가 아니면 연도를 앞에 붙인다.
const WEEKDAYS = ["일", "월", "화", "수", "목", "금", "토"];

export function formatMeetingWhen(
  o: { meetingDate?: string | null; startedAt?: string | null; timeZone?: string | null },
  now: Date = new Date(),
): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(o.meetingDate ?? "");
  if (!m) return "";
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
  const probe = new Date(Date.UTC(y, mo - 1, d));
  if (probe.getUTCFullYear() !== y || probe.getUTCMonth() !== mo - 1 || probe.getUTCDate() !== d) return "";
  const day = `${y !== now.getFullYear() ? `${y}년 ` : ""}${mo}월 ${d}일 (${WEEKDAYS[probe.getUTCDay()]})`;
  const time = startTime(o.startedAt, o.timeZone);
  return time ? `${day} ${time}` : day;
}

function startTime(startedAt?: string | null, timeZone?: string | null): string {
  if (!startedAt) return "";
  const t = new Date(startedAt);
  if (Number.isNaN(t.getTime())) return "";
  // 시간대 표시가 없는 값은 브라우저가 제 시간대로 읽어 틀리게 되므로 쓰지 않는다.
  if (!/(Z|[+-]\d{2}:?\d{2})$/.test(startedAt.trim())) return "";
  try {
    const parts = new Intl.DateTimeFormat("en-GB", { timeZone: timeZone || undefined, hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).formatToParts(t);
    const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "";
    return `${get("hour")}:${get("minute")}`;
  } catch {
    return "";
  }
}

/** 편집 모드의 시각 칸 초기값: 시작 시각과, 길이를 아는 때의 끝 시각(분 단위, 회의 시간대). */
export function clockRange(startedAt?: string | null, durationSec?: number | null, timeZone?: string | null): { start: string; end: string } {
  const start = startTime(startedAt, timeZone);
  if (!start || !startedAt) return { start: "", end: "" };
  const dur = Number(durationSec);
  if (!Number.isFinite(dur) || dur <= 0) return { start, end: "" };
  const end = startTime(new Date(new Date(startedAt).getTime() + Math.round(dur / 60) * 60000).toISOString(), timeZone);
  return { start, end };
}
