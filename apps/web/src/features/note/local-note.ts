import { emailNoteAccount, noteAccount, noteAuthorKnown } from "../../lib/offline-shell.ts";
import { has } from "../../lib/config.ts";
import { createStore } from "../../lib/store.ts";
import type { MemoBlock } from "../../types.ts";
import type { NoteInfo } from "./note-store.ts";

export interface LocalNote {
  info: NoteInfo;
  blocks: MemoBlock[];
  sent: { info: NoteInfo; blocks: MemoBlock[] } | null;
  owner?: string;
}

const KEY = "ax-meetings-local-note";
const RECORDING_KEY = `${KEY}:temp:`;
const ACCOUNT_RECORDING_KEY = `${KEY}:recording:`;
const KEPT_KEY = `${KEY}:kept:`;
const LEGACY_KEY = "ax-meetings-draft";
const PREPARED_KEY = "ax-meetings-prepared-session";

export const localNoteStore = createStore<{ active: boolean; stored: boolean; owned: boolean }>({ active: false, stored: true, owned: false });

const INFO_FIELDS = ["title", "projectValue", "projectEtc", "venue", "agenda", "meetingPurpose", "authorModel", "participantsText", "participantsStatus"] as const;
export const EMPTY_LOCAL_INFO: NoteInfo = { title: "", projectValue: "", projectEtc: "", venue: "", agenda: "", meetingPurpose: "auto", authorModel: "spark", participantsText: "", participantsStatus: "" };

const BLANK: LocalNote = { info: EMPTY_LOCAL_INFO, blocks: [], sent: null };

function parseInfo(raw: unknown): NoteInfo | null {
  if (!raw || typeof raw !== "object") return null;
  const info = { ...EMPTY_LOCAL_INFO };
  for (const key of INFO_FIELDS) {
    const value = (raw as Record<string, unknown>)[key];
    if (typeof value === "string") info[key] = value;
  }
  return info;
}

function parseBlocks(raw: unknown): MemoBlock[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter((b): b is Record<string, unknown> => !!b && typeof b === "object" && typeof b.id === "string").slice(0, 500).map((b) => ({
    id: b.id as string,
    text: typeof b.text === "string" ? b.text : "",
    clockTs: typeof b.clockTs === "string" ? b.clockTs : null,
    audioSec: typeof b.audioSec === "number" ? b.audioSec : null,
    source: (typeof b.source === "string" ? b.source : null) as MemoBlock["source"],
    updatedTs: typeof b.updatedTs === "string" ? b.updatedTs : null,
  }));
}

interface OpenNote { slot: string; note: LocalNote | null; seen: string | null; draft: string; fromEarlier?: boolean; unnumbered?: boolean; numberedElsewhere?: boolean }

let memory: OpenNote | null = null;

let recording: { key: string; at: string } | null = null;

const accountRecordingPrefix = (account = noteAccount()): string => `${ACCOUNT_RECORDING_KEY}${encodeURIComponent(account)}:`;

const accountSlot = (account = noteAccount()): string => (account ? `${KEY}:${account}` : KEY);

const slot = (): string =>
  recording && (recording.at.startsWith(RECORDING_KEY) || recording.at === accountRecordingPrefix() + recording.key) ? recording.at : accountSlot();

function savedKeys(text: string | null): string[] {
  try { return Object.keys((JSON.parse(text ?? "null") as object | null) ?? {}); } catch { return []; }
}

const isUnnumbered = (text: string | null): boolean => {
  const keys = savedKeys(text);
  return keys.length > 0 && !keys.includes("by") && !keys.includes("owner");
};

function takeUnmarkedNote(p: Storage, at: string): string | null {
  const older = p.getItem(KEY);
  if (has("accounts") || at !== accountSlot() || at === KEY || older === null || !isUnnumbered(older)) return null;
  try {
    p.setItem(at, older);
    p.removeItem(KEY);
  } catch {}
  return older;
}

function takeLegacyAccountNotes(p: Storage): void {
  const legacy = emailNoteAccount();
  if (!legacy) return;
  const own = keptPrefix(noteAccount());
  const moves: [from: string, to: string][] = [[accountSlot(legacy), accountSlot()]];
  for (const [from, to] of [[accountRecordingPrefix(legacy), accountRecordingPrefix()], [keptPrefix(legacy), own]]) {
    for (const at of keysUnder(p, from)) moves.push([at, to + at.slice(from.length)]);
  }
  for (const [from, to] of moves) {
    const text = p.getItem(from);
    if (text === null) continue;
    p.setItem(p.getItem(to) === null ? to : own + newDraft(), text);
    p.removeItem(from);
  }
}

