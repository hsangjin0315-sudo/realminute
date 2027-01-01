import type { MemoBlock, MemoSource } from "../../types.ts";

/** 서버 저장 형식(POST /api/meetings/memo의 memo_blocks 한 줄). */
export interface WireBlock {
  id: string;
  text: string;
  clock_ts: string | null;
  audio_sec: number | null;
  source: MemoBlock["source"];
  updated_ts: string | null;
  replaces?: { id: string; was: string[] };
}

export function fromWire(raw: unknown): MemoBlock[] {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((b): b is Record<string, unknown> => !!b && typeof b === "object" && typeof (b as { id?: unknown }).id === "string")
    .map((b) => ({
      id: b.id as string,
      text: typeof b.text === "string" ? b.text : "",
      clockTs: typeof b.clock_ts === "string" ? b.clock_ts : null,
      audioSec: typeof b.audio_sec === "number" ? b.audio_sec : null,
      source: (typeof b.source === "string" ? b.source : null) as MemoBlock["source"],
      updatedTs: typeof b.updated_ts === "string" ? b.updated_ts : null,
    }));
}

/** 내용 있는 블록만, 줄 끝 공백을 다듬어 서버 형식으로. */
export const savedLines = (blocks: MemoBlock[]): MemoBlock[] => blocks.filter((b) => b.text.trim());

export function toWire(blocks: MemoBlock[]): WireBlock[] {
  return savedLines(blocks)
    .map((b) => ({
      id: b.id,
      text: b.text.replace(/[ \t]+\n/g, "\n").trimEnd(),
      clock_ts: b.clockTs,
      audio_sec: b.audioSec,
      source: b.source,
      updated_ts: b.updatedTs,
    }));
}

export function stopBlocks(blocks: MemoBlock[], textsSent: (id: string) => string[]): WireBlock[] {
  return toWire(blocks).map((b) => {
    const was = textsSent(b.id).filter((text) => text !== b.text);
    return was.length ? { ...b, id: `${b.id}-e`, replaces: { id: b.id, was } } : b;
  });
}

export function stopBlocksSince(sent: MemoBlock[], blocks: MemoBlock[]): WireBlock[] {
  const before = new Map(toWire(sent).map((b) => [b.id, b.text]));
  return stopBlocks(blocks, (id) => (before.has(id) ? [before.get(id)!] : []));
}

export interface StampClock {
  source: MemoSource;
  startMs: number | null;
}

export function startMsOf(recordingStartedAt: string | null | undefined): number | null {
  if (!recordingStartedAt) return null;
  const start = Date.parse(recordingStartedAt);
  return Number.isNaN(start) ? null : start;
}

export function stampAt(block: MemoBlock, atMs: number, clock: StampClock): MemoBlock {
  if (block.clockTs) return block;
  block.source = clock.source;
  block.clockTs = new Date(atMs).toISOString();
  block.audioSec = clock.source === "recording" && clock.startMs !== null ? Math.max(0, (atMs - clock.startMs) / 1000) : null;
  block.updatedTs = block.clockTs;
  return block;
}

export function memoMatchesSaved(room: MemoBlock[], saved: MemoBlock[]): boolean {
  const a = toWire(room);
  const b = toWire(saved);
  if (a.length !== b.length) return false;
  return a.every((x, i) =>
    x.id === b[i].id && x.text === b[i].text && x.clock_ts === b[i].clock_ts &&
    x.audio_sec === b[i].audio_sec && x.source === b[i].source && x.updated_ts === b[i].updated_ts);
}
