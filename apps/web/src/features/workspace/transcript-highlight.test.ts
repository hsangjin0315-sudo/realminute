import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { toastStore } from "../../lib/toast.ts";
import { cleanHighlights, toggleHighlight } from "./transcript.ts";
import { wsOp, wsStore } from "./workspace-store.ts";

const initial = structuredClone(wsStore().get());
const LINES = [
  { speaker: "spk_1", start_sec: 1, end_sec: 3, text: "첫 문장" },
  { speaker: "spk_2", start_sec: 3, end_sec: 6, text: "둘째 문장" },
];

function highlightUrl(url: string): boolean {
  return new URL(url as string, "http://localhost").pathname.endsWith("/transcript/highlight");
}

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => { resolve = done; });
  return { promise, resolve };
}

describe("manual transcript highlight core", () => {
  it("drops malformed or out-of-range indices and keeps sorted unique ones", () => {
    assert.deepEqual(cleanHighlights([1, 0, 2, -1, 1.5, "1", true, null, 9999], LINES.length), [0, 1]);
    assert.deepEqual(cleanHighlights(undefined, LINES.length), []);
  });

  it("toggles only the chosen sentence", () => {
    assert.deepEqual(toggleHighlight([], 1), { highlights: [1], on: true });
    assert.deepEqual(toggleHighlight([0, 1], 1), { highlights: [0], on: false });
    assert.deepEqual(toggleHighlight([0, 2], 1), { highlights: [0, 1, 2], on: true });
  });
});