function place(): Storage | null {
  try {
    if (typeof localStorage === "undefined") return null;
    try { takeLegacyAccountNotes(localStorage); } catch {}
    return localStorage;
  } catch { return null; }
}

function storedText(at: string): string | null {
  try { return place()?.getItem(at) ?? null; } catch { return null; }
}

const keysUnder = (p: Storage, prefix: string): string[] =>
  Array.from({ length: p.length }, (_, i) => p.key(i)).filter((at) => typeof at === "string").filter((at) => at.startsWith(prefix));

const storedSlots = (prefix: string): string[] => {
  const p = place();
  return p ? keysUnder(p, prefix) : [];
};

export const isAccountNoteKey = (at: string): boolean =>
  at.startsWith(`${KEY}:`) && ![RECORDING_KEY, keptPrefix(""), accountRecordingPrefix("")].some((prefix) => at.startsWith(prefix));

const newDraft = (): string => Date.now().toString(36) + Math.random().toString(36).slice(2, 10);

const opened = (at: string): OpenNote | null => (memory?.slot === at ? memory : null);

const keptPrefix = (account: string): string => `${KEPT_KEY}${encodeURIComponent(account)}:`;
const keptKey = (draft: string): string => keptPrefix(noteAccount()) + draft;

const serialized = (note: LocalNote, draft: string): string => JSON.stringify({ v: 1, by: noteAccount(), draft, ...note });

const sameWords = (a: LocalNote, b: LocalNote): boolean =>
  INFO_FIELDS.every((key) => a.info[key] === b.info[key]) && a.blocks.map((x) => x.text).join("\n") === b.blocks.map((x) => x.text).join("\n");

function parseNote(text: string | null): LocalNote | null {
  try {
    const raw = JSON.parse(text ?? "null") as Record<string, unknown> | null;
    const info = parseInfo(raw?.info);
    if (!raw || !info) return null;
    const sentInfo = parseInfo((raw.sent as Record<string, unknown> | null)?.info);
    return {
      info,
      blocks: parseBlocks(raw.blocks),
      sent: sentInfo ? { info: sentInfo, blocks: parseBlocks((raw.sent as Record<string, unknown>).blocks) } : null,
      ...(typeof raw.owner === "string" ? { owner: raw.owner } : {}),
    };
  } catch { return null; }
}

function draftOf(text: string): string {
  const { draft } = JSON.parse(text) as { draft?: unknown };
  return typeof draft === "string" ? draft : newDraft();
}

function setAsideUnseen(p: Storage, at: string, next: LocalNote | null): void {
  const stored = p.getItem(at);
  if (stored === null || stored === (opened(at)?.seen ?? null)) return;
  const theirs = parseNote(stored);
  if (theirs && hasText(theirs) && !(next && sameWords(theirs, next))) p.setItem(keptKey(draftOf(stored)), stored);
}

export function reconcileStoredNote(): boolean {
  const at = slot();
  const stored = storedText(at);
  const own = opened(at);
  if (stored === (own?.seen ?? null)) return false;
  if (own?.note && hasText(own.note)) {
    const theirs = parseNote(stored);
    if (!theirs || !hasText(theirs)) {
      writeLocalNote(own.note);
      return false;
    }
    if (!sameWords(own.note, theirs)) {
      try { place()?.setItem(keptKey(own.draft), serialized(own.note, own.draft)); } catch { return false; }
    }
  }
  memory = null;
  return true;
}

export function refreshBlankLocalNote(): void {
  const own = opened(slot());
  if (own && !(own.note && hasText(own.note))) reconcileStoredNote();
}

const noteAt = (at: string): LocalNote | null => {
  const own = opened(at);
  return own ? own.note : parseNote(storedText(at));
};

export function readLocalNote(): LocalNote | null {
  const at = slot();
  const own = opened(at);
  if (own) return own.note;
  try {
    const p = place();
    const seen = p && (p.getItem(at) ?? takeUnmarkedNote(p, at));
    const note = parseNote(seen);
    memory = { slot: at, note, seen: storedText(at), draft: newDraft(), fromEarlier: !!note && hasText(note), unnumbered: isUnnumbered(seen) };
    if (note) localNoteStore.set({ active: true, owned: !!note.owner });
    return note;
  } catch { return null; }
}

