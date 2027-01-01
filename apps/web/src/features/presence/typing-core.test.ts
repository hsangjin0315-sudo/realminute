import { test } from "node:test";
import assert from "node:assert/strict";
import { INFO_UNITS, unitOf, type InfoField } from "../note/info-sync.ts";
import {
  TYPING_EXPIRE_MS, expireTyping, lockHint, lockedBy, nextExpiry, ownBlur, ownDeadline, ownInput, ownStopNow, ownTick, pruneTyping,
  receiveTyping, releaseLeaving, typingField, typingLabel, typingUnit, typistsIn, type Mine, type Owns, type Spot, type TypingSignal, type Typists,
} from "./typing-core.ts";

const venue = { sid: "s1", field: "info:venue" };
const agenda = { sid: "s1", field: "info:agenda" };

type Step = [at: number, what: "input" | "blur" | "leave", spot?: Spot];

function run(steps: Step[], until: number, savedAt = -Infinity): [number, TypingSignal][] {
  let owns: Owns = [];
  let clock = 0;
  const busy = () => clock < savedAt;
  const sent: [number, TypingSignal][] = [];
  const take = (at: number, step: { owns: Owns; send: TypingSignal[] }) => {
    owns = step.owns;
    for (const s of step.send) sent.push([at, s]);
  };
  const tickUntil = (at: number) => {
    for (;;) {
      const due = ownDeadline(owns);
      const next = Math.min(due ?? Infinity, savedAt > clock ? savedAt : Infinity);
      if (next > at) break;
      clock = next;
      take(next, ownTick(owns, next, busy));
    }
    clock = at;
  };
  for (const [at, what, spot = venue] of steps) {
    tickUntil(at);
    if (what === "input") take(at, ownInput(owns, spot, at, busy));
    else if (what === "blur") take(at, ownBlur(owns, spot, at, busy));
    else take(at, ownStopNow(owns));
  }
  tickUntil(until);
  return sent;
}

const on = (spot = venue): TypingSignal => ({ t: "typing", ...spot, on: true });
const off = (spot = venue): TypingSignal => ({ t: "typing", ...spot, on: false });

test("only info text boxes send; choice boxes and unknown boxes do not", () => {
  assert.equal(typingField("venue"), "info:venue");
  assert.equal(typingField("participantsText"), "info:participants");
  assert.equal(typingField("projectEtc"), "info:project");
  assert.equal(typingField("title"), "info:title");
  assert.equal(typingField("agenda"), "info:agenda");
  assert.equal(typingField("projectValue"), null);
  assert.equal(typingField("authorModel"), null);
  assert.equal(typingField("toString"), null);
  assert.equal(typingField(undefined), null);
});

test("each typing box names the info unit whose save it waits for", () => {
  for (const input of ["title", "venue", "agenda", "participantsText", "projectEtc"] as InfoField[]) {
    const unit = typingUnit(typingField(input)!);
    assert.ok(INFO_UNITS.includes(unit));
    assert.equal(unit, unitOf(input), input);
  }
});

test("one keystroke: on at once, off 1 s later", () => {
  assert.deepEqual(run([[100, "input"]], 5000), [[100, on()], [1100, off()]]);
});

test("steady typing refreshes every 0.5 s and stops 1 s after the last key", () => {
  const keys: Step[] = Array.from({ length: 13 }, (_, i) => [1000 + i * 100, "input"]);
  assert.deepEqual(run(keys, 9000), [[1000, on()], [1500, on()], [2000, on()], [2500, on()], [3200, off()]]);
});

test("keys just under 0.5 s apart still refresh the on within 0.5 s, so the receiver never expires it", () => {
  const keys: Step[] = Array.from({ length: 8 }, (_, i) => [i * 499, "input"]);
  const at = run(keys, 9000).filter(([, s]) => s.on).map(([t]) => t);
  const gaps = at.slice(1).map((t, i) => t - at[i]);
  assert.ok(Math.max(...gaps) <= 500, `on gaps ${gaps.join(",")}`);
});

test("a gap shorter than 1 s keeps the signal on; a longer gap turns it off and the next key starts again", () => {
  assert.deepEqual(run([[0, "input"], [900, "input"], [2000, "input"]], 9000),
    [[0, on()], [900, on()], [1900, off()], [2000, on()], [3000, off()]]);
});

