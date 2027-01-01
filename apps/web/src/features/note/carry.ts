import { getJSON, postJSON } from "../../lib/api.ts";
import type { MemoBlock, Session } from "../../types.ts";
import { fromWire, memoMatchesSaved, savedLines, stopBlocksSince, type WireBlock } from "./memo-core.ts";
import { carryMemo, chunkOps, type CarryLine, type Kept, type WriteAnswer } from "./memo-sync.ts";
import { promoteCas, unitOf } from "./info-sync.ts";
import { parseInfoRead } from "./note-info.ts";
import { readMemo } from "./note-memo.ts";
import { dropRecordingNote, EMPTY_LOCAL_INFO, noteOfUnknownAuthor, readLocalNote, recordingNote, recordingNoteOnScreen, recordingNoteSent, writeLocalNote, type LocalNote } from "./local-note.ts";
import {
  handOffNote, infoBody, keepUntilCarried, noteBody, noteCarried, noteStore, projectCodec, rereadNoteMemo, retainMemoLines, retainNoteInfo, takeLocalNote, trackCarriedInfo, noteWithdrawn, type NoteInfo,
} from "./note-store.ts";
import { projectOptions } from "./options.ts";

export type CarryRoute = "prepare" | "start" | "cloud-start" | "stop" | "seal" | "upload" | "resave";

export interface NoteCarry {
  readonly body: Record<string, unknown>;
  readonly full: Record<string, unknown>;
  readonly leftMemo?: WireBlock[];
  accepted(sid: string | null, hold?: HoldNote): void;
}

export type HoldNote = (stopBody: Record<string, unknown> | null) => void;

const NOT_STORED_ON_ROUTE: Partial<Record<CarryRoute, Exclude<keyof NoteInfo, "speechLanguage">[]>> = {
  "cloud-start": ["agenda", "meetingPurpose", "participantsStatus"],
  seal: ["agenda", "meetingPurpose", "participantsStatus"],
  upload: ["agenda", "meetingPurpose", "participantsStatus"],
  resave: ["title", "projectValue", "projectEtc", "venue", "agenda", "meetingPurpose", "authorModel", "participantsStatus"],
};

const ADOPTING_ROUTES: ReadonlySet<CarryRoute> = new Set(["start", "cloud-start"]);
const INFO_STORING_ROUTES: ReadonlySet<CarryRoute> = new Set(["stop", "seal"]);

function sentInfo(route: CarryRoute, now: NoteInfo, before: NoteInfo): NoteInfo {
  const out = { ...now };
  for (const key of NOT_STORED_ON_ROUTE[route] ?? []) out[key] = before[key];
  return out;
}

function sentBody(route: CarryRoute, body: Record<string, unknown>): Record<string, unknown> {
  const out = { ...body };
  const drop = NOT_STORED_ON_ROUTE[route] ?? [];
  if (drop.includes("agenda")) delete out.agenda;
  if (drop.includes("meetingPurpose")) delete out.meeting_purpose;
  if (drop.includes("participantsStatus")) delete out.participants_status;
  if (route === "resave") return { participants_text: out.participants_text, memo_blocks: out.memo_blocks };
  return out;
}

export async function carryNote(route: CarryRoute, into: string | null, from?: string | null): Promise<NoteCarry> {
  const carry = await gatherNote(route, into, from);
  return INFO_STORING_ROUTES.has(route) && into && noteWithdrawn(into) ? { body: {}, full: {}, accepted() {} } : carry;
}