export function writeLocalNote(note: LocalNote, draft = opened(slot())?.draft ?? newDraft()): boolean {
  const at = slot();
  const own = opened(at);
  const kept: LocalNote = { info: { ...note.info }, blocks: note.blocks.map((b) => ({ ...b })), sent: note.sent, owner: note.owner };
  const unnumbered = !!own?.unnumbered && !note.owner && noteAuthorKnown();
  const numberedElsewhere = unnumbered && (own?.numberedElsewhere || (own?.seen != null && !isUnnumbered(storedText(at))));
  let stored = false;
  let seen = own?.seen ?? null;
  try {
    const p = place();
    if (p) {
      setAsideUnseen(p, at, kept);
      const text = unnumbered ? JSON.stringify({ v: 1, draft, ...kept }) : serialized(kept, draft);
      p.setItem(at, text);
      seen = text;
      stored = true;
      p.removeItem(keptKey(draft));
    }
  } catch {}
  memory = { slot: at, note: kept, seen, draft, fromEarlier: own?.fromEarlier, unnumbered, numberedElsewhere };
  localNoteStore.set({ active: true, stored, owned: !!note.owner });
  return stored;
}

export function keepLocalNote(): boolean {
  const { active, stored } = localNoteStore.get();
  const note = active && !stored ? readLocalNote() : null;
  return !note || !hasText(note) || writeLocalNote(note);
}

export function clearLocalNote(): void {
  const at = slot();
  const draft = opened(at)?.draft;
  let removed = false;
  try {
    const p = place();
    if (p) {
      if (draft) p.removeItem(keptKey(draft));
      setAsideUnseen(p, at, null);
      p.removeItem(at);
      removed = true;
    }
  } catch {}
  recording = null;
  memory = removed && slot() === at ? { slot: at, note: null, seen: null, draft: newDraft() } : null;
  localNoteStore.set({ active: false, stored: true, owned: false });
}

export function claimLocalNote(owner: string): void {
  if (!noteAuthorKnown()) return;
  const kept = readLocalNote();
  writeLocalNote({ info: kept?.info ?? EMPTY_LOCAL_INFO, blocks: kept?.blocks ?? [], sent: kept?.sent ?? null, owner });
}

export function noteOfUnknownAuthor(): boolean {
  readLocalNote();
  return memory?.slot === KEY && !!memory.fromEarlier && !noteAuthorKnown();
}

export function confirmNoteAuthor(): void {
  if (memory) memory.fromEarlier = false;
}

export function openRecordingNote(key: string, take = true, signedIn = false): void {
  const from = slot();
  const kept = !take || noteOfUnknownAuthor() ? null : readLocalNote();
  if (!kept) reconcileStoredNote();
  const own = kept && opened(from);
  recording = { key, at: (signedIn ? accountRecordingPrefix() : RECORDING_KEY) + key };
  const moved = writeLocalNote({ ...(kept ?? BLANK), owner: signedIn ? key : undefined }, own?.draft);
  if (moved && own && storedText(from) === own.seen) place()?.removeItem(from);
}

export function reopenRecordingNote(key: string, signedIn = false): boolean {
  const found = findRecordingNote(key);
  if (!found) {
    openRecordingNote(key, true, signedIn);
    return false;
  }
  const target = found.at.startsWith(RECORDING_KEY) ? found.at : accountRecordingPrefix() + key;
  recording = { key, at: target };
  if (found.at === target) {
    if (memory?.slot !== target) memory = null;
    readLocalNote();
    return true;
  }
  const moved = writeLocalNote({ ...found.note, owner: signedIn ? key : found.note.owner });
  if (moved) {
    try { place()?.removeItem(found.at); } catch {}
  }
  return true;
}

export function closeRecordingNote(): void {
  recording = null;
  if (!readLocalNote()) writeLocalNote(BLANK);
}

export function openFollowUpNote(owner: string): void {
  recording = null;
  writeLocalNote({ ...BLANK, owner });
}

export const recordingNoteOpen = (key: string): boolean => recording?.key === key;

function findRecordingNote(key: string): { at: string; note: LocalNote; onScreen: boolean } | null {
  const temporary = noteAt(RECORDING_KEY + key);
  if (temporary) return { at: RECORDING_KEY + key, note: temporary, onScreen: slot() === RECORDING_KEY + key };
  const shown = readLocalNote();
  if (shown?.owner === key) return { at: slot(), note: shown, onScreen: true };
  for (const at of [accountRecordingPrefix() + key, accountSlot(), ...storedSlots(keptPrefix(noteAccount())), ...storedSlots(keptPrefix(""))]) {
    const note = parseNote(storedText(at));
    if (note?.owner === key) return { at, note, onScreen: false };
  }
  return null;
}