test("Korean composition counts as input: each composition step keeps the signal alive", () => {
  assert.deepEqual(run([[0, "input"], [300, "input"], [700, "input"], [1600, "input"]], 9000),
    [[0, on()], [500, on()], [1000, on()], [1600, on()], [2600, off()]]);
});

test("focus or a click without input sends nothing", () => {
  assert.deepEqual(run([], 5000), []);
  assert.deepEqual(run([[100, "blur"]], 5000), []);
});

test("blur with nothing left to save, or leaving the meeting, turns the signal off at once", () => {
  assert.deepEqual(run([[0, "input"], [300, "blur"]], 5000), [[0, on()], [300, off()]]);
  assert.deepEqual(run([[0, "input"], [300, "leave"]], 5000, 2000), [[0, on()], [300, off()]], "leaving does not wait for the save");
  assert.deepEqual(run([[0, "input"], [300, "leave"]], 5000), [[0, on()], [300, off()]]);
  assert.deepEqual(run([[0, "input"], [300, "blur", agenda]], 5000), [[0, on()], [1000, off()]], "leaving another box does not stop this one");
});

test("moving to another box while typing turns the first off before the second on", () => {
  assert.deepEqual(run([[0, "input"], [200, "input", agenda]], 5000), [[0, on()], [200, off()], [200, on(agenda)], [1200, off(agenda)]]);
});

test("after the last key the off waits until the box's save is answered, refreshing the on every 0.5 s", () => {
  assert.deepEqual(run([[0, "input"], [200, "input"]], 9000, 2300),
    [[0, on()], [500, on()], [1200, on()], [1700, on()], [2200, on()], [2300, off()]]);
  assert.deepEqual(run([[0, "input"]], 9000, 600), [[0, on()], [1000, off()]], "a save answered before the idle second changes nothing");
});

test("a save that is never answered holds the off at most 3 s after typing stopped", () => {
  const sent = run([[0, "input"]], 9000, Infinity);
  assert.deepEqual(sent.at(-1), [4000, off()]);
  assert.ok(sent.slice(0, -1).every(([, s]) => s.on), "only refreshes until then");
});

test("blur and moving to another box also wait for the left box's save", () => {
  assert.deepEqual(run([[0, "input"], [300, "blur"]], 9000, 1100), [[0, on()], [500, on()], [1000, on()], [1100, off()]]);
  assert.deepEqual(run([[0, "input"], [200, "input", agenda]], 9000, 900),
    [[0, on()], [200, on(agenda)], [500, on()], [900, off()], [1200, off(agenda)]]);
});

const me = "screen-B";
const fromA = (extra: Record<string, unknown> = {}) => ({ t: "typing", sid: "s1", field: "info:venue", on: true, screen: "screen-A", who: "wA", name: "A", color: 3, ...extra });

test("receiver keeps a signal for 1.5 s after the last refresh", () => {
  let others: Typists = receiveTyping(new Map(), fromA(), me, 0);
  assert.equal(typistsIn(others, "s1", "info:venue").length, 1);
  assert.equal(nextExpiry(others), TYPING_EXPIRE_MS);
  others = receiveTyping(others, fromA(), me, 500);
  assert.equal(typistsIn(expireTyping(others, 1999), "s1", "info:venue").length, 1);
  assert.equal(typistsIn(expireTyping(others, 2000), "s1", "info:venue").length, 0);
});

test("receiver drops the signal on off", () => {
  const others = receiveTyping(receiveTyping(new Map(), fromA(), me, 0), fromA({ on: false }), me, 300);
  assert.equal(others.size, 0);
});

