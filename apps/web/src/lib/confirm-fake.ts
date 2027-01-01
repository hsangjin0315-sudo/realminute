import { confirmStore, type ConfirmAsk } from "./confirm.ts";

export function answerConfirms(answer: (ask: ConfirmAsk) => boolean): () => void {
  return confirmStore.subscribe(() => {
    const ask = confirmStore.get().ask;
    if (ask) ask.resolve(answer(ask));
  });
}
