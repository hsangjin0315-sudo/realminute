import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { wsOp, wsStore } from "../workspace/workspace-store.ts";
import { requestTranscribe } from "../past/past-store.ts";
import { notifyJobStage } from "../../lib/completion-alerts.ts";
import { authorChoiceOptions, loadAuthorChoices, optionsStore } from "./options.ts";
import { authorPress, isNoAi, outsideLabel, sendPlaces } from "./press.ts";

const LISTING = {
  default: "spark", voice: ["gemini"],
  choices: [{ id: "spark", name: "Spark", sends_to: ["opencode"] }, { id: "none", name: "이번엔 AI 없이", sends_to: [] }],
};
const initialWs = structuredClone(wsStore().get());
const originalReg = { ...reg };
let bodies: Record<string, any>[] = [];
const sent = (path: string) => bodies.filter((b) => b.path === `/api/meetings/${path}`).map((b) => b.body);

beforeEach(() => {
  bodies = [];
  optionsStore.set({ authorListing: structuredClone(LISTING) });
  mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
    const path = new URL(url, "http://localhost").pathname;
    if (typeof init?.body === "string") bodies.push({ path, body: JSON.parse(init.body) });
    if (path.endsWith("/authoring-choices")) return Response.json({ ok: true, ...LISTING });
    return Response.json({ ok: true, job_id: "synthetic-job" });
  });
});
afterEach(() => {
  mock.restoreAll();
  optionsStore.set({ authorListing: null });
  wsStore().set(structuredClone(initialWs));
  Object.assign(reg, originalReg);
});

describe("what a press lists", () => {
  it("adds the transcriber only where the recording can leave", () => {
    assert.deepEqual(sendPlaces(LISTING, "spark"), ["opencode", "gemini"]);
    assert.deepEqual(sendPlaces(LISTING, "", { voice: false }), ["opencode"]);
    assert.deepEqual(sendPlaces(LISTING, "spark", { write: false }), ["gemini"]);
    assert.deepEqual(sendPlaces(LISTING, "none"), ["gemini"]);
  });

  it("marks a button only when something leaves", () => {
    assert.equal(outsideLabel("회의록 만들기", ["opencode"]), "회의록 만들기 · 외부 전송");
    assert.equal(outsideLabel("마치기", []), "마치기");
    assert.equal(isNoAi(LISTING, "none"), true);
    assert.equal(isNoAi(LISTING, ""), false);
  });

  it("has nothing to say before the list has arrived", () => {
    optionsStore.set({ authorListing: null });
    assert.equal(authorPress("spark"), undefined);
  });

  it("asks again when the first answer never came", async () => {
    optionsStore.set({ authorListing: null });
    let asked = 0;
    mock.method(globalThis, "fetch", async () => {
      asked += 1;
      if (asked === 1) throw new TypeError("offline");
      return Response.json({ ok: true, ...LISTING });
    });
    await loadAuthorChoices();
    assert.equal(asked, 2);
    assert.deepEqual(optionsStore.get().authorListing?.voice, ["gemini"]);
  });
});

describe("meeting buttons send what they showed", () => {
  it("transcribe again lists the transcriber only", async () => {
    reg.flow = { ...reg.flow, pollJob: async () => {} };
    reg.wsPast = { ...reg.wsPast, sid: () => null };
    await requestTranscribe("synthetic-meeting", { operation: "transcript_only" });
    assert.deepEqual(sent("transcribe")[0].author_choice, { choice: "spark", sends_to: ["gemini"] });
  });

  it("writing from the kept transcript never lists the transcriber", async () => {
    reg.flow = { ...reg.flow, adoptJob: () => {} };
    reg.wsPast = { ...reg.wsPast, sid: () => null, reveal: () => {} };
    optionsStore.set({ authorListing: { default: "local", voice: ["gemini"], choices: [
      { id: "local", name: "로컬 AI", sends_to: [] }, { id: "none", name: "이번엔 AI 없이", sends_to: [] }] } });
    await requestTranscribe("synthetic-meeting", { acceptLow: true });
    assert.deepEqual(sent("transcribe")[0].author_choice, { choice: "local", sends_to: [] });
  });

  it("an answer, a revision and a review list the writer only", async () => {
    const shown = { choice: "spark", sends_to: ["opencode"] };
    wsStore().set({ sid: "synthetic-meeting", lastFetchStage: "awaiting_answer" });
    await wsOp().submitAnswer("synthetic-job", [{ id: "q1", answer: "네" }]);
    wsStore().set({ sending: null, sendDisabled: false, chatDraft: "고쳐 주세요" });
    await wsOp().submitRevise();
    wsStore().set({ sending: null, currentVersion: 1, reviewResume: true });
    await wsOp().onReviewResume();
    for (const path of ["answer", "revise", "review/resume"]) {
      assert.deepEqual(sent(path)[0]?.author_choice, shown, path);
    }
  });
});

describe("the first transcript", () => {
  it("is announced as made, not as transcribed again", () => {
    const titles: string[] = [];
    const keep = ["Notification", "localStorage"].map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const);
    Object.defineProperty(globalThis, "Notification", { configurable: true,
      value: class { static permission = "granted"; constructor(title: string) { titles.push(title); } } });
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: { getItem: () => "on" } });
    try {
      notifyJobStage("first-job", "transcript_completed", () => {}, true);
      notifyJobStage("again-job", "transcript_completed", () => {});
    } finally {
      for (const [key, descriptor] of keep) {
        if (descriptor) Object.defineProperty(globalThis, key, descriptor);
        else Reflect.deleteProperty(globalThis, key);
      }
    }
    assert.deepEqual(titles, ["녹취록을 만들었습니다", "녹취록 다시 전사 완료"]);
  });
});

describe("a single-user install's one connected AI", () => {
  const listing = (id: string, sends_to: string[]) => ({
    voice: [], default: id, same_as_default: ["spark", "opus"], require_press: true,
    choices: [{ id, name: id, sends_to }, { id: "none", name: "이번엔 AI 없이", sends_to: [] }],
  });

  it("writes a meeting stored with a team-only model and shows where it goes", () => {
    optionsStore.set({ authorListing: listing("claude", ["claude"]) });
    assert.deepEqual(sendPlaces(optionsStore.get().authorListing, "spark"), ["claude"]);
    assert.deepEqual(authorPress("spark"), { choice: "claude", sends_to: ["claude"] });
    assert.deepEqual(authorChoiceOptions(optionsStore.get().authorListing, "spark").map((o) => o.label),
      ["claude · 외부 전송", "이번엔 AI 없이"]);
  });

  it("shows nothing leaving for a local AI", () => {
    optionsStore.set({ authorListing: listing("local", []) });
    assert.deepEqual(authorPress("opus"), { choice: "local", sends_to: [] });
  });
});
