import { screenName } from "../../lib/live-core.ts";
import type { InfoUnit } from "../note/info-sync.ts";

export const TYPING_REFRESH_MS = 500;
export const TYPING_IDLE_MS = 1000;
export const TYPING_EXPIRE_MS = 1500;
export const TYPING_OFF_WAIT_MAX_MS = 3000;

const FIELD_OF_INPUT: Readonly<Record<string, string>> = {
  title: "info:title",
  venue: "info:venue",
  participantsText: "info:participants",
  agenda: "info:agenda",
  projectEtc: "info:project",
};

export function typingField(infoField: string | undefined | null): string | null {
  return (infoField && Object.hasOwn(FIELD_OF_INPUT, infoField) && FIELD_OF_INPUT[infoField]) || null;
}

export const typingUnit = (field: string): InfoUnit => field.slice("info:".length) as InfoUnit;

export const memoTypingField = (lineId: string | undefined | null): string | null => (lineId ? `memo:${lineId}` : null);
export const memoTypingLine = (field: string): string | null => (field.startsWith("memo:") ? field.slice("memo:".length) : null);

export interface TypingSignal { t: "typing"; sid: string; field: string; on: boolean }
export interface Spot { sid: string; field: string }

export interface Own extends Spot { lastInput: number; lastSent: number; drainFrom: number | null }
export type Owns = readonly Own[];
export type Busy = (spot: Spot) => boolean;

export interface OwnStep { owns: Owns; send: TypingSignal[] }

const signal = (spot: Spot, on: boolean): TypingSignal => ({ t: "typing", sid: spot.sid, field: spot.field, on });
const sameSpot = (a: Spot, b: Spot) => a.sid === b.sid && a.field === b.field;

function drain(owns: Own[], now: number, busy: Busy, send: TypingSignal[]): Own[] {
  return owns.flatMap((own) => {
    const o = own.drainFrom === null && now - own.lastInput >= TYPING_IDLE_MS ? { ...own, drainFrom: own.lastInput + TYPING_IDLE_MS } : own;
    if (o.drainFrom === null) {
      if (o.lastInput <= o.lastSent || now - o.lastSent < TYPING_REFRESH_MS) return [o];
      send.push(signal(o, true));
      return [{ ...o, lastSent: now }];
    }
    if (!busy(o) || now >= o.drainFrom + TYPING_OFF_WAIT_MAX_MS) { send.push(signal(o, false)); return []; }
    if (now - o.lastSent < TYPING_REFRESH_MS) return [o];
    send.push(signal(o, true));
    return [{ ...o, lastSent: now }];
  });
}

export function ownInput(owns: Owns, spot: Spot, now: number, busy: Busy): OwnStep {
  const send: TypingSignal[] = [];
  const left = owns.filter((o) => !sameSpot(o, spot)).map((o) => (o.drainFrom === null ? { ...o, drainFrom: now } : o));
  const kept = drain(left, now, busy, send);
  const mine = owns.find((o) => sameSpot(o, spot));
  const refresh = !mine || now - mine.lastSent >= TYPING_REFRESH_MS;
  if (refresh) send.push(signal(spot, true));
  return { owns: [...kept, { ...spot, lastInput: now, lastSent: refresh ? now : mine.lastSent, drainFrom: null }], send };
}

export function ownBlur(owns: Owns, spot: Spot, now: number, busy: Busy): OwnStep {
  const send: TypingSignal[] = [];
  const left = owns.map((o) => (sameSpot(o, spot) && o.drainFrom === null ? { ...o, drainFrom: now } : o));
  return { owns: drain(left, now, busy, send), send };
}

export function ownStopNow(owns: Owns, keep: (own: Own) => boolean = () => false): OwnStep {
  return { owns: owns.filter(keep), send: owns.filter((o) => !keep(o)).map((o) => signal(o, false)) };
}

export function ownTick(owns: Owns, now: number, busy: Busy): OwnStep {
  const send: TypingSignal[] = [];
  return { owns: drain([...owns], now, busy, send), send };
}

