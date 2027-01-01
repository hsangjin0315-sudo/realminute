import { confirmStore } from "./confirm.ts";
import { toastStore, type ToastTone } from "./toast.ts";

export interface ShownToast { id: number; text: string; tone: ToastTone }

export function recordToasts(): { shown: ShownToast[]; stop: () => void } {
  const shown: ShownToast[] = [];
  const seen = new Set(toastStore.get().items.map((t) => t.id));
  const stop = toastStore.subscribe(() => {
    for (const t of toastStore.get().items) {
      if (seen.has(t.id)) continue;
      seen.add(t.id);
      shown.push({ id: t.id, text: t.text, tone: t.tone });
    }
  });
  return { shown, stop };
}

export function closeUnansweredConfirm(): void {
  const left = confirmStore.get().ask;
  if (!left) return;
  left.resolve(false);
  throw new Error(`a confirm was left unanswered, which blocks every later question: ${left.title}`);
}
