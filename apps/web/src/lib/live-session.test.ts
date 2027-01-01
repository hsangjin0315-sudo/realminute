import assert from "node:assert/strict";
import { beforeEach, it, mock } from "node:test";
import { getJSON, postJSON } from "./api.ts";
import { pageAccountBlocked, session } from "./csrf.ts";
import { liveStore, onLive, sendLive, waitForServerSignOut, startLive, tellTabsSignedOut } from "./live.ts";
import { sessionEnd } from "./session-end.ts";

const MARKER = "realminute:page-account";
const OWNER = "demo-owner";
const sockets: Socket[] = [];
const stored = new Map<string, string>();
const timers: (() => void)[] = [];
let storageBroken = false;
let sessionAnswer: () => Promise<Response>;
let requests: { path: string; headers: Headers; redirect?: string }[] = [];
let messages: string[] = [];
let shown: string[] = [];

class Socket {
  static CONNECTING = 0;
  static OPEN = 1;
  readyState = Socket.CONNECTING;
  sent: string[] = [];
  onopen?: () => void;
  onclose?: () => void;
  onmessage?: ((event: { data: string }) => void) | null;
  constructor() { sockets.push(this); }
  open() { this.readyState = Socket.OPEN; this.onopen?.(); }
  close() { this.readyState = 3; this.onclose?.(); }
  message(message: unknown) { this.onmessage?.({ data: JSON.stringify(message) }); }
  send(text: string) { this.sent.push(JSON.parse(text).t); }
}

const page = Object.assign(new EventTarget(), { hidden: false });
const view = Object.assign(new EventTarget(), {
  setTimeout: (fn: () => void) => timers.push(fn),
  clearTimeout: () => {},
});
Object.assign(globalThis, {
  window: view, document: page, WebSocket: Socket, location: new URL("https://app.example"),
  localStorage: {
    getItem: (key: string) => { if (storageBroken) throw new Error("blocked"); return stored.get(key) ?? null; },
    setItem: (key: string, value: string) => { if (storageBroken) throw new Error("blocked"); stored.set(key, value); },
    removeItem: (key: string) => void stored.delete(key),
  },
});

const settle = () => new Promise<void>((resolve) => setImmediate(resolve));
const answered = (user: string) => async () => Response.json({ ok: true, user, csrf: "t" });
const comeBack = () => page.dispatchEvent(new Event("visibilitychange"));
const otherTabWrites = (value: string | null) =>
  view.dispatchEvent(Object.assign(new Event("storage"), { key: MARKER, newValue: value }));
const covered = () => !["open", "uncover"].includes(shown.at(-1) ?? "open");
let screen: ReturnType<typeof sessionEnd>;
const current = () => sockets.at(-1)!;

function hello(user: string) {
  view.dispatchEvent(new Event("online"));
  const socket = current();
  if (socket.readyState === Socket.CONNECTING) socket.open();
  socket.message({ t: "hello", me: { id: user } });
}

onLive((msg) => {
  messages.push(msg.t);
  if (msg.t === "session-checking") screen.checking();
  if (msg.t === "signed-out") screen.signedOut();
  if (msg.t === "hello") screen.signedIn(msg.me.id, session().userId);
  if (msg.t === "session-open") screen.signedIn(msg.user, session().userId);
});

beforeEach(() => {
  storageBroken = false;
  sessionAnswer = answered(OWNER);
  session().userId = OWNER;
  shown = [];
  screen = sessionEnd({
    loggingOut: () => false,
    blocker: () => "recording",
    cover: (state) => shown.push(String(state)),
    uncover: () => shown.push("uncover"),
    leave: () => shown.push("leave"),
    every: () => () => {},
  });
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    requests.push({ path: url, headers: new Headers(init?.headers), redirect: init?.redirect });
    return url === "/auth/session" ? sessionAnswer() : Response.json({ ok: true });
  });
  startLive();
  hello(OWNER);
  requests = [];
  messages = [];
  shown = [];
  current().sent = [];
});

it("does not use a new connection until it names the page account", () => {
  current().close();
  view.dispatchEvent(new Event("online"));
  current().open();
  assert.equal(sendLive({ t: "presence" }), false);
  current().message({ t: "hello", me: { id: "demo-other" } });
  assert.equal(liveStore.get().me, null);
  assert.equal(pageAccountBlocked(), true);
  assert.deepEqual(messages.filter((type) => type !== "closed"), ["signed-out"]);
  hello(OWNER);
  assert.equal(pageAccountBlocked(), false);
  assert.equal(liveStore.get().me?.id, OWNER);
});

