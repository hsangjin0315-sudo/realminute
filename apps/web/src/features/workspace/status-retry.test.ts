import { afterEach, test, mock } from "node:test";
import assert from "node:assert/strict";
import { wsOp, wsStore } from "./workspace-store.ts";
const initial = structuredClone(wsStore().get());
afterEach(() => { mock.restoreAll(); wsStore().set(structuredClone(initial)); });

test("a failed session check preserves the visible question and unsent answer", async () => {
  wsStore().set({ sid: "demo-status", chatDraft: "Keep my answer", chatDisabled: false,
    sendDisabled: false, lastFetchStage: "awaiting_answer", confirmQuestions: [{ id: "q1", question: "Demo question?" }] });
  mock.method(globalThis, "fetch", async () => Response.json({ error: "temporary" }, { status: 500 }));
  await wsOp().refreshInputMode();
  const s = wsStore().get();
  assert.equal(s.lastFetchStage, "awaiting_answer");
  assert.equal(s.inputModeError, true);
  assert.equal(s.chatDraft, "Keep my answer");
  assert.equal(s.confirmQuestions[0].id, "q1");
  assert.equal(s.chatDisabled, false);
  mock.restoreAll();
  mock.method(globalThis, "fetch", async (url: string) => Response.json(
    String(url).includes("/session?") ? { session: { review_stage: "awaiting_answer", pending_questions: s.confirmQuestions } } : {}));
  await wsOp().refreshInputMode();
  assert.equal(wsStore().get().inputModeError, false);
  assert.equal(wsStore().get().chatDraft, "Keep my answer");
});

test("wiki status retry retains the accepted request and questions until a successful response", async () => {
  wsStore().set({ sid: "demo-status", currentVersion: 1, wikiRequestId: "accepted-1",
    wikiApproveQs: [{ id: "q1", question: "Demo question?" }] });
  mock.method(globalThis, "fetch", async () => Response.json({ error: "temporary" }, { status: 500 }));
  await wsOp().refreshWikiStatus();
  assert.equal(wsStore().get().wikiStatusError, true);
  assert.equal(wsStore().get().wikiRequestId, "accepted-1");
  assert.equal(wsStore().get().wikiApproveQs[0].id, "q1");
  mock.restoreAll();
  mock.method(globalThis, "fetch", async () => Response.json({ version: 1, request: { request_id: "accepted-1", status: "done" } }));
  await wsOp().refreshWikiStatus();
  assert.equal(wsStore().get().wikiStatusError, false);
  assert.equal(wsStore().get().wikiRequestId, "accepted-1");
});


test("project-list failure keeps the loaded list and exposes retry state", async () => {
  const { loadProjectOptions, optionsStore } = await import("../note/options.ts");
  const beforeOptions = structuredClone(optionsStore.get());
  try {
    optionsStore.set({ projectOptions: [{ id: "demo-project", label: "Synthetic project" }], projectLoadError: "" });
    mock.method(globalThis, "fetch", async () => Response.json({ error: "temporary" }, { status: 503 }));
    await loadProjectOptions();
    assert.equal(optionsStore.get().projectOptions[0].id, "demo-project");
    assert.ok(optionsStore.get().projectLoadError);
    mock.restoreAll();
    mock.method(globalThis, "fetch", async () => Response.json({ projects: [{ id: "demo-project", label: "Synthetic project" }, { id: "demo-2", label: "Example two" }] }));
    await loadProjectOptions();
    assert.equal(optionsStore.get().projectLoadError, "");
    assert.equal(optionsStore.get().projectOptions.length, 2);
  } finally { optionsStore.set(beforeOptions); }
});