describe("manual transcript highlight store", () => {
  beforeEach(() => {
    wsStore().set(structuredClone(initial));
  });

  afterEach(() => {
    mock.restoreAll();
    wsStore().set(structuredClone(initial));
    toastStore.set({ items: [] });
  });

  for (const mode of ["late request", "late response", "reject first", "reject second"]) {
    it(`keeps both sentences in sync with saved marks and reports failures: ${mode}`, async () => {
      const saved = new Set<number>();
      const release = deferred();
      const started = deferred();
      wsStore().set({ sid: "meeting-highlight" });
      mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
        if (!highlightUrl(url)) return Response.json({ segments: LINES, highlights: [...saved] });
        const { index } = JSON.parse(String(init?.body));
        if (index === 0) {
          started.resolve();
          if (mode === "late request") await release.promise;
        }
        const denied = mode === (index === 0 ? "reject first" : "reject second");
        if (!denied) saved.add(index);
        const response = denied
          ? Response.json({ ok: false, error: "저장할 수 없습니다." }, { status: 403 })
          : Response.json({ ok: true, highlights: [...saved] });
        if (index === 0) await release.promise;
        return response;
      });
      const op = wsOp();
      await op.loadTranscript();
      const first = op.toggleTranscriptHighlight(0);
      await started.promise;
      await op.toggleTranscriptHighlight(1);
      release.resolve();
      await first;
      const expected = mode === "reject first" ? [1] : mode === "reject second" ? [0] : [0, 1];
      assert.deepEqual(wsStore().get().transcript.highlights, expected);
      assert.equal(toastStore.get().items.some((item) => item.tone === "warn"), mode.startsWith("reject"));
      await op.loadTranscript();
      assert.deepEqual(wsStore().get().transcript.highlights, expected);
    });
  }

  for (const delay of ["write request", "write response", "read response"]) {
    for (const mark of [true, false]) {
      for (const denied of [false, true]) {
        it(`refreshes during a ${denied ? "refused" : "saved"} ${mark ? "mark" : "clear"} with a late ${delay}`, async () => {
          const started = deferred();
          const write = deferred();
          const read = deferred();
          const before = mark ? [] : [0];
          const after = denied ? before : mark ? [0] : [];
          wsStore().set({ sid: "meeting-highlight", transcript: {
            status: "ready", segments: LINES, revision: "same", highlights: before, error: "",
          } });
          mock.method(globalThis, "fetch", async (url: string) => {
            if (highlightUrl(url)) {
              started.resolve();
              await write.promise;
              return denied ? Response.json({ ok: false, error: "저장할 수 없습니다." }, { status: 403 })
                : Response.json({ ok: true, highlights: after });
            }
            const marks = delay === "write response" ? after : before;
            await read.promise;
            return Response.json({ segments: LINES, transcript_revision: "same", highlights: [...marks, 1] });
          });
          const op = wsOp();
          const pending = op.toggleTranscriptHighlight(0);
          await started.promise;
          const refresh = op.loadTranscript();
          if (delay === "read response") {
            write.resolve();
            await pending;
            assert.equal(toastStore.get().items.length, 0);
          }
          read.resolve();
          await refresh;
          write.resolve();
          await pending;
          assert.deepEqual(wsStore().get().transcript.highlights, [...after, 1]);
          assert.deepEqual(toastStore.get().items.map((item) => item.tone), denied ? ["warn"] : []);
        });
      }
    }
  }

  it("applies a saved sentence only after the latest read finishes its last page", async () => {
    const write = deferred();
    const lastPage = deferred();
    const reading = deferred();
    const stale = deferred();
    wsStore().set({ sid: "meeting-highlight", transcript: {
      status: "ready", segments: LINES, revision: "same", highlights: [], error: "",
    } });
    let reads = 0;
    mock.method(globalThis, "fetch", async (url: string) => {
      if (highlightUrl(url)) {
        await write.promise;
        return Response.json({ ok: true, highlights: [1] });
      }
      if (++reads === 1) {
        await stale.promise;
        return Response.json({ segments: LINES, transcript_revision: "old" });
      }
      if (url.endsWith("offset=0")) {
        return Response.json({ segments: [LINES[0]], next_offset: 1, transcript_revision: "same", highlights: [0] });
      }
      reading.resolve();
      await lastPage.promise;
      return Response.json({ segments: [LINES[1]], transcript_revision: "same" });
    });
    const op = wsOp();
    const pending = op.toggleTranscriptHighlight(1);
    const old = op.loadTranscript();
    const latest = op.loadTranscript();
    await reading.promise;
    write.resolve();
    await pending;
    stale.resolve();
    await old;
    assert.equal(wsStore().get().transcript.status, "loading");
    lastPage.resolve();
    await latest;
    assert.deepEqual(wsStore().get().transcript.highlights, [0, 1]);
  });

  it("binds the click to its transcript and ignores the reply after retranscription", async () => {
    const release = deferred();
    let revision = "first";
    let posted: unknown;
    wsStore().set({ sid: "meeting-highlight" });
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (!highlightUrl(url)) return Response.json({ segments: LINES, transcript_revision: revision });
      posted = JSON.parse(String(init?.body)).transcript_revision;
      await release.promise;
      return Response.json({ ok: true, highlights: [1] });
    });
    const op = wsOp();
    await op.loadTranscript();
    const pending = op.toggleTranscriptHighlight(1);
    revision = "second";
    await op.loadTranscript();
    release.resolve();
    await pending;
    assert.deepEqual(wsStore().get().transcript.highlights, []);
    assert.equal(posted, "first");
  });

  it("keeps a later clear when another response already showed the pending mark", async () => {
    const release = deferred();
    const sent = deferred();
    wsStore().set({ sid: "meeting-highlight", transcript: { status: "ready", segments: LINES, error: "", highlights: [] } });
    mock.method(globalThis, "fetch", async (_url: string, init?: RequestInit) => {
      const { index, highlight } = JSON.parse(String(init?.body));
      if (index === 0 && highlight) {
        sent.resolve();
        await release.promise;
        return Response.json({ ok: true, highlights: [0] });
      }
      return Response.json({ ok: true, highlights: highlight ? [0, 1] : [1] });
    });
    const op = wsOp();
    const first = op.toggleTranscriptHighlight(0);
    await sent.promise;
    await op.toggleTranscriptHighlight(1);
    assert.deepEqual(wsStore().get().transcript.highlights, [0, 1]);
    await op.toggleTranscriptHighlight(0);
    release.resolve();
    await first;
    assert.deepEqual(wsStore().get().transcript.highlights, [1]);
  });

  it("keeps the transcript readable and blocks edits until highlights can be read", async () => {
    let posts = 0;
    let marks: number[] | null = null;
    wsStore().set({ sid: "meeting-highlight" });
    mock.method(globalThis, "fetch", async (url: string) => {
      if (highlightUrl(url)) posts++;
      return Response.json({ ok: true, segments: LINES, highlights: marks });
    });
    await wsOp().loadTranscript();
    assert.deepEqual(wsStore().get().transcript.segments, LINES);
    assert.ok(wsStore().get().transcript.error);
    await wsOp().toggleTranscriptHighlight(0);
    assert.equal(posts, 0);
    marks = [1];
    await wsOp().loadTranscript();
    assert.equal(wsStore().get().transcript.error, "");
    assert.deepEqual(wsStore().get().transcript.highlights, [1]);
  });

  it("refuses to join pages from different transcript revisions", async () => {
    wsStore().set({ sid: "meeting-highlight" });
    mock.method(globalThis, "fetch", async (url: string) => Response.json(url.endsWith("offset=0")
      ? { segments: [LINES[0]], next_offset: 1, transcript_revision: "first", highlights: [1] }
      : { segments: [LINES[1]], next_offset: null, transcript_revision: "second" }));
    await wsOp().loadTranscript();
    assert.equal(wsStore().get().transcript.status, "error");
    assert.deepEqual(wsStore().get().transcript.highlights, []);
  });

  it("reads saved highlights when opening a meeting again", async () => {
    wsStore().set({ sid: "meeting-highlight" });
    mock.method(globalThis, "fetch", async () => Response.json({
      ok: true, segments: LINES, next_offset: null, highlights: [1],
    }));
    await wsOp().loadTranscript();
    assert.deepEqual(wsStore().get().transcript.highlights, [1]);
  });

  it("sends a manual toggle, then persists the server's full highlight set", async () => {
    const posts: Record<string, any>[] = [];
    wsStore().set({ sid: "meeting-highlight", transcript: { status: "ready", segments: LINES, error: "", highlights: [] } });
    const saved = [1];
    mock.method(globalThis, "fetch", async (url: string, init?: RequestInit) => {
      if (highlightUrl(url)) {
        posts.push(JSON.parse(String(init?.body)));
        return Response.json({ ok: true, session_id: "meeting-highlight", index: posts.at(-1)?.index,
          highlight: posts.at(-1)?.highlight, highlights: saved });
      }
      return Response.json({ ok: true, segments: LINES, next_offset: null, highlights: saved });
    });
    await wsOp().toggleTranscriptHighlight(1);
    assert.deepEqual(posts, [{ session_id: "meeting-highlight", index: 1, highlight: true }]);
    assert.deepEqual(wsStore().get().transcript.highlights, [1]);
    saved.length = 0;
    await wsOp().toggleTranscriptHighlight(1);
    assert.deepEqual(posts[1], { session_id: "meeting-highlight", index: 1, highlight: false });
    assert.deepEqual(wsStore().get().transcript.highlights, []);
  });

  it("refuses an out-of-range index without sending a request", async () => {
    wsStore().set({ sid: "meeting-highlight", transcript: { status: "ready", segments: LINES, error: "", highlights: [] } });
    let calls = 0;
    mock.method(globalThis, "fetch", async () => { calls += 1; return Response.json({ ok: true }); });
    await wsOp().toggleTranscriptHighlight(5);
    assert.equal(calls, 0);
    assert.deepEqual(wsStore().get().transcript.highlights, []);
  });

  it("keeps the previous highlights when the server refuses the write", async () => {
    wsStore().set({ sid: "meeting-highlight", transcript: { status: "ready", segments: LINES, error: "", highlights: [0] } });
    mock.method(globalThis, "fetch", async () => Response.json({ ok: false, error: "권한이 없습니다." }, { status: 403 }));
    await wsOp().toggleTranscriptHighlight(1);
    assert.deepEqual(wsStore().get().transcript.highlights, [0]);
  });

  it("does not write into another meeting after a session switch during the request", async () => {
    wsStore().set({ sid: "meeting-A", transcript: { status: "ready", segments: LINES, error: "", highlights: [] } });
    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    mock.method(globalThis, "fetch", async () => {
      await gate;
      return Response.json({ ok: true, highlights: [1] });
    });
    const pending = wsOp().toggleTranscriptHighlight(1);
    wsStore().set({ sid: "meeting-B", transcript: { status: "ready", segments: LINES, error: "", highlights: [2] } });
    release();
    await pending;
    assert.deepEqual(wsStore().get().transcript.highlights, [2]);
  });
});
