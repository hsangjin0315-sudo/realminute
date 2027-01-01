import type { MemoBlock } from "../../types.ts";

export interface MemoOps {
  updateText(id: string, rawText: string, el?: { value: string; selectionEnd?: number | null }): void;
  beginComposition(id: string): void;
  endComposition(id: string, rawText: string): void;
  /** Enter(Shift 없음): 현재 블록 다음에 빈 블록을 넣고 그 id를 돌려준다. */
  split(id: string): string | null;
  /** 빈 블록 Backspace: 지우고 되살리기 목록에 넣는다. 포커스를 옮길 id를 돌려준다. */
  remove(id: string): string | null;
  /** 빈 블록 Ctrl/⌘+Z: 지운 블록을 원래 자리에 되살리고 그 id를 돌려준다. */
  restore(): string | null;
  clip?(kind: "cut" | "copy", id: string, text: string): void;
  paste?(id: string, text: string): void;
  newBlock(): MemoBlock;
  clearUndo(): void;
}

export interface MemoHost {
  get(): MemoBlock[];
  /** 한 번의 바뀜. composing이면 한글 조합 중 중간 값이라 저장·공유를 미룬다. */
  set(blocks: MemoBlock[], composing: boolean): void;
  /** 처음 내용이 생긴 블록에 시각을 찍는다. */
  stamp(block: MemoBlock, atMs: number): MemoBlock;
  /** 조합 시작·끝(공동 편집이 조합 중 남의 수정을 보류한다). */
  onComposing?(on: boolean): void;
}

export function newBlockId(): string {
  try {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") return `b${crypto.randomUUID()}`;
  } catch {}
  return `b${Date.now().toString(36)}-${Math.floor(Math.random() * 2 ** 48).toString(36)}`;
}

export function emptyBlock(): MemoBlock {
  return { id: newBlockId(), text: "", clockTs: null, audioSec: null, source: "none", updatedTs: null };
}

export function makeMemoOps(host: MemoHost): MemoOps {
  let undo: { block: MemoBlock; index: number }[] = [];
  let composingBlock: string | null = null;
  let composingStamp = 0;
  /** 같이 고치는 사람이 지운 줄에 친 글자: 버리지 않고 새 줄로 살린다(포커스는 방이 옆 줄로 옮긴다). */
  const keepOrphanText = (rawText: string): void => {
    const text = clean(rawText);
    if (!text.trim()) return;
    const now = Date.now();
    const added = { ...host.stamp(emptyBlock(), now), text, updatedTs: new Date(now).toISOString() };
    host.set([...host.get(), added], false);
  };
  const clean = (raw: string) => raw.replace(/\u00a0/g, " ");

  return {
    updateText(id, rawText) {
      const blocks = host.get();
      const index = blocks.findIndex((b) => b.id === id);
      if (index < 0) {
        keepOrphanText(rawText);
        return;
      }
      const next = blocks.slice();
      if (composingBlock === id) {
        // 한글 조합 중에는 시각을 미루고 글자만 둔다.
        next[index] = { ...next[index], text: clean(rawText) };
        host.set(next, true);
        return;
      }
      const now = Date.now();
      let block = { ...blocks[index] };
      const wasEmpty = !block.text.trim();
      block.text = clean(rawText);
      if (wasEmpty && block.text.trim()) block = host.stamp(block, now);
      if (block.text.trim()) block.updatedTs = new Date(now).toISOString();
      next[index] = block;
      host.set(next, false);
    },
    beginComposition(id) {
      composingBlock = id;
      composingStamp = Date.now();
      host.onComposing?.(true);
    },
    endComposition(id, rawText) {
      composingBlock = null;
      const blocks = host.get();
      const index = blocks.findIndex((b) => b.id === id);
      if (index < 0) {
        keepOrphanText(rawText);
      } else {
        let block = { ...blocks[index], text: clean(rawText) };
        if (block.text.trim()) block = host.stamp(block, composingStamp || Date.now());
        const next = blocks.slice();
        next[index] = block;
        host.set(next, false);
      }
      host.onComposing?.(false);
    },
    split(id) {
      const blocks = host.get();
      const index = blocks.findIndex((b) => b.id === id);
      if (index < 0) return null;
      const block = emptyBlock();
      const next = blocks.slice();
      next.splice(index + 1, 0, block);
      host.set(next, false);
      return block.id;
    },
    remove(id) {
      const blocks = host.get();
      if (blocks.length < 2) return null;
      const index = blocks.findIndex((b) => b.id === id);
      if (index < 0 || blocks[index].text.trim()) return null;
      const next = blocks.slice();
      const [removed] = next.splice(index, 1);
      undo.push({ block: removed, index });
      if (undo.length > 20) undo.shift();
      host.set(next, false);
      return next[Math.max(0, index - 1)].id;
    },
    restore() {
      const entry = undo.pop();
      if (!entry) return null;
      const next = host.get().slice();
      next.splice(Math.min(entry.index, next.length), 0, entry.block);
      host.set(next, false);
      return entry.block.id;
    },
    newBlock: emptyBlock,
    clearUndo() {
      undo = [];
    },
  };
}

export function memoAriaLabel(block: MemoBlock, index: number): string {
  if (!block.text) return "새 메모 블록";
  return `메모 ${index + 1} ${blockLabel(block)}`;
}

/** 줄 머리 시각 표시. */
export function blockLabel(block: MemoBlock): string {
  if (block.source === "pre") return "회의 전";
  if (block.source === "post") return "회의 후";
  if (block.audioSec === null || block.audioSec === undefined) return "시간 없음";
  const t = Math.max(0, Math.floor(block.audioSec));
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(Math.floor(t / 3600))}:${pad(Math.floor((t % 3600) / 60))}:${pad(t % 60)}`;
}
