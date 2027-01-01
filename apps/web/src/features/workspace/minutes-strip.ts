// 회의록 보기에서 머리글이 이미 보이는 것을 뺀다(문서 자체는 그대로, 보기에서만).
// 순수 문자열 처리다. 보수적으로 맞춘다:
//  - 첫 요소가 h1이면 그 h1을 뺀다. 이어지는 머리 묶음(「-사업명」 줄, 「날짜. 작성자;」 줄, 구분선)도 뺀다.
//    정보 칸이 사업·과제와 일시를 보여 주기 때문이다. 날짜도 「-」도 없는 p(요약 문장 등)는 둔다.
//  - 첫 h2 구간(다음 h2 앞까지)에서 「일시: …」「장소: …」「참석자: …」처럼 라벨로 시작하는 li만 뺀다.
//    하위 목록(참석자 아래 기관별 줄)까지 통째로 뺀다. 목적 등 나머지는 둔다.
export const LABELS = ["일시", "회의 일시", "일자", "장소", "회의 장소", "참석자", "참석", "참석 인원"];
export const DATE_IN_TEXT = /\d{4}\s*[-./년]\s*\d{1,2}|\d{1,2}\s*월\s*\d{1,2}\s*일/;

const plain = (html: string) => html.replace(/<[^>]*>/g, "").replace(/&nbsp;/g, " ").trim();

function isHeaderLabelItem(liHtml: string): boolean {
  const text = plain(liHtml);
  const m = /^([^:：]{1,12})\s*[:：]/.exec(text);
  return !!m && LABELS.includes(m[1].trim());
}

/** 라벨 li를 하위 목록째 뺀다. li 안의 li를 세어 짝이 맞는 </li>까지를 한 항목으로 본다. */
function dropLabelItems(html: string): string {
  const tag = /<(\/?)li\b[^>]*>/gi;
  let out = "";
  let from = 0;
  let open = -1;
  let depth = 0;
  for (let m = tag.exec(html); m; m = tag.exec(html)) {
    if (!m[1]) {
      if (depth === 0) open = m.index;
      depth++;
      continue;
    }
    if (depth === 0) continue;
    depth--;
    if (depth > 0) continue;
    let close = m.index + m[0].length;
    const item = html.slice(open, close);
    const firstLine = item.replace(/<ul\b[\s\S]*$|<ol\b[\s\S]*$/i, "");
    if (isHeaderLabelItem(firstLine)) {
      close += /^\s*/.exec(html.slice(close))![0].length;
      out += html.slice(from, open);
      from = close;
    }
  }
  return out + html.slice(from);
}

export function stripHeaderDuplicates(html: string): string {
  let out = html;
  const h1 = /^\s*<h1\b[^>]*>[\s\S]*?<\/h1>\s*/i.exec(out);
  if (h1) {
    out = out.slice(h1[0].length);
    for (;;) {
      const hr = /^<hr\b[^>]*>\s*/i.exec(out);
      if (hr) { out = out.slice(hr[0].length); continue; }
      const p = /^<p\b[^>]*>([\s\S]*?)<\/p>\s*/i.exec(out);
      const text = p ? plain(p[1]) : "";
      const dated = /^\d/.test(text) && DATE_IN_TEXT.test(text);
      if (!p || !(dated || /^-\s*\S/.test(text))) break;
      out = out.slice(p[0].length);
    }
  }
  const first = /<h2\b/i.exec(out);
  if (!first) return out;
  const afterFirst = out.slice(first.index + 3);
  const next = /<h2\b/i.exec(afterFirst);
  const end = next ? first.index + 3 + next.index : out.length;
  let section = out.slice(first.index, end);
  section = dropLabelItems(section);
  section = section.replace(/<ul\b[^>]*>\s*<\/ul>\s*/gi, "");
  return out.slice(0, first.index) + section + out.slice(end);
}
