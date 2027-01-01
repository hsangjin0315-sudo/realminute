import assert from "node:assert/strict";
import test from "node:test";
import { parseSnapshot, parseViewerCaption, setCaptionTranslation } from "./caption-results.ts";
import { filterTranslationLanguages, TRANSLATION_LANGUAGES, translationLanguageName } from "./caption-translation-languages.ts";

const SID = "session-1";
const RUN = "abcdef0123456789abcdef0123456789abcdef0123456789".slice(0, 32);
const RATE = 48000;

function runOf(generation: AbortSignal) {
  return { sid: SID, run: RUN, sampleRate: RATE, generation } as unknown as Parameters<typeof parseSnapshot>[1];
}

function segment(id: number, kind: string, text: string, revision = 1, extra: Record<string, unknown> = {}) {
  return {
    id, revision, kind, text,
    first_seq: 0, last_seq: 0, start_sample: 0, end_sample: 240,
    ...extra,
  };
}

function envelope(over: Record<string, unknown> = {}) {
  return {
    ok: true,
    snapshot: {
      session_id: SID, run: RUN, sample_rate: RATE, cursor: 1, reset: true,
      evicted_through: 0, state: { status: "active", input_gaps: 0 },
      finals: [], partial: null, ...over,
    },
  };
}

function viewerPayload(over: Record<string, unknown> = {}) {
  return {
    ok: true,
    captions: {
      finals: [], partial: null, input_gaps: 0, ...over,
    },
  };
}

test("translation omitted keeps source captions", () => {
  const controller = new AbortController();
  try {
    const accepted = parseSnapshot(envelope({ finals: [segment(1, "final", "가")] }), runOf(controller.signal));
    assert.equal(accepted.kind, "accepted");
    if (accepted.kind === "accepted") {
      assert.equal(accepted.value.translation, undefined);
      assert.equal(accepted.value.finals[0]?.translation, undefined);
    }
    const viewer = parseViewerCaption(viewerPayload({ finals: [{ id: 1, revision: 1, text: "가" }] }));
    assert.ok(viewer && typeof viewer === "object" && "finals" in viewer);
    if (viewer && typeof viewer === "object" && "finals" in viewer) {
      assert.equal(viewer.translation, undefined);
    }
  } finally {
    controller.abort();
  }
});

test("active translation carries pending translated unavailable finals", () => {
  const controller = new AbortController();
  try {
    const accepted = parseSnapshot(envelope({
      finals: [
        segment(1, "final", "가", 1, { translation: { status: "pending", text: null, reason: null } }),
        segment(2, "final", "나", 1, { translation: { status: "translated", text: "Hello", reason: null } }),
        segment(3, "final", "다", 1, { translation: { status: "unavailable", text: null, reason: "quota" } }),
      ],
      translation: { status: "active", target_language: "en", reason: null },
    }), runOf(controller.signal));
    assert.equal(accepted.kind, "accepted");
    if (accepted.kind === "accepted") {
      assert.deepEqual(accepted.value.translation, { status: "active", targetLanguage: "en", reason: null });
      assert.deepEqual(accepted.value.finals[0]?.translation, { status: "pending", text: null, reason: null });
      assert.deepEqual(accepted.value.finals[1]?.translation, { status: "translated", text: "Hello", reason: null });
      assert.deepEqual(accepted.value.finals[2]?.translation, { status: "unavailable", text: null, reason: "quota" });
    }
    const viewer = parseViewerCaption(viewerPayload({
      finals: [
        { id: 1, revision: 1, text: "가", translation: { status: "pending", text: null, reason: null } },
        { id: 2, revision: 1, text: "나", translation: { status: "translated", text: "Hello", reason: null } },
        { id: 3, revision: 1, text: "다", translation: { status: "unavailable", text: null, reason: "busy" } },
      ],
      translation: { status: "active", target_language: "en", reason: null },
    }));
    assert.ok(viewer && typeof viewer === "object" && "finals" in viewer);
    if (viewer && typeof viewer === "object" && "finals" in viewer) {
      assert.deepEqual(viewer.translation, { status: "active", targetLanguage: "en", reason: null });
      assert.deepEqual(viewer.finals[1]?.translation, { status: "translated", text: "Hello", reason: null });
    }
  } finally {
    controller.abort();
  }
});

test("degraded and halted run states stay accepted", () => {
  const controller = new AbortController();
  try {
    for (const state of [
      { status: "degraded", target_language: "en", reason: "slow" },
      { status: "halted", target_language: "ko", reason: "quota" },
    ]) {
      const accepted = parseSnapshot(envelope({ translation: state }), runOf(controller.signal));
      assert.equal(accepted.kind, "accepted");
      if (accepted.kind === "accepted") {
        assert.equal(accepted.value.translation?.status, state.status);
      }
      const viewer = parseViewerCaption(viewerPayload({ translation: state }));
      assert.ok(viewer && typeof viewer === "object" && "translation" in viewer);
    }
  } finally {
    controller.abort();
  }
});

