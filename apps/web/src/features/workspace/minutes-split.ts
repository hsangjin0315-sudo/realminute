// 편집기용 Markdown 가르기: 머리글(제목·날짜·일시/장소/참석자)은 이미 위 정보 줄에 있으니 편집기는 본문만 보인다.
// 숨기는 부분: 맨 앞 「# 제목」과 그 아래 날짜가 든 문단, 첫 「## 」 절 안의 일시·장소·참석자 같은 항목(들여 쓴 하위 항목 포함).
// 서버가 저장 때 info로 머리글을 다시 쓰므로, 되붙인 머리글은 형식만 맞으면 된다.
// 보기(HTML)용 minutes-strip.ts와 같은 라벨 목록·날짜 판정을 쓴다.
import { DATE_IN_TEXT, LABELS } from "./minutes-strip.ts";

export interface MinutesParts {
  /** 맨 앞에서 숨긴 줄들(제목·날짜 문단과 사이 빈 줄). */
  prefix: string[];
  section: string[];
  removed: { lineFromHeading: number; lines: string[]; nextSectionLine: number }[];
}

const isH2 = (line: string) => /^##\s/.test(line);

function isHeaderBullet(line: string): boolean {
  const m = /^\s{0,3}[-*+]\s+(.*)$/.exec(line);
  if (!m) return false;
  const text = m[1].replace(/\*\*|__|`/g, "").trim();
  const lm = /^([^:：]{1,12})\s*[:：]/.exec(text);
  return !!lm && LABELS.includes(lm[1].trim());
}

function matchLines(a: string[], b: string[]): number[] {
  const tail = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0));
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      tail[i][j] = a[i] === b[j] ? tail[i + 1][j + 1] + 1 : Math.max(tail[i + 1][j], tail[i][j + 1]);
    }
  }
  const match = new Array<number>(a.length).fill(-1);
  for (let i = 0, j = 0; i < a.length && j < b.length;) {
    if (a[i] === b[j]) match[i++] = j++;
    else if (tail[i + 1][j] >= tail[i][j + 1]) i++;
    else j++;
  }
  return match;
}

export function splitMinutesHeader(md: string): { body: string; parts: MinutesParts } {
  let lines = md.split("\n");
  const parts: MinutesParts = { prefix: [], section: [], removed: [] };
  // 1) 제목 아래 사업 줄과 날짜/작성자 문단. 실제 서식은 둘 사이에도 빈 줄을 둔다.
  if (lines.length > 0 && /^#\s/.test(lines[0])) {
    let i = 1;
    while (i < lines.length && lines[i].trim() === "") i++;
    let end = i;
    while (i < lines.length && !lines[i].startsWith("#")) {
      let j = i;
      while (j < lines.length && lines[j].trim() !== "" && !lines[j].startsWith("#")) j++;
      const paragraph = lines.slice(i, j);
      let next = j;
      while (next < lines.length && lines[next].trim() === "") next++;
      const dated = /^\d/.test(lines[i].trim()) && DATE_IN_TEXT.test(paragraph.join(" "));
      const project = /^-\S/.test(lines[i]) && (paragraph.length === 1 || DATE_IN_TEXT.test(paragraph.join(" ")))
        || paragraph.length === 1 && /^-\s+\S/.test(lines[i]) && /^\d/.test(lines[next]?.trim() ?? "") && DATE_IN_TEXT.test(lines[next] ?? "");
      if (!dated && !project) break; // A real summary, including prose mentioning a date, stays editable.
      end = i = next;
    }
    parts.prefix = lines.slice(0, end);
    lines = lines.slice(end);
  }
  // 2) 첫 ## 절 안의 머리글 항목
  const h = lines.findIndex(isH2);
  if (h >= 0) {
    let end = lines.findIndex((l, idx) => idx > h && isH2(l));
    if (end < 0) end = lines.length;
    const kept = lines.slice(0, h + 1);
    let i = h + 1;
    while (i < end) {
      if (isHeaderBullet(lines[i])) {
        let k = i + 1;
        while (k < end && /^\s+\S/.test(lines[k])) k++;
        parts.removed.push({ lineFromHeading: i - h, lines: lines.slice(i, k), nextSectionLine: kept.length - h - 1 });
        i = k;
      } else {
        kept.push(lines[i]);
        i++;
      }
    }
    parts.section = kept.slice(h + 1);
    lines = [...kept, ...lines.slice(end)];
  }
  return { body: lines.join("\n"), parts };
}

/** 숨겼던 머리글을 고친 본문에 되붙인다. 안 고친 본문이면 처음 문서와 글자 하나까지 같다. */
export function joinMinutesHeader(parts: MinutesParts, body: string): string {
  const lines = body.split("\n");
  if (parts.removed.length > 0) {
    const h = lines.findIndex(isH2);
    if (h >= 0) {
      const next = lines.findIndex((line, index) => index > h && isH2(line));
      const end = next < 0 ? lines.length : next;
      const match = matchLines(parts.section, lines.slice(h + 1, end));
      const at = (anchor: number) => {
        for (let a = anchor; a < match.length; a++) if (match[a] >= 0) return h + 1 + match[a];
        return end;
      };
      for (const r of parts.removed.toReversed()) lines.splice(at(r.nextSectionLine), 0, ...r.lines);
    }
  }
  return [...parts.prefix, ...lines].join("\n");
}

/** Map a visible textarea position to/from the full Y.Text, skipping hidden header lines. */
export function minutesOffset(md: string, offset: number, fromBody: boolean): number {
  const { body, parts } = splitMinutesHeader(md);
  const lines = md.split("\n");
  const hidden = new Set(Array.from({ length: parts.prefix.length }, (_, i) => i));
  const h = lines.findIndex(isH2);
  for (const r of parts.removed) {
    for (let i = 0; i < r.lines.length; i++) hidden.add(h + r.lineFromHeading + i);
  }
  let source = 0, visible = 0;
  for (let i = 0; i < lines.length; i++) {
    const size = lines[i].length + (i < lines.length - 1 ? 1 : 0);
    if (!hidden.has(i)) {
      if (fromBody && offset < visible + size) return source + Math.max(0, offset - visible);
      if (!fromBody && offset < source + size) return Math.min(body.length, visible + Math.max(0, offset - source));
      visible += size;
    } else if (!fromBody && offset < source + size) return Math.min(body.length, visible);
    source += size;
  }
  return fromBody ? md.length : body.length;
}
