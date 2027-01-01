import { liveStore, onLive, sendLive } from "../../lib/live.ts";
import { createStore, useStore } from "../../lib/store.ts";
import { infoReading, infoUnitBusy, memoLineBusy, noteStore, onInfoActivity } from "../note/note-store.ts";
import { pastStore } from "../past/past-store.ts";
import {
  expireTyping, lockedBy, nextExpiry, ownBlur, ownDeadline, ownInput, ownStopNow, ownTick, pruneTyping, receiveTyping, releaseLeaving,
  memoTypingField, memoTypingLine, typingField, typingUnit, typistsIn, type Busy, type Mine, type Owns, type OwnStep, type Spot, type Typist, type Typists,
} from "./typing-core.ts";

interface TypingState { others: Typists; mine: Mine }

export const typingStore = createStore<TypingState>({ others: new Map(), mine: { typed: null, composing: null } });

let owns: Owns = [];
let timer: number | null = null;
let started = false;
let lastInput: number | null = null;
const composingEls = new Set<EventTarget>();

export const lastInputAt = (): number | null => lastInput;
export function composingNow(): boolean {
  for (const el of composingEls) if ((el as Node).isConnected === false) composingEls.delete(el);
  return composingEls.size > 0;
}

const busy: Busy = (spot) => {
  const line = memoTypingLine(spot.field);
  return line ? memoLineBusy(spot.sid, line) : infoUnitBusy(spot.sid, typingUnit(spot.field));
};

function meetingSid(): string | null {
  const sid = pastStore.get().viewSid;
  const note = noteStore.get();
  return sid && note.mode === "meeting" && note.sid === sid ? sid : null;
}

function spotOf(target: EventTarget | null): Spot | null {
  const el = target as HTMLElement | null;
  const field = typingField(el?.dataset?.infoField)
    ?? (el?.closest?.('[data-memo-scope="past"]') ? memoTypingField(el.dataset?.block) : null);
  const sid = field ? meetingSid() : null;
  return field && sid ? { sid, field } : null;
}

function apply(step: OwnStep): void {
  owns = step.owns;
  for (const signal of step.send) sendLive({ ...signal });
  schedule();
}

function setOthers(others: Typists): void {
  if (others !== typingStore.get().others) typingStore.set({ others });
  schedule();
}

function setMine(patch: Partial<Mine>): void {
  const mine = typingStore.get().mine;
  if (Object.entries(patch).every(([k, v]) => mine[k as keyof Mine] === v)) return;
  typingStore.set({ mine: { ...mine, ...patch } });
}

function schedule(): void {
  if (timer !== null) window.clearTimeout(timer);
  timer = null;
  const due = [ownDeadline(owns), nextExpiry(typingStore.get().others)].filter((t): t is number => t !== null);
  if (!due.length) return;
  timer = window.setTimeout(() => {
    timer = null;
    const now = Date.now();
    setOthers(expireTyping(typingStore.get().others, now));
    apply(ownTick(owns, now, busy));
  }, Math.max(0, Math.min(...due) - Date.now()));
}

function onInput(ev: Event): void {
  lastInput = Date.now();
  const spot = spotOf(ev.target);
  if (!spot) return;
  apply(ownInput(owns, spot, lastInput, busy));
  const typed = typingStore.get().mine.typed;
  if (typed?.sid !== spot.sid || typed.field !== spot.field) setMine({ typed: spot });
}

export function startTyping(): void {
  if (started || typeof document === "undefined") return;
  started = true;
  // 버블 단계에서 듣는다: React의 onChange보다 먼저 저장소를 바꾸면 제어 입력란이 옛 값으로 다시 그려져 친 글자가 빠진다.
  document.addEventListener("input", onInput);
  document.addEventListener("compositionupdate", onInput);
  document.addEventListener("compositionstart", (ev) => {
    if (ev.target) composingEls.add(ev.target);
    const spot = spotOf(ev.target);
    if (spot) setMine({ composing: spot });
    onInput(ev);
  });
  document.addEventListener("compositionend", (ev) => {
    if (ev.target) composingEls.delete(ev.target);
    setMine({ composing: null });
  });
  document.addEventListener("focusout", (ev) => {
    if (ev.target && composingEls.delete(ev.target)) setMine({ composing: null });
    const spot = spotOf(ev.target);
    if (!spot) return;
    const typed = typingStore.get().mine.typed;
    if (typed?.sid === spot.sid && typed.field === spot.field) setMine({ typed: null });
    apply(ownBlur(owns, spot, Date.now(), busy));
  });
  window.addEventListener("pagehide", () => {
    apply(ownStopNow(owns));
    setMine({ typed: null });
  });
  const leave = () => {
    const sid = meetingSid();
    if (owns.some((o) => o.sid !== sid)) apply(ownStopNow(owns, (o) => o.sid === sid));
    const { typed, composing } = typingStore.get().mine;
    if (typed && typed.sid !== sid) setMine({ typed: null });
    if (composing && composing.sid !== sid) setMine({ composing: null });
  };
  pastStore.subscribe(leave);
  noteStore.subscribe(leave);
  onInfoActivity(() => {
    if (owns.length) apply(ownTick(owns, Date.now(), busy));
    setOthers(releaseLeaving(typingStore.get().others, infoReading));
  });
  onLive((msg) => {
    if (msg.t === "typing") {
      const me = liveStore.get().me;
      setOthers(receiveTyping(typingStore.get().others, msg, me?.screen ?? me?.who, Date.now(), infoReading));
    } else if (msg.t === "presence") {
      setOthers(pruneTyping(typingStore.get().others, msg.presence?.people));
    } else if (msg.t === "hello" || msg.t === "closed") {
      setOthers(new Map());
    }
  });
}

export function useTypists(field: string): Typist[] {
  const { others } = useStore(typingStore);
  const { viewSid } = useStore(pastStore);
  return typistsIn(others, viewSid, field);
}

export function useLockedBy(field: string): Typist[] {
  const { others, mine } = useStore(typingStore);
  const { viewSid } = useStore(pastStore);
  return lockedBy(others, mine, viewSid, field);
}

export const lockHintId = (field: string) => `typing-hint-${field.replace(/[^\w-]/g, "-")}`;

export interface LockProps { readOnly?: boolean; "aria-readonly"?: boolean; "aria-describedby"?: string }

export function useTypingLocks(): (field: string) => LockProps {
  const { others, mine } = useStore(typingStore);
  const { viewSid } = useStore(pastStore);
  return (field) => (lockedBy(others, mine, viewSid, field).length
    ? { readOnly: true, "aria-readonly": true, "aria-describedby": lockHintId(field) } : {});
}
