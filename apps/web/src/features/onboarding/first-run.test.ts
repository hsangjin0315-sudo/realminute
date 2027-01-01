import assert from "node:assert/strict";
import test from "node:test";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { toastStore } from "../../lib/toast.ts";
import {
  backStep, chooseApiTranscription, closeFirstRun, deleteApiKey, enterStep, firstRunStore, loadFirstRun, nextStep, openFirstRun, recoverCorrupt,
  resetFirstRunForTest, restartFirstRun, resumeFirstRun, saveApiKey, setLocalAiDraft, setProfileDraft, setWikiDraft, skipAll, skipStep,
} from "./first-run.ts";
import { type AiTool, chooseAiWriting, chooseToolWriting, refreshTools, needsKeyInput, outboundNote, setAutoWriting } from "./first-run.ts";

function fakePc(saved: Record<string, any> = {}) {
  const pc = {
    state: {
      step: 0, completed_at: null as string | null, skipped_steps: [] as string[], display_name: "", org_name: "",
      ai: { transcription: { mode: "local" } }, ...saved,
    },
    meetings: false,
    corrupt: false,
    fail: "",
    stored: false,
    posted: [] as { url: string; method: string; body: any }[],
    tools: [] as AiTool[],
  };
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (method !== "GET") pc.posted.push({ url, method, body });
    if (method !== "GET" && pc.fail) return Response.json({ ok: false, error: pc.fail }, { status: 400 });
    if (url === "/api/ai-keys") {
      if (method === "POST") pc.stored = true;
      if (method === "DELETE") {
        pc.stored = false;
        pc.state.ai.transcription.mode = "local";
      }
      return Response.json({ ok: true, supported: true, reason: "", stored: pc.stored });
    }
    if (url === "/api/ai-tools") return Response.json({ ok: true, tools: pc.tools });
    if (body?.reset_corrupt) pc.corrupt = false;
    if (pc.corrupt) return Response.json({ ok: false, error: "손상", recoverable: true, has_meetings: pc.meetings }, { status: 409 });
    if (body) {
      const { complete, ai, ...rest } = body;
      Object.assign(pc.state, rest);
      if (complete) pc.state.completed_at = "2030-01-01T00:00:00Z";
      if (ai) Object.assign(pc.state.ai.transcription, ai.transcription);
    }
    return Response.json({
      ok: true, onboarding: structuredClone(pc.state), has_meetings: pc.meetings,
      storage: { dir: "/demo", free_bytes: 1, can_change: true },
      sends_audio: pc.state.ai.transcription.mode === "api",
    });
  }) as typeof fetch;
  resetFirstRunForTest();
  return pc;
}

const view = () => firstRunStore.get();

test("a new install opens, but a finished setup or existing meetings do not", async () => {
  fakePc();
  await loadFirstRun(true);
  assert.equal(view().open, true);
  assert.deepEqual(view().steps, ["setup", "ai", "phone"]);

  fakePc({ completed_at: "2030-01-01T00:00:00Z" });
  await loadFirstRun(true);
  assert.equal(view().open, false);

  const pc = fakePc();
  pc.meetings = true;
  await loadFirstRun(true);
  assert.equal(view().open, false);
  await openFirstRun();
  assert.equal(view().open, true);
});

test("the phone step is left out when this PC cannot link a phone", async () => {
  fakePc();
  await loadFirstRun(false);
  assert.deepEqual(view().steps, ["setup", "ai"]);
});

test("next and skip are saved one step at a time, and back does not lose the profile", async () => {
  const pc = fakePc();
  await loadFirstRun(true);
  setProfileDraft({ displayName: "김하늘", orgName: "예시상사" });
  await nextStep();
  assert.deepEqual([pc.state.display_name, pc.state.org_name, pc.state.step], ["김하늘", "예시상사", 1]);
  backStep();
  await skipStep();
  assert.deepEqual([pc.state.step, pc.state.skipped_steps], [1, ["setup"]]);
  backStep();
  await nextStep();
  assert.deepEqual(pc.state.skipped_steps, []);
  assert.equal(view().displayName, "김하늘");
});

test("a failed save keeps the step and what was typed", async () => {
  const pc = fakePc();
  await loadFirstRun(true);
  setProfileDraft({ orgName: "예시상사" });
  pc.fail = "저장하지 못했습니다.";
  await nextStep();
  assert.deepEqual([view().index, view().orgName, view().error], [0, "예시상사", "저장하지 못했습니다."]);
});

test("an unfinished setup offers to resume where it stopped or to start over", async () => {
  fakePc({ step: 1, skipped_steps: ["setup"] });
  await loadFirstRun(true);
  assert.equal(view().resume, true);
  resumeFirstRun();
  assert.equal(view().index, 1);

  const pc = fakePc({ step: 1, skipped_steps: ["setup"] });
  await loadFirstRun(true);
  await restartFirstRun();
  assert.deepEqual([view().index, pc.state.step, pc.state.skipped_steps], [0, 0, []]);
});

test("a paused five-step setup resumes on a valid three-step screen", async () => {
  for (const step of [0, 1, 2, 3, 4, 5]) {
    for (const canConnect of [true, false]) {
      const pc = fakePc({ step, skipped_steps: step >= 3 ? ["storage", "profile", "ai", "data"] : [] });
      await loadFirstRun(canConnect);
      if (view().resume) resumeFirstRun();
      const expected = Math.min(step, view().steps.length - 1);
      assert.equal(view().index, expected);
      assert.ok(view().steps[view().index]);
      await skipAll();
      assert.ok(pc.state.completed_at);
      assert.equal(view().open, false);
    }
  }
});

