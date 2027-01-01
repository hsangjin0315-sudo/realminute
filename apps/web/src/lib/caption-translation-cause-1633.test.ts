import assert from "node:assert/strict";
import test from "node:test";
import { captionTranslationTargetError, setCaptionTranslation } from "./caption-results.ts";

const SID = "session-1";
const RUN = "abcdef0123456789abcdef0123456789".slice(0, 32);

function stubTranslation(status: number, body: unknown) {
  const previous = globalThis.fetch;
  globalThis.fetch = (async () => new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  })) as typeof fetch;
  return () => {
    globalThis.fetch = previous;
  };
}

test("translation permission refusal keeps the server-sent cause", async () => {
  const serverError = "자막 입력은 녹음한 사람만 쓸 수 있습니다.";
  const restore = stubTranslation(403, { ok: false, block: "caption-forbidden", error: serverError });
  try {
    const result = await setCaptionTranslation(SID, RUN, "en");
    assert.equal(result.ok, false);
    assert.equal(result.block, "caption-forbidden");
    const uiText = captionTranslationTargetError(result);
    assert.ok(uiText?.includes(serverError), `server cause lost in: ${uiText}`);
    assert.notEqual(uiText, "자막 번역 설정을 바꾸지 못했습니다. 다시 시도해 주세요.");
  } finally {
    restore();
  }
});

test("translation resync refusal keeps the reload instruction", async () => {
  const serverError = "자막을 처음부터 다시 받아오세요.";
  const restore = stubTranslation(409, { ok: false, block: "caption-stale-run", reset: true, retryable: true, error: serverError });
  try {
    const result = await setCaptionTranslation(SID, RUN, "en");
    assert.equal(result.ok, false);
    assert.equal(result.block, "caption-stale-run");
    assert.equal(captionTranslationTargetError(result), serverError);
  } finally {
    restore();
  }
});

test("translation language refusal keeps the server-sent cause", async () => {
  const serverError = "자막 입력을 받지 못했습니다.";
  const restore = stubTranslation(400, { ok: false, block: "caption-bad-language", error: serverError });
  try {
    const result = await setCaptionTranslation(SID, RUN, "en");
    assert.equal(result.ok, false);
    assert.equal(captionTranslationTargetError(result), serverError);
  } finally {
    restore();
  }
});

test("disabled translation keeps the existing server notice", async () => {
  const restore = stubTranslation(503, { ok: false, block: "caption-translation-disabled", retryable: false, error: "자막 번역을 받지 않습니다." });
  try {
    const result = await setCaptionTranslation(SID, RUN, "en");
    assert.equal(result.ok, false);
    assert.equal(captionTranslationTargetError(result), "이 서버에서는 자막 번역을 사용할 수 없습니다.");
  } finally {
    restore();
  }
});

test("successful translation change shows no error", () => {
  assert.equal(
    captionTranslationTargetError({ ok: true, translation: { status: "active", targetLanguage: "en", reason: null } }),
    null,
  );
});

test("translation failure without a server message falls back to retry", () => {
  assert.equal(
    captionTranslationTargetError({ ok: false, error: "network" }),
    "자막 번역 설정을 바꾸지 못했습니다. 다시 시도해 주세요.",
  );
  assert.equal(
    captionTranslationTargetError({ ok: false, error: "caption-forbidden", block: "caption-forbidden" }),
    "자막 번역 설정을 바꾸지 못했습니다. 다시 시도해 주세요.",
  );
  assert.equal(
    captionTranslationTargetError({ ok: false }),
    "자막 번역 설정을 바꾸지 못했습니다. 다시 시도해 주세요.",
  );
});
