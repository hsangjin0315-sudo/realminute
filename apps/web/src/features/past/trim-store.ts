import { errMsg, getJSON, postJSON } from "../../lib/api.ts";
import { createStore, meetingScope } from "../../lib/store.ts";
import { patchSession } from "./past-store.ts";
import type { Session, TrimResult, TrimSuggestion } from "../../types.ts";

export type TrimPhase =
  | { kind: "loading" }
  | { kind: "ready"; suggestion: TrimSuggestion; error: string }
  | { kind: "saving"; suggestion: TrimSuggestion }
  | { kind: "done"; trim: TrimResult }
  | { kind: "error"; message: string };

export const trimStore = createStore<{ sid: string | null; phase: TrimPhase }>({ sid: null, phase: { kind: "loading" } });

export function closeTrim(): void {
  trimStore.set({ sid: null });
}

export async function openTrim(sid: string): Promise<void> {
  trimStore.set({ sid, phase: { kind: "loading" } });
  const here = meetingScope(trimStore, sid);
  try {
    const suggestion = await postJSON<TrimSuggestion>("/api/meetings/trim/suggest", { session_id: sid });
    here.set({ phase: { kind: "ready", suggestion, error: "" } });
  } catch (err) {
    here.set({ phase: { kind: "error", message: errMsg(err) } });
  }
}

export function parseClock(text: string): number | null {
  const match = /^(?:(\d{1,2}):)?(\d{1,3}):([0-5]\d)$/.exec(text.trim());
  if (!match) return null;
  return Number(match[1] ?? 0) * 3600 + Number(match[2]) * 60 + Number(match[3]);
}

export function clockText(seconds: number): string {
  const total = Math.round(seconds);
  const two = (n: number) => String(n).padStart(2, "0");
  const hours = Math.floor(total / 3600);
  return `${hours ? `${two(hours)}:` : ""}${two(Math.floor(total / 60) % 60)}:${two(total % 60)}`;
}

export async function saveTrim(text: string): Promise<void> {
  const { sid, phase } = trimStore.get();
  if (!sid || phase.kind !== "ready") return;
  const { suggestion } = phase;
  const endSec = parseClock(text);
  if (endSec === null) {
    trimStore.set({ phase: { kind: "ready", suggestion, error: "분:초로 적어 주세요. 예: 42:30" } });
    return;
  }
  const here = meetingScope(trimStore, sid);
  trimStore.set({ phase: { kind: "saving", suggestion } });
  let trim: TrimResult;
  try {
    ({ trim } = await postJSON<{ trim: TrimResult }>("/api/meetings/trim", { session_id: sid, end_sec: endSec }));
  } catch (err) {
    here.set({ phase: { kind: "ready", suggestion, error: errMsg(err) } });
    return;
  }
  here.set({ phase: { kind: "done", trim } });
  try {
    const { session } = await getJSON<{ session?: Session }>(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
    if (session?.session_id === sid) patchSession(session);
  } catch {}
}