for (const marker of ["unchanged", "unreadable"] as const) {
  it(`covers the page and holds everything while a slow check is pending (${marker} marker)`, async () => {
    storageBroken = marker === "unreadable";
    let answer!: (response: Response) => void;
    sessionAnswer = () => new Promise((resolve) => { answer = resolve; });
    comeBack();
    assert.equal(covered(), true, "covered before any answer arrives");
    const read = getJSON("/api/meetings/sessions");
    const write = postJSON("/api/meetings/memo", {});
    sendLive({ t: "edit.update" });
    current().message({ t: "session-note", text: "another account's words" });
    await settle();
    assert.deepEqual(requests.map((r) => r.path), ["/auth/session"]);
    assert.deepEqual(current().sent, []);
    assert.equal(messages.includes("session-note"), false);

    answer(await answered(OWNER)());
    await Promise.all([read, write]);
    assert.equal(covered(), false);
    assert.deepEqual(current().sent, ["edit.update"]);
    assert.equal(messages.includes("session-note"), true);
    assert.deepEqual(requests.slice(1).map((r) => [r.headers.get("X-RealMinute-Page-User"), r.redirect]), [[OWNER, "manual"], [OWNER, "manual"]]);
  });
}

const refusals: [string, () => Promise<Response>][] = [
  ["another account", answered("demo-other")],
  ["no account", async () => Response.json({ ok: false }, { status: 401 })],
  ["a proxy sign-in redirect", async () => Object.defineProperty(new Response(null), "type", { value: "opaqueredirect" })],
];
for (const [name, answer] of refusals) {
  it(`stays covered and sends nothing when the check answers with ${name}`, async () => {
    sessionAnswer = answer;
    const socket = current();
    comeBack();
    sendLive({ t: "edit.update" });
    socket.message({ t: "session-note" });
    const write = postJSON("/api/meetings/memo", {});
    await assert.rejects(write, { status: 401 });
    await assert.rejects(getJSON("/api/meetings/sessions"), { status: 401 });
    assert.equal(covered(), true);
    assert.equal(messages.includes("session-note"), false);
    assert.deepEqual(socket.sent, []);
    assert.deepEqual(requests.map((r) => r.path), ["/auth/session"]);
  });
}

it("does not take a success that names nobody as a confirmation", async () => {
  storageBroken = true;
  sessionAnswer = async () => new Response("<html>", { status: 200 });
  comeBack();
  await settle();
  assert.equal(covered(), true);
  assert.equal(pageAccountBlocked(), true);
});

it("keeps an offline page usable only while this browser still names its account", async () => {
  sessionAnswer = async () => { throw new TypeError("offline"); };
  comeBack();
  await settle();
  assert.equal(covered(), false);
  stored.set(MARKER, "demo-other");
  comeBack();
  await settle();
  assert.equal(covered(), true);
  assert.equal(pageAccountBlocked(), true);
});

it("covers at once when another tab signs out or signs in as someone else", async () => {
  for (const value of ["signed-out:1", "demo-other"]) {
    otherTabWrites(value);
    assert.equal(covered(), true);
    assert.equal(sendLive({ t: "presence" }), false);
    await settle();
    assert.deepEqual(requests, []);
    hello(OWNER);
    assert.equal(covered(), false);
  }
});

it("ignores a confirmation that was asked for before the sign-out", async () => {
  let answer!: (response: Response) => void;
  sessionAnswer = () => new Promise((resolve) => { answer = resolve; });
  comeBack();
  otherTabWrites("signed-out:1");
  answer(await answered(OWNER)());
  await settle();
  assert.equal(pageAccountBlocked(), true);
  assert.equal(covered(), true);
});

it("tells the other tabs when this one signs out", () => {
  tellTabsSignedOut();
  assert.match(stored.get(MARKER)!, /^signed-out:/);
});

it("waits for the session to end before the page is opened again", async () => {
  let done = false;
  const waiting = waitForServerSignOut().then(() => { done = true; });
  await settle();
  assert.equal(done, false);
  sessionAnswer = async () => Response.json({ ok: false }, { status: 401 });
  timers.at(-1)!();
  await waiting;
  assert.equal(done, true);
});
