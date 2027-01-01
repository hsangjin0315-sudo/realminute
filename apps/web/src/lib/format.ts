// 시간·크기·판본 표기와 시간대 계산.
import type { VersionIndex, VersionRecord } from "../types.ts";

const pad = (n: number) => String(n).padStart(2, "0");

export function fmtTimer(totalSec: number): string {
  const t = Math.max(0, Math.floor(totalSec));
  return `${pad(Math.floor(t / 3600))}:${pad(Math.floor((t % 3600) / 60))}:${pad(t % 60)}`;
}

export function fmtShort(totalSec: number): string {
  const t = Math.max(0, Math.floor(totalSec));
  return `${Math.floor(t / 60)}:${pad(t % 60)}`;
}

/** 문장 속 길이: "34초", "12분 34초", "1시간 2분". */
export function fmtKoDuration(totalSec: number): string {
  const t = Math.max(0, Math.floor(totalSec));
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = t % 60;
  return h > 0 ? `${h}시간 ${m}분` : m > 0 ? `${m}분 ${s}초` : `${s}초`;
}

/** 경과 시간: 한 시간 안은 "m:ss", 넘으면 "h:mm:ss". */
export function fmtElapsed(totalSec: number): string {
  const t = Math.max(0, Math.floor(totalSec));
  return t < 3600 ? fmtShort(t) : `${Math.floor(t / 3600)}:${pad(Math.floor((t % 3600) / 60))}:${pad(t % 60)}`;
}

export function fmtClock(ts?: string | null): string {
  if (!ts) return "";
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("ko-KR", { hour12: false, hour: "2-digit", minute: "2-digit" });
}