test("a paused five-step setup resumes on the matching three-step screen without skipping unfinished steps", async () => {
  for (const [legacyStep, skipped, expectedId] of [
    [1, ["storage"], "setup"],
    [2, ["storage"], "ai"],
    [2, ["storage", "profile"], "ai"],
    [3, ["storage", "profile", "ai"], "phone"],
    [4, ["storage", "profile", "ai", "data"], "phone"],
  ] as const) {
    const pc = fakePc({ step: legacyStep, skipped_steps: [...skipped] });
    await loadFirstRun(true);
    assert.equal(view().resume, true);
    resumeFirstRun();
    assert.equal(view().steps[view().index], expectedId, `legacy step ${legacyStep}`);
    assert.equal(pc.posted.length, 0);
  }

  const legacyIds = ["storage", "profile", "ai", "data"];
  for (const step of [1, 2, 3, 4]) {
    const allowed = legacyIds.slice(0, step);
    for (let mask = 0; mask < 1 << allowed.length; mask += 1) {
      const skipped = allowed.filter((_, i) => mask & (1 << i));
      if (step <= 2 && skipped.length === 0) continue;
      const pc = fakePc({ step, skipped_steps: skipped });
      await loadFirstRun(true);
      assert.equal(view().resume, true);
      resumeFirstRun();
      const expected = step <= 1 ? "setup" : step === 2 ? "ai" : "phone";
      assert.equal(view().steps[view().index], expected, `legacy step ${step} with ${skipped.join()}`);
      await loadFirstRun(true);
      await skipAll();
      assert.equal(pc.state.skipped_steps.includes("phone"), true, `skip all phone at legacy step ${step} with ${skipped.join()}`);
      assert.ok(pc.state.completed_at);
    }
  }
});

test("a paused three-step setup returns to its current step and skip all still records phone", async () => {
  const pc = fakePc();
  await loadFirstRun(true);
  await nextStep();
  await loadFirstRun(true);
  assert.equal(view().resume, true);
  resumeFirstRun();
  assert.equal(view().steps[view().index], "ai");
  await nextStep();
  await loadFirstRun(true);
  resumeFirstRun();
  assert.equal(view().steps[view().index], "phone");
  await loadFirstRun(true);
  await skipAll();
  assert.deepEqual(pc.state.skipped_steps, ["phone"]);
});

test("opening the AI choice from settings goes straight to the AI step", async () => {
  fakePc({ step: 3, completed_at: "2030-01-01T00:00:00Z", skipped_steps: ["setup", "ai", "phone"] });
  await loadFirstRun(true);
  assert.equal(view().open, false);
  await openFirstRun("ai");
  assert.deepEqual([view().open, view().resume, view().steps[view().index]], [true, false, "ai"]);
});

test("skip all completes setup and records the steps that were not seen", async () => {
  const pc = fakePc();
  await loadFirstRun(true);
  await nextStep();
  await skipAll();
  assert.deepEqual(pc.state.skipped_steps, ["ai", "phone"]);
  assert.ok(pc.state.completed_at);
  assert.equal(view().open, false);
});

test("skip all from the resume screen keeps the steps already done", async () => {
  for (const [step, done, skipped] of [
    [1, [], ["ai", "phone"]],
    [1, ["setup"], ["setup", "ai", "phone"]],
    [2, [], ["phone"]],
  ] as const) {
    const pc = fakePc({ step, skipped_steps: [...done] });
    await loadFirstRun(true);
    assert.equal(view().resume, true);
    await skipAll();
    assert.deepEqual(pc.state.skipped_steps, [...skipped]);
    assert.equal(pc.state.step, 3);
    assert.ok(pc.state.completed_at);
    assert.equal(view().open, false);
  }
});

test("finishing the last step completes setup", async () => {
  const pc = fakePc();
  await loadFirstRun(false);
  for (let i = 0; i < view().steps.length; i += 1) await nextStep();
  assert.ok(pc.state.completed_at);
  assert.equal(view().open, false);
});

test("a damaged settings file is replaced only after a confirmation", async (t) => {
  const pc = fakePc();
  pc.corrupt = true;
  await loadFirstRun(true);
  assert.deepEqual(view().corrupt, { recoverable: true });

  let answer = false;
  t.after(answerConfirms(() => answer));
  await recoverCorrupt();
  assert.deepEqual(pc.posted, []);
  answer = true;
  await recoverCorrupt();
  assert.equal(view().corrupt, null);
  assert.equal(view().open, true);
});

test("an API key is sent only after agreeing that audio goes to Google", async (t) => {
  const pc = fakePc({ step: 1 });
  await loadFirstRun(true);
  resumeFirstRun();
  await enterStep();
  let answer = false;
  t.after(answerConfirms(() => answer));
  await saveApiKey("demo-key-value-0000");
  assert.deepEqual(pc.posted, []);
  answer = true;
  await saveApiKey("demo-key-value-0000");
  assert.equal(view().saved?.ai.transcription.mode, "api");
  assert.equal(view().sendsAudio, true);
  assert.equal(view().keys?.stored, true);
  assert.equal(JSON.stringify(view()).includes("demo-key-value-0000"), false);

  await deleteApiKey();
  assert.equal(view().saved?.ai.transcription.mode, "local");
  assert.equal(view().keys?.stored, false);
});