test("a failed HWPX status refresh keeps the ready download and shows the cause with retry", async () => {
  const readyHref = "/api/meetings/hwpx/download?session_id=demo-hwpx&version=3&template=meeting_public_kr_v3";
  wsStore().set({ sid: "demo-hwpx", currentVersion: 3, hwpxTemplate: "meeting_public_kr_v3",
    hwpxHref: readyHref, hwpxStatus: "HWPX 준비됨. 내려받기로 저장하세요." });
  mock.method(globalThis, "fetch", async () => Response.json({ ok: false, error: "synthetic renderer outage" }, { status: 500 }));
  await wsOp().refreshHwpxStatus();
  const failed = wsStore().get();
  assert.equal(failed.hwpxHref, readyHref);
  assert.match(failed.hwpxStatus, /synthetic renderer outage/);
  assert.equal(failed.hwpxStatusError, true);
  mock.restoreAll();
  mock.method(globalThis, "fetch", async () => Response.json({ ok: true,
    renders: [{ template: "meeting_public_kr_v3", variant: "main", exists: true, verified: true }] }));
  await wsOp().refreshHwpxStatus();
  const retried = wsStore().get();
  assert.equal(retried.hwpxStatusError, false);
  assert.ok(retried.hwpxHref);
  assert.match(retried.hwpxStatus, /준비됨/);
});

test("a failed HWPX status refresh with no ready download shows the cause instead of staying silent", async () => {
  wsStore().set({ sid: "demo-hwpx", currentVersion: 3, hwpxTemplate: "meeting_public_kr_v3",
    hwpxHref: null, hwpxStatus: "" });
  mock.method(globalThis, "fetch", async () => Response.json({ ok: false, error: "synthetic renderer outage" }, { status: 500 }));
  await wsOp().refreshHwpxStatus();
  const s = wsStore().get();
  assert.equal(s.hwpxHref, null);
  assert.match(s.hwpxStatus, /synthetic renderer outage/);
  assert.equal(s.hwpxStatusError, true);
});

test("a failed recovery-status refresh keeps transcript-low guidance and shows the cause", async () => {
  const line = "분량이 부족합니다. 그대로 작성하거나 다시 전사하세요.";
  wsStore().set({ sid: "meeting-low", currentVersion: 1,
    recovery: { phase: "transcript_low", action: "transcript_check", action_detail: line },
    recoveryLine: line, recoveryDetail: "", reviewResume: false, transcriptCheck: true });
  mock.method(globalThis, "fetch", async () => Response.json({ ok: false, error: "synthetic status outage" }, { status: 500 }));
  await wsOp().refreshRecoveryStatus();
  const kept = wsStore().get();
  assert.equal(kept.transcriptCheck, true);
  assert.equal(kept.recoveryLine, line);
  assert.equal(kept.reviewResume, false);
  assert.equal(kept.recovery?.action, "transcript_check");
  assert.ok(kept.recoveryDetail.length > 0);
  mock.restoreAll();
  mock.method(globalThis, "fetch", async () => Response.json({ phase: "transcript_low", action: "transcript_check", action_detail: line }));
  await wsOp().refreshRecoveryStatus();
  const back = wsStore().get();
  assert.equal(back.transcriptCheck, true);
  assert.equal(back.recoveryLine, line);
  assert.equal(back.recoveryDetail, "");
});

test("an older failed wiki read cannot replace the success of a newer retry", async () => {
  wsStore().set({ sid: "demo-status", currentVersion: 1 });
  let failOld!: () => void;
  let calls = 0;
  mock.method(globalThis, "fetch", async () => {
    if (++calls === 1) return new Promise<Response>((resolve) => { failOld = () => resolve(Response.json({ error: "old failure" }, { status: 500 })); });
    return Response.json({ version: 1, request: { request_id: "fresh", status: "done" } });
  });
  const old = wsOp().refreshWikiStatus();
  await wsOp().refreshWikiStatus();
  failOld(); await old;
  assert.equal(wsStore().get().wikiStatusError, false);
  assert.equal(wsStore().get().wikiRequestId, "fresh");
});

test("an older failed chat load cannot replace the success of a newer retry", async () => {
  wsStore().set({ sid: "demo-chat", visible: false, chatMessages: [], chatHint: "HINT-BEFORE", chatError: "" });
  let failOld!: () => void;
  let chatCalls = 0;
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/meetings/chat")) {
      if (++chatCalls === 1) return new Promise<Response>((resolve) => { failOld = () => resolve(Response.json({ ok: false, error: "DB 일시 오류" }, { status: 500 })); });
      return Response.json({ ok: true, messages: [{ id: "m-new", role: "agent", kind: "stage", text: "새 대화", ts: 2 }] });
    }
    if (u.pathname.endsWith("/meetings/session")) {
      return Response.json({ ok: true, session: { review_stage: "idle" } });
    }
    if (u.pathname.endsWith("/meetings/pending")) {
      return Response.json({ ok: true, job_id: null, questions: [] });
    }
    return Response.json({ ok: true });
  });
  const old = wsOp().refreshChat();
  await wsOp().refreshChat();
  failOld(); await old;
  assert.equal(wsStore().get().chatError, "");
  assert.equal(wsStore().get().chatMessages.length, 1);
  assert.equal(wsStore().get().chatMessages[0].id, "m-new");
});