/** 판본 created_at 표시(withYear면 연도 포함). 현지 시각, 파싱 실패 시 "". */
export function fmtVersion(createdAt?: string | null, withYear = false): string {
  if (!createdAt) return "";
  const d = new Date(createdAt);
  if (Number.isNaN(d.getTime())) return "";
  const mdhm = `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  return withYear ? `${d.getFullYear()}-${mdhm}` : mdhm;
}

export function fmtBytes(n: number): string {
  if (!Number.isFinite(n) || n < 0) return "";
  if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(1)}GB`;
  if (n >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(1)}MB`;
  if (n >= 1024) return `${Math.round(n / 1024)}KB`;
  return `${n}B`;
}

export function findVersion(index: VersionIndex | null | undefined, version: number | null | undefined): VersionRecord | undefined {
  return (index?.versions ?? []).find((r) => Number(r?.version) === Number(version));
}

/** 검토된 판본의 드롭다운 꼬리표. 미검토면 "". */
export function versionReviewSuffix(record: VersionRecord | undefined, version: number): string {
  const of = record?.trace?.review?.of_version;
  return typeof of === "number" && of ? ` · 검토(v${of}→v${version})` : "";
}

/** 회의 정보 칸 이름(서버 기록 값) → 목록에 보이는 짧은 이름. */
const INFO_FIELD_LABELS: Record<string, string> = {
  title: "제목",
  meeting_date: "일시",
  meeting_time: "일시",
  venue: "장소",
  participants_text: "참석자",
  agenda: "안건",
  project: "사업·과제",
};

/** 사람 수정본이 바꾼 정보 칸(일시는 한 번만). */
export function userEditInfoLabels(record: VersionRecord): string[] {
  const fields = record.trace?.user_edit?.info_fields;
  if (!Array.isArray(fields)) return [];
  const out: string[] = [];
  for (const f of fields) {
    const label = typeof f === "string" ? INFO_FIELD_LABELS[f] : undefined;
    if (label && !out.includes(label)) out.push(label);
  }
  return out;
}

export function versionLabel(record: VersionRecord, currentVersion?: number | null): string {
  const v = Number(record.version);
  let label = `판본 v${v}`;
  const when = fmtVersion(record.created_at);
  if (when) label += ` · ${when}`;
  if (currentVersion != null && v === Number(currentVersion)) label += " · 현재";
  if ((record.files ?? []).some((f) => f?.kind === "external")) label += " · 제출용 포함";
  if (record.origin === "user_edit") {
    const base = record.base_version;
    label += (typeof base === "number" && base ? ` · 직접 수정(v${base}→v${v})` : " · 직접 수정");
    const changed = userEditInfoLabels(record);
    if (changed.length) label += ` · ${changed.join("·")} 수정`;
    return label;
  }
  if (record.origin === "info_undo") return label + " · 정보 되돌림";
  return label + versionReviewSuffix(record, v);
}

export function versionShortLabel(record: VersionRecord, currentVersion?: number | null): string {
  const v = Number(record.version);
  const when = fmtVersion(record.created_at);
  let label = when ? `v${v} · ${when}` : `v${v}`;
  if (currentVersion != null && v === Number(currentVersion)) label += " · 현재";
  if (record.origin === "user_edit") {
    label += " · 직접 수정";
    const changed = userEditInfoLabels(record);
    if (changed.length) label += ` · ${changed.join("·")} 수정`;
  }
  else if (record.origin === "info_undo") label += " · 정보 되돌림";
  return label;
}

/* ---------------- 시간대 ---------------- */

export const TZ_CHOICES: [string, string][] = [
  ["Asia/Seoul", "서울"], ["Asia/Ulaanbaatar", "울란바토르"], ["Asia/Tashkent", "타슈켄트"],
  ["Asia/Almaty", "알마티"], ["Asia/Bishkek", "비슈케크"], ["Asia/Ho_Chi_Minh", "하노이·호찌민"],
  ["Asia/Bangkok", "방콕"], ["Asia/Phnom_Penh", "프놈펜"], ["Asia/Vientiane", "비엔티안"],
  ["Asia/Jakarta", "자카르타"], ["Asia/Manila", "마닐라"], ["Asia/Kuala_Lumpur", "쿠알라룸푸르"],
  ["Asia/Dhaka", "다카"], ["Asia/Kathmandu", "카트만두"], ["Asia/Colombo", "콜롬보"],
  ["Asia/Kolkata", "뉴델리"], ["Asia/Dubai", "두바이"], ["Africa/Nairobi", "나이로비"],
  ["Africa/Addis_Ababa", "아디스아바바"], ["Africa/Accra", "아크라"], ["Africa/Cairo", "카이로"],
  ["Europe/London", "런던"], ["Europe/Paris", "파리·베를린"], ["America/New_York", "뉴욕·워싱턴"],
  ["America/Los_Angeles", "로스앤젤레스"], ["America/Lima", "리마"], ["America/Bogota", "보고타"],
  ["UTC", "UTC"],
];

export function detectTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

export function isValidZone(zone: unknown): zone is string {
  if (typeof zone !== "string" || !zone) return false;
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: zone });
    return true;
  } catch {
    return false;
  }
}

function zoneParts(ms: number, zone: string) {
  const fmt = new Intl.DateTimeFormat("en-US", {
    timeZone: zone, hourCycle: "h23",
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const out: Record<string, number> = {};
  for (const part of fmt.formatToParts(new Date(ms))) if (part.type !== "literal") out[part.type] = Number(part.value);
  if (out.hour === 24) out.hour = 0;
  return out as { year: number; month: number; day: number; hour: number; minute: number; second: number };
}

export function zoneOffsetMinutes(ms: number, zone: string): number {
  const p = zoneParts(ms, zone);
  const asUtc = Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second);
  return Math.round((asUtc - Math.floor(ms / 1000) * 1000) / 60000);
}

export function offsetText(min: number): string {
  const a = Math.abs(min);
  return `UTC${min < 0 ? "-" : "+"}${pad(Math.floor(a / 60))}:${pad(a % 60)}`;
}

export function dateInZone(ms: number, zone: string): string {
  const p = zoneParts(ms, zone);
  return `${p.year}-${pad(p.month)}-${pad(p.day)}`;
}

/** 오프셋 붙은 ISO 8601(예: 2026-09-21T10:05:00+08:00). 서버는 이 값에서 회의일을 정한다. */
export function zonedIso(ms: number, zone: string): string {
  const p = zoneParts(ms, zone);
  const off = zoneOffsetMinutes(ms, zone);
  const a = Math.abs(off);
  return `${p.year}-${pad(p.month)}-${pad(p.day)}T${pad(p.hour)}:${pad(p.minute)}:${pad(p.second)}`
    + `${off < 0 ? "-" : "+"}${pad(Math.floor(a / 60))}:${pad(a % 60)}`;
}

export function zoneLabel(zone: string, ms = Date.now()): string {
  const city = TZ_CHOICES.find(([z]) => z === zone)?.[1];
  const off = offsetText(zoneOffsetMinutes(ms, zone));
  return city ? `${city} (${zone}, ${off})` : `${zone} (${off})`;
}