test("leaving an API choice without a saved key says so instead of staying local in silence", async (t) => {
  const pc = fakePc({ step: 1 });
  await loadFirstRun(true);
  resumeFirstRun();
  await enterStep();
  await chooseApiTranscription();

  const asked: string[] = [];
  let answer = false;
  t.after(answerConfirms((ask) => { asked.push(ask.title); return answer; }));
  for (const leave of [nextStep, skipStep, skipAll]) await leave();
  assert.deepEqual([asked.length, view().index, view().wantsApi, pc.posted.length], [3, 1, true, 0]);

  answer = true;
  await nextStep();
  assert.deepEqual([view().index, view().wantsApi, view().sendsAudio], [2, false, false]);
});

test("closing with an unsaved API choice warns that transcription stays on this PC", async () => {
  fakePc({ step: 1 });
  await loadFirstRun(true);
  resumeFirstRun();
  await chooseApiTranscription();
  const before = toastStore.get().items.length;
  closeFirstRun();
  assert.equal(toastStore.get().items.length, before + 1);
});

test("closing or skipping with a typed but unsaved name says so", async (t) => {
  const pc = fakePc({ step: 0 });
  await loadFirstRun(true);
  setProfileDraft({ displayName: "김하늘" });

  const asked: string[] = [];
  let answer = false;
  t.after(answerConfirms((ask) => { asked.push(ask.title); return answer; }));
  for (const leave of [skipStep, skipAll]) await leave();
  assert.deepEqual([asked.length, view().index, view().displayName, pc.posted.length], [2, 0, "김하늘", 0]);

  toastStore.set({ items: [] });
  closeFirstRun();
  assert.equal(toastStore.get().items.length, 1);
});

test("leaving the setup step or closing with a typed but unsaved wiki path says so", async (t) => {
  const pc = fakePc({ step: 0 });
  await loadFirstRun(true);
  setWikiDraft("/demo/wiki");

  const asked: string[] = [];
  let answer = false;
  const stop = answerConfirms((ask) => { asked.push(ask.title); return answer; });
  t.after(stop);
  for (const leave of [nextStep, skipStep, skipAll]) await leave();
  assert.deepEqual([asked.length, view().index, pc.posted.length], [3, 0, 0]);

  toastStore.set({ items: [] });
  closeFirstRun();
  assert.equal(toastStore.get().items.length, 1);
  await openFirstRun();
  toastStore.set({ items: [] });
  closeFirstRun();
  assert.equal(toastStore.get().items.length, 0);
  stop();
});

test("editing a database form clears the earlier connection test result", async () => {
  const { setDatabaseDirty, testDatabase } = await import("./first-run.ts");
  const baseFetch = globalThis.fetch;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (url === "/api/database/test") return Response.json({ ok: true, read_only: true });
    return baseFetch(url, init);
  }) as typeof fetch;
  fakePc();
  await loadFirstRun(false);
  const input = { host: "db.example.com", port: "5432", dbname: "rm_connect", user: "rm_reader", password: "demo-secret" };
  assert.equal(await testDatabase(input), true);
  assert.deepEqual([view().dbTestOk, view().dbTestMessage], [true, "연결됨 · 읽기 전용 확인"]);
  setDatabaseDirty(true);
  assert.deepEqual([view().dbTestOk, view().dbTestMessage, view().dbDirty], [null, "", true]);
});

test("leaving the AI step or closing with a typed but unsaved local AI says so", async (t) => {
  const step = 1;
  const pc = fakePc({ step });
  await loadFirstRun(true);
  if (view().resume) resumeFirstRun();
  setLocalAiDraft({ url: "http://127.0.0.1:11434", model: "demo" });

  const asked: string[] = [];
  let answer = false;
  const stop = answerConfirms((ask) => { asked.push(ask.title); return answer; });
  t.after(stop);
  for (const leave of [nextStep, skipStep, skipAll]) await leave();
  assert.deepEqual([asked.length, view().index, pc.posted.length], [3, step, 0]);

  toastStore.set({ items: [] });
  closeFirstRun();
  assert.equal(toastStore.get().items.length, 1);

  await openFirstRun();
  toastStore.set({ items: [] });
  closeFirstRun();
  assert.equal(toastStore.get().items.length, 0);
  stop();
});

test("a refused key reports failure so the typed value can stay", async (t) => {
  const pc = fakePc({ step: 1 });
  await loadFirstRun(true);
  resumeFirstRun();
  t.after(answerConfirms(() => true));
  pc.fail = "키를 확인하세요.";
  assert.equal(await saveApiKey("demo-key-value-0000"), false);
  assert.equal(view().error, "키를 확인하세요.");
});

function authoringPc() {
  const pc = fakePc({ step: 1, authoring_consent: null });
  const base = globalThis.fetch;
  const sent: any[] = [];
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (url !== "/api/authoring") return base(url, init);
    const body = JSON.parse(String(init?.body));
    sent.push(body);
    Object.assign(pc.state, { authoring_consent: { provider: body.provider, auto: body.auto } });
    const answer = await (await base("/api/onboarding")).json();
    return Response.json({ ...answer, sends_text: body.provider });
  }) as typeof fetch;
  return { pc, sent };
}