test("malformed translation fails open on source segments", () => {
  const controller = new AbortController();
  try {
    const accepted = parseSnapshot(envelope({
      finals: [
        segment(1, "final", "가", 1, { translation: { status: "bogus", text: "x", reason: null } }),
        segment(2, "final", "나", 1, { translation: { status: "translated", text: 42, reason: null } }),
        segment(3, "final", "다", 1, { translation: { status: "translated", text: "ok", reason: 7 } }),
      ],
      translation: { status: "maybe", target_language: "en", reason: null },
    }), runOf(controller.signal));
    assert.equal(accepted.kind, "accepted");
    if (accepted.kind === "accepted") {
      assert.equal(accepted.value.translation, undefined);
      for (const line of accepted.value.finals) {
        assert.equal(line.translation, undefined);
      }
    }
    const huge = "x".repeat(5000);
    const oversized = parseSnapshot(envelope({
      finals: [segment(1, "final", "가", 1, { translation: { status: "translated", text: huge, reason: null } })],
      translation: { status: "active", target_language: "en", reason: null },
    }), runOf(controller.signal));
    assert.equal(oversized.kind, "accepted");
    if (oversized.kind === "accepted") {
      assert.equal(oversized.value.finals[0]?.translation, undefined);
      assert.deepEqual(oversized.value.translation, { status: "active", targetLanguage: "en", reason: null });
    }
    const viewer = parseViewerCaption(viewerPayload({
      finals: [{ id: 1, revision: 1, text: "가", translation: { status: "nope", text: "x", reason: null } }],
      translation: { status: "broken", target_language: 42, reason: null },
    }));
    assert.ok(viewer && typeof viewer === "object" && "finals" in viewer);
    if (viewer && typeof viewer === "object" && "finals" in viewer) {
      assert.equal(viewer.translation, undefined);
      assert.equal(viewer.finals[0]?.translation, undefined);
    }
  } finally {
    controller.abort();
  }
});

test("setCaptionTranslation posts shaped body and parses success", async () => {
  const previous = globalThis.fetch;
  const seen: Array<{ url: string; init: Record<string, unknown> }> = [];
  globalThis.fetch = (async (url: unknown, init: unknown) => {
    seen.push({ url: String(url), init: (init ?? {}) as Record<string, unknown> });
    return new Response(JSON.stringify({ ok: true, translation: { status: "active", target_language: "en", reason: null } }), { status: 200 });
  }) as typeof fetch;
  try {
    const result = await setCaptionTranslation(SID, RUN, "en");
    assert.deepEqual(result, { ok: true, translation: { status: "active", targetLanguage: "en", reason: null } });
    assert.equal(seen.length, 1);
    assert.equal(seen[0]?.url, "/api/meetings/captions/translation");
    const init = seen[0]?.init ?? {};
    assert.equal(init.method, "POST");
    assert.equal(init.credentials, "same-origin");
    assert.deepEqual(init.headers, { "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/json" });
    assert.deepEqual(JSON.parse(String((init.body as string) ?? "")), { session_id: SID, run: RUN, target_language: "en" });
    assert.ok(init.signal instanceof AbortSignal);
  } finally {
    globalThis.fetch = previous;
  }
});

test("setCaptionTranslation sends null to switch off and reports refusal", async () => {
  const previous = globalThis.fetch;
  const bodies: unknown[] = [];
  globalThis.fetch = (async (_url: unknown, init: unknown) => {
    try {
      bodies.push(JSON.parse(String(((init ?? {}) as Record<string, unknown>).body ?? "")));
    } catch {}
    return new Response(JSON.stringify({ ok: false, block: "caption-stale-run", error: "stale" }), { status: 409 });
  }) as typeof fetch;
  try {
    const result = await setCaptionTranslation(SID, RUN, null);
    assert.equal(result.ok, false);
    assert.equal(result.error, "stale");
    assert.deepEqual(bodies[0], { session_id: SID, run: RUN, target_language: null });
  } finally {
    globalThis.fetch = previous;
  }
});

test("setCaptionTranslation never throws on network faults", async () => {
  const previous = globalThis.fetch;
  globalThis.fetch = (async () => {
    throw new Error("down");
  }) as typeof fetch;
  try {
    const result = await setCaptionTranslation(SID, RUN, "ko");
    assert.equal(result.ok, false);
    assert.equal(typeof result.error, "string");
  } finally {
    globalThis.fetch = previous;
  }
  globalThis.fetch = (async () => {
    throw new DOMException("aborted", "AbortError");
  }) as typeof fetch;
  try {
    const result = await setCaptionTranslation(SID, RUN, "ko");
    assert.deepEqual(result, { ok: false, error: "timeout" });
  } finally {
    globalThis.fetch = previous;
  }
  globalThis.fetch = (async () => new Response("not json", { status: 200 })) as typeof fetch;
  try {
    const result = await setCaptionTranslation("x" as unknown as string, RUN, "ko");
    assert.equal(result.ok, false);
  } finally {
    globalThis.fetch = previous;
  }
  assert.equal(globalThis.fetch, previous);
});

test("TRANSLATION_LANGUAGES is sorted in Korean alphabetical order and searchable", () => {
  const names = TRANSLATION_LANGUAGES.map(([, name]) => name);
  const sorted = [...names].sort((a, b) => a.localeCompare(b, "ko"));
  assert.deepEqual(names, sorted);
  assert.equal(translationLanguageName("ru"), "러시아어");
  assert.ok(filterTranslationLanguages("러시아").some(([code]) => code === "ru"));
  assert.ok(filterTranslationLanguages("russian").some(([code]) => code === "ru"));
  assert.ok(filterTranslationLanguages("ru").some(([code]) => code === "ru"));
  assert.deepEqual(filterTranslationLanguages("zzzzzz"), []);
});