test("an older successful chat load cannot clear a newer failure", async () => {
  wsStore().set({ sid: "demo-chat", visible: false, chatMessages: [], chatHint: "HINT-BEFORE", chatError: "" });
  let succeedOld!: () => void;
  let chatCalls = 0;
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/meetings/chat")) {
      if (++chatCalls === 1) {
        return new Promise<Response>((resolve) => {
          succeedOld = () => resolve(Response.json({ ok: true, messages: [{ id: "m-old", role: "agent", kind: "stage", text: "낡은 대화", ts: 1 }] }));
        });
      }
      return Response.json({ ok: false, error: "DB 일시 오류" }, { status: 500 });
    }
    if (u.pathname.endsWith("/meetings/session")) {
      return Response.json({ ok: true, session: { review_stage: "idle" } });
    }
    if (u.pathname.endsWith("/meetings/pending")) {
      return Response.json({ ok: true, job_id: null, questions: [] });
    }
    return Response.json({ ok: true });
  });
  const old = wsOp().refreshChat();
  await wsOp().refreshChat();
  assert.match(wsStore().get().chatError, /DB 일시 오류/);
  succeedOld(); await old;
  assert.match(wsStore().get().chatError, /DB 일시 오류/);
  assert.match(wsStore().get().chatHint, /불러오지 못했습니다/);
});
test("a failed conversation load surfaces the server reason with retry, and retry recovers", async () => {
  wsStore().set({ sid: "demo-chat", visible: false,
    chatMessages: [{ id: "m1", role: "agent", kind: "stage", text: "이전 대화", ts: 1 } as never],
    chatHint: "HINT-BEFORE", chatError: "" });
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/meetings/chat")) {
      return Response.json({ ok: false, error: "DB 일시 오류" }, { status: 500 });
    }
    if (u.pathname.endsWith("/meetings/pending")) {
      return Response.json({ ok: true, job_id: null, questions: [] });
    }
    return Response.json({ ok: true, session: null });
  });
  await wsOp().refreshChat();
  const failed = wsStore().get();
  assert.equal(failed.chatMessages.length, 1);
  assert.equal(failed.chatMessages[0].text, "이전 대화");
  assert.match(failed.chatError, /DB 일시 오류/);
  assert.match(failed.chatHint, /불러오지 못했습니다/);
  assert.match(failed.chatHint, /DB 일시 오류/);
  assert.match(failed.chatHint, /다시/);
  mock.restoreAll();
  mock.method(globalThis, "fetch", async (url: string) => {
    const u = new URL(String(url), "http://localhost");
    if (u.pathname.endsWith("/meetings/chat")) {
      return Response.json({ ok: true, messages: [{ id: "m2", role: "agent", kind: "stage", text: "새 대화", ts: 2 }] });
    }
    if (u.pathname.endsWith("/meetings/session")) {
      return Response.json({ ok: true, session: { review_stage: "idle" } });
    }
    return Response.json({ ok: true, job_id: null, questions: [] });
  });
  await wsOp().refreshChat();
  const recovered = wsStore().get();
  assert.equal(recovered.chatError, "");
  assert.equal(recovered.chatMessages.length, 1);
  assert.equal(recovered.chatMessages[0].id, "m2");
});

test("a server with no wiki connected shows no wiki status error", async () => {
  wsStore().set({ sid: "demo-nowiki", currentVersion: 1 });
  mock.method(globalThis, "fetch", async () => Response.json(
    { ok: false, block: "wiki-unconnected", error: "synthetic not connected" }, { status: 503 }));
  await wsOp().refreshWikiStatus();
  assert.equal(wsStore().get().wikiLine, "");
  assert.equal(wsStore().get().wikiStatusError, false);
});