async function gatherNote(route: CarryRoute, into: string | null, from?: string | null): Promise<NoteCarry> {
  if (into && from && from !== into) {
    const handed = await handOffNote(from, !ADOPTING_ROUTES.has(route));
    const full = handed.bound ? sentBody(route, noteBody(handed.full.info, handed.full.blocks)) : {};
    return { body: full, full, accepted() {} };
  }
  if (into) {
    const h = await handOffNote(into, !ADOPTING_ROUTES.has(route));
    if (!h.bound) {
      const body = sentBody(route, { ...h.info, ...h.memo });
      return { body, full: body, leftMemo: h.leftMemo, accepted(sid) { if (sid === into) noteCarried(into, {}); } };
    }
    const full = sentBody(route, noteBody(h.full.info, h.full.blocks));
    if (ADOPTING_ROUTES.has(route)) return { body: full, full, accepted() {} };
    const body = sentBody(route, { ...h.info, ...h.memo });
    if (INFO_STORING_ROUTES.has(route)) trackCarriedInfo(into, ["speechLanguage", ...(NOT_STORED_ON_ROUTE[route] ?? [])]);
    return {
      body,
      full,
      leftMemo: h.leftMemo,
      accepted(sid) {
        if (sid !== into) return;
        const drop = NOT_STORED_ON_ROUTE[route] ?? [];
        const carried = h.changed.filter((key) => key !== "speechLanguage" && !drop.includes(key));
        noteCarried(into, Object.fromEntries(carried.map((key) => [key, h.full.info[key]])));
      },
    };
  }
  const local = noteStore.get().mode === "local" ? { info: noteStore.get().info, blocks: noteStore.get().blocks } : readLocalNote();
  if (!local || noteOfUnknownAuthor() || (route === "prepare" && readLocalNote()?.owner)) return { body: {}, full: {}, accepted() {} };
  const full = { info: { ...local.info }, blocks: local.blocks.map((b) => ({ ...b })) };
  const body = sentBody(route, noteBody(full.info, full.blocks));
  if (INFO_STORING_ROUTES.has(route)) body.memo_blocks = stopBlocksSince(readLocalNote()?.sent?.blocks ?? [], full.blocks);
  return {
    body,
    full: body,
    accepted(sid, hold) {
      const kept = readLocalNote() ?? { ...full, sent: null };
      const sent = { info: sentInfo(route, full.info, kept.sent?.info ?? EMPTY_LOCAL_INFO), blocks: savedLines(full.blocks) };
      if (sid) void promoteLocal(sid, sent, hold);
      else writeLocalNote({ ...kept, sent, owner: route === "stop" || route === "seal" ? kept.owner : undefined });
    },
  };
}

export function carryRecordingNote(route: "stop" | "seal", key: string): NoteCarry {
  const note = recordingNote(key);
  const body = note ? sentBody(route, noteBody(note.info, note.blocks)) : {};
  if (note) body.memo_blocks = stopBlocksSince(note.sent?.blocks ?? [], note.blocks);
  return {
    body,
    full: body,
    accepted() {
      if (note) recordingNoteSent(key, { info: sentInfo(route, note.info, note.sent?.info ?? EMPTY_LOCAL_INFO), blocks: savedLines(note.blocks) });
    },
  };
}

function takeRecordingNote(key: string, sid: string): LocalNote | null {
  if (recordingNoteOnScreen(key)) return takeLocalNote(sid);
  const note = recordingNote(key);
  dropRecordingNote(key);
  return note;
}

export function takeRecordingNoteIntoStop(key: string, sid: string): Record<string, unknown> | null {
  const now = takeRecordingNote(key, sid);
  return now && { ...sentBody("stop", noteBody(now.info, now.blocks)), memo_blocks: stopBlocksSince(now.sent?.blocks ?? [], now.blocks) };
}

type Promoted = "done" | "nothing" | "kept";

export const promoteLocal = (sid: string, sentNow?: LocalNote["sent"], hold?: HoldNote): Promise<Promoted> => promote(sid, takeLocalNote(sid), sentNow, hold);

export const promoteRecordingNote = (key: string, sid: string, hold?: HoldNote): Promise<Promoted> => promote(sid, takeRecordingNote(key, sid), undefined, hold);