test("cancelling the Google notice turns nothing on and sends nothing", async (t) => {
  const { pc, sent } = authoringPc();
  await loadFirstRun(true);
  resumeFirstRun();
  t.after(answerConfirms(() => false));
  await chooseAiWriting();
  assert.equal(await saveApiKey("demo-key-value-0000"), false);
  assert.deepEqual([sent.length, pc.posted.length, pc.stored], [0, 0, false]);
});

test("agreeing turns AI writing on with automatic writing off", async (t) => {
  const { sent } = authoringPc();
  await loadFirstRun(true);
  resumeFirstRun();
  t.after(answerConfirms(() => true));
  await chooseAiWriting();
  assert.equal(await saveApiKey("demo-key-value-0000"), true);
  assert.deepEqual(sent, [{ provider: "gemini", consent: true, auto: false }]);
  assert.deepEqual([view().sendsText, view().wantsAi, view().sendsAudio], ["gemini", false, false]);
});

test("choosing AI writing again keeps automatic writing on and asks nothing", async (t) => {
  const { sent } = authoringPc();
  await loadFirstRun(true);
  resumeFirstRun();
  firstRunStore.set({ saved: { ...view().saved!, authoring_consent: { provider: "gemini", auto: true } } });
  const asked: string[] = [];
  t.after(answerConfirms((ask) => { asked.push(ask.title); return true; }));
  await chooseAiWriting();
  assert.deepEqual([asked.length, sent.length, view().saved?.authoring_consent?.auto], [0, 0, true]);
});

test("a saved API choice without a stored key shows the key input at once", async () => {
  fakePc({ step: 1, ai: { transcription: { mode: "api" } } });
  await loadFirstRun(true);
  resumeFirstRun();
  await enterStep();
  assert.equal(needsKeyInput(view()), true);
});

test("re-entering a key for AI writing alone leaves transcription on this PC", async (t) => {
  const { pc } = authoringPc();
  Object.assign(pc.state, { authoring_consent: { provider: "gemini", auto: false } });
  await loadFirstRun(true);
  resumeFirstRun();
  await enterStep();
  assert.equal(needsKeyInput(view()), true);
  t.after(answerConfirms(() => true));
  assert.equal(await saveApiKey("demo-key-value-0000"), true);
  assert.deepEqual(pc.posted.map((post) => post.url), ["/api/ai-keys"]);
});

test("database step uses PostgreSQL wording and handles skip, test, consent, disconnect, and unsaved draft", async (t) => {
  const {
    SENDS_DB_NOTE, STEP_TITLES, deleteDatabase, loadDatabaseStatus, outboundNote, saveDatabase, setDatabaseDirty, testDatabase,
  } = await import("./first-run.ts");
  assert.deepEqual(Object.keys(STEP_TITLES), ["setup", "ai", "phone"]);
  assert.equal(STEP_TITLES.setup, "기본 설정");
  assert.equal(STEP_TITLES.ai, "AI 고르기");
  assert.equal(STEP_TITLES.phone, "다른 기기 접속");
  assert.equal(outboundNote({ sendsAudio: false, sendsText: "gemini", dbConnected: true }).includes(SENDS_DB_NOTE), true);
  assert.equal(outboundNote({ sendsAudio: false, sendsText: "", dbConnected: true }).includes(SENDS_DB_NOTE), false);

  const pc = fakePc({ step: 1, authoring_consent: { provider: "gemini", auto: false } });
  const baseFetch = globalThis.fetch;
  let dbStored = false;
  let dbFail = "";
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (url === "/api/database") {
      if (method !== "GET") pc.posted.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      if (method !== "GET" && dbFail) return Response.json({ ok: false, error: dbFail }, { status: 400 });
      if (method === "POST") dbStored = true;
      if (method === "DELETE") dbStored = false;
      return Response.json({
        ok: true, supported: true, reason: "", stored: dbStored,
        host: dbStored ? "db.example.com" : "", port: 5432,
        dbname: dbStored ? "rm_connect" : "", user: dbStored ? "rm_reader" : "",
      });
    }
    if (url === "/api/database/test") {
      pc.posted.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      if (dbFail) return Response.json({ ok: false, error: dbFail }, { status: 400 });
      return Response.json({ ok: true, read_only: true });
    }
    return baseFetch(url, init);
  }) as typeof fetch;

  await loadFirstRun(false);
  await nextStep();
  assert.equal(pc.posted.some((post) => post.url === "/api/database"), false);

  await loadFirstRun(false);
  await loadDatabaseStatus();
  const draft = { host: "db.example.com", port: "5432", dbname: "rm_connect", user: "rm_reader", password: "secret" };
  setDatabaseDirty(true);
  dbFail = "쓰기 권한이 있는 계정은 연결할 수 없습니다.";
  assert.equal(await testDatabase(draft), false);
  assert.deepEqual([view().dbTestOk, view().dbTestMessage, view().dbDirty], [false, dbFail, true]);

  dbFail = "";
  let confirmAnswer = false;
  t.after(answerConfirms(() => confirmAnswer));
  assert.equal(await saveDatabase(draft), false);
  assert.equal(pc.posted.some((post) => post.url === "/api/database"), false);

  confirmAnswer = true;
  assert.equal(await saveDatabase(draft), true);
  assert.deepEqual([view().dbConnected, view().dbDirty, view().dbTestOk], [true, false, true]);

  await deleteDatabase();
  assert.deepEqual([view().dbConnected, view().db?.stored], [false, false]);
});

