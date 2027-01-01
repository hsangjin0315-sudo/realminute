// 검토 화면의 저장 상태 한 줄. 회의 정보(infoMsg)와 메모(memoMsg)는 따로 저장되지만 화면에는 하나만 보인다.
// 나쁜 쪽이 이긴다: 실패·확인 필요 > 저장 중 > 저장됨. 둘 다 저장됨이면 더 늦은 시각을 보인다.
export type SaveKind = "failed" | "saving" | "saved" | "idle";

const RANK: Record<SaveKind, number> = { failed: 3, saving: 2, saved: 1, idle: 0 };

export function saveKind(msg: string): SaveKind {
  const m = msg.trim();
  if (!m) return "idle";
  if (m.startsWith("저장됨")) return "saved";
  // 「저장 안 됨 — 다시 저장하는 중」처럼 실패 문구가 먼저다. 알 수 없는 문구도 숨기지 않으려고 실패 쪽으로 둔다.
  if (/안 됨|못했|휴지통/.test(m)) return "failed";
  if (/저장 중|저장하는 중/.test(m)) return "saving";
  return "failed";
}

/** 「저장됨 오후 03:12」·「저장됨 15:12」의 하루 안 분 단위 시각. 읽지 못하면 -1. */
export function clockMinutes(msg: string): number {
  const m = /(오전|오후)?\s*(\d{1,2}):(\d{2})/.exec(msg);
  if (!m) return -1;
  const h = Number(m[2]);
  const hour = m[1] ? (h % 12) + (m[1] === "오후" ? 12 : 0) : h;
  return hour * 60 + Number(m[3]);
}

export function combineSaveText(infoMsg: string, memoMsg: string): string {
  const a = saveKind(infoMsg);
  const b = saveKind(memoMsg);
  if (RANK[a] !== RANK[b]) return RANK[a] > RANK[b] ? infoMsg : memoMsg;
  if (a === "saved") return clockMinutes(infoMsg) > clockMinutes(memoMsg) ? infoMsg : memoMsg;
  return a === "idle" ? "" : infoMsg;
}