async function promote(sid: string, now: LocalNote | null, sentNow?: LocalNote["sent"], hold?: HoldNote): Promise<Promoted> {
  if (!now) return "nothing";
  const sent = sentNow ?? now.sent ?? { info: EMPTY_LOCAL_INFO, blocks: [] };
  const unsent = Object.fromEntries((Object.keys(now.info) as (keyof NoteInfo)[])
    .filter((key) => now.info[key] !== sent.info[key]).map((key) => [key, now.info[key]]));
  const memoUnsent = !memoMatchesSaved(now.blocks, sent.blocks);
  if (!Object.keys(unsent).length && !memoUnsent) return "done";
  const blocks = memoUnsent ? stopBlocksSince(sent.blocks, now.blocks) : [];
  hold?.(sentBody("stop", {
    ...infoBody(Object.keys(unsent) as (keyof NoteInfo)[], now.info), ...(memoUnsent ? { memo_blocks: blocks } : {}),
  }));
  const carried = keepUntilCarried(sid, now.info, unsent, memoUnsent ? now.blocks : null);
  try {
    const q = encodeURIComponent(sid);
    const [detail, inputs] = await Promise.all([
      getJSON<{ session?: Session }>(`/api/meetings/session?id=${q}`),
      getJSON<{ info?: unknown; info_rev?: unknown }>(`/api/meetings/inputs?session_id=${q}&part=info`),
    ]);
    const s = detail.session;
    const read = parseInfoRead(inputs);
    if (!s || !read) throw new Error("no session");
    const revision = s.note_revision ?? "";
    const prefix = `promote${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
    const { cas, conflicts } = promoteCas(read.info, now.info, sent.info, projectCodec(projectOptions), prefix);
    let kept: Kept[] = [];
    if (memoUnsent) {
      kept = await carryLines(sid, revision, sent.blocks, now.blocks);
      if (kept.length) retainMemoLines(sid, kept);
    }
    if (Object.keys(cas).length) {
      const answer = await postJSON<{ info_results?: Record<string, { status?: string }> }>("/api/meetings/memo", { session_id: sid, info_cas: cas }, { headers: { "X-Meeting-Revision": revision } });
      const failed = new Set(Object.keys(cas).filter((unit) => !["ok", "landed"].includes(answer.info_results?.[unit]?.status ?? "")));
      for (const key of Object.keys(now.info) as (keyof NoteInfo)[]) if (failed.has(unitOf(key))) conflicts[key] = now.info[key];
    }
    const refused = new Set(kept.map((line) => line.id));
    hold?.(refused.size ? { memo_blocks: blocks.filter((b) => refused.has(b.replaces?.id ?? b.id)) } : null);
    carried();
    if (Object.keys(conflicts).length) retainNoteInfo(sid, { ...now.info }, conflicts);
    return "done";
  } catch {
    return "kept";
  }
}

const carryLine = (b: MemoBlock): CarryLine => ({ id: b.id, value: { text: b.text, clock_ts: b.clockTs, audio_sec: b.audioSec, source: b.source ?? "none" } });

export async function carryLines(sid: string, revision: string, sent: MemoBlock[], now: MemoBlock[]): Promise<Kept[]> {
  const server = await readMemo(sid);
  const prefix = `carry${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
  const { ops, kept } = carryMemo(server.memo_lines, sent.map(carryLine), now.map(carryLine), prefix);
  for (const body of chunkOps(sid, ops)) {
    const answer = await postJSON<WriteAnswer>("/api/meetings/memo", body, { headers: { "X-Meeting-Revision": revision } });
    for (const r of answer.results) {
      const op = body.memo_lines.find((o) => o.id === r.id);
      if (op?.op === "put" && r.status !== "ok" && r.status !== "landed") kept.push({ id: op.id, text: op.value.text });
    }
  }
  if (ops.length) rereadNoteMemo(sid);
  return kept;
}

export async function carryInto(sid: string, revision: string, body: Record<string, unknown>, sent: MemoBlock[]): Promise<void> {
  const { memo_blocks, ...info } = body;
  if (Object.keys(info).length) await postJSON("/api/meetings/memo", { session_id: sid, ...info }, { headers: { "X-Meeting-Revision": revision } });
  if (!Array.isArray(memo_blocks)) return;
  const kept = await carryLines(sid, revision, sent, fromWire(memo_blocks));
  if (kept.length) retainMemoLines(sid, kept);
}
