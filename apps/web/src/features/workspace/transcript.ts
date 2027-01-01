// 클릭 재생: 시간대별 전사 구간과 탐색 위치.
import { fmtTimer } from "../../lib/format.ts";
export interface TranscriptWord {
  word: string;
  start_sec: number;
  end_sec: number;
}

export interface TranscriptSegment {
  speaker: string;
  /** 서버가 붙인 원문 화자 라벨(화자 이름 대응 뒤에도 `spk_N`이 남는다). */
  speaker_label?: string;
  start_sec: number;
  end_sec: number;
  text: string;
  words?: TranscriptWord[];
}

/** 서버 구간 목록에서 버튼에 쓸 것만 남긴다. 어긋난 항목은 버린다. */
export function cleanSegments(value: unknown): TranscriptSegment[] {
  if (!Array.isArray(value)) return [];
  const out: TranscriptSegment[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    const text = typeof rec.text === "string" ? rec.text.trim() : "";
    const start = Number(rec.start_sec);
    if (!text || !Number.isFinite(start)) continue;
    const end = Number(rec.end_sec);
    const from = Math.max(0, start);
    const seg: TranscriptSegment = {
      speaker: typeof rec.speaker === "string" ? rec.speaker : "",
      start_sec: from,
      end_sec: Number.isFinite(end) ? Math.max(from, end) : from,
      text,
    };
    if (typeof rec.speaker_label === "string" && rec.speaker_label.trim()) {
      seg.speaker_label = rec.speaker_label.trim();
    }
    const words = cleanWords(rec.words, seg.start_sec, seg.end_sec);
    if (words && alignWords(seg.text, words)) seg.words = words;
    out.push(seg);
  }
  return out;
}

const WORD_TEXT_MAX = 120;
const WORDS_MAX = 512;

function cleanWords(value: unknown, start: number, end: number): TranscriptWord[] | undefined {
  if (!Array.isArray(value) || value.length === 0 || value.length > WORDS_MAX) return undefined;
  const out: TranscriptWord[] = [];
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    const raw = rec.word ?? rec.text;
    const word = typeof raw === "string" ? raw.trim() : "";
    if (!word || word.length > WORD_TEXT_MAX) continue;
    const begin = Number(rec.start_sec);
    if (!Number.isFinite(begin)) continue;
    const finish = rec.end_sec == null ? begin : Number(rec.end_sec);
    if (!Number.isFinite(finish)) continue;
    const from = Math.min(Math.max(begin, start), end);
    out.push({ word, start_sec: from, end_sec: Math.min(Math.max(finish, from), end) });
  }
  return out.length > 0 ? out : undefined;
}

export interface AlignedWord {
  word: string;
  start: number;
  end: number;
  start_sec: number;
  end_sec: number;
}

const WORD_SEP = /[\s\p{P}]/u;

export function alignWords(text: string, words: Pick<TranscriptWord, "word" | "start_sec" | "end_sec">[]): AlignedWord[] | null {
  const out: AlignedWord[] = [];
  let at = 0;
  for (const w of words) {
    if (!w.word) return null;
    while (at < text.length && WORD_SEP.test(text[at] ?? "")) at += 1;
    if (!text.startsWith(w.word, at)) return null;
    out.push({ word: w.word, start: at, end: at + w.word.length, start_sec: w.start_sec, end_sec: w.end_sec });
    at += w.word.length;
  }
  return out;
}

type Segmenter = new () => { segment(text: string): Iterable<{ segment: string }> };

function segmenter(): Segmenter | null {
  const ctor = (Intl as unknown as { Segmenter?: Segmenter }).Segmenter;
  return typeof ctor === "function" ? ctor : null;
}

function readPrefix(word: string, count: number): number {
  const ctor = segmenter();
  if (!ctor) return Array.from(word.slice(0)).slice(0, count).join("").length;
  let taken = 0;
  let size = 0;
  for (const part of new ctor().segment(word)) {
    if (taken >= count) break;
    size += part.segment.length;
    taken += 1;
  }
  return size;
}

