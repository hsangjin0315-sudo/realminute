import { createStore } from "./store.ts";

export type ToastTone = "ok" | "warn" | "meeting";
export interface ToastItem { id: number; text: string; tone: ToastTone; context?: { sid: string; detail: string; open?: () => void } }

const MAX_SHOWN = 3;

export const toastStore = createStore<{ items: ToastItem[] }>({ items: [] });
let seq = 0;

export function toast(text: string, tone: ToastTone = "ok", context?: ToastItem["context"]): number {
  const item = { id: ++seq, text, tone, context };
  const samePlacement = (t: ToastItem) => (t.tone === "meeting") === (tone === "meeting");
  toastStore.set(({ items }) => ({
    items: [
      ...items.filter((t) => !samePlacement(t)),
      ...items.filter((t) => samePlacement(t) && (t.text !== text || t.context?.sid !== context?.sid)).slice(1 - MAX_SHOWN),
      item,
    ],
  }));
  return item.id;
}

export function dismissToast(id: number) {
  toastStore.set((s) => ({ items: s.items.filter((t) => t.id !== id) }));
}
