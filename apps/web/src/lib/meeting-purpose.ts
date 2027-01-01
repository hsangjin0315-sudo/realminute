/** Meeting purpose affects emphasis while preserving the existing minutes structure. */
export const MEETING_PURPOSE_OPTIONS = [
  { id: "auto", label: "자동 추천" },
  { id: "cooperation", label: "협력·사업 협의" },
  { id: "research", label: "현황·수요 파악" },
  { id: "advisory", label: "결과 설명·자문" },
  { id: "progress", label: "업무·진행 점검" },
  { id: "deliberation", label: "쟁점 검토·조정" },
] as const;

export function normalizeMeetingPurpose(value: unknown): string {
  return MEETING_PURPOSE_OPTIONS.some((p) => p.id === value) ? String(value) : "auto";
}

/** "unknown" means the classifier ran without enough evidence; nothing means it never ran. */
export function meetingPurposeLabel(value: unknown): string {
  if (value === "unknown") return "판단 보류";
  return MEETING_PURPOSE_OPTIONS.find((p) => p.id === value && p.id !== "auto")?.label ?? "아직 분류되지 않음";
}

export interface PurposeRecord {
  meeting_purpose?: string;
  meeting_purpose_mode?: string;
  meeting_purpose_source?: string;
}

/** The purpose the shown version was written for (or labelled with), e.g. "협력·사업 협의 · 자동". */
export function versionPurposeText(record: PurposeRecord | undefined): string {
  const value = record?.meeting_purpose;
  const label = meetingPurposeLabel(value);
  if (!value || value === "unknown") return label;
  if (record?.meeting_purpose_mode === "manual") return `${label} · 직접 선택`;
  return `${label} · ${record?.meeting_purpose_source === "backfill" ? "자동(소급, 본문 반영 전)" : "자동"}`;
}

/** Adds the meeting's setting for the next writing when it differs from the shown version. */
export function purposeRowText(record: PurposeRecord | undefined, sessionPurpose: unknown): string {
  const text = versionPurposeText(record);
  const next = normalizeMeetingPurpose(sessionPurpose);
  const manual = record?.meeting_purpose_mode === "manual";
  if (next === "auto") return manual ? `${text} · 다음 작성은 자동 추천` : text;
  if (manual && next === record?.meeting_purpose) return text;
  return `${text} · 다음 작성은 ${meetingPurposeLabel(next)}`;
}
