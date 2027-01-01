import { useLayoutEffect } from "react";
import { createStore } from "../../lib/store.ts";

export const noticeHost = createStore<{ sid: string | null; count: number }>({ sid: null, count: 0 });

export function useNoticeHost(sid: string | null, on: boolean, count: number): void {
  useLayoutEffect(() => {
    if (!on || !sid) return;
    noticeHost.set({ sid, count });
    return () => { if (noticeHost.get().sid === sid) noticeHost.set({ sid: null, count: 0 }); };
  }, [sid, on, count]);
}

export const dockAlreadySaysIt = createStore<{ on: boolean }>({ on: false });

export const materialsAdded = createStore<{ sid: string | null }>({ sid: null });

export const UPLOAD_NOWHERE = "(no-meeting)";
export const uploadNotice = createStore<{ sid: string | null; tone: "warn" | "danger"; text: string }>({ sid: null, tone: "warn", text: "" });