function wordSize(word: string): number {
  const ctor = segmenter();
  if (!ctor) return Array.from(word).length;
  let size = 0;
  for (const _part of new ctor().segment(word)) size += 1;
  return size;
}

export function wordProgress(aligned: AlignedWord[], sec: number): number {
  if (aligned.length === 0 || !Number.isFinite(sec)) return 0;
  let pos = 0;
  for (const w of aligned) {
    if (sec < w.start_sec) break;
    if (sec >= w.end_sec || w.end_sec <= w.start_sec) {
      pos = w.end;
      continue;
    }
    const total = wordSize(w.word);
    const done = Math.min(total, Math.max(0, Math.floor(((sec - w.start_sec) / (w.end_sec - w.start_sec)) * total)));
    pos = w.start + readPrefix(w.word, done);
  }
  return pos;
}

/** 서버가 돌려준 사람이 직접 표시한 문장 번호만 남긴다. */
export function cleanHighlights(value: unknown, total: number): number[] {
  if (!Array.isArray(value)) return [];
  const held = new Set<number>();
  for (const item of value) {
    if (typeof item === "number" && Number.isInteger(item) && item >= 0 && item < total) held.add(item);
  }
  return [...held].sort((a, b) => a - b);
}

/** 한 문장의 하이라이트를 켜거나 끈 결과. */
export function toggleHighlight(highlights: number[], index: number): { highlights: number[]; on: boolean } {
  const on = !highlights.includes(index);
  const next = on ? [...highlights, index] : highlights.filter((i) => i !== index);
  return { highlights: next.sort((a, b) => a - b), on };
}

/** 구간 버튼을 누르면 오디오가 이동할 위치(초). */
export function seekSecond(seg: Pick<TranscriptSegment, "start_sec">): number {
  const s = Number(seg?.start_sec);
  return Number.isFinite(s) ? Math.max(0, s) : 0;
}

/** 화면에 보이는 화자 이름. 서버의 `spk_1`(1부터)·`spk:0`(0부터)과 「화자1」을 「화자 N」으로 통일한다. 사람 이름은 그대로 둔다. */
export function speakerLabel(raw: unknown): string {
  const text = typeof raw === "string" ? raw.trim() : "";
  if (!text) return "";
  const underscore = /^spk[_\-\s]?(\d+)$/i.exec(text);
  if (underscore) return `화자 ${Number(underscore[1])}`;
  const colon = /^spk:(\d+)$/i.exec(text);
  if (colon) return `화자 ${Number(colon[1]) + 1}`;
  const korean = /^화자\s*(\d+)$/.exec(text);
  if (korean) return `화자 ${Number(korean[1])}`;
  return text;
}

/** 화자 라벨 찾는 키: `spk:0`도 `spk_1`로 고치고 소문자로 맞춘다. 라벨이 아니면 빈 문자열. */
export function speakerKey(raw: unknown): string {
  const text = typeof raw === "string" ? raw.trim().toLowerCase() : "";
  if (!text) return "";
  const colon = /^spk:(\d+)$/.exec(text);
  if (colon) {
    const n = Number(colon[1]) + 1;
    return Number.isSafeInteger(n) && n >= 1 ? `spk_${n}` : "";
  }
  const plain = /^spk[_\-\s]?(\d+)$/.exec(text);
  if (plain) {
    const n = Number(plain[1]);
    return Number.isSafeInteger(n) && n >= 1 ? `spk_${n}` : "";
  }
  return "";
}

/** 라벨→실명 표. 키는 `speakerKey` 형태(`spk_1`), 값은 사람 이름. */
export type SpeakerNames = Record<string, string>;

