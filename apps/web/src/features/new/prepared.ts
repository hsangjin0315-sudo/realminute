import { getJSON, postJSON } from "../../lib/api.ts";
import { liveStore, onLive, rememberLiveNote } from "../../lib/live.ts";
import { carryNote, type HoldNote } from "../note/carry.ts";
import { noteSettled, noteStore } from "../note/note-store.ts";
import { hasText } from "../note/local-note.ts";
import { has } from "../../lib/config.ts";
import { recordingGate } from "../../lib/offline-shell.ts";
import { toast } from "../../lib/toast.ts";
import { flowStore } from "./flow-store.ts";
import { recBody } from "./rec-setup.ts";

const KEY = "ax-meetings-prepared-session";
let pending: Promise<string | null> | null = null;
const PREPARE_TIMEOUT_MS = 3000;
const ADOPT_TIMEOUT_MS = 4000;
const ADOPT_FIELDS = ["mime_type", "meeting_date", "recording_started_at", "time_zone", "speech_language", "audience", "profile", "mic_info", "record_choice"];
let adoptionClaim = 0;
let heldForPrepared: { sid: string; note: Record<string, unknown> } | null = null;

export const heldNoteFor = (sid: string | null) => (sid && heldForPrepared?.sid === sid ? heldForPrepared.note : undefined);

export function setPrepared(sid: string | null, revision = ""): void {
  if (sid) rememberLiveNote(sid, revision);
  flowStore.set({ preparedSid: sid });
  try {
    if (sid) localStorage.setItem(KEY, sid);
    else localStorage.removeItem(KEY);
  } catch { /* 저장소 차단 시 무시 */ }
}

export function ensurePrepared(): Promise<string | null> {
  const f = flowStore.get();
  if (f.isRecording) return Promise.resolve(null);
  if (f.preparedSid) return Promise.resolve(f.preparedSid);
  if (liveStore.get().link !== "up") return Promise.resolve(null);
  pending ??= (async () => {
    try {
      if (has("accounts") && await recordingGate() === "signed-out") {
        toast("로그인이 바뀌었거나 풀렸습니다. 적은 글은 이 기기에 있습니다. 새로 고쳐 로그인하세요.", "warn");
        return null;
      }
      const carry = await carryNote("prepare", null);
      const { time_zone, speech_language, audience } = recBody();
      const data = await postJSON("/api/meetings/start", {
        prepare: true, ...carry.body, time_zone, speech_language, audience,
      }, { signal: AbortSignal.timeout(PREPARE_TIMEOUT_MS) });
      const sid = typeof data?.session_id === "string" ? data.session_id : null;
      // 만드는 사이 녹음을 시작했으면 그 녹음이 새로 접수됐다. 이 회의는 비어 있으면 서버가 정리한다.
      if (sid && !flowStore.get().isRecording && !flowStore.get().preparedSid) setPrepared(sid, data.session?.note_revision ?? "");
      const hold: HoldNote = (note) => { heldForPrepared = note && sid ? { sid, note } : null; };
      if (sid) carry.accepted(sid, hold);
      return sid && flowStore.get().preparedSid === sid ? sid : null;
    } catch {
      return null;
    } finally {
      pending = null;
    }
  })();
  return pending;
}

export async function discardUntouchedPrepared(openingSid?: string): Promise<boolean> {
  const claim = adoptionClaim;
  const sid = flowStore.get().preparedSid ?? (pending ? await pending : null);
  if (!sid || sid === openingSid || flowStore.get().preparedSid !== sid
      || flowStore.get().isRecording || claim !== adoptionClaim) return false;
  const n = noteStore.get();
  if (n.sid === sid && hasText(n)) return false;
  await noteSettled(sid);
  if (flowStore.get().preparedSid !== sid || flowStore.get().isRecording || claim !== adoptionClaim) return false;
  try {
    await postJSON("/api/meetings/discard", { session_id: sid, empty_preparing_only: true });
  } catch (err) {
    if ((err as { status?: number })?.status !== 404) return false;
  }
  if (flowStore.get().preparedSid === sid && claim === adoptionClaim) setPrepared(null);
  return true;
}

export function preparedSettled(disconnected = false): Promise<string | null> {
  adoptionClaim += 1;
  if (disconnected) {
    try { return Promise.resolve(flowStore.get().preparedSid ?? localStorage.getItem(KEY)); }
    catch { return Promise.resolve(flowStore.get().preparedSid); }
  }
  return pending ?? Promise.resolve(flowStore.get().preparedSid);
}

export async function restorePrepared(): Promise<string | null> {
  let sid: string | null = null;
  try { sid = localStorage.getItem(KEY); } catch { sid = null; }
  if (!sid) return null;
  try {
    const data = await getJSON(`/api/meetings/session?id=${encodeURIComponent(sid)}`);
    if (flowStore.get().isRecording) return null;
    if (data?.session?.status === "preparing") {
      setPrepared(sid, data.session.note_revision ?? "");
      return sid;
    }
    setPrepared(null);
  } catch (err: unknown) {
    if ((err as { status?: number })?.status === 404) setPrepared(null);
  }
  return null;
}

onLive((msg) => {
  if (msg.t !== "session") return;
  const f = flowStore.get();
  if (!f.preparedSid || msg.session?.session_id !== f.preparedSid || f.isRecording) return;
  if (msg.session.status !== "preparing") setPrepared(null);
});

export async function announceCloudStart(preparedSid: string, relayItem: string, start: Record<string, unknown>, onDiscardBlocked: () => void): Promise<string | null> {
  const body: Record<string, unknown> = { prepared_session_id: preparedSid, adopt_only: true, relay: "cloud", relay_item: relayItem };
  for (const key of ADOPT_FIELDS) if (start[key] !== undefined) body[key] = start[key];
  try {
    const data = await postJSON<{
      ok?: unknown;
      adopted?: unknown;
      session_id?: unknown;
      can_discard?: unknown;
      session?: { prepared_by?: { relay_item?: unknown } };
    }>("/api/meetings/start", body, { signal: AbortSignal.timeout(ADOPT_TIMEOUT_MS) });
    if (data?.ok === true && data.adopted === true && data.session_id === preparedSid
        && data.session?.prepared_by?.relay_item === relayItem) {
      if (data.can_discard === false) onDiscardBlocked();
      return preparedSid;
    }
  } catch {}
  return null;
}
