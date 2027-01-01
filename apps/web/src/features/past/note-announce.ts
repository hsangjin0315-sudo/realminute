import { createStore } from "../../lib/store.ts";
import { modalDialogOpen } from "../../lib/modal-guard.ts";

export const noteAnnounce = createStore<{ text: string; id: number }>({ text: "", id: 0 });
let announceSeq = 0;

export function noteOpenedText(title: string): string {
  const name = title.trim();
  return name
    ? `「${name}」 회의 노트를 열었습니다. 제목 입력칸으로 이동했습니다.`
    : "새 회의 노트를 열었습니다. 제목 입력칸으로 이동했습니다.";
}

export function announceNote(text: string): void {
  announceSeq += 1;
  if (text !== "" && noteAnnounce.get().text === text) {
    const clearedId = announceSeq;
    noteAnnounce.set({ text: "", id: clearedId });
    announceSeq += 1;
    const id = announceSeq;
    queueMicrotask(() => {
      if (noteAnnounce.get().id === clearedId) noteAnnounce.set({ text, id });
    });
    return;
  }
  noteAnnounce.set({ text, id: announceSeq });
}

interface NoteFocusPending {
  key: string;
  id: number;
  current: () => boolean;
}

export const noteFocus = createStore<{ pending: NoteFocusPending | null }>({ pending: null });
let focusSeq = 0;

export function oweNoteFocus(key: string, current: () => boolean = () => true): void {
  focusSeq += 1;
  noteFocus.set({ pending: { key, id: focusSeq, current } });
}

export function takeNoteFocus(key: string | null | undefined, id = noteFocus.get().pending?.id): boolean {
  const pending = noteFocus.get().pending;
  if (!pending || pending.key !== key || pending.id !== id) return false;
  noteFocus.set({ pending: null });
  return pending.current();
}

export function __resetNoteFocusForTest(): void {
  focusSeq += 1;
  announceSeq += 1;
  noteFocus.set({ pending: null });
  noteAnnounce.set({ text: "", id: announceSeq });
}

function noteTarget(requireTitle: boolean): HTMLElement | null {
  try {
    const title = document.querySelector<HTMLElement>("#note-title");
    if (title && !(title as HTMLInputElement).disabled) return title;
    if (title || requireTitle) return null;
    return document.querySelector<HTMLElement>("#panel-note");
  } catch {
    return null;
  }
}

export function focusNotePanel(): boolean {
  try {
    const panel = document.querySelector<HTMLElement>("#panel-note");
    if (!panel) return false;
    panel.focus();
    return true;
  } catch {
    return false;
  }
}

export interface NoteSkipDeps {
  narrow: boolean;
  listView: boolean;
  preventDefault: () => void;
  revealNote: () => void;
  defer: (fn: () => void) => void;
}

export function activateNoteSkip(deps: NoteSkipDeps): void {
  if (!deps.narrow || !deps.listView) return;
  deps.preventDefault();
  deps.revealNote();
  deps.defer(() => {
    focusNotePanel();
  });
}

export function focusNoteTitle(
  current: () => boolean = () => true,
  retries = 200,
  onFocused?: (target: HTMLElement) => void | boolean,
  requireTitle = false,
): () => void {
  let timer: number | undefined;
  const cancel = () => { if (timer !== undefined) window.clearTimeout(timer); };
  if (typeof document === "undefined") return cancel;
  const attempt = (left: number) => {
    timer = undefined;
    if (!current()) return;
    if (!modalDialogOpen()) {
      const el = noteTarget(requireTitle);
      if (el) {
        if (!current()) return;
        // A plain focus scrolls a long title to its end on a phone, hiding how it starts.
        el.focus({ preventScroll: true });
        if (onFocused?.(el) !== false) return;
      }
    }
    if (left > 0 && typeof window !== "undefined") {
      timer = window.setTimeout(() => attempt(left - 1), 50);
      return;
    }
    if (!current() || modalDialogOpen()) return;
    const panel = document.querySelector<HTMLElement>("#panel-note");
    if (panel && focusNotePanel()) onFocused?.(panel);
  };
  attempt(retries);
  return cancel;
}