/** `spk_1=김철수` 줄들을 표로 바꾼다. `#` 설명·빈 줄·어긋난 줄은 버리고 먼저 나온 것이 이긴다. */
export function parseSpeakerMapping(text: unknown): SpeakerNames {
  const out: SpeakerNames = {};
  if (typeof text !== "string") return out;
  for (const line of text.split("\n")) {
    const stripped = line.trim();
    if (!stripped || stripped.startsWith("#")) continue;
    // `=` 먼저, 없으면 `:`로 나눈다(`spk:0=김철수`의 라벨 안 쌍점을 건드리지 않게).
    const eq = stripped.indexOf("=");
    const cut = eq >= 0 ? eq : stripped.indexOf(":");
    if (cut < 0) continue;
    const key = speakerKey(stripped.slice(0, cut).trim());
    const name = stripped.slice(cut + 1).trim().replace(/\s+/g, " ");
    if (!key || !name || name.length > 50 || speakerKey(name)) continue;
    if (!(key in out)) {
      out[key] = name;
      if (Object.keys(out).length >= 64) break;
    }
  }
  return out;
}

/** 표를 `spk_1=김철수` 줄(번호순)로 되돌린다. 저장·전송용. */
export function formatSpeakerMapping(names: SpeakerNames): string {
  const keys = Object.keys(names ?? {}).filter((k) => speakerKey(k) === k);
  keys.sort((a, b) => Number(a.slice(4)) - Number(b.slice(4)));
  const lines: string[] = [];
  for (const key of keys) {
    const name = (names[key] ?? "").trim().replace(/\s+/g, " ");
    if (name && !speakerKey(name)) lines.push(`${key}=${name}`);
  }
  return lines.join("\n");
}

/** 화자 이름 대응 불러오기 결과: 성공한 읽기가 있어야 저장할 수 있다. */
export interface SpeakerMappingLoad {
  names: SpeakerNames;
  candidates: string[];
}

/** 참석자 입력과 함께 화자 이름 대응을 읽는다. 실패하면 그대로 던진다: 호출부는 실패를 빈 대응과 구분해(읽지 않은 채로 두어) 저장하지 않고 다시 불러오기를 내놓는다. 빈 값을 저장하면 서버가 기존 대응을 지우므로, 읽지 않은 채 저장은 금지다. */
export async function fetchSpeakerMappingLoad(
  fetcher: () => Promise<{ speaker_mapping?: unknown; participants_text?: unknown }>,
): Promise<SpeakerMappingLoad> {
  const data = await fetcher();
  return {
    names: parseSpeakerMapping(data?.speaker_mapping),
    candidates: speakerCandidates(data?.participants_text),
  };
}

/** 저장할 본문. 읽기에 실패했거나 아직 읽지 않았으면(`null`) 저장을 막는다: 빈 값을 보내면 서버가 기존 대응을 지운다. */
export function speakerMappingSaveBody(load: SpeakerMappingLoad | null): string | null {
  if (!load) return null;
  return formatSpeakerMapping(load.names);
}

/** 화면에 보이는 화자 이름: 표에 실명이 있으면 실명, 없으면 `speakerLabel` 그대로. */
export function resolveSpeakerLabel(raw: unknown, names?: SpeakerNames | null): string {
  const text = typeof raw === "string" ? raw.trim() : "";
  if (!text) return "";
  const hit = names?.[speakerKey(text)];
  if (hit) return hit;
  return speakerLabel(text);
}

/** 참석자 칸(`기관: 이름 직급, …` 한 줄에 한 기관)에서 이름 후보를 순서대로 뽑는다. */
export function speakerCandidates(participantsText: unknown): string[] {
  if (typeof participantsText !== "string" || !participantsText.trim()) return [];
  const out: string[] = [];
  for (const line of participantsText.split("\n")) {
    const cut = line.search(/[:：]/);
    if (cut < 0) continue;
    for (const name of line.slice(cut + 1).split(/[,、，]/)) {
      const cleaned = name.trim().replace(/\s+/g, " ");
      if (cleaned && !speakerKey(cleaned) && !out.includes(cleaned)) {
        out.push(cleaned);
        if (out.length >= 64) return out;
      }
    }
  }
  return out;
}