test("switching to local writing or deleting the API key confirms DB removal when connected", async (t) => {
  const { chooseLocalWriting } = await import("./first-run.ts");
  const pc = fakePc({ authoring_consent: { provider: "gemini", auto: false } });
  const baseFetch = globalThis.fetch;
  pc.stored = true;
  let dbConnected = true;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (url === "/api/authoring") {
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      pc.posted.push({ url, method, body });
      if (body?.provider === "extractive") {
        Object.assign(pc.state, { authoring_consent: null });
        dbConnected = false;
      }
      return Response.json({
        ok: true, onboarding: structuredClone(pc.state), has_meetings: false,
        storage: { dir: "/demo", free_bytes: 1, can_change: true },
        sends_audio: false, sends_text: "", db_connected: dbConnected,
      });
    }
    if (url === "/api/ai-keys" && method === "DELETE") {
      pc.posted.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      pc.stored = false;
      dbConnected = false;
      return Response.json({ ok: true, supported: true, reason: "", stored: false });
    }
    if (url === "/api/onboarding" && method === "GET") {
      return Response.json({
        ok: true, onboarding: structuredClone(pc.state), has_meetings: false,
        storage: { dir: "/demo", free_bytes: 1, can_change: true },
        sends_audio: false, sends_text: "", db_connected: dbConnected,
      });
    }
    return baseFetch(url, init);
  }) as typeof fetch;

  await loadFirstRun(false);
  firstRunStore.set({ dbConnected: true });

  const asked: string[] = [];
  let confirmAnswer = false;
  t.after(answerConfirms((ask) => { asked.push(ask.description ?? ""); return confirmAnswer; }));

  await chooseLocalWriting();
  assert.equal(asked.at(-1)?.includes("저장한 데이터베이스 연결도 지웁니다"), true);
  assert.equal(pc.posted.length, 0);
  assert.equal(view().dbConnected, true);

  await deleteApiKey();
  assert.equal(asked.at(-1)?.includes("저장한 데이터베이스 연결도 지웁니다"), true);
  assert.equal(pc.posted.length, 0);
  assert.equal(view().dbConnected, true);

  confirmAnswer = true;
  await chooseLocalWriting();
  assert.deepEqual(pc.posted.map((p) => p.url), ["/api/authoring"]);
  assert.equal(view().dbConnected, false);

  pc.posted.length = 0;
  dbConnected = true;
  firstRunStore.set({ dbConnected: true });
  await deleteApiKey();
  assert.deepEqual(pc.posted.map((p) => p.url), ["/api/ai-keys"]);
  assert.equal(view().dbConnected, false);
});

test("cancelling the Claude Code notice sends nothing", async (t) => {
  const { sent } = authoringPc();
  await loadFirstRun(true);
  resumeFirstRun();
  t.after(answerConfirms(() => false));
  await chooseToolWriting("claude");
  assert.deepEqual([sent.length, view().saved?.authoring_consent], [0, null]);
});

test("Claude Code turns on with automatic writing off and names where the text goes", async (t) => {
  const { sent } = authoringPc();
  await loadFirstRun(true);
  resumeFirstRun();
  t.after(answerConfirms(() => true));
  await chooseToolWriting("claude");
  await setAutoWriting(true);
  assert.deepEqual(sent, [
    { provider: "claude", consent: true, auto: false },
    { provider: "claude", consent: true, auto: true },
  ]);
  assert.match(outboundNote(view()), /Anthropic/);
  assert.doesNotMatch(outboundNote(view()), /Google|무료/);
});

test("a plan warning from this PC is repeated before the tool is turned on", async (t) => {
  const { pc, sent } = authoringPc();
  const warning = "회사·조직 계정이면 조직의 이용 규정을 먼저 확인하세요.";
  pc.tools = [{ id: "claude", name: "Claude Code", installed: true, ready: true, reason: "", warning }];
  await loadFirstRun(true);
  resumeFirstRun();
  await refreshTools();
  const notices: string[] = [];
  t.after(answerConfirms((request) => {
    notices.push(String(request.description));
    return true;
  }));
  await chooseToolWriting("claude");
  assert.ok(notices[0].startsWith(warning));
  assert.deepEqual(sent, [{ provider: "claude", consent: true, auto: false }]);
});

for (const [tool, vendor] of [["codex", "OpenAI"], ["opencode", "OpenCode"]]) {
  test(`${tool} turns on only after a notice that names ${vendor}`, async (t) => {
    const { sent } = authoringPc();
    await loadFirstRun(true);
    resumeFirstRun();
    let answer = false;
    const notices: string[] = [];
    t.after(answerConfirms((request) => {
      notices.push(`${request.title} ${request.description}`);
      return answer;
    }));
    await chooseToolWriting(tool);
    assert.deepEqual(sent, []);
    answer = true;
    await chooseToolWriting(tool);
    assert.deepEqual(sent, [{ provider: tool, consent: true, auto: false }]);
    assert.match(notices[1], new RegExp(`${vendor}.*전송됩니다.*제공자 정책`));
    assert.match(outboundNote(view()), new RegExp(`${vendor}로 전송됩니다`));
  });
}

