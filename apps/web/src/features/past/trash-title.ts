export const TRASH_TITLE_CLASS = "line-clamp-3 break-words type-title tracking-tight text-fg";

export function trashTitleText(title?: string | null): string {
  return title?.trim() || "제목 없는 회의";
}
