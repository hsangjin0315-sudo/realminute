import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { reg } from "../../registry.ts";
import { bindLocal, bindNote, noteStore, type NoteInfo } from "../note/note-store.ts";
import { EMPTY_LOCAL_INFO, clearLocalNote, writeLocalNote } from "../note/local-note.ts";
import { pastStore } from "../past/past-store.ts";
import { flowStore } from "./flow-store.ts";
import { applyStageToFloat, keepUploadFile, micErrorMessage, onFileChosen, newMeeting, pollJob, showUploadShortGate, startRecording, stopRecording, uploadAndMake } from "./flow.ts";
import { gapEvidenceBody } from "./flow.ts";
import { wsOp, wsStore } from "../workspace/workspace-store.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const initialPast = structuredClone(pastStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
async function typeLocal(info: Partial<NoteInfo>, blocks: { id: string; text: string }[] = []) {
  clearLocalNote();
  writeLocalNote({
    info: { ...EMPTY_LOCAL_INFO, ...info },
    blocks: blocks.map((b) => ({ ...b, clockTs: null, audioSec: null, source: "pre" as const, updatedTs: null })),
    sent: null,
  });
  noteStore.set({ mode: "meeting", sid: null, loaded: false });
  await bindLocal();
}

describe("independent meeting flows", () => {
  beforeEach(async () => {
    const { deviceNotices } = await import("./device-notices.ts");
    deviceNotices.set({ items: {} });
    flowStore.set(initialFlow);
    pastStore.set(structuredClone(initialPast));
    clearLocalNote();
    noteStore.set(structuredClone(initialNote));
    Object.assign(reg, originalReg);
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0), clearTimeout,
      setInterval: () => 0, clearInterval,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) },
    } });
    reg.past = {
      ...reg.past, refreshSessions: async () => {}, openDetail: mock.fn(async () => {}),
      openLocal: async () => { pastStore.set({ viewSid: null, localView: true }); },
    };
    let sid: string | null = "meeting-a";
    reg.wsPast = {
      sid: () => sid, bind: (next: string) => { sid = next; },
      reveal: mock.fn(), hide: mock.fn(), onStageChange: mock.fn(),
      refreshChat: async () => {}, refreshDoc: async () => {}, refreshWikiStatus: async () => {},
    };
  });
  afterEach(async () => {
    mock.restoreAll();
    Object.assign(reg, originalReg);
    await bindNote(null, []);
    clearLocalNote();
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("uploads B with its own memo while A waits, preserving A's questions", async () => {
    const calls: { path: string; body: Record<string, unknown> }[] = [];
    const pastStage = mock.method(reg.wsPast, "onStageChange");
    const a = { stage: "awaiting_answer", questions: [{ id: "q-a", question: "Which demo milestone?" }] };
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (init?.method === "POST" && typeof init.body === "string") calls.push({ path, body: JSON.parse(init.body) });
      const data = path.endsWith("/upload") ? { session_id: "meeting-b" }
        : path.endsWith("/transcribe") ? { job_id: "job-b" }
        : path.endsWith("/job") ? { job: { session_id: "meeting-b", stage: "awaiting_answer", result: {} } }
        : {};
      return Response.json({ ok: true, ...data });
    });
    flowStore.set({ recordingSid: "meeting-a", stage: a.stage, mode: "need-answer", jobActive: true, recStartDisabled: true });
    await typeLocal({ title: "Demo meeting B" }, [{ id: "memo-b", text: "B only: review the demo schedule." }]);
    const typed = structuredClone({ info: noteStore.get().info, blocks: noteStore.get().blocks });
    await newMeeting();
    assert.equal(flowStore.get().recordingSid, null);
    assert.equal(flowStore.get().recStartDisabled, false);
    assert.deepEqual({ info: noteStore.get().info, blocks: noteStore.get().blocks }, typed, "the note on screen is B's own");
    assert.equal(reg.wsPast.sid(), "meeting-a");
    onFileChosen(new File(["synthetic audio"], "meeting-b.wav", { type: "audio/wav" }));
    await uploadAndMake({ force_short: true });
    const stop = calls.find((c) => c.path.endsWith("/stop"))?.body;
    assert.equal(stop?.session_id, "meeting-b");
    assert.equal((stop?.memo_blocks as { text: string }[])[0].text, "B only: review the demo schedule.");
    assert.equal(calls.find((c) => c.path.endsWith("/transcribe"))?.body.session_id, "meeting-b");
    assert.equal(flowStore.get().recordingSid, "meeting-b");
    assert.equal(flowStore.get().mode, "need-answer");
    assert.equal(flowStore.get().fileName, null);
    assert.equal(flowStore.get().uploadDisabled, true);
    assert.equal(reg.wsPast.sid(), "meeting-a");
    assert.equal(pastStage.mock.callCount(), 0);
    assert.ok(calls.every((call) => call.body.session_id !== "meeting-a"));
    // 이 기기 노트에서 올렸으니 B의 진행은 B의 노트로 연다.
    const opened = (reg.past.openDetail as unknown as ReturnType<typeof mock.fn>).mock.calls.map((c) => c.arguments[0]);
    assert.ok(opened.length > 0 && opened.every((sid) => sid === "meeting-b"), "only B's note opens");
  });

  it("does not pull the screen to B when the user opened another meeting before B was accepted", async () => {
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/upload")) pastStore.set({ viewSid: "meeting-a", localView: false });
      const data = path.endsWith("/upload") ? { session_id: "meeting-b" }
        : path.endsWith("/transcribe") ? { job_id: "job-b" }
        : path.endsWith("/job") ? { job: { session_id: "meeting-b", stage: "awaiting_answer", result: {} } }
        : {};
      return Response.json({ ok: true, ...data });
    });
    await newMeeting();
    onFileChosen(new File(["synthetic audio"], "meeting-b.wav", { type: "audio/wav" }));
    await uploadAndMake({ force_short: true });
    assert.equal(flowStore.get().recordingSid, "meeting-b");
    assert.equal((reg.past.openDetail as unknown as ReturnType<typeof mock.fn>).mock.callCount(), 0);
  });

  it("re-saves only the field the stop did not save, so a teammate's memo is not overwritten", async () => {
    const calls: { path: string; body: Record<string, unknown> }[] = [];
    let stops = 0;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (init?.method === "POST" && typeof init.body === "string") calls.push({ path, body: JSON.parse(init.body) });
      if (path.endsWith("/stop") && ++stops === 1) {
        noteStore.set({ sid: "meeting-b", mode: "meeting", loaded: true, info: { ...noteStore.get().info, participantsText: "Demo Co: Jiho" } });
        return Response.json({ ok: true, warnings: ["참석자 형식이 올바르지 않아 저장하지 않았습니다."], warning_fields: ["participants_text"] });
      }
      const data = path.endsWith("/upload") ? { session_id: "meeting-b" }
        : path.endsWith("/transcribe") ? { job_id: "job-b" }
        : path.endsWith("/job") ? { job: { session_id: "meeting-b", stage: "awaiting_answer", result: {} } }
        : {};
      return Response.json({ ok: true, ...data });
    });
    await newMeeting();
    await typeLocal({ title: "Demo meeting B", participantsText: "Demo Co: Jiho" }, [{ id: "memo-b", text: "Device memo for B." }]);
    onFileChosen(new File(["synthetic audio"], "meeting-b.wav", { type: "audio/wav" }));
    await uploadAndMake({ force_short: true });
    assert.equal(flowStore.get().uploadLabel, "입력 다시 저장하고 만들기");
    assert.equal(calls.some((c) => c.path.endsWith("/transcribe")), false);
    await uploadAndMake({ force_short: true });
    const resave = calls.find((c) => c.path.endsWith("/memo"))?.body;
    assert.equal(resave?.session_id, "meeting-b");
    assert.ok("participants_text" in (resave ?? {}));
    assert.equal("memo_blocks" in (resave ?? {}), false);
    assert.equal(calls.find((c) => c.path.endsWith("/transcribe"))?.body.session_id, "meeting-b");
  });

  it("starts a new recording without answering A and leaves an active recording alone", async () => {
    const starts: Record<string, unknown>[] = [];
    mock.method(globalThis, "fetch", async (_url: string, init?: RequestInit) => {
      starts.push(JSON.parse(init?.body as string));
      return Response.json({ ok: true, session_id: "recording-b" });
    });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class {
      start() {}
    } });
    flowStore.set({ mode: "need-answer", stage: "awaiting_answer", recordingSid: "meeting-a", jobActive: true });
    await newMeeting();
    await typeLocal({ title: "Demo recording B" });
    await startRecording();
    assert.equal(starts[0].title, "Demo recording B");
    assert.equal(flowStore.get().recordingSid, "recording-b");
    assert.equal(flowStore.get().isRecording, true);
    const recording = { ...flowStore.get() };
    await newMeeting();
    assert.deepEqual(flowStore.get(), recording);
  });

  it("resumes A in the background while B owns the upload dock", async () => {
    const ops = wsOp();
    wsStore().set({ sid: "meeting-a", sending: null, chatDraft: "", chatMessages: [] });
    mock.method(ops, "refreshChat", async () => {});
    mock.method(ops, "refreshDoc", async () => {});
    mock.method(ops, "refreshInputMode", async () => {});
    mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
    const follow = mock.method(reg.flow, "pollJob", async () => {});
    flowStore.set({ recordingSid: "meeting-b", mode: "uploading", stage: "running", jobActive: true });
    const dock = { ...flowStore.get() };
    await ops.submitAnswer("job-a", [{ id: "q-a", answer: "Use the demo milestone." }]);
    assert.deepEqual(follow.mock.calls[0].arguments, ["job-a", true]);
    assert.deepEqual(flowStore.get(), dock);
  });

  it("a late answer response for A does not clear B's conversation or refresh B's document", async () => {
    const ops = wsOp();
    wsStore().set({ sid: "meeting-a", sending: null, chatDraft: "", chatMessages: [] });
    const refresh = mock.method(ops, "refreshDoc", async () => {});
    mock.method(ops, "refreshChat", async () => {});
    const follow = mock.method(reg.flow, "pollJob", async () => {});
    let respond!: (response: Response) => void;
    mock.method(globalThis, "fetch", () => new Promise<Response>((resolve) => { respond = resolve; }));
    const answer = ops.submitAnswer("job-a", [{ id: "q-a", answer: "Use the demo milestone." }]);
    wsStore().set({ sid: "meeting-b", sending: null, chatDraft: "B draft", lastFetchStage: "queued" });
    flowStore.set({ recordingSid: "meeting-b", mode: "uploading" });
    const conversation = { ...wsStore().get() };
    respond(Response.json({ ok: true }));
    await answer;
    assert.deepEqual(follow.mock.calls[0].arguments, ["job-a", true]);
    assert.deepEqual(wsStore().get(), conversation);
    assert.equal(refresh.mock.callCount(), 0);
  });

  it("reloads the open note document when its followed job completes", async () => {
    const ops = wsOp();
    wsStore().set({ sid: "meeting-a", lastFetchStage: "authoring", lastJobStage: "authoring" });
    const doc = mock.method(ops, "refreshDoc", async () => {});
    mock.method(ops, "refreshChat", async () => {});
    mock.method(ops, "refreshInputMode", async () => {});
    ops.onStageChange("review_pending");
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(doc.mock.callCount(), 1);
  });

  it("does not reload the document while the followed job is still working", async () => {
    const ops = wsOp();
    wsStore().set({ sid: "meeting-a", lastFetchStage: "authoring", lastJobStage: "queued" });
    const doc = mock.method(ops, "refreshDoc", async () => {});
    mock.method(ops, "refreshChat", async () => {});
    mock.method(ops, "refreshInputMode", async () => {});
    ops.onStageChange("authoring");
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(doc.mock.callCount(), 0);
  });

  it("loads the finished minutes into the open note when polling sees review_pending", async () => {
    let sid: string | null = "meeting-a";
    const doc = mock.fn(async () => {});
    reg.wsPast = {
      sid: () => sid, bind: (next: string) => { sid = next; },
      reveal: mock.fn(), hide: mock.fn(), onStageChange: mock.fn(),
      refreshChat: async () => {}, refreshDoc: doc, refreshWikiStatus: async () => {},
    };
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/job")) {
        return Response.json({ ok: true, job: { session_id: "meeting-a", stage: "review_pending", result: { minutes_version: 1 } } });
      }
      return Response.json({ ok: true });
    });
    flowStore.set({ isRecording: false, recordingSid: "meeting-a" });
    await pollJob("job-done-a");
    assert.equal(doc.mock.callCount(), 1);
  });

  it("keeps the selected meeting when a different job finishes", async () => {
    let sid: string | null = "meeting-b";
    const doc = mock.fn(async () => {});
    reg.wsPast = {
      sid: () => sid, bind: (next: string) => { sid = next; },
      reveal: mock.fn(), hide: mock.fn(), onStageChange: mock.fn(),
      refreshChat: async () => {}, refreshDoc: doc, refreshWikiStatus: async () => {},
    };
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/job")) {
        return Response.json({ ok: true, job: { session_id: "meeting-a", stage: "review_pending", result: { minutes_version: 1 } } });
      }
      return Response.json({ ok: true });
    });
    flowStore.set({ isRecording: false, recordingSid: "meeting-a" });
    await pollJob("job-done-other");
    assert.equal(doc.mock.callCount(), 0);
    assert.equal((reg.wsPast.onStageChange as unknown as ReturnType<typeof mock.fn>).mock.callCount(), 0);
  });

  it("discards a late minutes response after the user opens another meeting", async () => {
    const ops = wsOp();
    wsStore().set({
      sid: "meeting-a", currentVariant: "main", docHtml: "", docRaw: "",
      currentVersion: null, versionIndex: null, mdHref: "#",
    });
    let releaseHtml!: (value: Response) => void;
    const htmlGate = new Promise<Response>((resolve) => { releaseHtml = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/minutes/html")) {
        if (u.searchParams.get("session_id") === "meeting-a") return htmlGate;
        return Response.json({ html: "<p>B minutes</p>", version: 7 });
      }
      if (u.pathname.endsWith("/minutes/versions")) return Response.json({ index: null, confirmed: null });
      if (u.pathname.endsWith("/minutes")) return Response.json({ minutes: "B raw", version: 7 });
      if (u.pathname.endsWith("/session")) {
        return Response.json({ session: { session_id: "x", title: "Demo" } });
      }
      return Response.json({ ok: true });
    });
    const pending = ops.refreshDoc("current", "main");
    // A가 끝나 A가 열려 있을 때 새로고침을 시작하고, 응답이 오기 전에 B를 열었다.
    wsStore().set({ sid: "meeting-b", docHtml: "", docRaw: "", currentVersion: null });
    releaseHtml(Response.json({ html: "<p>A minutes</p>", version: 1 }));
    await pending;
    await new Promise((r) => setTimeout(r, 0));
    const st = wsStore().get();
    assert.equal(st.sid, "meeting-b");
    assert.ok(!String(st.docHtml).includes("A minutes"), "stale A document must not overwrite B");
    assert.notEqual(st.currentVersion, 1);
  });

  it("discards late version metadata after the user opens another meeting", async () => {
    const ops = wsOp();
    wsStore().set({
      sid: "meeting-a", currentVariant: "main", docHtml: "", docRaw: "",
      currentVersion: null, versionIndex: null, mdHref: "#",
    });
    let releaseVersions!: (value: Response) => void;
    const versionsGate = new Promise<Response>((resolve) => { releaseVersions = resolve; });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url, "http://localhost");
      const sid = u.searchParams.get("session_id") ?? u.searchParams.get("id");
      if (u.pathname.endsWith("/minutes/html")) {
        return Response.json({ html: `<p>${sid} minutes</p>`, version: sid === "meeting-a" ? 1 : 7 });
      }
      if (u.pathname.endsWith("/minutes/versions")) {
        if (sid === "meeting-a") return versionsGate;
        return Response.json({ index: { versions: [{ version: 7 }] }, confirmed: null });
      }
      if (u.pathname.endsWith("/minutes")) {
        return Response.json({ minutes: `${sid} raw`, version: sid === "meeting-a" ? 1 : 7 });
      }
      if (u.pathname.endsWith("/session")) {
        return Response.json({ session: { session_id: sid, title: "Demo" } });
      }
      return Response.json({ ok: true });
    });
    const pending = ops.refreshDoc("current", "main");
    await new Promise((r) => setTimeout(r, 0));
    // A 문서까지는 A가 열려 있을 때 읽고, 판본 목록이 오기 전에 B를 열었다.
    wsStore().set({
      sid: "meeting-b", docHtml: "", docRaw: "", currentVersion: null,
      versionIndex: null, mdHref: "#",
    });
    releaseVersions(Response.json({ index: { versions: [{ version: 1 }] }, confirmed: null }));
    await pending;
    await new Promise((r) => setTimeout(r, 0));
    const st = wsStore().get();
    assert.equal(st.sid, "meeting-b");
    assert.equal(st.versionIndex, null);
    assert.equal(st.mdHref, "#");
  });

  it("loads the finished document when the meeting stays open", async () => {
    const ops = wsOp();
    wsStore().set({
      sid: "meeting-a", currentVariant: "main", docHtml: "", docRaw: "",
      currentVersion: null, versionIndex: null, mdHref: "#",
    });
    mock.method(globalThis, "fetch", async (url: string) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname.endsWith("/minutes/html")) return Response.json({ html: "<p>A minutes</p>", version: 1 });
      if (u.pathname.endsWith("/minutes/versions")) {
        return Response.json({ index: { versions: [{ version: 1 }] }, confirmed: null });
      }
      if (u.pathname.endsWith("/minutes")) return Response.json({ minutes: "A raw", version: 1 });
      if (u.pathname.endsWith("/session")) {
        return Response.json({ session: { session_id: "meeting-a", title: "Demo" } });
      }
      return Response.json({ ok: true });
    });
    await ops.refreshDoc("current", "main");
    const st = wsStore().get();
    assert.ok(String(st.docHtml).includes("A minutes"));
    assert.equal(st.currentVersion, 1);
    assert.ok(String(st.mdHref).includes("meeting-a"));
  });

  it("maps microphone failures to Korean without the raw browser text", () => {
    const named = (name: string) => Object.assign(new Error("Requested device not found"), { name });
    assert.equal(
      micErrorMessage(named("NotFoundError")),
      "마이크를 찾지 못했습니다. 마이크를 연결한 뒤 다시 누르세요. 메모는 그대로 보관됩니다.",
    );
    assert.equal(
      micErrorMessage(named("OverconstrainedError")),
      "마이크를 찾지 못했습니다. 마이크를 연결한 뒤 다시 누르세요. 메모는 그대로 보관됩니다.",
    );
    assert.equal(
      micErrorMessage(named("NotAllowedError")),
      "마이크 사용이 허용되지 않았습니다. 브라우저 주소창의 권한 설정에서 마이크를 허용하세요. 메모는 그대로 보관됩니다.",
    );
    assert.equal(
      micErrorMessage(named("SecurityError")),
      "마이크 사용이 허용되지 않았습니다. 브라우저 주소창의 권한 설정에서 마이크를 허용하세요. 메모는 그대로 보관됩니다.",
    );
    assert.equal(
      micErrorMessage(named("NotReadableError")),
      "마이크를 열지 못했습니다. 줌·팀즈 같은 다른 프로그램이 마이크를 쓰고 있거나 윈도우 마이크 권한이 꺼져 있을 수 있습니다. 확인한 뒤 다시 누르세요. 메모는 그대로 보관됩니다.",
    );
    assert.equal(
      micErrorMessage(named("AbortError")),
      "마이크를 열지 못했습니다. 줌·팀즈 같은 다른 프로그램이 마이크를 쓰고 있거나 윈도우 마이크 권한이 꺼져 있을 수 있습니다. 확인한 뒤 다시 누르세요. 메모는 그대로 보관됩니다.",
    );
    const bySystem = Object.assign(new Error("Permission denied by system"), { name: "NotAllowedError" });
    assert.match(micErrorMessage(bySystem), /윈도우가 이 브라우저의 마이크 사용을 막았습니다/);
    assert.equal(micErrorMessage(new Error("weird")), "마이크를 쓸 수 없습니다. 브라우저와 윈도우의 마이크 권한을 확인한 뒤 다시 누르세요. 메모는 그대로 보관됩니다.");
    assert.doesNotMatch(micErrorMessage(named("NotFoundError")), /Requested device not found/);
  });

  it("shows the mapped Korean dock text when no microphone is found", async () => {
    const { attachStore } = await import("./flow.ts");
    attachStore.set({ items: [] });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      ...(globalThis.window as object), confirm: () => true,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true,
      mediaDevices: { getUserMedia: async () => { throw Object.assign(new Error("Requested device not found"), { name: "NotFoundError" }); } },
    } });
    await startRecording();
    assert.equal(flowStore.get().mode, "error");
    assert.equal(
      flowStore.get().stateText,
      "마이크를 찾지 못했습니다. 마이크를 연결한 뒤 다시 누르세요. 메모는 그대로 보관됩니다.",
    );
    assert.doesNotMatch(flowStore.get().stateText, /Requested device not found/);
  });

  it("names the real upload button and the file in the file-ready notice", () => {
    onFileChosen(new File(["synthetic audio"], "meeting-b.wav", { type: "audio/wav" }));
    assert.equal(flowStore.get().mode, "file-ready");
    assert.equal(
      flowStore.get().stateText,
      "선택됨: meeting-b.wav — 「회의록 만들기」를 누르면 시작합니다.",
    );
  });

  it("keeps file wording on the upload short-gate keep path", () => {
    showUploadShortGate(5);
    assert.equal(flowStore.get().shortOrigin, "upload");
    keepUploadFile();
    assert.equal(flowStore.get().mode, "file-ready");
    assert.equal(
      flowStore.get().stateText,
      "파일을 선택해 두었습니다. 준비되면 「회의록 만들기」를 누르세요.",
    );
  });

  it("uses file wording only for the upload short-gate dock labels", () => {
    const dockSrc = readFileSync(join(import.meta.dirname, "RecorderDock.tsx"), "utf8");
    for (const label of ["짧은 파일 확인", "나중에 만들기", "선택 취소"]) assert.ok(dockSrc.includes(label), label);
    for (const label of ["짧은 녹음 확인", "녹음만 보관", "삭제"]) assert.ok(dockSrc.includes(label), label);
  });

  it("unknown stage shows Korean-only dock text without the raw code", () => {
    applyStageToFloat("mystery_stage_xyz", {});
    const text = flowStore.get().stateText;
    assert.equal(text, "진행 중입니다.");
    assert.ok(!text.includes("mystery_stage_xyz"));
    assert.ok(!/[A-Za-z_]/.test(text));
  });

  it("failed job dock shows Korean stage text without the raw code", async () => {
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true, job: { session_id: "meeting-a", stage: "failed", result: {} } });
    });
    flowStore.set({ isRecording: false, recordingSid: "meeting-a" });
    await pollJob("job-failed-ko");
    const text = flowStore.get().stateText;
    assert.equal(text, "문제 발생: 작업이 끝나지 못했습니다. 목록에서 이 회의를 열어 다시 시도하세요.");
    assert.ok(!text.includes("failed"));
    assert.ok(!/[A-Za-z_]/.test(text));
  });

  it("stops the active recorder when the server auto-stops the session", async () => {
    const { attachStore } = await import("./flow.ts");
    attachStore.set({ items: [] });
    const paths: string[] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      paths.push(path);
      if (path.endsWith("/chunk")) {
        return Response.json({ ok: true, bytes_written: 16, chunks_received: 1, auto_stopped: true });
      }
      if (path.endsWith("/stop")) {
        return Response.json({ ok: true });
      }
      if (path.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
      if (path.endsWith("/start")) return Response.json({ ok: true, session_id: "recording-auto" });
      return Response.json({ ok: true });
    });
    const box: { rec: {
      ondataavailable: ((evt: { data: Blob }) => void) | null;
      onstop: (() => void) | null;
      state: string; stop: () => void;
    } | null } = { rec: null };
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class {
      state = "recording";
      ondataavailable: ((evt: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      constructor() { box.rec = this; }
      start() {}
      stop() { this.state = "inactive"; this.onstop?.(); }
    } });
    await startRecording();
    assert.equal(flowStore.get().recordingSid, "recording-auto");
    assert.equal(flowStore.get().isRecording, true);
    flowStore.set({ elapsedSec: 120 });
    box.rec?.ondataavailable?.({ data: new Blob(["synthetic chunk"]) });
    for (let i = 0; i < 200 && flowStore.get().isRecording; i++) {
      await new Promise((r) => setTimeout(r, 10));
    }
    assert.equal(flowStore.get().isRecording, false);
    assert.ok(paths.some((p) => p.endsWith("/stop")), "auto-stop must run the normal client finalization");
    assert.equal(paths.filter((p) => p.endsWith("/transcribe")).length, 0);
    assert.match(flowStore.get().stateText, /녹음을 저장했습니다.*목록에서/);
  });

  it("warns and freezes the timer when chunks stop while the clock advances", async () => {
    const { attachStore, CHUNK_STALL_TEXT, tickTimer } = await import("./flow.ts");
    attachStore.set({ items: [] });
    const stops: Record<string, unknown>[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/stop")) {
        stops.push(JSON.parse(init?.body as string));
        return Response.json({ ok: true });
      }
      if (path.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
      if (path.endsWith("/start")) return Response.json({ ok: true, session_id: "recording-stall" });
      return Response.json({ ok: true });
    });
    const box: { rec: {
      ondataavailable: ((evt: { data: Blob }) => void) | null;
      onstop: (() => void) | null;
      state: string; stop: () => void;
    } | null } = { rec: null };
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class {
      state = "recording";
      ondataavailable: ((evt: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      constructor() { box.rec = this; }
      start() {}
      stop() { this.state = "inactive"; this.onstop?.(); }
    } });
    const realNow = Date.now;
    let now = 1700000000000;
    Date.now = () => now;
    try {
      await startRecording();
      assert.equal(flowStore.get().isRecording, true);
      assert.equal(flowStore.get().stateText, "녹음 중");
      box.rec?.ondataavailable?.({ data: new Blob(["synthetic chunk 0"]) });
      box.rec?.ondataavailable?.({ data: new Blob(["synthetic chunk 1"]) });
      now += 1000;
      tickTimer(now);
      assert.equal(flowStore.get().stateText, "녹음 중");
      const running = flowStore.get().elapsedSec;
      assert.ok(running >= 1 && running < 3, `expected a running wall-clock timer, got ${running}`);
      // Chunks stop but the clock keeps advancing: warn in plain words and freeze the timer.
      now += 5000;
      tickTimer(now);
      assert.equal(flowStore.get().stateText, CHUNK_STALL_TEXT);
      assert.ok(!flowStore.get().stateText.includes("녹음 중"));
      // Silence beyond the 3s stall threshold is not counted, so the display freezes (wall 6s, 3s of silence).
      assert.equal(flowStore.get().elapsedSec, 3);
      now += 1000;
      tickTimer(now);
      assert.equal(flowStore.get().elapsedSec, 3, "the display stays frozen while stalled");
      // New audio clears the warning and restarts the wall-clock timer.
      box.rec?.ondataavailable?.({ data: new Blob(["synthetic chunk 2"]) });
      tickTimer(now);
      assert.equal(flowStore.get().stateText, "녹음 중");
      // Stall again, then stop: the reported duration is the audio produced, not the wall clock.
      now += 5000;
      tickTimer(now);
      assert.equal(flowStore.get().stateText, CHUNK_STALL_TEXT);
      assert.equal(flowStore.get().elapsedSec, 6);
      await stopRecording();
      assert.ok(stops.length >= 1, "stop must be sent");
      const body = stops[0];
      assert.equal(body.chunk_produced, 3);
      assert.equal(body.duration_seconds, 6);
    } finally {
      Date.now = realNow;
    }
  });

  it("finishes a recording after an audio-damaged chunk and keeps the damage notice", async () => {
    const damage = "녹음 파일 일부가 손상되었습니다. 기존 음성까지만 저장됩니다.";
    const paths: string[] = [];
    mock.method(globalThis, "fetch", async (url: string) => {
      const path = new URL(url, "http://localhost").pathname;
      paths.push(path);
      if (path.endsWith("/chunk")) {
        return Response.json({ ok: false, block: "audio-damaged", error: damage }, { status: 409 });
      }
      if (path.endsWith("/stop")) {
        return Response.json({ ok: true, session: { session_id: "recording-d" }, warnings: [damage], audio_damaged: damage });
      }
      if (path.endsWith("/transcribe")) return Response.json({ ok: true, done: true });
      if (path.endsWith("/start")) return Response.json({ ok: true, session_id: "recording-d" });
      return Response.json({ ok: true });
    });
    const box: { rec: {
      ondataavailable: ((evt: { data: Blob }) => void) | null;
      onstop: (() => void) | null;
      state: string; stop: () => void;
    } | null } = { rec: null };
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class {
      state = "recording";
      ondataavailable: ((evt: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      constructor() { box.rec = this; }
      start() {}
      stop() { this.state = "inactive"; this.onstop?.(); }
    } });
    await startRecording();
    assert.equal(flowStore.get().recordingSid, "recording-d");
    box.rec?.ondataavailable?.({ data: new Blob(["synthetic chunk"]) });
    flowStore.set({ elapsedSec: 120 });
    await stopRecording(true);
    assert.ok(paths.some((p) => p.endsWith("/stop")), "stop must be sent despite the damaged chunk");
    assert.ok(paths.some((p) => p.endsWith("/transcribe")), "completion must continue with the surviving audio");
    assert.equal(flowStore.get().mode, "done");
  });

  it("publishing seeds and advances list/header polling with an active live connection", async () => {
    const { pastStore, isLive } = await import("../past/past-store.ts");
    const { liveStore } = await import("../../lib/live.ts");
    const { describeSession } = await import("../../lib/policy.ts");
    const initialPast = pastStore.get();
    const initialWorkspace = wsStore().get();
    const initialLink = liveStore.get().link;
    const documentDescriptor = Object.getOwnPropertyDescriptor(globalThis, "document");
    const timers: { callback: () => void; delay: number }[] = [];
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      ...(globalThis.window as object),
      setTimeout: (callback: () => void, delay: number) => {
        timers.push({ callback, delay });
        return timers.length;
      },
    } });
    Object.defineProperty(globalThis, "document", { configurable: true, value: { visibilityState: "visible" } });
    const row = {
      session_id: "meeting-publish-q", status: "completed", transcribe_status: "completed",
      review_stage: "review_pending", minutes_current_version: 1, duration_seconds: 120,
    };
    pastStore.set({ sessions: [{ ...row }], selected: { ...row }, total: 1, viewSid: row.session_id });
    wsStore().set({ sid: row.session_id, currentVersion: 1, recovery: null });
    liveStore.set({ link: "up" });
    const ops = wsOp();
    mock.method(ops, "refreshRecoveryStatus", async () => {});
    const states = [
      { status: "pending", queue: { lane: "publish", position: 2, depth: 2, ahead: 2, running: true } },
      { status: "pending", queue: { lane: "publish", position: 1, depth: 1, ahead: 1, running: true } },
      { status: "running", queue: { lane: "publish", position: 0, depth: 0, ahead: 0, running: true } },
      { status: "done", queue: null },
    ];
    let statusReads = 0;
    let sessionReads = 0;
    const submissions: Record<string, unknown>[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const path = new URL(url, "http://localhost").pathname;
      if (path.endsWith("/wiki/request")) {
        submissions.push(JSON.parse(init?.body as string));
        return Response.json({ ok: true, request: { request_id: "publish-q", status: "pending" } });
      }
      if (path.endsWith("/wiki/status")) {
        const state = states[Math.min(statusReads++, states.length - 1)];
        return Response.json({ ok: true, version: 1, queue: state.queue,
          request: { request_id: "publish-q", status: state.status, version: 1 } });
      }
      if (path.endsWith("/session")) {
        sessionReads += 1;
        return Response.json({ ok: true, session: { ...row, queue: states[Math.max(0, statusReads - 1)].queue } });
      }
      throw new Error(`Unexpected request: ${path}`);
    });
    const flush = () => new Promise<void>((resolve) => setImmediate(resolve));
    const tick = async (delay: number) => {
      const index = timers.findIndex((timer) => timer.delay === delay);
      assert.ok(index >= 0, `Expected a ${delay}ms poll`);
      timers.splice(index, 1)[0].callback();
      await flush();
    };
    const assertPosition = (position: number) => {
      const st = pastStore.get();
      assert.equal(st.sessions[0].queue?.position, position);
      assert.equal(st.selected?.queue?.position, position);
      for (const session of [st.sessions[0], st.selected]) {
        assert.equal(session?.status, row.status);
        assert.equal(session?.transcribe_status, row.transcribe_status);
        assert.equal(session?.review_stage, row.review_stage);
      }
    };
    try {
      assert.equal(isLive(pastStore.get().sessions[0]), false);
      await ops.onWikiReflect();
      assert.deepEqual(submissions, [{ session_id: row.session_id, version: 1 }]);
      assertPosition(2);
      assert.equal(isLive(pastStore.get().sessions[0]), true);
      assert.match(describeSession(pastStore.get().selected), /대기 2번째 · 앞: 반영 2건/);
      assert.match(wsStore().get().wikiLine, /대기 2번째/);
      await tick(5000);
      assert.equal(sessionReads, 1, "Queue merge must start session polling even with the live link up");
      assert.equal(liveStore.get().link, "up");
      await tick(3000);
      assertPosition(1);
      assert.match(describeSession(pastStore.get().selected), /대기 1번째 · 앞: 반영 1건/);
      assert.match(wsStore().get().wikiLine, /대기 1번째/);
      await tick(3000);
      assertPosition(0);
      assert.doesNotMatch(wsStore().get().wikiLine, /대기 \d번째/);
      await tick(3000);
      assert.equal(pastStore.get().sessions[0].queue, null);
      assert.equal(pastStore.get().selected?.queue, null);
      assert.equal(isLive(pastStore.get().sessions[0]), false);
      assert.equal(timers.some((timer) => timer.delay === 3000), false);
      assert.doesNotMatch(wsStore().get().wikiLine, /대기 \d번째/);
    } finally {
      pastStore.set({ sessions: [], selected: null });
      // Let the pending live tick clear its module timer without scheduling
      // another one, so this controlled clock cannot affect later tests.
      for (const timer of timers.splice(0)) if (timer.delay === 5000) timer.callback();
      await flush();
      pastStore.set(initialPast);
      wsStore().set(initialWorkspace);
      liveStore.set({ link: initialLink });
      if (documentDescriptor) Object.defineProperty(globalThis, "document", documentDescriptor);
      else Reflect.deleteProperty(globalThis, "document");
    }
  });

  for (const target of [
    { sid: "meeting-wiki-b", version: 2, label: "another meeting and version" },
    { sid: "meeting-wiki-b", version: 1, label: "another meeting at the same version" },
    { sid: "meeting-wiki-a", version: 2, label: "another version of the same meeting" },
  ]) for (const phase of ["delay", "response"]) {
    it(`wiki polling preserves ${target.label} when navigation happens during its ${phase}`, async () => {
      const { pastStore } = await import("../past/past-store.ts");
      const initialPast = pastStore.get();
      const initialWorkspace = wsStore().get();
      const timers: { callback: () => void; delay: number }[] = [];
      Object.defineProperty(globalThis, "window", { configurable: true, value: {
        ...(globalThis.window as object),
        setTimeout: (callback: () => void, delay: number) => {
          timers.push({ callback, delay });
          return timers.length;
        },
      } });
      const sourceSid = "meeting-wiki-a";
      const source = { session_id: sourceSid, status: "completed", minutes_current_version: 1 };
      const destination = { session_id: target.sid, status: "completed", minutes_current_version: target.version };
      pastStore.set({ sessions: [source], selected: source });
      wsStore().set({ sid: sourceSid, currentVersion: 1, recovery: null });
      const ops = wsOp();
      mock.method(ops, "refreshRecoveryStatus", async () => {});
      let releaseResponse!: (response: Response) => void;
      const response = new Promise<Response>((resolve) => { releaseResponse = resolve; });
      let startPoll!: () => void;
      const pollStarted = new Promise<void>((resolve) => { startPoll = resolve; });
      const reads: string[] = [];
      mock.method(globalThis, "fetch", async (url: string) => {
        const u = new URL(url, "http://localhost");
        if (u.pathname.endsWith("/wiki/request")) {
          return Response.json({ ok: true, request: { request_id: "publish-a", status: "pending" } });
        }
        assert.ok(u.pathname.endsWith("/wiki/status"), `Unexpected request: ${u.pathname}`);
        const sid = u.searchParams.get("session_id");
        const version = u.searchParams.get("version");
        reads.push(`${sid}:${version}`);
        if (sid === sourceSid && version === "1") {
          if (reads.length === 1) {
            return Response.json({ ok: true, version: 1, queue: null,
              request: { request_id: "publish-a", status: "pending", version: 1 } });
          }
          startPoll();
          return response;
        }
        return Response.json({ ok: true, version: target.version, queue: null,
          request: { request_id: "publish-destination", status: "done", version: target.version,
            wiki_url: "https://wiki.example/demo-destination" } });
      });
      const flush = () => new Promise<void>((resolve) => setImmediate(resolve));
      const tick = () => {
        const index = timers.findIndex((timer) => timer.delay === 3000);
        assert.ok(index >= 0, "Expected the originating wiki poll delay");
        timers.splice(index, 1)[0].callback();
      };
      try {
        await ops.onWikiReflect();
        if (phase === "response") {
          tick();
          await pollStarted;
        }
        // Load the destination's actual wiki state before the old response arrives.
        pastStore.set({ sessions: [destination], selected: destination });
        wsStore().set({ sid: target.sid, currentVersion: target.version });
        await ops.refreshWikiStatus();
        const expectedWorkspace = structuredClone(wsStore().get());
        const expectedSession = structuredClone(pastStore.get().selected);
        assert.equal(expectedWorkspace.wikiRequestId, "publish-destination");
        assert.equal(expectedWorkspace.wikiUrl, "https://wiki.example/demo-destination");
        if (phase === "delay") tick();
        else releaseResponse(Response.json({ ok: true, version: 1,
          request: { request_id: "publish-a", status: "pending", version: 1 },
          queue: { lane: "publish", position: 2, depth: 2, ahead: 2, running: true } }));
        await flush();
        assert.deepEqual(wsStore().get(), expectedWorkspace, "Old polling must preserve the destination's wiki state");
        assert.deepEqual(pastStore.get().selected, expectedSession, "Old polling must preserve the destination's header queue");
        assert.deepEqual(reads, phase === "response"
          ? [`${sourceSid}:1`, `${sourceSid}:1`, `${target.sid}:${target.version}`]
          : [`${sourceSid}:1`, `${target.sid}:${target.version}`]);
        assert.equal(timers.some((timer) => timer.delay === 3000), false, "A stale poll must stop");
      } finally {
        releaseResponse(Response.json({ ok: true }));
        wsStore().set({ sid: null });
        pastStore.set({ sessions: [], selected: null });
        for (const timer of timers.splice(0)) timer.callback();
        await flush();
        pastStore.set(initialPast);
        wsStore().set(initialWorkspace);
      }
    });
  }

  it("keeps following authoring queue waits after transcription has completed", async () => {
    const { pastStore } = await import("../past/past-store.ts");
    const initialPast = pastStore.get();
    const row = { session_id: "meeting-handoff-q", status: "completed", transcribe_status: "completed" };
    pastStore.set({ sessions: [{ ...row }], selected: { ...row }, total: 1 });
    reg.wsPast.bind(row.session_id);
    const observed: { stage: string; position: number | null | undefined; text: string }[] = [];
    mock.method(reg.wsPast, "onStageChange", (stage: string) => {
      const st = pastStore.get();
      assert.equal(st.sessions[0].queue?.position, st.selected?.queue?.position);
      assert.equal(st.selected?.transcribe_status, "completed");
      observed.push({ stage, position: st.selected?.queue?.position, text: flowStore.get().stageText });
    });
    const stages = ["queued", "queued", "authoring", "review_pending"];
    const positions = [2, 1, 0, 0];
    let calls = 0;
    mock.method(globalThis, "fetch", async (url: string) => {
      assert.equal(new URL(url, "http://localhost").pathname, "/api/meetings/job");
      const index = calls++;
      assert.ok(index < stages.length, "Polling continued beyond completion");
      return Response.json({ ok: true, job: {
        session_id: row.session_id, stage: stages[index], queue_lane: "author",
        queue_position: positions[index], queue_running: true, result: {},
      } });
    });
    try {
      flowStore.set({ isRecording: false, recordingSid: row.session_id, jobActive: true });
      await pollJob("job-author-handoff-q");
      assert.equal(calls, 4);
      assert.deepEqual(observed.map((item) => item.stage), stages);
      assert.deepEqual(observed.map((item) => item.position), positions);
      assert.match(observed[0].text, /대기 2번째 · 앞: 작성 2건/);
      assert.match(observed[1].text, /대기 1번째 · 앞: 작성 1건/);
      assert.equal(flowStore.get().jobActive, false);
    } finally {
      pastStore.set(initialPast);
    }
  });

  it("queued job polling merges queue position into list row and selected header", async () => {
    const { pastStore } = await import("../past/past-store.ts");
    const row = { session_id: "meeting-q", status: "completed", duration_seconds: 120 };
    pastStore.set({ sessions: [{ ...row }], selected: { ...row }, total: 1 });
    try {
      let calls = 0;
      mock.method(globalThis, "fetch", async (url: string) => {
        const path = new URL(url, "http://localhost").pathname;
        if (path.endsWith("/job")) {
          calls += 1;
          if (calls === 1) {
            return Response.json({ ok: true, job: {
              session_id: "meeting-q", stage: "queued",
              queue_lane: "author", queue_position: 2, queue_depth: 2, queue_running: true,
            } });
          }
          return Response.json({ ok: true, job: { session_id: "meeting-q", stage: "review_pending", result: {} } });
        }
        return Response.json({ ok: true });
      });
      flowStore.set({ isRecording: false, recordingSid: "meeting-q" });
      await pollJob("job-queue-q");
      const st = pastStore.get();
      assert.equal(st.sessions[0].queue?.position, 2);
      assert.equal(st.selected?.queue?.position, 2);
      assert.equal(st.selected?.review_stage, undefined);
    } finally {
      pastStore.set({ sessions: [], selected: null, total: 0 });
    }
  });
  for (const failed of [false, true]) it(`retains the original cloud upload until handoff (failed=${failed})`, async () => {
    const { outbox } = await import("../../lib/outbox.ts");
    const { forgetIntake } = await import("../../lib/intake.ts");
    const { clearNotice, deviceNotices, noticeView } = await import("./device-notices.ts");
    const jobs = new Map<string, import("../../lib/outbox.ts").OutJob>();
    mock.method(outbox, "putJob", async (j: import("../../lib/outbox.ts").OutJob) => { jobs.set(j.key, j); return undefined; });
    mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); return undefined; });
    forgetIntake();
    localStorage.setItem("realminute-intake", JSON.stringify({ url: "https://intake.example", key: "test-key", expiresAt: Date.now() / 1000 + 86400, record: true }));
    let sealed = false;
    let release!: () => void;
    let waiting!: () => void;
    const started = new Promise<void>((resolve) => { waiting = resolve; });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.origin !== "https://intake.example") throw new TypeError("Synthetic offline server");
      if (init?.method === "POST") { sealed = true; return Response.json({ ok: true }); }
      if (init?.method === "PUT") return Response.json({ ok: true });
      if (!sealed) return Response.json({ ok: true, parts: [], sealed: false });
      waiting();
      return new Promise<Response>((resolve) => { release = () => resolve(Response.json(failed
        ? { ok: true, failure: "Synthetic intake failure" }
        : { ok: true, done: true, session_id: "demo-cloud-upload" })); });
    });
    onFileChosen(new File(["synthetic audio"], "cloud-demo.wav", { type: "audio/wav" }));
    const upload = uploadAndMake({ force_short: true });
    const { logoutHandler } = await import("../../lib/logout.ts");
    const flow = await import("./flow.ts");
    const attempt = async () => {
      let sent = false;
      await logoutHandler({
        safeToLeave: async () => jobs.size === 0,
        work: () => ({ recording: false, pending: flow.logoutBlocked() }),
        warn: () => {}, cover: () => {}, send: () => { sent = true; },
      })();
      return sent;
    };
    await started;
    assert.equal(jobs.size, 1);
    assert.equal([...jobs.values()][0].file!.size, 15);
    assert.equal(Object.values(deviceNotices.get().items)[0].state.kind, "cloud-wait");
    assert.equal(flow.logoutBlocked(), true);
    const during = await attempt();
    release();
    await upload;
    assert.equal(during, false, "cannot sign out before handoff");
    if (!failed) assert.equal(await attempt(), true, "successful handoff permits sign-out");
    assert.equal(jobs.size, failed ? 1 : 0);
    if (failed) {
      const [n] = Object.values(deviceNotices.get().items);
      assert.match(noticeView(n).body, /Synthetic intake failure/);
      assert.ok(noticeView(n).actions.includes("retry"));
      assert.ok(noticeView(n).actions.includes("save"), "the kept original can be saved as a file");
      assert.equal(await attempt(), false);
      mock.method(outbox, "jobs", async () => [...jobs.values()]);
      const { confirmStore } = await import("../../lib/confirm.ts");
      const discard = flow.noticeAction(n.key, "discard");
      await new Promise((resolve) => setTimeout(resolve, 0));
      assert.ok(confirmStore.get().ask);
      confirmStore.get().ask!.resolve(true);
      await discard;
      assert.equal(jobs.size, 0);
      assert.equal(await attempt(), true);
    }
    for (const key of Object.keys(deviceNotices.get().items)) clearNotice(key);
    forgetIntake();
  });

  it("cloud recording with attachments waits for the backend stop and retries recording-open", async () => {
    const { attachStore } = await import("./flow.ts");
    const { forgetIntake } = await import("../../lib/intake.ts");
    attachStore.set({ items: [] });
    localStorage.setItem("realminute-intake", JSON.stringify({
      url: "https://intake.example", key: "test-key",
      expiresAt: Date.now() / 1000 + 86400, record: true,
    }));
    let sessionReads = 0;
    let transcribes = 0;
    const transcribeBodies: Record<string, unknown>[] = [];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      const method = init?.method ?? "GET";
      if (u.origin === "https://intake.example") {
        if (method === "PUT") return Response.json({ ok: true });
        if (method === "POST") return Response.json({ ok: true, sealed: true });
        // The Worker exposes done=true as soon as the audio handoff finishes,
        // while the backend stop is still pending.
        return Response.json({ ok: true, parts: [0], bytes: 15, sealed: true, session_id: "sess-cloud-327", done: true });
      }
      const path = u.pathname;
      if (path.endsWith("/session")) {
        sessionReads += 1;
        const status = sessionReads <= 2 ? "recording" : "completed";
        return Response.json({ ok: true, session: { session_id: "sess-cloud-327", status, transcribe_status: "idle" } });
      }
      if (path.endsWith("/attachment")) return Response.json({ ok: true, attachment_id: "att-1" });
      if (path.endsWith("/transcribe")) {
        transcribes += 1;
        if (typeof init?.body === "string") transcribeBodies.push(JSON.parse(init.body));
        if (transcribes === 1) {
          return Response.json({ ok: false, block: "recording-open", error: "녹음이 진행 중입니다." }, { status: 409 });
        }
        return Response.json({ ok: true, done: true });
      }
      if (path.endsWith("/recovery/status")) return Response.json({ ok: true });
      return Response.json({ ok: true });
    });
    const box: { rec: {
      ondataavailable: ((evt: { data: Blob }) => void) | null;
      onstop: (() => void) | null;
      state: string; stop: () => void;
    } | null } = { rec: null };
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class {
      state = "recording";
      ondataavailable: ((evt: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      constructor() { box.rec = this; }
      start() {}
      stop() { this.state = "inactive"; this.onstop?.(); }
    } });
    try {
      await startRecording();
      assert.equal(flowStore.get().isRecording, true);
      attachStore.set({ items: [{
        id: "a1", file: new File(["reference"], "ref.txt", { type: "text/plain" }),
        status: "pending", error: "", attachmentId: "",
      }] });
      box.rec?.ondataavailable?.({ data: new Blob(["synthetic chunk"]) });
      flowStore.set({ elapsedSec: 120 });
      await stopRecording(true);
      assert.equal(transcribes, 2, "a recording-open rejection must be retried after the backend stop, not dropped");
      assert.ok(sessionReads >= 3, "the client must wait for backend finalization, not just the done marker");
      assert.deepEqual(transcribeBodies[1]?.attachment_ids, ["att-1"]);
      assert.equal(flowStore.get().mode, "done");
    } finally {
      forgetIntake();
      attachStore.set({ items: [] });
    }
  });
  for (const finish of ["automatic", "pressed", "connection lost"] as const) it(`a device without an intake key fetches one and finishes a cloud recording (${finish})`, async () => {
    const { attachStore } = await import("./flow.ts");
    const { forgetIntake } = await import("../../lib/intake.ts");
    attachStore.set({ items: [] });
    forgetIntake();
    const posted: string[] = [];
    let finishing = false;
    let lost = false;
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname === "/api/meetings/intake-key") {
        return Response.json({ ok: true, enabled: true, url: "https://intake.example", key: "issued-key", expires_at: 4102444800, record: true });
      }
      if (u.origin === "https://intake.example") {
        return Response.json({ ok: true, parts: [0], bytes: 15, sealed: true, session_id: "sess-issued-key", done: true });
      }
      if (init?.method === "POST") posted.push(u.pathname);
      if (finish === "connection lost" && finishing && !lost && u.searchParams.has("finish_check")) {
        lost = true;
        throw new TypeError("synthetic finish check connection lost");
      }
      if (u.pathname.endsWith("/session")) return Response.json({ ok: true, session: { session_id: "sess-issued-key", status: "completed", transcribe_status: "idle" } });
      if (u.pathname.endsWith("/attachment")) return Response.json({ ok: true, attachment_id: "att-1" });
      return Response.json({ ok: true, done: true });
    });
    const box: { rec: { ondataavailable: ((evt: { data: Blob }) => void) | null } | null } = { rec: null };
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: class {
      state = "recording";
      ondataavailable: ((evt: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      constructor() { box.rec = this; }
      start() {}
      stop() { this.state = "inactive"; this.onstop?.(); }
    } });
    try {
      await startRecording();
      assert.equal(flowStore.get().isRecording, true);
      assert.equal(posted.includes("/api/meetings/start"), false, "the recording must not open a session on the server directly");
      attachStore.set({ items: [{
        id: "a1", file: new File(["reference"], "ref.txt", { type: "text/plain" }),
        status: "pending", error: "", attachmentId: "",
      }] });
      box.rec?.ondataavailable?.({ data: new Blob(["synthetic chunk"]) });
      flowStore.set({ elapsedSec: 120 });
      const notices: string[] = [];
      const unsubscribe = flowStore.subscribe(() => notices.push(flowStore.get().stateText));
      try {
        finishing = true;
        await stopRecording(finish !== "automatic");
      } finally {
        unsubscribe();
      }
      assert.equal(lost, finish === "connection lost");
      assert.equal(posted.filter((p) => p.endsWith("/attachment")).length, 1);
      assert.equal(posted.filter((p) => p.endsWith("/transcribe")).length, finish === "pressed" ? 1 : 0);
      if (finish !== "pressed") {
        assert.match(flowStore.get().stateText, /녹음을 저장했습니다.*목록에서/);
        assert.ok(notices.every((text) => !text.includes("회의록을 만듭니다")));
      }
    } finally {
      forgetIntake();
      attachStore.set({ items: [] });
    }
  });
});

describe("gap evidence", () => {
  it("stop carries gap evidence for the server to record", () => {
    assert.deepEqual(gapEvidenceBody({}), {});
    assert.deepEqual(
      gapEvidenceBody({ sendFailures: [10, 11], hadOffline: true, interrupted: true }),
      { send_failures: [10, 11], device_offline: true, tab_closed: true },
    );
    const body = gapEvidenceBody({ sendFailures: [] });
    assert.ok(!("send_failures" in body));
  });
});
