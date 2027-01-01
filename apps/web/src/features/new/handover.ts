import { errMsg, postJSON } from "../../lib/api.ts";
import { createStore } from "../../lib/store.ts";

export interface HandAccount { id: string; name: string }

export const handoverStore = createStore<{ sid: string; accounts: HandAccount[]; busy: boolean; error: string }>(
  { sid: "", accounts: [], busy: false, error: "" });

export const closeHandover = () => handoverStore.set({ sid: "", accounts: [], busy: false, error: "" });

export function offerHandover(sid: string, accounts: HandAccount[]): void {
  if (accounts.length) handoverStore.set({ sid, accounts, busy: false, error: "" });
}

export async function handOver(account: string): Promise<void> {
  const { sid } = handoverStore.get();
  if (!sid || !account) return closeHandover();
  handoverStore.set({ busy: true, error: "" });
  try {
    await postJSON("/api/meetings/hand", { session_id: sid, account });
    if (handoverStore.get().sid === sid) closeHandover();
  } catch (err) {
    if (handoverStore.get().sid === sid) handoverStore.set({ busy: false, error: `맡기지 못했습니다: ${errMsg(err)}` });
  }
}
