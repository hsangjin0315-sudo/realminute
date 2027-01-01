// 직접 편집·백필의 순수 함수(화면·서버 호출 없음). edit-store가 쓰고 backfill.test.ts가 시험한다.

/** 서버 `POST /api/meetings/minutes/edit` 성공 응답. */
export interface BackfillResult {
  version: number;
  base_version: number;
  title?: string;
  title_changed?: boolean;
  info_changed?: boolean;
  info_fields?: string[];
  info?: unknown;
  hwpx?: { template: string; ok: boolean; error?: string | null }[];
  wiki_reflected_version?: number | null;
  wiki_existing?: boolean;
}

/** 회의 정보 칸 이름(서버 값) → 화면에 보이는 짧은 이름. */
const INFO_FIELD_LABELS: Record<string, string> = {
  title: "제목",
  meeting_date: "일시",
  meeting_time: "일시",
  venue: "장소",
  participants_text: "참석자",
  agenda: "안건",
  project: "사업·과제",
};

/** 바뀐 정보 칸을 화면 이름으로(일시는 한 번만). */
export function infoFieldLabels(fields: readonly string[] | undefined): string[] {
  const out: string[] = [];
  for (const f of fields ?? []) {
    const label = INFO_FIELD_LABELS[f];
    if (label && !out.includes(label)) out.push(label);
  }
  return out;
}

export function editStorageKey(key: string, account = ""): string {
  return account ? `enp-minute:account:${encodeURIComponent(account)}:${key}` : `enp-minute:${key}`;
}

export const isAccountEditKey = (key: string): boolean => /^enp-minute:account:[^:]+:/.test(key);

export function draftKey(sid: string, base: number, account = ""): string {
  return editStorageKey(`edit:${sid}:v${base}`, account);
}

/** 보관 열쇠를 세션·기준 판본으로 푼다. 우리 열쇠가 아니면 null. */
export function parseDraftKey(key: string, account = ""): { sid: string; base: number } | null {
  const prefix = editStorageKey("edit:", account);
  if (!key.startsWith(prefix)) return null;
  const m = /^(.+):v(\d+)(?::copy:[a-z0-9-]+)?$/.exec(key.slice(prefix.length));
  if (!m) return null;
  return { sid: m[1], base: Number(m[2]) };
}

/** 같은 회의의 다른 기준 판본 초안 열쇠를 찾는다(#189: 새 판본이 생겨도
 *  낡은 기준의 초안을 버리지 않고 건넨다). 여러 개면 가장 새 기준을 먼저.
 *  없으면 null. includeCurrent는 같은 기준의 별도 복구 사본도 찾을 때 쓴다. */
export function findStaleDraft(keys: string[], sid: string, base: number, includeCurrent = false, account = ""): string | null {
  let best: string | null = null;
  let bestBase = -1;
  for (const key of keys) {
    const parsed = parseDraftKey(key, account);
    if (!parsed || parsed.sid !== sid || parsed.base > base || (!includeCurrent && parsed.base === base)) continue;
    if (parsed.base > bestBase) {
      bestBase = parsed.base;
      best = key;
    }
  }
  return best;
}

/** 위키 재등재를 화면이 이어서 요청해야 하는지. 팀 서버판은 위키 기능이 없다. */
export function needsWikiRefresh(r: BackfillResult, noWiki: boolean): boolean {
  return !noWiki && (r.wiki_reflected_version != null || !!r.wiki_existing);
}

/** 백필 결과 안내 줄들. 서식 id는 화면 이름으로 바꿔 보인다. */
export function backfillSummary(
  r: BackfillResult, noWiki: boolean, templateLabel: (id: string) => string,
): string[] {
  const lines = [`저장 완료: 새 판본 v${r.version} (v${r.base_version} 기준 수정).`];
  const changed = infoFieldLabels(r.info_fields);
  if (changed.length) lines.push(`회의 정보도 바꿨습니다: ${changed.join("·")}.`);
  else if (r.info_changed) lines.push("회의 정보도 바꿨습니다.");
  if (r.title_changed && r.title) lines.push(`목록 제목도 맞췄습니다: 「${r.title}」.`);
  const made = (r.hwpx ?? []).filter((h) => h.ok).map((h) => templateLabel(h.template));
  const failed = (r.hwpx ?? []).filter((h) => !h.ok).map((h) => templateLabel(h.template));
  if (made.length) lines.push(`HWPX도 새 판본으로 다시 만들었습니다: ${made.join(", ")}.`);
  if (failed.length) lines.push(`HWPX 다시 만들기 실패: ${failed.join(", ")}. 내려받기에서 다시 만들어 주세요.`);
  if (needsWikiRefresh(r, noWiki)) lines.push("이미 위키에 올린 회의라 새 판본으로 다시 반영을 요청합니다.");
  return lines;
}
