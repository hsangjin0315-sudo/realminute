import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { reg } from "../../registry.ts";
import { forgetIntake } from "../../lib/intake.ts";
import { outbox, type OutChunk, type OutJob } from "../../lib/outbox.ts";
import { deviceNotices } from "./device-notices.ts";
import { fakeWebLocks } from "./fake-web-locks.ts";
import { attachStore, resumeDeviceJobs } from "./flow.ts";

const originalReg = { ...reg };
const globals = ["window", "navigator", "localStorage"] as const;
const descriptors = globals.map((key) => Object.getOwnPropertyDescriptor(globalThis, key));
const issued = { ok: true, enabled: true, url: "https://intake.example", key: "new-key", expires_at: 4102444800, record: true };

const recording: OutJob = {
  key: "", origin: "recording", sid: null, step: "chunks", produced: 2, elapsedSec: 120,
  stopBody: { audience: "all" }, forceShort: false, extraPaths: [], attachments: [],
  cloudStart: { title: "Synthetic weekly sync" }, cloudAfter: "stop", bytes: 2, devicePrincipal: "a".repeat(64), updatedAt: 1,
};
const upload: OutJob = {
  key: "", origin: "upload", sid: null, step: "upload", produced: 0, elapsedSec: 0,
  stopBody: { audience: "all" }, forceShort: false, extraPaths: [], attachments: [], intakeId: "demo-upload",
  file: new Blob(["synthetic audio"], { type: "audio/wav" }), uploadQuery: "upload_key=demo-upload",
  devicePrincipal: "a".repeat(64), updatedAt: 1,
};

let runs = 0;
let key: string;
let jobs: OutJob[];
let chunks: OutChunk[];
let sent: { what: string; auth: string | null }[];
let answerKey: (body: unknown) => void;

const sealed = () => sent.some((s) => s.what.startsWith("POST") && s.what.endsWith("/seal"));
const until = async (done: () => boolean) => {
  for (let i = 0; i < 600 && !done(); i++) await new Promise((r) => setTimeout(r, 5));
};
const stateOf = () => deviceNotices.get().items[key]?.state;

describe("a cloud job resumed before the new sign-in has its intake key", () => {
  beforeEach(() => {
    key = `demo-resume-${++runs}`;
    Object.assign(reg, originalReg);
    reg.past = { ...reg.past, refreshSessions: async () => {}, openDetail: async () => {} };
    attachStore.set({ items: [] });
    deviceNotices.set({ items: {} });
    const storage = new Map<string, string>();
    Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
      getItem: (name: string) => storage.get(name) ?? null,
      setItem: (name: string, value: string) => storage.set(name, value),
      removeItem: (name: string) => storage.delete(name),
    } });
    Object.defineProperty(globalThis, "window", { configurable: true, value: {
      setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
      addEventListener: () => {}, removeEventListener: () => {},
    } });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: { onLine: true, locks: fakeWebLocks().locks } });
    forgetIntake();
    sent = [];
    chunks = [0, 1].map((seq) => ({ sid: key, seq, blob: new Blob([new Uint8Array([seq + 1])]) }));
    mock.method(outbox, "jobs", async () => jobs.map((j) => structuredClone(j)));
    mock.method(outbox, "putJob", async (j: OutJob) => { jobs = [structuredClone(j)]; });
    mock.method(outbox, "chunks", async () => chunks);
    mock.method(outbox, "chunkInventory", async () => chunks);
    mock.method(outbox, "delChunk", async () => {});
    const keyAnswer = new Promise<unknown>((resolve) => { answerKey = resolve; });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      const u = new URL(url, "http://localhost");
      if (u.pathname === "/api/meetings/intake-key") return Response.json(await keyAnswer);
      if (u.origin !== "https://intake.example") return Response.json({ ok: true });
      sent.push({ what: `${init?.method ?? "GET"} ${u.pathname}`, auth: new Headers(init?.headers).get("Authorization") });
      if (sealed()) return Response.json({ ok: false, block: "synthetic-end", error: "Synthetic end" }, { status: 410 });
      return Response.json({ ok: true, parts: [], bytes: 0, sealed: false });
    });
  });

  afterEach(() => {
    forgetIntake();
    deviceNotices.set({ items: {} });
    mock.restoreAll();
    Object.assign(reg, originalReg);
    globals.forEach((name, index) => {
      const descriptor = descriptors[index];
      if (descriptor) Object.defineProperty(globalThis, name, descriptor);
      else Reflect.deleteProperty(globalThis, name);
    });
  });

  for (const [name, job, answer] of [
    ["a recording", recording, issued],
    ["an uploaded file", upload, issued],
    ["an uploaded file on a server that takes no cloud recordings", upload, { ...issued, record: false }],
  ] as const) {
    it(`sends ${name} once the key arrives`, async () => {
      jobs = [{ ...structuredClone(job), key }];
      resumeDeviceJobs();
      await new Promise((r) => setTimeout(r, 50));
      assert.notEqual(stateOf()?.kind, "cloud-refused", "a key still on its way is not a refusal");
      assert.equal(sent.length, 0, "nothing reaches the cloud without a key");
      answerKey(answer);
      await until(() => sealed() && stateOf()?.kind === "cloud-refused");
      assert.ok(sealed(), `expected a seal, got ${JSON.stringify({ sent, state: stateOf() })}`);
      assert.ok(sent.every((s) => s.auth === "Intake new-key"));
    });
  }

  for (const [name, job] of [["a recording", recording], ["an uploaded file", upload]] as const) {
    it(`keeps ${name} on the device when the server turned the cloud off`, async () => {
      jobs = [{ ...structuredClone(job), key }];
      resumeDeviceJobs();
      answerKey({ ok: true, enabled: false });
      await until(() => stateOf()?.kind === "cloud-refused");
      assert.equal(stateOf()?.kind, "cloud-refused");
      assert.equal(sent.length, 0);
      assert.equal(jobs.length, 1);
    });
  }
});
