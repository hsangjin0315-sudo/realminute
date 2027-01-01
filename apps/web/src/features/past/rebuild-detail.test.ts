import assert from "node:assert/strict";
import { afterEach, test, mock } from "node:test";
import { reg } from "../../registry.ts";
import type { Session } from "../../types.ts";
import { finishRebuild, pastStore, patchSession, retryDetail } from "./past-store.ts";

const initial = pastStore.get();
const originalReg = { ...reg };
const meeting = (sid: string, changed = false): Session => ({
  session_id: sid, status: "completed", review_stage: "review_pending", minutes_current_version: 2,
  rebuild_recommendations: {
    speech_language_changed: changed, transcript_changed: false, meeting_info_changed: false,
  },
});
const detail = (s: Session) => Response.json({ ok: true, session: s });
const settled = () => new Promise<void>((resolve) => setImmediate(resolve));

afterEach(() => {
  mock.restoreAll();
  pastStore.set(initial);
  Object.assign(reg, originalReg);
});

test("repeated saves keep the last recommendation when detail replies arrive out of order", async () => {
  const sid = "example-rebuild-saves";
  const replies: ((response: Response) => void)[] = [];
  pastStore.set({ selected: meeting(sid), viewSid: sid });
  mock.method(globalThis, "fetch", () => new Promise<Response>((resolve) => replies.push(resolve)));

  patchSession({ session_id: sid, speech_language: "en" }, true);
  patchSession({ session_id: sid, speech_language: "ko" }, true);
  assert.equal(replies.length, 2);
  replies[1](detail({ ...meeting(sid), speech_language: "ko" }));
  await settled();
  replies[0](detail({ ...meeting(sid, true), speech_language: "en" }));
  await settled();
  assert.equal(pastStore.get().selected?.speech_language, "ko");
  assert.equal(pastStore.get().selected?.rebuild_recommendations?.speech_language_changed, false);
});

test("an explicit action submits only its operation once while the job is pending", async () => {
  const sid = "example-rebuild-submit";
  const posts: unknown[] = [];
  const polls: [string, boolean | undefined][] = [];
  const operation = "transcript_only";
  const jobId = "example-transcript-job";
  let endPoll!: () => void;
  const polling = new Promise<void>((resolve) => { endPoll = resolve; });
  reg.flow = {
    ...reg.flow,
    pollJob(id, background) { polls.push([id, background]); return polling; },
  };
  pastStore.set({ selected: meeting(sid, true), viewSid: sid });
  mock.method(globalThis, "fetch", async (url: string, options?: RequestInit) => {
    const path = new URL(url, "http://localhost").pathname;
    if (path === "/api/meetings/session") return detail(meeting(sid));
    assert.equal(path, "/api/meetings/transcribe");
    assert.equal(options?.method, "POST");
    posts.push(JSON.parse(String(options?.body)));
    return Response.json({ ok: true, job_id: jobId }, { status: 202 });
  });

  await retryDetail({ operation });
  await retryDetail({ operation: "author_only" });
  assert.deepEqual(posts, [{ session_id: sid, dry_run: false, operation }]);
  assert.deepEqual(polls, [[jobId, true]]);
  assert.equal(pastStore.get().selected?.rebuild_recommendations?.speech_language_changed, true);
  await finishRebuild(sid, jobId, operation, "transcript_completed", "");
  endPoll();
  assert.equal(pastStore.get().selected?.rebuild_recommendations?.speech_language_changed, false);
  assert.equal(pastStore.get().selected?.minutes_current_version, 2);
});

test("a completion read cannot replace the meeting selected while it is pending", async () => {
  const a = meeting("example-rebuild-first");
  const b = meeting("example-rebuild-second");
  let reply!: (response: Response) => void;
  mock.method(globalThis, "fetch", () => new Promise<Response>((resolve) => { reply = resolve; }));
  pastStore.set({ selected: a, viewSid: a.session_id });
  const pending = finishRebuild(a.session_id, "example-job", "author_only", "review_pending", "");
  pastStore.set({ selected: b, viewSid: b.session_id });
  reply(detail({ ...a, minutes_current_version: 3 }));
  await pending;
  assert.deepEqual(pastStore.get().selected, b);
});
