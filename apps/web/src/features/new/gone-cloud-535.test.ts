import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { forgetIntake } from "../../lib/intake.ts";
import { deviceNotices, noticeView } from "./device-notices.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { noteStore } from "../note/note-store.ts";
import { flowStore } from "./flow-store.ts";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { closeUnansweredConfirm } from "../../lib/notice-fakes.ts";
import { attachStore, GONE_CONFIRM_TEXT, recoverLast } from "./flow.ts";

const initialFlow = structuredClone(flowStore.get());
const initialNote = structuredClone(noteStore.get());
const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const refusals = [
  { status: 410, block: "intake-expired", error: "Synthetic intake expired before handoff" },
  { status: 404, block: "synthetic-item-missing", error: "Synthetic intake item unavailable" },
] as const;
type Refusal = typeof refusals[number];
type Request = { origin: string; path: string; method: string };
let jobs: Map<string, OutJob>;
let chunks: Map<string, OutChunk>;
let deletedJobs: string[];
let deletedChunks: string[];
let confirmCalls: string[];
let stopAnswering: () => void;
let requests: Request[];
let reply: (url: URL, init?: RequestInit) => Response;

const refused = (refusal: Refusal) => Response.json({
  ok: false, block: refusal.block, error: refusal.error,
}, { status: refusal.status });

function resetView() {
  flowStore.set(structuredClone(initialFlow));
  noteStore.set(structuredClone(initialNote));
  attachStore.set({ items: [] });
  deviceNotices.set({ items: {} });
}
const goneChoices = () => Object.values(deviceNotices.get().items).filter((n) => n.state.kind === "gone").map((n) => n.key);

async function chunkSnapshot() {
  return Promise.all([...chunks.values()].map(async (chunk) => ({
    sid: chunk.sid, seq: chunk.seq, type: chunk.blob.type,
    bytes: [...new Uint8Array(await chunk.blob.arrayBuffer())],
  })));
}

function expectNoDeletionChoice() {
  assert.deepEqual(deletedJobs, [], "must not call delJob");
  assert.deepEqual(deletedChunks, [], "must not call delChunks");
  assert.deepEqual(confirmCalls, [], "intake refusals must not ask to delete a meeting");
  assert.deepEqual(goneChoices(), [], "intake refusals must not create a discard choice");
}

async function expectRetained(expected: OutJob, refusal: Refusal) {
  assert.equal(jobs.size, 1);
  const saved = jobs.get(expected.key);
  assert.ok(saved, "the persisted resume job must survive");
  assert.deepEqual(saved, expected, "preserve the original resume metadata");
  if (expected.file) {
    assert.ok(saved.file);
    assert.deepEqual(await saved.file.arrayBuffer(), await expected.file.arrayBuffer());
    assert.equal(saved.file.type, expected.file.type);
  }
  expectNoDeletionChoice();
  const n = deviceNotices.get().items[expected.key];
  assert.ok(n, "show a recoverable cloud error");
  assert.equal(n.state.kind, "cloud-refused", "a permanent refusal is no longer a working handoff");
  assert.equal(n.meeting.sid, expected.sid);
  const view = noticeView(n);
  assert.ok(view.actions.includes("retry"));
  assert.ok(view.body.includes(refusal.error), "keep the actual refusal visible");
  assert.match(view.body, /음성은 이 기기에 있습니다/);
  if (expected.file) assert.equal(n.wholeAudio, "file");
  assert.ok(!flowStore.get().stateText.includes(refusal.error), "the refusal shows once, in its entry");
}