/** 구간에서 서로 다른 화자 라벨(`spk_N`)만 번호순으로 모은다. 이름 대응 뒤에도 원문 라벨을 쓴다. */
export function distinctSpeakerKeys(segments: Pick<TranscriptSegment, "speaker" | "speaker_label">[]): string[] {
  const seen = new Set<string>();
  for (const seg of segments) {
    const key = speakerKey(seg.speaker_label ?? seg.speaker);
    if (key) seen.add(key);
  }
  return [...seen].sort((a, b) => Number(a.slice(4)) - Number(b.slice(4)));
}

export function transcriptRowLabel(seg: Pick<TranscriptSegment, "speaker" | "start_sec" | "text">): string {
  const who = speakerLabel(seg.speaker);
  const at = fmtTimer(seg.start_sec);
  return who ? `${at} ${who}: ${seg.text}` : `${at} ${seg.text}`;
}

/** 지금 재생 위치에 해당하는 줄: 시작 시각이 위치 이하인 마지막 줄. 첫 줄 앞이거나 줄이 없으면 -1. 줄은 시작 시각 순이다. */
export function activeSegmentIndex(segments: Pick<TranscriptSegment, "start_sec">[], sec: number): number {
  if (!Number.isFinite(sec)) return -1;
  let lo = 0;
  let hi = segments.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (segments[mid].start_sec <= sec) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
}

/** 찾기: 글자(대소문자 무시)나 화자 이름이 들어 있는 줄의 번호들. 빈 검색어는 빈 목록. */
export function searchSegments(segments: Pick<TranscriptSegment, "text" | "speaker">[], query: string): number[] {
  const needle = query.trim().toLocaleLowerCase();
  if (!needle) return [];
  const hits: number[] = [];
  segments.forEach((seg, i) => {
    if (seg.text.toLocaleLowerCase().includes(needle) || speakerLabel(seg.speaker).toLocaleLowerCase().includes(needle)) hits.push(i);
  });
  return hits;
}

/** 구간 목록을 쪽 단위로 끝까지 읽는다. 읽는 도중 회의가 바뀌면(current가 false) null. 이어받기 위치가 앞으로 가지 않으면 오류. */
export async function loadSegmentPages(
  fetchPage: (offset: number) => Promise<{ segments?: unknown; next_offset?: unknown }>,
  current: () => boolean,
): Promise<TranscriptSegment[] | null> {
  const loaded: TranscriptSegment[] = [];
  let offset = 0;
  while (current()) {
    const page = await fetchPage(offset);
    if (!current()) return null;
    loaded.push(...cleanSegments(page.segments));
    const next = page.next_offset;
    if (next === null || next === undefined) {
      return loaded.sort((a, b) => a.start_sec - b.start_sec);
    }
    if (typeof next !== "number" || !Number.isSafeInteger(next) || next <= offset) {
      throw new Error("Invalid transcript continuation");
    }
    offset = next;
  }
  return null;
}

export interface TimestampHit {
  start: number;
  end: number;
  sec: number;
  text: string;
}

const BRACKET_TS = /\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\]/g;
const BARE_TS = /(?<![\d:])(\d{1,2}):(\d{2}):(\d{2})(?![\d:])/g;

/** 회의록 글 속 시각 표시: `[12:34]`·`[1:02:03]`(대괄호) 또는 `00:12:34`. 시계 시각일 수 있는 `13:30`은 잡지 않는다. */
export function findTimestamps(text: string): TimestampHit[] {
  const hits: TimestampHit[] = [];
  const push = (m: RegExpMatchArray, h: number, mi: number, s: number) => {
    if (mi > 59 || s > 59) return;
    const start = m.index ?? 0;
    hits.push({ start, end: start + m[0].length, sec: h * 3600 + mi * 60 + s, text: m[0] });
  };
  for (const m of text.matchAll(BRACKET_TS)) push(m, Number(m[1] ?? 0), Number(m[2]), Number(m[3]));
  for (const m of text.matchAll(BARE_TS)) {
    const start = m.index ?? 0;
    if (hits.some((h) => start < h.end && start + m[0].length > h.start)) continue;
    push(m, Number(m[1]), Number(m[2]), Number(m[3]));
  }
  return hits.sort((a, b) => a.start - b.start);
}
