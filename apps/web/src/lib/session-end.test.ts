import assert from "node:assert/strict";
import { it } from "node:test";
import { sessionEnd, type SessionBlock } from "./session-end.ts";

function screen(blocker: SessionBlock | null, loggingOut = false) {
  const seen: string[] = [];
  const state = { blocker, loggingOut };
  let tick: (() => void) | null = null;
  const end = sessionEnd({
    loggingOut: () => state.loggingOut,
    blocker: () => state.blocker,
    cover: (now) => seen.push(`cover:${now ?? "leaving"}`),
    uncover: () => seen.push("uncover"),
    leave: () => seen.push("leave"),
    every: (fn) => { tick = fn; return () => { tick = null; }; },
  });
  return { end, seen, state, tick: () => tick?.() };
}

it("covers the screen and leaves for sign-in at once when nothing would be lost", () => {
  const s = screen(null);
  s.end.signedOut();
  s.end.signedOut();
  assert.deepEqual(s.seen, ["cover:leaving", "leave"]);
});

it("stays covered until the recording and unsaved work are on this device", () => {
  const s = screen("recording");
  s.end.signedOut();
  s.tick();
  assert.deepEqual(s.seen, ["cover:recording", "cover:recording"]);
  s.state.blocker = "text";
  s.tick();
  s.state.blocker = null;
  s.tick();
  s.tick();
  assert.deepEqual(s.seen.slice(2), ["cover:text", "cover:leaving", "leave"]);
});

it("shows the screen again only when the same account signs back in", () => {
  const s = screen("recording");
  s.end.signedOut();
  s.end.signedIn("demo-other", "demo-owner");
  assert.equal(s.seen.includes("uncover"), false);
  s.end.signedIn("demo-owner", "demo-owner");
  assert.equal(s.seen.at(-1), "uncover");
  s.state.blocker = null;
  s.tick();
  assert.equal(s.seen.includes("leave"), false);
});

it("leaves a logout this window already started alone", () => {
  const s = screen(null, true);
  s.end.signedOut();
  assert.deepEqual(s.seen, []);
});

it("covers on account change without waiting for a sign-out event, then waits for storage", () => {
  const s = screen("audio");
  s.end.signedIn("demo-owner", "demo-owner");
  assert.deepEqual(s.seen, []);
  s.end.signedIn("demo-other", "demo-owner");
  s.tick();
  assert.deepEqual(s.seen, ["cover:audio", "cover:audio"]);
  s.state.blocker = null;
  s.tick();
  assert.deepEqual(s.seen.slice(2), ["cover:leaving", "leave"]);
});

it("does not leave when the local preservation check fails", () => {
  const seen: string[] = [];
  const end = sessionEnd({
    loggingOut: () => false,
    blocker: () => { throw new Error("local storage unavailable"); },
    cover: (state) => seen.push(String(state)),
    uncover: () => seen.push("uncover"),
    leave: () => seen.push("leave"),
    every: () => () => {},
  });
  end.signedOut();
  assert.deepEqual(seen, ["text"]);
  end.signedIn("demo-owner", "demo-owner");
  assert.deepEqual(seen, ["text", "uncover"]);
});

it("covers while the account is being checked and opens only for the page account", () => {
  const s = screen("text");
  s.end.checking();
  assert.deepEqual(s.seen, ["cover:checking"]);
  s.end.signedIn("demo-owner", "demo-owner");
  assert.deepEqual(s.seen.slice(1), ["uncover"]);
  s.end.checking();
  s.end.signedIn("demo-other", "demo-owner");
  assert.equal(s.seen.at(-1), "cover:text");
});