export function ownDeadline(owns: Owns): number | null {
  const due = owns.map((o) => (o.drainFrom === null
    ? (o.lastInput > o.lastSent ? Math.min(o.lastInput + TYPING_IDLE_MS, o.lastSent + TYPING_REFRESH_MS) : o.lastInput + TYPING_IDLE_MS)
    : Math.min(o.lastSent + TYPING_REFRESH_MS, o.drainFrom + TYPING_OFF_WAIT_MAX_MS)));
  return due.length ? Math.min(...due) : null;
}

export interface Typist extends Spot { screen: string; who: string; name: string; color: number; at: number; offWaitsForMyRead?: boolean }
export type Typists = ReadonlyMap<string, Typist>;

const keyOf = (t: { screen: string; field: string }) => `${t.screen}\n${t.field}`;

export function receiveTyping(
  others: Typists, msg: Record<string, unknown>, me: string | null | undefined, now: number, reading: (sid: string) => boolean = () => false,
): Typists {
  const { sid, field, on, screen, who, name, color } = msg;
  if (!me || typeof sid !== "string" || !sid || typeof field !== "string" || !field || typeof on !== "boolean"
    || typeof who !== "string" || !who) return others;
  const id = typeof screen === "string" && screen ? screen : who;
  if (id === me) return others;
  const next = new Map(others);
  const key = keyOf({ screen: id, field });
  if (!on) {
    const was = next.get(key);
    if (!was) return others;
    if (reading(sid)) next.set(key, { ...was, at: now, offWaitsForMyRead: true });
    else next.delete(key);
    return next;
  }
  next.set(key, {
    sid, field, screen: id, who, at: now,
    name: screenName(typeof name === "string" && name ? name : "이름 없음", typeof screen === "string" ? screen : undefined),
    color: typeof color === "number" ? color : 0,
  });
  return next;
}

export function releaseLeaving(others: Typists, reading: (sid: string) => boolean): Typists {
  const next = new Map([...others].filter(([, t]) => !t.offWaitsForMyRead || reading(t.sid)));
  return next.size === others.size ? others : next;
}

export function expireTyping(others: Typists, now: number): Typists {
  const next = new Map([...others].filter(([, t]) => now - t.at < TYPING_EXPIRE_MS));
  return next.size === others.size ? others : next;
}

export function nextExpiry(others: Typists): number | null {
  let soonest: number | null = null;
  for (const t of others.values()) soonest = Math.min(soonest ?? Infinity, t.at + TYPING_EXPIRE_MS);
  return soonest;
}

export function pruneTyping(others: Typists, people: readonly { screen?: string; who: string; sid: string }[] | undefined): Typists {
  if (!Array.isArray(people)) return others;
  const here = new Set(people.map((p) => `${p.screen || p.who}\n${p.sid}`));
  const next = new Map([...others].filter(([, t]) => here.has(`${t.screen}\n${t.sid}`)));
  return next.size === others.size ? others : next;
}

export function typistsIn(others: Typists, sid: string | null | undefined, field: string): Typist[] {
  if (!sid) return [];
  return [...others.values()].filter((t) => t.sid === sid && t.field === field);
}

export interface Mine { typed: Spot | null; composing: Spot | null }

const same = (a: Spot | null, sid: string, field: string) => !!a && a.sid === sid && a.field === field;

export function lockedBy(others: Typists, mine: Mine, sid: string | null | undefined, field: string): Typist[] {
  if (!sid || same(mine.typed, sid, field) || same(mine.composing, sid, field)) return [];
  return typistsIn(others, sid, field);
}

export function typingLabel(people: readonly { name: string }[]): string {
  return `${people.map((p) => p.name).join(", ")} 입력 중`;
}

export function lockHint(people: readonly { name: string }[]): string {
  return `${people.map((p) => p.name).join(", ")}님이 입력 중입니다. 잠시 뒤 입력할 수 있습니다.`;
}
