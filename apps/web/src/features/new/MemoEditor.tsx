import { useEffect, useId, useRef, useState, type ChangeEvent, type ClipboardEvent, type DragEvent, type FormEvent, type KeyboardEvent } from "react";
import { Check } from "lucide-react";
import type { MemoBlock } from "../../types.ts";
import { ProgressRing } from "../../ui/status.tsx";
import { saveKind } from "../note/save-state.ts";
import { blockLabel, memoAriaLabel, type MemoOps } from "../note/memo-ops.ts";
import type { Person } from "../../lib/live-core.ts";
import { PresenceTag, ringStyle, useFieldHolders } from "../presence/presence.tsx";
import { lockHintId, useLockedBy, useTypists } from "../presence/typing.ts";
import { lockHint, typingLabel } from "../presence/typing-core.ts";

export interface MemoEditorProps {
  blocks: MemoBlock[];
  ops: MemoOps;
  saveStateText: string;
  /** 입력란 범위 이름. 공동 편집이 남의 수정을 넣을 때 커서를 지키려고 찾는다(memo-room.ts). */
  scope: string;
  /** 「○○님과 함께 고치는 중」 한 줄. */
  coeditLine?: string;
  /** 메모를 아직 읽는 중이면 입력을 막는다. */
  disabled?: boolean;
  readOnly?: boolean;
}

export function MemoEditor({ blocks, ops, saveStateText, scope, coeditLine, disabled, readOnly }: MemoEditorProps) {
  const refs = useRef(new Map<string, HTMLTextAreaElement>());
  const [focusId, setFocusId] = useState<string | null>(null);
  const count = blocks.filter((b) => b.text && b.text.trim()).length;
  const headId = `mtg-memo-h-${scope}`;
  const holders = useFieldHolders();
  const saveState = saveKind(saveStateText);

  useEffect(() => {
    if (!focusId) return;
    const el = refs.current.get(focusId);
    setFocusId(null);
    if (el) {
      el.focus();
      el.setSelectionRange(el.value.length, el.value.length);
    }
  }, [focusId, blocks]);

  // 입력마다 높이를 내용에 맞춘다. 글과 폭이 그대로인 칸은 건드리지 않는다(모든 칸을 다시 재면 휴대폰 화면이 튄다).
  const sized = useRef(new WeakMap<HTMLTextAreaElement, string>());
  useEffect(() => {
    for (const el of refs.current.values()) {
      const key = `${el.clientWidth}:${el.value}`;
      if (sized.current.get(el) === key) continue;
      sized.current.set(el, key);
      el.style.height = "auto";
      el.style.height = `${el.scrollHeight}px`;
    }
  });

  const onKeyDown = (id: string, locked: boolean, e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (readOnly || e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      const next = ops.split(id);
      if (next) setFocusId(next);
      return;
    }
    if (e.key === "Backspace" && !e.currentTarget.value.trim() && blocks.length > 1) {
      e.preventDefault();
      if (locked) return;
      const target = ops.remove(id);
      if (target) setFocusId(target);
      return;
    }
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey
      && (e.key === "z" || e.key === "Z") && !e.currentTarget.value.trim()) {
      e.preventDefault();
      if (locked) return;
      const restored = ops.restore();
      if (restored) setFocusId(restored);
    }
  };

  return (
    <section className="mt-8" aria-labelledby={headId}>
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h2 id={headId} aria-label={count > 0 ? `회의 메모 ${count}개` : "회의 메모"} className="text-(length:--rm-size-control) font-medium text-fg-muted">
          회의 메모{count > 0 ? <span className="ml-2 font-normal text-fg-faint">{`${count}개`}</span> : null}
        </h2>
        {saveStateText ? <p role="status" className="flex min-w-0 items-center gap-1 text-(length:--rm-size-label) text-fg-faint tabular-nums">
          {saveState === "saved" ? <Check aria-hidden className="size-3.5 shrink-0 text-brand" />
            : saveState === "saving" ? <ProgressRing mode="spin" className="size-3.5" /> : null}
          <span className="min-w-0">{saveStateText}</span>
        </p> : null}
      </div>
      {coeditLine ? <p role="status" className="mt-1 text-(length:--rm-size-label) text-fg-muted">{coeditLine}</p> : null}
      <div role="group" aria-label="시간 메모 블록 목록" data-memo-scope={scope} className="mt-2">
        {blocks.map((block, i) => (
          <MemoLine
            key={block.id}
            block={block}
            index={i}
            first={i === 0}
            ops={ops}
            disabled={disabled}
            readOnly={readOnly}
            holders={holders.get(`memo:${block.id}`)}
            onKeyDown={onKeyDown}
            bind={(el) => {
              if (el) refs.current.set(block.id, el);
              else refs.current.delete(block.id);
            }}
          />
        ))}
      </div>
      <button
        type="button"
        disabled={disabled || readOnly}
        onClick={() => {
          const last = blocks[blocks.length - 1];
          if (!last) return;
          const next = ops.split(last.id);
          if (next) setFocusId(next);
        }}
        className="mt-1 px-2 py-1 text-(length:--rm-size-label) text-fg-faint underline underline-offset-2 hover:text-fg-muted disabled:opacity-50"
      >
        메모 추가
      </button>
    </section>
  );
}

