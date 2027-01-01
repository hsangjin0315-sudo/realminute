export type NoticeTone = "neutral" | "brand" | "warn" | "danger";

export function noticeRole(tone: NoticeTone): "alert" | "status" {
  return tone === "danger" ? "alert" : "status";
}

export function noticeToneLabel(tone: NoticeTone): string | null {
  if (tone === "danger") return "오류";
  if (tone === "warn") return "경고";
  return null;
}