test("a Claude Code user can still switch to Gemini and needs no key until then", async (t) => {
  const { pc, sent } = authoringPc();
  pc.stored = true;
  Object.assign(pc.state, { authoring_consent: { provider: "claude", auto: true } });
  await loadFirstRun(true);
  resumeFirstRun();
  await enterStep();
  t.after(answerConfirms(() => true));
  await chooseAiWriting();
  assert.deepEqual(sent, [{ provider: "gemini", consent: true, auto: false }]);
});

test("a Claude Code choice alone asks for no Gemini key", async () => {
  const { pc } = authoringPc();
  Object.assign(pc.state, { authoring_consent: { provider: "claude", auto: false } });
  await loadFirstRun(true);
  resumeFirstRun();
  await enterStep();
  assert.equal(needsKeyInput(view()), false);
});

test("the database is only announced for the writer it was allowed for, and can be allowed again", async (t) => {
  const { SENDS_DB_NOTE, reconfirmDatabase } = await import("./first-run.ts");
  const { pc } = authoringPc();
  Object.assign(pc.state, { authoring_consent: { provider: "claude", auto: false } });
  const stored = { supported: true, reason: "", stored: true, host: "db.example.com", port: 5432, dbname: "rm", user: "reader" };
  let sendTo = "gemini";
  const baseFetch = globalThis.fetch;
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (url === "/api/database") {
      if (method === "POST") {
        const body = JSON.parse(String(init?.body));
        pc.posted.push({ url, method, body });
        sendTo = body.reconfirm;
      }
      return Response.json({ ok: true, ...stored, send_to: sendTo });
    }
    if (url === "/api/onboarding" && method === "GET") {
      return Response.json({
        ok: true, onboarding: structuredClone(pc.state), has_meetings: false,
        storage: { dir: "/demo", free_bytes: 1, can_change: true },
        sends_audio: false, sends_text: "claude", db_connected: true, db_send_to: sendTo,
      });
    }
    return baseFetch(url, init);
  }) as typeof fetch;

  await loadFirstRun(false);
  assert.equal(outboundNote(view()).includes(SENDS_DB_NOTE), false);

  const asked: string[] = [];
  let answer = false;
  t.after(answerConfirms((ask) => { asked.push(ask.description ?? ""); return answer; }));
  await reconfirmDatabase();
  assert.equal(pc.posted.length, 0);
  assert.match(asked[0], /Anthropic/);

  answer = true;
  await reconfirmDatabase();
  assert.deepEqual(pc.posted.map((post) => post.body), [{ reconfirm: "claude", consent: true }]);
  assert.equal(outboundNote(view()).includes(SENDS_DB_NOTE), true);
});

test("the header name follows the writing choice", async (t) => {
  const { productName } = await import("./first-run.ts");
  const { sent } = authoringPc();
  assert.equal(productName(view()), "");
  await loadFirstRun(true);
  resumeFirstRun();
  assert.equal(productName(view()), "RealMinute · AI 작성 꺼짐");
  t.after(answerConfirms(() => true));
  await chooseToolWriting("claude");
  assert.equal(sent.length, 1);
  assert.equal(productName(view()), "RealMinute · AI 작성");
});

test("each outbound notice is a finished sentence", () => {
  const note = outboundNote({ sendsAudio: true, sendsText: "gemini", dbConnected: true });
  assert.equal(note.endsWith("."), true);
  assert.equal(note.includes(".."), false);
  assert.equal(outboundNote({ sendsAudio: false, sendsText: "", dbConnected: false }), "");
});

test("the setup step has no database or folder section and can jump to the AI choice", async () => {
  const { goToStep } = await import("./first-run.ts");
  fakePc({ step: 1 });
  await loadFirstRun(false);
  resumeFirstRun();
  assert.equal(view().steps[view().index], "ai");
  goToStep("setup");
  assert.equal(view().steps[view().index], "setup");
  assert.equal(view().db, null);
  assert.equal(view().wikiDir, "");
});

test("the automatic writing switch changes a setting and never turns writing on", async () => {
  const { pc } = authoringPc();
  Object.assign(pc.state, { authoring_consent: { provider: "gemini", auto: true } });
  const baseFetch = globalThis.fetch;
  const methods: string[] = [];
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (url !== "/api/authoring") return baseFetch(url, init);
    methods.push(init?.method ?? "GET");
    Object.assign(pc.state, { authoring_consent: null });
    return Response.json({ ok: false, error: "작성 AI가 바뀌었습니다." }, { status: 400 });
  }) as typeof fetch;

  await loadFirstRun(false);
  await setAutoWriting(false);
  assert.deepEqual(methods, ["PATCH"]);
  assert.equal(view().saved?.authoring_consent, null);
  assert.equal(view().error, "작성 AI가 바뀌었습니다.");
});

test("saving the database names the writer the confirmation showed", async (t) => {
  const { saveDatabase } = await import("./first-run.ts");
  const pc = fakePc({ authoring_consent: { provider: "claude", auto: false } });
  t.after(answerConfirms(() => true));
  await loadFirstRun(false);
  await saveDatabase({ host: "db.example.com", port: "5432", dbname: "rm", user: "reader", password: "secret" });
  assert.equal(pc.posted.find((post) => post.url === "/api/database")?.body.provider, "claude");
});