const selected = (el: HTMLTextAreaElement) => el.value.slice(el.selectionStart ?? 0, el.selectionEnd ?? 0);

function MemoLine({ block, index, first, ops, disabled, readOnly, holders, onKeyDown, bind }: {
  block: MemoBlock; index: number; first: boolean; ops: MemoOps; disabled?: boolean; readOnly?: boolean; holders?: Person[];
  onKeyDown: (id: string, locked: boolean, e: KeyboardEvent<HTMLTextAreaElement>) => void;
  bind: (el: HTMLTextAreaElement | null) => void;
}) {
  const field = `memo:${block.id}`;
  const textareaId = useId();
  const typists = useTypists(field);
  const locked = useLockedBy(field);
  const signalled = useRef({ cut: false, paste: false });
  const label = blockLabel(block);
  const name = memoAriaLabel(block, index);
  const people = typists.length ? typists : holders;
  const peerLocked = locked.length > 0;
  const isLocked = readOnly || peerLocked;
  const clip = (kind: "cut" | "copy", e: ClipboardEvent<HTMLTextAreaElement> | DragEvent<HTMLTextAreaElement>) => {
    const text = selected(e.currentTarget);
    if (!text || (kind === "cut" && isLocked)) return;
    if (kind === "cut") signalled.current.cut = true;
    ops.clip?.(kind, block.id, text);
  };
  const paste = (text: string | undefined) => {
    signalled.current.paste = true;
    if (text) ops.paste?.(block.id, text);
  };
  const onBeforeInput = (e: FormEvent<HTMLTextAreaElement>) => {
    const ev = e.nativeEvent as InputEvent;
    if (ev.inputType === "deleteByCut" && !signalled.current.cut) ops.clip?.("cut", block.id, selected(e.currentTarget));
    if ((ev.inputType === "insertFromPaste" || ev.inputType === "insertFromDrop") && !signalled.current.paste) {
      paste(ev.dataTransfer?.getData("text/plain") ?? ev.data ?? undefined);
    }
    signalled.current = { cut: false, paste: false };
  };
  return (
    <div
      data-presence={field}
      style={ringStyle(people)}
      className="group relative grid grid-cols-[72px_minmax(0,1fr)] gap-3 rounded-sm px-2 py-1 hover:bg-hover/60 focus-within:bg-hover/60"
    >
      <PresenceTag people={people} text={typists.length ? typingLabel(typists) : undefined} />
      <span aria-hidden className="pt-[3px] font-mono text-(length:--rm-size-label) text-fg-faint tabular-nums">
        {block.text ? label : "––:––:––"}
      </span>
      <textarea
        id={textareaId}
        ref={bind}
        rows={1}
        data-block={block.id}
        disabled={disabled}
        readOnly={isLocked || undefined}
        aria-readonly={isLocked || undefined}
        aria-describedby={peerLocked ? lockHintId(field) : undefined}
        value={block.text}
        aria-label={name}
        placeholder={first ? "메모" : undefined}
        onChange={(e: ChangeEvent<HTMLTextAreaElement>) => ops.updateText(block.id, e.target.value, e.target)}
        onCompositionStart={() => ops.beginComposition(block.id)}
        onCompositionEnd={(e) => ops.endComposition(block.id, e.currentTarget.value)}
        onKeyDown={(e) => onKeyDown(block.id, isLocked, e)}
        onCut={(e) => clip("cut", e)}
        onCopy={(e) => clip("copy", e)}
        onPaste={(e) => { if (isLocked) e.preventDefault(); else paste(e.clipboardData.getData("text/plain")); }}
        onDragStart={(e) => clip("copy", e)}
        onDrop={(e) => { if (isLocked) e.preventDefault(); else paste(e.dataTransfer.getData("text/plain")); }}
        onBeforeInput={onBeforeInput}
        className="w-full resize-none bg-transparent text-(length:--rm-size-reading) leading-7 text-fg placeholder:text-fg-faint outline-none"
      />
      {peerLocked ? (
        <p id={lockHintId(field)} role="status" className="col-start-2 hidden text-(length:--rm-size-label) leading-snug text-fg-muted group-focus-within:block">
          {lockHint(locked)}
        </p>
      ) : null}
    </div>
  );
}