test("an off that arrives while this screen still reads the typist's last save keeps the lock until the read lands", () => {
  const idle: Mine = { typed: null, composing: null };
  let reading = true;
  const isReading = (sid: string) => sid === "s1" && reading;
  const others = receiveTyping(receiveTyping(new Map(), fromA(), me, 0, isReading), fromA({ on: false }), me, 300, isReading);
  assert.equal(lockedBy(others, idle, "s1", "info:venue").length, 1);
  assert.equal(releaseLeaving(others, isReading), others, "still reading");
  reading = false;
  assert.equal(lockedBy(releaseLeaving(others, isReading), idle, "s1", "info:venue").length, 0);
  assert.equal(typistsIn(expireTyping(others, 300 + TYPING_EXPIRE_MS), "s1", "info:venue").length, 0, "a read that never lands still expires");
  const fresh = receiveTyping(others, fromA(), me, 400, isReading);
  assert.equal(releaseLeaving(fresh, isReading).size, 1, "a new on after the off is typing again");
});

test("receiver ignores its own screen, unknown me and malformed messages", () => {
  assert.equal(receiveTyping(new Map(), fromA({ screen: me }), me, 0).size, 0);
  assert.equal(receiveTyping(new Map(), fromA(), null, 0).size, 0);
  assert.equal(receiveTyping(new Map(), fromA({ on: "yes" }), me, 0).size, 0);
  assert.equal(receiveTyping(new Map(), fromA({ field: "" }), me, 0).size, 0);
  assert.equal(receiveTyping(new Map(), fromA({ who: undefined }), me, 0).size, 0);
  const other = receiveTyping(new Map(), fromA({ screen: "screen-B2", who: "wB" }), me, 0);
  assert.equal(other.size, 1, "another tab of the same person is another screen");
});

test("a screen that leaves presence or the meeting loses its signal", () => {
  const others = receiveTyping(new Map(), fromA(), me, 0);
  const stay = [{ screen: "screen-A", who: "wA", sid: "s1" }];
  assert.equal(pruneTyping(others, stay), others);
  assert.equal(pruneTyping(others, []).size, 0);
  assert.equal(pruneTyping(others, [{ screen: "screen-A", who: "wA", sid: "s2" }]).size, 0);
  assert.equal(pruneTyping(others, undefined), others, "a server without people keeps the signal until it expires");
});

test("names follow the presence naming", () => {
  const others = receiveTyping(new Map(), fromA({ name: "이름 없음", screen: "abcd1234" }), me, 0);
  assert.deepEqual(typistsIn(others, "s1", "info:venue").map((t) => t.name), ["익명 abcd"]);
  assert.equal(typingLabel([{ name: "A" }]), "A 입력 중");
  assert.equal(lockHint([{ name: "A" }]), "A님이 입력 중입니다. 잠시 뒤 입력할 수 있습니다.");
});

test("lock table: another screen typing x this screen having typed here since focusing it, or composing x box", () => {
  const others = receiveTyping(new Map(), fromA(), me, 0);
  const idle: Mine = { typed: null, composing: null };
  const cases: [string, Typists, Mine, string, boolean][] = [
    ["other types here, I only focused here", others, idle, "info:venue", true],
    ["other types here, I typed here and paused", others, { typed: venue, composing: null }, "info:venue", false],
    ["other types here, I compose here", others, { typed: null, composing: venue }, "info:venue", false],
    ["other types here, I typed elsewhere", others, { typed: agenda, composing: null }, "info:venue", true],
    ["other types elsewhere", others, idle, "info:agenda", false],
    ["nobody types", new Map(), idle, "info:venue", false],
    ["other types in the same box of another meeting", others, { typed: null, composing: null }, "info:venue@s2", false],
  ];
  for (const [name, o, mine, field, locked] of cases) {
    const [f, sid = "s1"] = field.split("@");
    assert.equal(lockedBy(o, mine, sid, f).length > 0, locked, name);
  }
  assert.deepEqual(lockedBy(others, idle, null, "info:venue"), [], "no meeting, no lock");
});

test("the lock releases when the other's signal goes, by off or by expiry", () => {
  const idle: Mine = { typed: null, composing: null };
  let others: Typists = receiveTyping(new Map(), fromA(), me, 0);
  assert.equal(lockedBy(others, idle, "s1", "info:venue").length, 1);
  assert.equal(lockedBy(receiveTyping(others, fromA({ on: false }), me, 1000), idle, "s1", "info:venue").length, 0);
  others = expireTyping(others, 1500);
  assert.equal(lockedBy(others, idle, "s1", "info:venue").length, 0);
});