test("a local AI is connected by its address and nothing is said to leave", async () => {
  const { saveLocalAi, chooseLocalAi, productName } = await import("./first-run.ts");
  const pc = fakePc();
  await loadFirstRun(false);
  chooseLocalAi();
  await saveLocalAi("http://127.0.0.1:11434", "demo-model");
  assert.deepEqual(pc.posted.at(-1), {
    url: "/api/authoring", method: "POST",
    body: { provider: "local-llm", url: "http://127.0.0.1:11434", model: "demo-model", consent: true, auto: false },
  });
  assert.equal(view().wantsLocalAi, false);
  assert.equal(outboundNote(view()), "");
  assert.equal(productName({ saved: { ...view().saved!, authoring_consent: { provider: "local-llm", auto: false } }, sendsText: "" }),
    "RealMinute · AI 작성");
});

test("the wiki folder picked on this PC is saved", async (t) => {
  const { pickWikiDir } = await import("./first-run.ts");
  const pc = fakePc();
  await loadFirstRun(false);
  const before = globalThis.window;
  globalThis.window = { realminuteDesktop: { chooseWikiDir: async () => ({ ok: true, dir: "/demo/wiki" }) } } as never;
  t.after(() => { globalThis.window = before; });
  await pickWikiDir();
  assert.deepEqual(pc.posted.at(-1), { url: "/api/wiki-folder", method: "POST", body: { dir: "/demo/wiki" } });
});

test("an older wiki lookup cannot replace the saved path or its connection status", async (t) => {
  const { loadWikiDir, saveWikiDir } = await import("./first-run.ts");
  resetFirstRunForTest();
  let finish!: (response: Response) => void;
  const read = new Promise<Response>((resolve) => { finish = resolve; });
  t.mock.method(globalThis, "fetch", async (_url: string, init: RequestInit) =>
    init.method === "POST" ? Response.json({ ok: true, dir: "/demo/new", connected: false }) : read);
  const pending = loadWikiDir();
  await saveWikiDir("/demo/new");
  finish(Response.json({ ok: true, dir: "/demo/old", connected: true }));
  await pending;
  assert.equal(view().wikiDir, "/demo/new");
  assert.equal(view().wikiConnected, false);
});

test("resume and skip all respect the saved layout with every combination of skipped steps", async () => {
  const { chooseLocalTranscription, resumeIndex } = await import("./first-run.ts");
  for (const layout of [undefined, "three"] as const) {
    const ids = layout ? ["setup", "ai"] : ["storage", "profile", "ai", "data"];
    for (const canConnect of [true, false]) {
      for (let step = 1; step <= ids.length; step++) {
        for (let mask = 0; mask < 1 << step; mask++) {
          const skipped = ids.filter((_, i) => mask & (1 << i));
          const pc = fakePc({ onboarding_version: 1, step, step_layout: layout, skipped_steps: skipped });
          await loadFirstRun(canConnect);
          const expected = Math.min(layout ? step : [0, 0, 1, 2, 2][step], canConnect ? 2 : 1);
          assert.equal(view().resume, true);
          assert.equal(resumeIndex(view()), expected);
          resumeFirstRun();
          assert.equal(view().index, expected);
          assert.equal(pc.posted.length, 0);
          await chooseLocalTranscription();
          assert.deepEqual(Object.keys(pc.posted[0].body), ["ai"]);
          await openFirstRun();
          assert.equal(resumeIndex(view()), expected);
          await skipAll();
          const prior = skipped.filter(id => id !== "storage" && id !== "data").map(id => id === "profile" ? "setup" : id);
          assert.deepEqual(pc.state.skipped_steps, [...new Set([...prior, ...view().steps.slice(expected)])]);
          assert.equal(pc.posted.at(-1)?.body.step_layout, "three");
        }
      }
    }
  }
});

test("a new setup records its layout on every progress write", async () => {
  const pc = fakePc({ onboarding_version: 1, step: 1 });
  await loadFirstRun(true);
  await restartFirstRun();
  await skipStep();
  await nextStep();
  await nextStep();
  assert.deepEqual(pc.posted.map(({ body }) => [body.step, body.step_layout]), [
    [0, "three"], [1, "three"], [2, "three"], [3, "three"],
  ]);
});

test("database replies cannot outlive an edit, reload or reset", async () => {
  const { loadDatabaseStatus, setDatabaseDirty, testDatabase } = await import("./first-run.ts");
  for (const status of [200, 400]) {
    for (const change of ["edit", "reload", "reset"]) {
      fakePc();
      setDatabaseDirty(true);
      let reply!: (response: Response) => void;
      globalThis.fetch = async url => url === "/api/database/test"
        ? new Promise<Response>(resolve => { reply = resolve; })
        : Response.json({ ok: true, stored: false });
      const pending = testDatabase();
      const finish = reply;
      if (change === "edit") setDatabaseDirty(true);
      if (change === "reload") await loadDatabaseStatus();
      if (change === "reset") resetFirstRunForTest();
      const retry = change === "reset" ? testDatabase() : null;
      finish(Response.json({ ok: status === 200, error: "old result" }, { status }));
      assert.equal(await pending, false);
      assert.deepEqual([view().dbTestOk, view().dbTestMessage, view().busy], [null, "", !!retry]);
      const current = retry ?? testDatabase();
      reply(Response.json({ ok: true, read_only: true }));
      assert.equal(await current, true);
      assert.equal(view().busy, false);
    }
  }
});

