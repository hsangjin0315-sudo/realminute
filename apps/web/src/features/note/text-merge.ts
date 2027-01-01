import { diffSplice } from "../workspace/coedit-core.ts";

export const TYPED = -1;
export interface Splice { index: number; remove: number; insert: string }
export type Merged = { text: string; prov: number[] } | null;

export const ident = (n: number) => Array.from({ length: n }, (_, i) => i);

export function editOf(before: string, after: string, selection?: readonly [number, number], caret?: number): Splice {
  if (selection) {
    const [a, b] = selection;
    const tail = before.length - b;
    const end = after.length - tail;
    if (a <= b && b <= before.length && end >= a && after.startsWith(before.slice(0, a)) && after.endsWith(before.slice(b)) && after.length >= a + tail) {
      return { index: a, remove: b - a, insert: after.slice(a, end) };
    }
  }
  if (caret !== undefined && caret >= 0 && caret <= after.length) {
    const tail = after.length - caret;
    if (tail <= before.length && before.endsWith(after.slice(caret))) {
      const head = before.length - tail;
      let i = 0;
      while (i < head && i < caret && before[i] === after[i]) i++;
      return { index: i, remove: head - i, insert: after.slice(i, caret) };
    }
  }
  return diffSplice(before, after);
}

export function spliceProv(prov: number[], sp: Splice): void {
  prov.splice(sp.index, sp.remove, ...new Array<number>(sp.insert.length).fill(TYPED));
}

export const applySplice = (t: string, sp: Splice) => t.slice(0, sp.index) + sp.insert + t.slice(sp.index + sp.remove);

export function greedy(a: string, b: string): number[] {
  const out: number[] = [];
  let j = 0;
  for (let i = 0; i < a.length; i++) {
    let k = j;
    while (k < b.length && b[k] !== a[i]) k++;
    if (k < b.length) { out.push(k); j = k + 1; } else out.push(TYPED);
  }
  return out;
}

export const compose = (x: number[], map: number[]) => x.map((k) => (k >= 0 ? map[k] ?? TYPED : TYPED));

export function diffFromEnd(before: string, after: string): Splice {
  let endB = before.length, endA = after.length;
  while (endB > 0 && endA > 0 && before[endB - 1] === after[endA - 1]) { endB--; endA--; }
  if (endB < before.length && /[\udc00-\udfff]/.test(before[endB])) { endB++; endA++; }
  let start = 0;
  while (start < endB && start < endA && before[start] === after[start]) start++;
  return { index: start, remove: endB - start, insert: after.slice(start, endA) };
}

export function mergeText(base: string, local: string, prov: number[], theirs: string): Merged {
  if (prov.length !== local.length) prov = greedy(local, base);
  const front = mergeAt(base, local, prov, diffSplice(base, theirs));
  const back = mergeAt(base, local, prov, diffFromEnd(base, theirs));
  return front && back && front.text === back.text ? front : null;
}

export function mergeAt(base: string, local: string, prov: number[], t: Splice): Merged {
  const te = t.index + t.remove;
  const pos = new Map<number, number>();
  prov.forEach((k, i) => { if (k >= 0) pos.set(k, i); });
  if (t.remove > 0) {
    for (let k = t.index; k < te; k++) if (!pos.has(k)) return null;
    for (let k = t.index + 1; k < te; k++) if (pos.get(k) !== pos.get(k - 1)! + 1) return null;
    if ((t.index > 0 && !pos.has(t.index - 1)) || (te < base.length && !pos.has(te))) return null;
  } else {
    if (t.index > 0 && !pos.has(t.index - 1)) return null;
    if (t.index < base.length && !pos.has(t.index)) return null;
  }
  for (let i = 0; i < local.length; i++) {
    if (prov[i] !== TYPED) continue;
    let j = i;
    while (j < local.length && prov[j] === TYPED) j++;
    const prev = i > 0 ? prov[i - 1] : TYPED, next = j < local.length ? prov[j] : TYPED;
    if (t.remove > 0 && ((prev >= t.index && prev < te) || (next >= t.index && next < te))) return null;
    i = j;
  }
  let out = "";
  const np: number[] = [];
  let emitted = false;
  const shift = (k: number) => (k < t.index ? k : k - t.remove + t.insert.length);
  const emit = () => {
    if (emitted) return;
    emitted = true;
    out += t.insert;
    for (let j = 0; j < t.insert.length; j++) np.push(t.index + j);
  };
  for (let i = 0; i < local.length; i++) {
    const k = prov[i];
    if (t.remove > 0 && k >= t.index && k < te) { emit(); continue; }
    if (t.remove === 0 && k >= t.index) emit();
    out += local[i];
    np.push(k < 0 ? TYPED : shift(k));
  }
  emit();
  return { text: out, prov: np };
}