export const recordingNote = (key: string): LocalNote | null => findRecordingNote(key)?.note ?? null;

export const recordingNoteOnScreen = (key: string): boolean => !!findRecordingNote(key)?.onScreen;

export function dropRecordingNote(key: string): void {
  const found = findRecordingNote(key);
  if (!found) return;
  if (memory?.slot === found.at && (found.onScreen || found.at.startsWith(RECORDING_KEY))) memory = null;
  try { place()?.removeItem(found.at); } catch {}
}

export function recordingNoteSent(key: string, sent: NonNullable<LocalNote["sent"]>): void {
  const found = findRecordingNote(key);
  if (!found) return;
  if (found.at.startsWith(RECORDING_KEY)) dropRecordingNote(key);
  else if (found.onScreen) writeLocalNote({ ...found.note, sent });
  else try { place()?.setItem(found.at, serialized({ ...found.note, sent }, newDraft())); } catch {}
}

const canNumber = (): boolean => !has("accounts") && noteAuthorKnown();

const unnumberedSlots = (): string[] =>
  canNumber() ? [...new Set([accountSlot(), KEY])].filter((at) => isUnnumbered(storedText(at))) : [];

export const hasUnnumberedNote = (): boolean => unnumberedSlots().length > 0 || (canNumber() && !!opened(accountSlot())?.unnumbered);

function dropNoteNumberedElsewhere(): boolean {
  const at = accountSlot();
  const own = opened(at);
  const seen = parseNote(own?.seen ?? null);
  if (!canNumber() || !own?.unnumbered || !own.note || !seen || storedText(at) === own.seen || !sameWords(own.note, seen)) return false;
  memory = null;
  return true;
}

export interface WaitingRecording { key: string; own: boolean }

export function numberStoredNote(waiting: readonly WaitingRecording[]): boolean {
  let left = dropNoteNumberedElsewhere();
  readLocalNote();
  for (const at of unnumberedSlots()) {
    const text = storedText(at);
    const note = parseNote(text);
    if (!text || !note) continue;
    const [only, another] = waiting;
    const own = opened(at);
    if ((!only && !own?.numberedElsewhere) || (!hasText(note) && waiting.length !== 1)) {
      if (!own?.note) continue;
      own.unnumbered = false;
      writeLocalNote(own.note);
      continue;
    }
    const recorder = only && !another && !own?.numberedElsewhere && !recordingNote(only.key) ? only : null;
    const numbered = recorder ? JSON.stringify({ ...note, owner: recorder.key }) : text;
    try {
      place()?.setItem(recorder?.own ? accountRecordingPrefix() + recorder.key : keptPrefix("") + newDraft(), numbered);
      place()?.removeItem(at);
    } catch { continue; }
    if (!own) continue;
    memory = null;
    left = true;
  }
  if (left) localNoteStore.set({ active: !!readLocalNote() });
  return left;
}

export function separateInterruptedNote(interrupted: ReadonlySet<string>): boolean {
  const at = accountSlot();
  const stored = storedText(at);
  const owner = parseNote(stored)?.owner;
  if (stored === null || !owner || !interrupted.has(owner)) return false;
  try {
    place()?.setItem(accountRecordingPrefix() + owner, stored);
    place()?.removeItem(at);
  } catch { return false; }
  if (opened(at)?.note?.owner !== owner) return false;
  memory = null;
  localNoteStore.set({ active: !!readLocalNote() });
  return true;
}

export function leaveEarlierRecordingNote(next?: string): boolean {
  const at = slot();
  const note = readLocalNote();
  if (!note?.owner || note.owner === next || (at === accountSlot() && !note.sent) || !writeLocalNote(note)) return false;
  if (at === accountSlot()) {
    try {
      place()?.setItem(accountRecordingPrefix() + note.owner, serialized(note, newDraft()));
      place()?.removeItem(at);
    } catch { return false; }
  }
  recording = null;
  memory = null;
  localNoteStore.set({ active: !!readLocalNote() });
  return true;
}

function releaseRecordingNote(key: string, kept: LocalNote): void {
  if (recordingNoteOpen(key)) recording = null;
  if (hasText(kept)) {
    if ([noteAt(KEY), parseNote(storedText(KEY))].some((shared) => shared && hasText(shared))) return;
    try { place()?.setItem(KEY, JSON.stringify({ v: 1, by: "", ...kept })); } catch { return; }
    if (memory?.slot === KEY) memory = null;
  }
  dropRecordingNote(key);
  localNoteStore.set({ active: !!readLocalNote() });
}