function databaseReply(host: string, sendTo = "gemini") {
  return Response.json({ ok: true, supported: true, stored: !!host, host, port: 5432, send_to: host ? sendTo : "" });
}

function holdDatabaseLoads() {
  const replies: ((response: Response) => void)[] = [];
  const baseFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (url !== "/api/database") return baseFetch(url, init);
    if (init?.method === "DELETE") return databaseReply("");
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      return databaseReply(body.host ?? "first.example.com", body.reconfirm ?? body.provider);
    }
    return new Promise<Response>(resolve => replies.push(resolve));
  };
  return replies;
}

for (const order of [[0, 1], [1, 0]]) {
  test(`only the latest database status appears when replies arrive in order ${order.join("")}`, async () => {
    const { loadDatabaseStatus } = await import("./first-run.ts");
    fakePc();
    const replies = holdDatabaseLoads();
    const loads = [loadDatabaseStatus(), loadDatabaseStatus()];
    const shown = [];
    for (const i of order) {
      replies[i](i === 0 ? databaseReply("first.example.com", "claude") : databaseReply("second.example.com"));
      await loads[i];
      shown.push(view().db?.host);
    }
    assert.deepEqual(shown, [order[0] === 0 ? undefined : "second.example.com", "second.example.com"]);
    assert.deepEqual([view().dbConnected, view().dbSendTo], [true, "gemini"]);
  });
}

for (const [order, outcome] of [[[0, 1], "delayed"], [[0, 1], "lost"], [[1, 0], "lost"]] as const) {
  test(`a previous visit's database stays hidden during a ${outcome} lookup in order ${order.join("")}`, async () => {
    const { loadDatabaseStatus } = await import("./first-run.ts");
    fakePc();
    const replies = holdDatabaseLoads();
    const visit = loadDatabaseStatus();
    replies[0](databaseReply("first.example.com", "claude"));
    await visit;
    assert.equal(view().db?.host, "first.example.com");

    const loads = [loadDatabaseStatus(), loadDatabaseStatus()];
    const shown = [view().db?.host];
    for (const i of order) {
      replies[i + 1](i === 1 && outcome === "lost" ? Response.error() : databaseReply("second.example.com"));
      await loads[i];
      shown.push(view().db?.host);
    }
    assert.deepEqual(shown, [undefined, undefined, outcome === "lost" ? undefined : "second.example.com"]);
    if (outcome === "lost") {
      assert.ok(view().error);
      const retry = loadDatabaseStatus();
      replies[3](databaseReply("second.example.com"));
      await retry;
    }
    assert.deepEqual([view().db?.host, view().dbSendTo, view().error], ["second.example.com", "gemini", ""]);
  });
}

test("a failed database refresh keeps the unsaved connection form available", async () => {
  const { loadDatabaseStatus, setDatabaseDirty } = await import("./first-run.ts");
  fakePc();
  const replies = holdDatabaseLoads();
  const visit = loadDatabaseStatus();
  replies[0](databaseReply(""));
  await visit;
  setDatabaseDirty(true);
  const pending = loadDatabaseStatus();
  assert.equal(view().db?.stored, false);
  replies[1](Response.error());
  await pending;
  assert.deepEqual([view().db?.stored, view().dbDirty], [false, true]);
});

test("only the latest database lookup can report an error", async () => {
  const { loadDatabaseStatus } = await import("./first-run.ts");
  for (const failed of [0, 1]) {
    fakePc();
    const replies = holdDatabaseLoads();
    const loads = [loadDatabaseStatus(), loadDatabaseStatus()];
    for (const i of [1, 0]) {
      replies[i](i === failed ? Response.json({ error: "lookup failed" }, { status: 400 }) : databaseReply("db.example.com"));
      await loads[i];
    }
    assert.deepEqual([view().db?.host, view().error], failed === 0 ? ["db.example.com", ""] : [undefined, "lookup failed"]);
  }
});

test("late database lookups cannot undo a change to the connection or a logout", async (t) => {
  const { chooseLocalWriting, deleteDatabase, loadDatabaseStatus, reconfirmDatabase, saveDatabase } = await import("./first-run.ts");
  t.after(answerConfirms(() => true));
  const save = () => saveDatabase({ host: "second.example.com", port: "5432", dbname: "rm", user: "reader", password: "" });
  for (const [change, host] of [
    [save, "second.example.com"], [reconfirmDatabase, "first.example.com"], [deleteDatabase, ""],
    [chooseLocalWriting, undefined], [deleteApiKey, undefined], [resetFirstRunForTest, undefined],
  ] as const) {
    fakePc({ authoring_consent: { provider: "gemini", auto: false } });
    await loadFirstRun(false);
    const replies = holdDatabaseLoads();
    const initial = loadDatabaseStatus();
    replies[0](databaseReply(change === save ? "" : "first.example.com", "claude"));
    await initial;
    const pending = loadDatabaseStatus();
    await change();
    replies[1](databaseReply("first.example.com", "claude"));
    await pending;
    assert.equal(view().db?.host, host, change.name);
    if (host !== undefined) assert.deepEqual([view().dbConnected, view().dbSendTo], [!!host, host ? "gemini" : ""], change.name);
  }
});
