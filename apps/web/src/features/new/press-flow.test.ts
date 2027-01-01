import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { liveStore } from "../../lib/live.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { referenceConsentChoice } from "../../lib/reference-consent.ts";
import { noteStore, setNoteInfo } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { attachStore, onAttachmentsChosen, onShortGateMake, onShortKeep, onShortMake, recoverLast, startRecording, stopRecording, tickTimer, uploadAttachments } from "./flow.ts";
import { deviceNotices } from "./device-notices.ts";
import { loadAuthorChoices, optionsStore } from "../note/options.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";
import { config } from "../../lib/config.ts";
import { requestTranscribe } from "../past/past-store.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage", "MediaRecorder"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
let recorder: SyntheticRecorder;
let chunks: Map<string, OutChunk>;
let jobs: Map<string, OutJob>;
let startSeq = 0;
let transcribeSeq = 0;

class SyntheticRecorder {
  state = "recording";
  ondataavailable: ((evt: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  constructor() { recorder = this; }
  start() {}
  stop() { this.state = "inactive"; this.onstop?.(); }
  emit(seq: number) { this.ondataavailable?.({ data: new Blob([`synthetic chunk ${seq}`]) }); }
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
async function waitFor(check: () => boolean) {
  for (let i = 0; i < 200 && !check(); i += 1) await tick();
  assert.ok(check(), "flow did not reach the expected checkpoint");
}

function chunkKey(sid: string, seq: number) { return `${sid}:${seq}`; }

const LISTING = {
  default: "spark", voice: ["gemini"], record: ["gemini"],
  choices: [{ id: "spark", name: "Spark", sends_to: ["opencode"] }, { id: "none", name: "이번엔 AI 없이", sends_to: [] }],
};
let bodies: { path: string; body: Record<string, any> }[] = [];
let lookups: string[] = [];
let uploadedFiles: string[] = [];
let failNext = "";
let answer: (path: string) => Promise<Response | undefined> | Response | undefined = () => undefined;
const sent = (path: string) => bodies.filter((b) => b.path === `/api/meetings/${path}`).map((b) => b.body);

async function record(model = "spark") {
  await startRecording();
  setNoteInfo({ authorModel: model });
  flowStore.set({ elapsedSec: 120 });
  recorder.emit(0);
  await waitFor(() => jobs.size === 1);
}

describe("a press travels only with the click", () => {
  beforeEach(() => {
    flowStore.set(structuredClone(initialFlow));
    deviceNotices.set({ items: {} });
    noteStore.set(structuredClone(initialNote));
    attachStore.set({ items: [] });
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} };
    const storage = new Map<string, string>();
    startSeq = 0;
    transcribeSeq = 0;
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: (fn: () => void) => setTimeout(fn, 0), addEventListener: () => {}, removeEventListener: () => {},
      clearTimeout, setInterval: () => 0, clearInterval,
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
      onLine: true, mediaDevices: { getUserMedia: async () => ({ getTracks: () => [] }) }, locks: fakeWebLocks().locks,
    } });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: SyntheticRecorder });
    chunks = new Map(); jobs = new Map();
    mock.method(outbox, "putChunk", async (chunk: OutChunk) => {
      chunks.set(chunkKey(chunk.sid, chunk.seq), chunk);
      return undefined;
    });
    mock.method(outbox, "chunks", async (key: string) =>
      [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "chunkInventory", async (key: string) =>
      [...chunks.values()].filter((c) => c.sid === key));
    mock.method(outbox, "delChunks", async (key: string) => {
      for (const [k, chunk] of chunks) if (chunk.sid === key) chunks.delete(k);
      return undefined;
    });
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs.set(j.key, structuredClone(j)); return undefined; });
    mock.method(outbox, "delJob", async (key: string) => { jobs.delete(key); return undefined; });
    mock.method(outbox, "jobs", async () => [...jobs.values()]);
    bodies = [];
    lookups = [];
    uploadedFiles = [];
    failNext = "";
    answer = () => undefined;
    optionsStore.set({ authorListing: structuredClone(LISTING) });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const target = new URL(url, "http://localhost");
      const path = target.pathname;
      if (typeof init?.body === "string") bodies.push({ path, body: JSON.parse(init.body) });
      if (path.endsWith("/recovery/status") || path.endsWith("/job")) lookups.push(url);
      if (failNext && path.endsWith(failNext)) { failNext = ""; throw new TypeError("offline"); }
      const special = await answer(path);
      if (special) return special;
      if (path.endsWith("/authoring-choices")) return Response.json({ ok: true, ...LISTING });
      if (path.endsWith("/attachment")) {
        uploadedFiles.push(target.searchParams.get("session_id") ?? "");
        return Response.json({ ok: true, attachment_id: "synthetic-file" });
      }
      if (path.endsWith("/chunk")) return Response.json({ ok: true });
      if (path.endsWith("/stop")) return Response.json({ ok: true });
      if (path.endsWith("/transcribe")) {
        transcribeSeq += 1;
        return Response.json({ ok: true, job_id: `demo-720-job-${transcribeSeq}` });
      }
      if (path.endsWith("/job")) {
        return Response.json({ ok: true, job: { stage: "review_pending", result: { minutes_version: 1 } } });
      }
      if (path.endsWith("/start")) {
        startSeq += 1;
        return Response.json({ ok: true, session_id: `demo-720-${startSeq}` });
      }
      return Response.json({ ok: true });
    });
  });
  afterEach(() => {
    mock.restoreAll();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  it("sends what the screen showed with the start and the finishing press", async () => {
    await record();
    await stopRecording(true);
    assert.deepEqual(sent("start")[0].record_choice, { sends_to: ["gemini"] });
    assert.deepEqual(sent("transcribe")[0].author_choice, { choice: "spark", sends_to: ["opencode", "gemini"] });
    assert.ok(![...jobs.values()].some((j) => "author_choice" in j.stopBody), "the press is never stored");
  });

  it("names only the transcriber when this meeting uses no AI", async () => {
    await record("none");
    await stopRecording(true);
    assert.deepEqual(sent("transcribe")[0].author_choice, { choice: "none", sends_to: ["gemini"] });
  });

  it("saves without asking for minutes when the recording stops without a click", async () => {
    await record();
    await stopRecording();
    assert.equal(sent("stop").length, 1);
    assert.equal(sent("transcribe").length, 0);
    assert.equal(lookups.length, 0);
    assert.match(flowStore.get().stateText, /녹음을 저장했습니다.*목록에서/);
  });

  it("permits a finish press on an installation without authoring choices", async () => {
    optionsStore.set({ authorListing: null });
    let choiceReads = 0;
    answer = (path) => {
      if (!path.endsWith("/authoring-choices")) return undefined;
      choiceReads += 1;
      return new Response(null, { status: 404 });
    };
    await loadAuthorChoices();
    assert.equal(choiceReads, 1);
    await record();
    await stopRecording(true);
    assert.equal(sent("transcribe").length, 1);
    assert.equal(sent("transcribe")[0].author_choice, undefined);
  });

  for (const source of ["clock", "server"]) {
    it(`saves after the ${source} auto-stop with no minutes request`, async () => {
      await record();
      if (source === "clock") {
        flowStore.set({ shortConfirmSec: 0 });
        tickTimer(flowStore.get().recStartWall + 4 * 60 * 60 * 1000);
      } else {
        answer = (path) => path.endsWith("/chunk") ? Response.json({ ok: true, auto_stopped: true }) : undefined;
        recorder.emit(1);
      }
      await waitFor(() => jobs.size === 0);
      assert.equal(sent("stop").length, 1);
      assert.equal(sent("transcribe").length, 0);
      assert.equal(lookups.length, 0);
      assert.match(flowStore.get().stateText, /녹음을 저장했습니다.*목록에서/);
    });
  }

  it("saves after a finish input made offline", async () => {
    await record();
    Object.assign(navigator, { onLine: false });
    const finishing = stopRecording(true);
    Object.assign(navigator, { onLine: true });
    await finishing;
    assert.equal(sent("stop").length, 1);
    assert.equal(sent("transcribe").length, 0);
  });

  for (const path of ["transcribe", "stop"]) {
    it(`saves without another minutes request once /${path} fails to connect`, async () => {
      await record();
      failNext = `/${path}`;
      await stopRecording(true);
      assert.equal(sent("transcribe").length, path === "transcribe" ? 1 : 0);
      assert.equal(lookups.length, path === "transcribe" ? 1 : 0);
      assert.match(flowStore.get().stateText, /녹음을 저장했습니다.*목록에서/);
    });
  }

  for (const lost of ["connection", "reply body"]) {
    it(`follows the accepted job after losing the ${lost} without submitting again`, async () => {
      await record();
      if (lost === "connection") failNext = "/transcribe";
      answer = (path) => {
        if (path.endsWith("/recovery/status")) {
          return Response.json({ ok: true, reason_code: "active_job", job_id: "synthetic-accepted" });
        }
        if (path.endsWith("/transcribe")) return new Response(null, { status: 202 });
      };
      await stopRecording(true);
      assert.equal(sent("transcribe").length, 1);
      assert.equal(lookups.filter((url) => url.includes("/recovery/status")).length, 1);
      assert.ok(lookups.some((url) => url.endsWith("/job?job_id=synthetic-accepted")));
    });
  }

  for (const lost of [false, true]) {
    it(`follows the transcript-only job ${lost ? "after losing its reply" : "after receiving its reply"}`, async () => {
      await record();
      const sid = flowStore.get().recordingSid!;
      answer = (path) => {
        if (path.endsWith("/recovery/status")) {
          return Response.json({ ok: true, reason_code: "active_job", job_id: "transcript-job" });
        }
        if (!path.endsWith("/transcribe")) return;
        if (sent("transcribe").at(-1)?.operation === "transcript_only") {
          return lost ? new Response(null, { status: 202 }) : Response.json({ ok: true, job_id: "transcript-job" });
        }
        return Response.json({ ok: false, block: "reference-consent-required", places: ["opencode"], choice: "spark" }, { status: 409 });
      };
      const modes: string[] = [];
      const unsubscribe = flowStore.subscribe(() => modes.push(flowStore.get().mode));
      try {
        const finishing = stopRecording(true);
        await waitFor(() => !!referenceConsentChoice.get().pending);
        referenceConsentChoice.get().pending!.choose({ kind: "cancel" });
        await finishing;
      } finally {
        unsubscribe();
      }
      assert.deepEqual(sent("transcribe").map((body) => [body.session_id, body.operation]),
        [[sid, undefined], [sid, "transcript_only"]]);
      assert.deepEqual(lookups, [
        ...(lost ? [`/api/meetings/recovery/status?session_id=${sid}&version=current`] : []),
        "/api/meetings/job?job_id=transcript-job",
      ]);
      assert.ok(modes.includes("working"));
    });
  }

  const attach = () => attachStore.set({ items: [
    { id: "a", file: new File(["synthetic"], "a.txt"), status: "pending", error: "", attachmentId: "" },
  ] });

  for (const stored of [false, true]) {
    it(`keeps a ${stored ? "saved" : "selected"} reference for the same meeting after correcting its inputs`, async () => {
      await record();
      const sid = flowStore.get().recordingSid!;
      noteStore.set({ sid, loaded: true, mode: "meeting" });
      attach();
      const [reference] = attachStore.get().items;
      const attachmentId = stored ? "already-saved-reference" : "";
      if (stored) attachStore.set({ items: [{ ...reference, status: "done", attachmentId }] });
      answer = (path) => path.endsWith("/stop")
        ? Response.json({ ok: true, warnings: ["합성 입력을 저장하지 못했습니다."], warning_fields: ["participants_text"] })
        : undefined;
      await stopRecording();
      assert.equal(flowStore.get().recStopFixup, true);
      assert.equal(sent("transcribe").length, 0);
      assert.equal(uploadedFiles.length, 0);
      assert.equal(attachStore.get().items[0]?.file, reference.file);
      assert.equal(attachStore.get().items[0]?.attachmentId, attachmentId);
      assert.deepEqual(await uploadAttachments("another-meeting"), { ids: [], failed: [] });
      setNoteInfo({ participantsText: "합성 참가자" });
      await stopRecording(true);
      assert.deepEqual(uploadedFiles, stored ? [] : [sid]);
      assert.deepEqual(sent("memo").map((body) => body.session_id), [sid]);
      assert.deepEqual(sent("transcribe").map((body) => [body.session_id, body.attachment_ids]),
        [[sid, [attachmentId || "synthetic-file"]]]);
    });
  }

  async function finishShortRecording(withFile = false) {
    mock.method(outbox, "updateJob", async (key: string, change: (job: OutJob) => void | false) => {
      const saved = jobs.get(key);
      if (!saved) return { kind: "missing" };
      const latest = structuredClone(saved);
      if (change(latest) === false) return { kind: "inactive" };
      jobs.set(key, latest);
      return { kind: "updated", job: structuredClone(latest) };
    });
    await record();
    if (withFile) onAttachmentsChosen([new File(["synthetic reference"], "reference.txt")]);
    flowStore.set({ elapsedSec: 20 });
    await stopRecording(true);
    assert.equal(flowStore.get().mode, "short-gate");
    assert.deepEqual(sent("transcribe"), []);
    return flowStore.get().recordingSid!;
  }

  for (const keep of [true, false]) {
    it(`restores a short recording after ${keep ? "keeping it" : "leaving the decision open"} without submitting`, async () => {
      const sid = await finishShortRecording();
      if (keep) await onShortKeep();
      flowStore.set(structuredClone(initialFlow));
      await recoverLast();
      assert.deepEqual(sent("transcribe"), []);
      assert.equal(flowStore.get().mode, keep ? "idle" : "short-gate");
      if (!keep) {
        await Promise.all([onShortGateMake(), onShortGateMake()]);
        assert.deepEqual(sent("transcribe").map(body => [body.session_id, body.force_short]), [[sid, true]]);
      }
    });
  }

  it("keeps the short decision open if saving the choice fails", async () => {
    await finishShortRecording();
    mock.method(outbox, "updateJob", async () => ({ kind: "failed" }));
    await onShortKeep();
    assert.equal(flowStore.get().mode, "short-gate");
    await onShortGateMake();
    assert.deepEqual(sent("transcribe"), []);
    await recoverLast();
    assert.equal(flowStore.get().mode, "short-gate");
  });

  for (const reload of [false, true]) {
    it(`keeps a short recording's unsent reference out of the next meeting${reload ? " after reload" : ""}`, async () => {
      const sid = await finishShortRecording(true);
      if (reload) {
        flowStore.set(structuredClone(initialFlow));
        attachStore.set({ items: [] });
        await recoverLast();
      }
      assert.equal(flowStore.get().mode, "short-gate");
      assert.deepEqual(await uploadAttachments("another-meeting"), { ids: [], failed: [] });
      assert.deepEqual(await uploadAttachments("another-meeting", jobs.get(sid)), { ids: [], failed: [], storage: "inactive" });
      await onShortKeep();
      await startRecording();
      const next = flowStore.get().recordingSid;
      assert.notEqual(next, sid);
      flowStore.set({ elapsedSec: 64 });
      recorder.emit(0);
      await stopRecording(true);
      assert.deepEqual(sent("transcribe").map(body => [body.session_id, body.attachment_ids]), [[next, undefined]]);
      await recoverLast();
      assert.deepEqual(uploadedFiles, [sid]);
      assert.equal(sent("transcribe").length, 1);
    });
  }

  it("requires a fresh short-recording click after the meeting server returns", async () => {
    const link = liveStore.get().link;
    try {
      liveStore.set({ link: "up" });
      await record();
      flowStore.set({ elapsedSec: 5 });
      await stopRecording();
      assert.equal(flowStore.get().mode, "short-gate");
      liveStore.set({ link: "down" });
      assert.equal(navigator.onLine, true);
      const clicked = onShortGateMake();
      liveStore.set({ link: "up" });
      await clicked;
      assert.equal(sent("transcribe").length, 0);
      assert.equal(flowStore.get().mode, "short-gate");
      await onShortGateMake();
      assert.equal(sent("transcribe").length, 1);
    } finally {
      liveStore.set({ link });
    }
  });

  it("saves reference files and allows one explicit request from the saved meeting", async () => {
    reg.wsPast = {
      sid: () => null, bind() {}, reveal() {}, hide() {}, onStageChange() {},
      async refreshChat() {}, async refreshDoc() {}, async refreshWikiStatus() {},
    };
    await record();
    const sid = flowStore.get().recordingSid!;
    attach();
    await stopRecording();
    assert.deepEqual(uploadedFiles, [sid]);
    assert.equal(sent("transcribe").length, 0);
    await requestTranscribe(sid, {}, () => false);
    assert.equal(sent("transcribe").length, 1);
    assert.equal(sent("transcribe")[0].session_id, sid);
  });

  it("saves a short recording and its references before a new make input", async () => {
    await record();
    const sid = flowStore.get().recordingSid!;
    flowStore.set({ elapsedSec: 5 });
    attach();
    await stopRecording();
    assert.deepEqual(uploadedFiles, [sid]);
    assert.equal(sent("transcribe").length, 0);
    assert.equal(flowStore.get().mode, "short-gate");
    await onShortMake(true);
    assert.equal(sent("transcribe").length, 1);
    assert.equal(sent("transcribe")[0].force_short, true);
  });

  for (const drops of [false, true]) {
    it(`${drops ? "drops" : "keeps"} the press when the reference file ${drops ? "loses the connection" : "uploads at once"}`, async () => {
      await record();
      attach();
      if (drops) failNext = "/attachment";
      await stopRecording(true);
      assert.deepEqual(uploadedFiles, [sent("stop")[0].session_id]);
      assert.equal(sent("transcribe").length, drops ? 0 : 1);
      if (!drops) assert.deepEqual(sent("transcribe")[0].attachment_ids, ["synthetic-file"]);
    });

    it(`${drops ? "drops" : "keeps"} the press when the server is still finishing and ${drops ? "cannot be reached" : "answers"}`, async () => {
      await record();
      let open = true;
      let statusReads = 0;
      answer = (path) => {
        if (path.endsWith("/transcribe") && open) {
          open = false;
          if (drops) failNext = "/session";
          return Response.json({ ok: false, block: "recording-open", error: "합성" }, { status: 409 });
        }
        if (open || statusReads >= 2 || !path.endsWith("/session")) return undefined;
        const status = statusReads++ === 0 ? "recording" : "completed";
        return Response.json({ ok: true, session: { status } });
      };
      await stopRecording(true);
      assert.equal(statusReads, 2);
      assert.equal(sent("transcribe").length, drops ? 1 : 2);
      if (!drops) assert.ok(sent("transcribe")[1].author_choice);
    });
  }

  for (const during of ["sending", "saving"]) it(`drops the press when audio cut off before the click arrives while ${during}`, async () => {
    await record();
    const arrived = () => sentChunks > 0;
    let sentChunks = 0;
    if (during === "saving") {
      mock.method(outbox, "putJob", async (j: OutJob) => {
        jobs.set(j.key, structuredClone(j));
        if (j.step === "chunks") { release(); await waitFor(arrived); await tick(); }
        return undefined;
      });
    }
    let release = () => {};
    const back = new Promise<void>((resolve) => { release = resolve; });
    let waiting = false;
    failNext = "/chunk";
    answer = async (path) => {
      if (path.endsWith("/chunk")) { waiting = true; await back; sentChunks += 1; }
      return undefined;
    };
    recorder.emit(1);
    await waitFor(() => waiting);
    const done = stopRecording(true);
    if (during === "sending") {
      await waitFor(() => flowStore.get().ring === "spin");
      release();
    }
    await done;
    assert.equal(sent("transcribe").length, 0);
  });

  for (const [guest, lost] of [[false, false], [true, false], [true, true]] as const) {
    it(`${guest ? "a guest" : "a member"} finishing ${lost ? "over a lost connection" : "online"} ${guest && !lost ? "sends" : "sends no"} press with the stop`, async () => {
      config.guest = guest;
      try {
        answer = (path) => path.endsWith("/stop") && guest
          ? Response.json({ ok: true, minutes: lost ? "skipped" : "requested" }) : undefined;
        await record();
        if (lost) failNext = "/stop";
        await stopRecording(true);
        assert.deepEqual(sent("stop").at(-1)!.author_choice,
          guest && !lost ? { choice: "spark", sends_to: ["opencode", "gemini"] } : undefined);
        assert.equal(sent("stop").length, lost ? 2 : 1);
      } finally {
        config.guest = false;
      }
    });
  }

  it("saves an automatically stopped guest recording with no author choice", async () => {
    config.guest = true;
    try {
      await record();
      answer = (path) => {
        if (path.endsWith("/chunk")) return Response.json({ ok: true, auto_stopped: true });
        if (path.endsWith("/stop")) return Response.json({ ok: true, minutes: "skipped" });
      };
      recorder.emit(1);
      await waitFor(() => jobs.size === 0);
      assert.equal(sent("stop").length, 1);
      assert.equal(sent("stop")[0].author_choice, undefined);
      assert.equal(sent("transcribe").length, 0);
    } finally {
      config.guest = false;
    }
  });

  it("leaves no press behind for a recording whose finish was refused", async () => {
    await record();
    let refuse = true;
    answer = (path) => path.endsWith("/stop") && refuse
      ? Response.json({ ok: false, error: "합성 거절" }, { status: 400 }) : undefined;
    await stopRecording(true);
    assert.equal(sent("transcribe").length, 0);
    refuse = false;
    await recoverLast();
    assert.equal(sent("transcribe").length, 0);
  });

  for (const shown of [null, { ...LISTING, record: [] }]) {
    it(`starts with ${shown ? "the places" : "nothing when no places were"} shown at the click, not with a later list`, async () => {
      optionsStore.set({ authorListing: shown });
      navigator.mediaDevices.getUserMedia = async () => {
        optionsStore.set({ authorListing: structuredClone(LISTING) });
        return { getTracks: () => [] } as unknown as MediaStream;
      };
      await startRecording();
      await stopRecording();
      assert.deepEqual(sent("start")[0].record_choice, shown ? { sends_to: [] } : undefined);
    });
  }
});
