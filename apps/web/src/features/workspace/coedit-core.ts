// 회의록 공동 편집의 판단 부분(소켓·화면 없음). coedit-core.test.ts가 시험한다.
// 문서는 Yjs 공유 문서 하나(Y.Text "minutes")이고, 서버는 내용을 모른 채 변경 묶음만 나르고 디스크에 쌓는다
// (realminute.live). 그래서 여러 사람이 동시에 쳐도 덮어쓰지 않고 합쳐진다.
import * as Y from "yjs";

export const TEXT_KEY = "minutes";
/** Yjs assoc: a caret stays after the character on its left, so text inserted at it by others lands before it. */
export const CARET_STICKS_LEFT = -1;

/** 입력란의 이전·새 값 차이를 한 번의 지우기+넣기로 줄인다(공통 앞·뒤를 뺀 가운데). */
export function diffSplice(before: string, after: string): { index: number; remove: number; insert: string } {
  let start = 0;
  const max = Math.min(before.length, after.length);
  while (start < max && before.charCodeAt(start) === after.charCodeAt(start)) start++;
  let endB = before.length;
  let endA = after.length;
  while (endB > start && endA > start && before.charCodeAt(endB - 1) === after.charCodeAt(endA - 1)) {
    endB--;
    endA--;
  }
  // 서로게이트 쌍(이모지 등) 한가운데서 자르지 않는다.
  if (start > 0 && isLowSurrogate(before.charCodeAt(start))) start--;
  return { index: start, remove: endB - start, insert: after.slice(start, endA) };
}

function isLowSurrogate(code: number): boolean {
  return code >= 0xdc00 && code <= 0xdfff;
}

/** 입력란 값을 공유 문서에 반영한다. 바뀐 게 없으면 아무 일도 하지 않는다. */
export function applyLocalText(doc: Y.Doc, text: string, origin: unknown = "local"): void {
  const ytext = doc.getText(TEXT_KEY);
  const before = ytext.toString();
  if (before === text) return;
  const { index, remove, insert } = diffSplice(before, text);
  doc.transact(() => {
    if (remove) ytext.delete(index, remove);
    if (insert) ytext.insert(index, insert);
  }, origin);
}

export function toB64(update: Uint8Array): string {
  let s = "";
  for (let i = 0; i < update.length; i += 0x8000) s += String.fromCharCode(...update.subarray(i, i + 0x8000));
  return btoa(s);
}

export function fromB64(b64: string): Uint8Array {
  const s = atob(b64);
  const out = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
  return out;
}

/**
 * 서버가 준 쌓인 변경으로 문서를 만든다. seed면(빈 기록의 첫 사람) 지금 원문을 넣어 첫 변경으로 보낸다.
 * 반환: 문서와, 서버에 보낼 첫 변경(없으면 null).
 */
export function openShared(updates: string[], seed: boolean, original: string): { doc: Y.Doc; seedUpdate: string | null } {
  const doc = new Y.Doc();
  for (const u of updates) Y.applyUpdate(doc, fromB64(u), "remote");
  if (seed && doc.getText(TEXT_KEY).length === 0 && original) {
    applyLocalText(doc, original, "seed");
    return { doc, seedUpdate: toB64(Y.encodeStateAsUpdate(doc)) };
  }
  return { doc, seedUpdate: null };
}

/**
 * 서버 기록 중 문서에 실제로 들어간 연속 앞부분의 끝. 스냅샷은 compact가 가리킨
 * 경계까지 빠짐없이 들어간 뒤에만 보내야 한다. 서버 중계는 방 잠금을 풀고
 * 보내므로 순서가 뒤바뀔 수 있어, 가장 큰 번호가 아니라 빠짐없이 이어진
 * 앞부분만 센다. 내 변경은 서버가 돌려주는 edit.ack 번호로 메운다.
 */
export class SeqTracker {
  applied = -1;
  private buffered = new Set<number>();

  reset(seq0: number, count: number): void {
    this.buffered.clear();
    if (!Number.isInteger(seq0) || !Number.isInteger(count) || count <= 0) {
      this.applied = Number.isInteger(seq0) ? seq0 - 1 : -1;
      return;
    }
    this.applied = seq0 + count - 1;
  }

  add(seq: number): void {
    if (!Number.isInteger(seq) || seq <= this.applied || this.buffered.has(seq)) return;
    this.buffered.add(seq);
    while (this.buffered.has(this.applied + 1)) {
      this.buffered.delete(this.applied + 1);
      this.applied += 1;
    }
  }
}

/** 다른 사람 변경 전후로 커서(선택 범위)를 같은 글자 자리에 붙여 둔다. */
export function keepSelection(doc: Y.Doc, sel: { start: number; end: number }, apply: () => void): { start: number; end: number } {
  const ytext = doc.getText(TEXT_KEY);
  const rs = Y.createRelativePositionFromTypeIndex(ytext, sel.start, CARET_STICKS_LEFT);
  const re = Y.createRelativePositionFromTypeIndex(ytext, sel.end, CARET_STICKS_LEFT);
  apply();
  const as = Y.createAbsolutePositionFromRelativePosition(rs, doc);
  const ae = Y.createAbsolutePositionFromRelativePosition(re, doc);
  return { start: as?.index ?? sel.start, end: ae?.index ?? sel.end };
}

/** 편집기 위에 보일 「같이 고치는 사람」 한 줄. 나는 빼고 이름을 나열한다. */
export function coeditorsLine(names: string[], me: string | null | undefined): string {
  const others = names.filter((n) => n && n !== me);
  if (!others.length) return "";
  return `${others.map((n) => `${n}님`).join(", ")}과 함께 고치는 중입니다. 고친 내용은 바로 서로 보입니다.`;
}
