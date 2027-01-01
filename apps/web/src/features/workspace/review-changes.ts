// 검토가 고친 곳: 서버가 돌려준 목록을 유형별로 묶는다. 검토 모델이 목록을 남기기 전 판본은
// 서버가 문단 비교로 만든 목록(source "diff", 유형 없음)을 준다.
import type { VersionRecord } from "../../types.ts";

export interface ReviewChange { type: string; section: string; before: string; after: string; reason: string }
export interface ReviewChanges { source: "reviewer" | "diff" | "none"; of_version: number | null; changes: ReviewChange[] }

export const TYPE_ORDER = ["사실 정정", "표기 정정", "누락 보충", "중복 정리", "확인 필요 처리", "표현 다듬기"] as const;
const OTHER = "그 밖";

/** 검토로 만든 판본이면 검토 전 판본 번호, 아니면 null. */
export function reviewedFrom(record: VersionRecord | undefined): number | null {
  const of = record?.trace?.review?.of_version;
  return typeof of === "number" && of > 0 ? of : null;
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

/** 응답을 화면 모양으로. 모르는 값은 빈 목록. */
export function parseReviewChanges(data: unknown): ReviewChanges {
  const d = (data ?? {}) as Record<string, unknown>;
  const source = d.source === "reviewer" || d.source === "diff" ? d.source : "none";
  const of = typeof d.of_version === "number" ? d.of_version : null;
  const changes = (Array.isArray(d.changes) ? d.changes : [])
    .filter((c): c is Record<string, unknown> => !!c && typeof c === "object")
    .map((c) => ({ type: text(c.type), section: text(c.section), before: text(c.before), after: text(c.after), reason: text(c.reason) }))
    .filter((c) => c.before || c.after);
  return { source, of_version: of, changes };
}

/** 유형별 묶음. 정한 순서대로, 유형이 없거나 모르는 것은 맨 뒤 하나로. */
export function groupChanges(changes: ReviewChange[]): { type: string; items: ReviewChange[] }[] {
  const groups = new Map<string, ReviewChange[]>();
  for (const c of changes) {
    const key = (TYPE_ORDER as readonly string[]).includes(c.type) ? c.type : OTHER;
    groups.set(key, [...(groups.get(key) ?? []), c]);
  }
  const order = [...TYPE_ORDER, OTHER];
  return order.filter((t) => groups.has(t)).map((t) => ({ type: t, items: groups.get(t)! }));
}

/** 본문에서 소제목이 같은 제목 요소. 없으면 null. */
export function findSectionHeading(root: ParentNode, section: string): HTMLElement | null {
  const want = section.replace(/\s+/g, " ").trim();
  if (!want) return null;
  for (const h of Array.from(root.querySelectorAll<HTMLElement>("h1,h2,h3,h4"))) {
    if ((h.textContent ?? "").replace(/\s+/g, " ").trim() === want) return h;
  }
  return null;
}