export const temporaryRecordingOf = (at: string): string | null =>
  at.startsWith(RECORDING_KEY) ? at.slice(RECORDING_KEY.length) : null;

export interface LeftNote { at: string; note: LocalNote; takeable: boolean; fromTab: boolean; fromRecording: boolean }

export function leftNotes(waitingRecordings: ReadonlySet<string> | "unreadable"): LeftNote[] {
  const p = place();
  if (!p) return [];
  const readable = [...new Set(["", noteAccount()])].map(keptPrefix);
  const mine = accountRecordingPrefix();
  const orphaned = (at: string) => at.startsWith(mine) && (waitingRecordings === "unreadable" || !waitingRecordings.has(at.slice(mine.length)));
  const slots = storedSlots(KEY)
    .filter((at) => at === KEY || at.startsWith(RECORDING_KEY) || orphaned(at) || readable.some((prefix) => at.startsWith(prefix)))
    .filter((at) => at !== slot() && at !== (memory && keptKey(memory.draft)));
  return slots.flatMap((at) => {
    const note = parseNote(storedText(at));
    const fromTab = at.startsWith(KEPT_KEY) && savedKeys(storedText(at)).includes("by");
    const fromRecording = at.startsWith(mine);
    const takeable = fromRecording ? waitingRecordings !== "unreadable" : !at.startsWith(RECORDING_KEY) || (waitingRecordings !== "unreadable" && !waitingRecordings.has(at.slice(RECORDING_KEY.length)));
    const goesWithRecording = waitingRecordings !== "unreadable" && !!note?.owner && waitingRecordings.has(note.owner);
    return note && hasText(note) && !goesWithRecording ? [{ at, note, takeable, fromTab, fromRecording }] : [];
  });
}

export function takeLeftNote(at: string): boolean {
  const left = leftNotes(new Set()).find((x) => x.at === at)?.note;
  const own = readLocalNote();
  if (!left || (own && (own.owner || hasText(own)))) return false;
  if (!writeLocalNote({ ...left, sent: null, owner: undefined })) {
    clearLocalNote();
    return false;
  }
  try { place()?.removeItem(at); } catch {}
  return true;
}

export function releaseLocalNote(owner: string): void {
  const found = findRecordingNote(owner);
  if (found?.at.startsWith(RECORDING_KEY)) return releaseRecordingNote(owner, found.note);
  if (!found) {
    if (recordingNoteOpen(owner)) recording = null;
    return;
  }
  const { at, note, onScreen } = found;
  const freed = { ...note, owner: undefined };
  if (!onScreen) {
    try {
      const draft = newDraft();
      if (hasText(note)) place()?.setItem(keptKey(draft), serialized(freed, draft));
      place()?.removeItem(at);
    } catch {}
  } else if (!hasText(note) && !note.sent) {
    clearLocalNote();
    localNoteStore.set({ active: !!readLocalNote() });
  } else {
    const draft = opened(at)?.draft;
    recording = null;
    if (writeLocalNote(freed, draft) && at !== slot()) place()?.removeItem(at);
  }
}

export const hasText = (n: Pick<LocalNote, "info" | "blocks">): boolean =>
  INFO_FIELDS.some((key) => key !== "meetingPurpose" && key !== "authorModel" && key !== "participantsStatus" && n.info[key].trim() !== "")
  || n.info.meetingPurpose !== "auto" || n.blocks.some((b) => b.text.trim() !== "");

export function importLegacyDraft(): void {
  const p = place();
  if (!p) return;
  try {
    const raw = JSON.parse(p.getItem(LEGACY_KEY) ?? "null") as Record<string, unknown> | null;
    if (!raw || typeof raw !== "object" || (!("form" in raw) && !("blocks" in raw))) return;
    const { form, blocks, ...rest } = raw;
    const info = parseInfo(form);
    const memo = parseBlocks(blocks);
    if (info && has("accounts") && hasText({ info, blocks: memo })) {
      const shared = noteAt(KEY);
      if (shared && hasText(shared)) return;
      p.setItem(KEY, JSON.stringify({ v: 1, by: "", info, blocks: memo }));
    } else if (info && !p.getItem(PREPARED_KEY) && !readLocalNote() && hasText({ info, blocks: memo })) {
      writeLocalNote({ info, blocks: memo, sent: null });
    }
    p.setItem(LEGACY_KEY, JSON.stringify(rest));
  } catch {}
}

export const hasStoredNote = (): boolean => storedSlots(KEY).some((at) => {
  const note = parseNote(storedText(at));
  return !!note && hasText(note);
});
