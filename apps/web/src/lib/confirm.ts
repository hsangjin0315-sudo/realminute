import { createStore } from "./store.ts";

export interface ConfirmAsk {
  title: string;
  description: string;
  confirmLabel: string;
  cancelLabel?: string;
  danger?: boolean;
  check?: { label: string; onConfirm: (checked: boolean) => void };
}

export const confirmStore = createStore<{ ask: (ConfirmAsk & { resolve: (ok: boolean) => void }) | null }>({ ask: null });

let queue: Promise<unknown> = Promise.resolve();
let closing = false;

export const confirmPending = () => confirmStore.get().ask !== null || closing;

export function askConfirm(ask: ConfirmAsk): Promise<boolean> {
  const answer = queue.then(() => new Promise<boolean>((resolve) => {
    confirmStore.set({
      ask: {
        ...ask,
        resolve: (ok) => {
          confirmStore.set({ ask: null });
          closing = true;
          setTimeout(() => { closing = false; }, 0);
          resolve(ok);
        },
      },
    });
  }));
  queue = answer;
  return answer;
}