describe("intake refusals are not missing-meeting evidence (#535)", () => {
  beforeEach(() => {
    resetView();
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} };
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (key: string) => storage.get(key) ?? null,
      setItem: (key: string, value: string) => storage.set(key, value),
      removeItem: (key: string) => storage.delete(key),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},
    } });
    stopAnswering = answerConfirms((ask) => { confirmCalls.push(ask.description); return false; });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true } });
    forgetIntake();
    localStorage.setItem("realminute-intake", JSON.stringify({
      url: "https://intake.example", key: "synthetic-key", expiresAt: 4102444800, record: true,
    }));
    jobs = new Map(); chunks = new Map(); deletedJobs = []; deletedChunks = [];
    confirmCalls = []; requests = [];
    reply = () => { throw new Error("Unexpected synthetic request"); };
    mock.method(outbox, "jobs", async () => [...jobs.values()].map((j) => structuredClone(j)));
    mock.method(outbox, "putJob", async (j: OutJob) => {
      jobs.set(j.key, structuredClone(j));
      return undefined;
    });
    mock.method(outbox, "delJob", async (key: string) => {
      deletedJobs.push(key); jobs.delete(key);
      return undefined;
    });
    mock.method(outbox, "chunks", async (key: string) =>
      [...chunks.values()].filter((c) => c.sid === key).map((c) => structuredClone(c)));
    mock.method(outbox, "chunkInventory", async (key: string) =>
      [...chunks.values()].filter((c) => c.sid === key).map((c) => structuredClone(c)));
    mock.method(outbox, "delChunks", async (key: string) => {
      deletedChunks.push(key);
      for (const [id, chunk] of chunks) if (chunk.sid === key) chunks.delete(id);
      return undefined;
    });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (["/api/meetings/profile-options", "/api/meetings/projects"].includes(u.pathname)) {
        return Response.json({ ok: true });
      }
      requests.push({ origin: u.origin, path: u.pathname, method: init?.method ?? "GET" });
      return reply(u, init);
    });
  });

  afterEach(() => {
    stopAnswering();
    closeUnansweredConfirm();
    forgetIntake();
    resetView();
    mock.restoreAll();
    Object.assign(reg, originalReg);
    globals.forEach((key, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    });
  });

  for (const refusal of refusals) {
    for (const after of ["stop", "client"] as const) {
      for (const sid of [null, "demo-cloud-known-session"]) {
        it(`retains sealed ${after} recording on intake ${refusal.status} (sid=${sid})`, async () => {
          const key = `demo-cloud-535-${after}-${sid ?? "pending"}-${refusal.status}`;
          const saved: OutJob = {
            key, origin: "recording", sid, step: "chunks", produced: 2, elapsedSec: 120,
            stopBody: { audience: "all", memo_blocks: [] }, forceShort: false, extraPaths: [],
            attachments: after === "client" ? [{ id: "demo-reference", name: "synthetic.txt",
              blob: new Blob(["synthetic attachment"]), attachmentId: "" }] : [],
            cloudStart: { title: "Synthetic retained recording", recording_started_at: "2026-01-01T10:00:00Z" },
            cloudSealed: true, cloudAfter: after, bytes: 8, hadOffline: true, updatedAt: 1,
          };
          jobs.set(key, structuredClone(saved));
          for (const chunkSid of sid ? [key, sid] : [key]) {
            for (const seq of [0, 1]) {
              chunks.set(`${chunkSid}:${seq}`, { sid: chunkSid, seq,
                blob: new Blob([new Uint8Array([0, seq + 1, 255, 100])], { type: "audio/webm" }) });
            }
          }
          const originalChunks = await chunkSnapshot();
          reply = () => refused(refusal);
          for (let reopen = 1; reopen <= 2; reopen += 1) {
            resetView();
            await recoverLast();
            await expectRetained({ ...saved, step: after === "client" ? "transcribe" : "chunks" }, refusal);
            assert.deepEqual(await chunkSnapshot(), originalChunks, "keep original bytes under both intake and session keys");
            assert.deepEqual(requests, Array.from({ length: reopen }, () => ({
              origin: "https://intake.example", path: `/intake/v1/items/${key}`, method: "GET",
            })), "sealed items must only check status, without resending parts, seal, or direct meeting operations");
          }
        });
      }
    }

    for (const phase of ["initial status", "part", "seal", "handoff status"] as const) {
      it(`retains upload bytes and retry metadata on intake ${refusal.status} at ${phase}`, async () => {
        const id = `demo-intake-upload-535-${refusal.status}-${phase.replaceAll(" ", "-")}`;
        const saved: OutJob = {
          key: `upload:${id}`, origin: "upload", sid: null, step: "upload", produced: 0, elapsedSec: 0,
          stopBody: { audience: "all", participants_text: "Synthetic participants" }, forceShort: true,
          extraPaths: [], attachments: [], intakeId: id,
          file: new Blob([new Uint8Array([0, 255, 1, 128, 10])], { type: "audio/wav" }),
          uploadQuery: `upload_key=${id}&meeting_date=2026-01-01&title=Synthetic`, hadOffline: true, updatedAt: 1,
        };
        jobs.set(saved.key, structuredClone(saved));
        let statusCalls = 0;
        reply = (_url, init) => {
          const method = init?.method ?? "GET";
          if (method === "GET") {
            statusCalls += 1;
            if (phase === "initial status" || (phase === "handoff status" && statusCalls % 2 === 0)) {
              return refused(refusal);
            }
            return Response.json({ ok: true, parts: [], sealed: phase === "handoff status" });
          }
          if ((phase === "part" && method === "PUT") || (phase === "seal" && method === "POST")) {
            return refused(refusal);
          }
          return Response.json({ ok: true });
        };
        const expectedRequests: Request[] = [{ origin: "https://intake.example", path: `/intake/v1/items/${id}`, method: "GET" }];
        if (phase === "part" || phase === "seal") {
          expectedRequests.push({ origin: "https://intake.example", path: `/intake/v1/items/${id}/parts/0`, method: "PUT" });
        }
        if (phase === "seal") {
          expectedRequests.push({ origin: "https://intake.example", path: `/intake/v1/items/${id}/seal`, method: "POST" });
        }
        if (phase === "handoff status") expectedRequests.push({ ...expectedRequests[0] });
        for (let reopen = 1; reopen <= 2; reopen += 1) {
          resetView();
          await recoverLast();
          await expectRetained(saved, refusal);
          assert.deepEqual(requests, Array.from({ length: reopen }, () => expectedRequests).flat(),
            "only an explicit reopen retries the same intake item");
        }
      });
    }

    it(`shows a direct upload ${refusal.status} refusal without treating it as a gone meeting`, async () => {
      const saved: OutJob = {
        key: `upload:demo-direct-535-${refusal.status}`, origin: "upload", sid: null, step: "upload",
        produced: 0, elapsedSec: 0, stopBody: {}, forceShort: false, extraPaths: [], attachments: [],
        file: new Blob(["synthetic original"]), uploadQuery: "upload_key=demo-direct-535", updatedAt: 1,
      };
      jobs.set(saved.key, structuredClone(saved));
      localStorage.removeItem("realminute-intake");
      forgetIntake();
      reply = () => refused(refusal);
      await recoverLast();
      assert.equal(flowStore.get().mode, "error");
      assert.ok(flowStore.get().stateText.includes(refusal.error));
      assert.deepEqual(confirmCalls, []);
      assert.deepEqual(goneChoices(), []);
      assert.deepEqual(deviceNotices.get().items, {});
      assert.deepEqual(requests, [{ origin: "http://localhost", path: "/api/meetings/upload", method: "POST" }]);
    });

    it(`sends an uploaded file through the cloud first, so it stays as the backup (${refusal.status})`, async () => {
      const saved: OutJob = {
        key: `upload:demo-cloud-first-${refusal.status}`, origin: "upload", sid: null, step: "upload",
        produced: 0, elapsedSec: 0, stopBody: {}, forceShort: false, extraPaths: [], attachments: [],
        file: new Blob(["synthetic original"]), uploadQuery: "upload_key=demo-cloud-first", updatedAt: 1,
      };
      jobs.set(saved.key, structuredClone(saved));
      reply = () => refused(refusal);
      await recoverLast();
      assert.ok(requests.length > 0);
      assert.ok(requests.every((r) => r.origin === "https://intake.example"), "the meeting server is not contacted first");
      assert.equal(typeof jobs.get(saved.key)?.intakeId, "string");
    });

    it(`keeps the direct stop confirmation when loss handoff returns ${refusal.status}`, async () => {
      const sid = `demo-direct-stop-handoff-535-${refusal.status}`;
      const saved: OutJob = {
        key: sid, origin: "recording", sid, step: "stop", produced: 2, elapsedSec: 120,
        stopBody: { audience: "all" }, forceShort: false, extraPaths: [], attachments: [], updatedAt: 1,
      };
      jobs.set(sid, structuredClone(saved));
      chunks.set(`${sid}:0`, { sid, seq: 0, blob: new Blob(["synthetic surviving original"]) });
      const originalChunks = await chunkSnapshot();
      const stops: Record<string, unknown>[] = [];
      reply = (_url, init) => {
        stops.push(JSON.parse(init?.body as string));
        if (stops.length === 1) return Response.json({ ok: false, block: "chunk-gap", missing: [1], gap_handoff: true }, { status: 409 });
        return Response.json({ ok: false, error: "녹음 세션을 찾을 수 없습니다." }, { status: refusal.status });
      };
      await recoverLast();
      assert.equal(stops.length, 2);
      assert.deepEqual(stops[1].unrecoverable_chunks, [1]);
      assert.deepEqual(confirmCalls, [GONE_CONFIRM_TEXT]);
      assert.deepEqual(goneChoices(), [sid]);
      assert.deepEqual(jobs.get(sid), saved);
      assert.deepEqual(await chunkSnapshot(), originalChunks);
      assert.deepEqual(deletedJobs, []);
      assert.deepEqual(deletedChunks, []);
      assert.ok(!Object.values(deviceNotices.get().items).some((x) => x.state.kind === "cloud-refused"), "known direct stop evidence does not become an intake error");
    });
  }
});
