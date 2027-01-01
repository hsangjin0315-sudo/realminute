import assert from "node:assert/strict";
import test from "node:test";
import { deleteMyKey, keySavePayload, readMyKey, saveMyKey } from "./my-key-api.ts";

test("a new personal key never enables voice transcription by default", () => {
  assert.deepEqual(keySavePayload({ key: "  synthetic-personal-key-000  " }), {
    key: "synthetic-personal-key-000", voice: false, writes: true,
  });
  assert.deepEqual(keySavePayload({ key: "synthetic-personal-key-000", voice: true, writes: false }), {
    key: "synthetic-personal-key-000", voice: true, writes: false,
  });
  assert.deepEqual(keySavePayload({}), { voice: false, writes: true });
});

test("personal key requests go only to /api/my-key", async () => {
  const sent: { url: string; method: string; body?: unknown; headers: Record<string, string> }[] = [];
  globalThis.fetch = (async (url: string | URL, init?: RequestInit) => {
    sent.push({ url: String(url), method: init?.method ?? "GET",
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
      headers: Object.fromEntries(new Headers(init?.headers).entries()) });
    return Response.json({ ok: true, supported: true, stored: true, voice: false, writes: true });
  }) as typeof fetch;

  await readMyKey();
  await saveMyKey({ key: "synthetic-personal-key-000" });
  await deleteMyKey();

  assert.deepEqual(sent.map((s) => [s.url, s.method]), [
    ["/api/my-key", "GET"], ["/api/my-key", "POST"], ["/api/my-key", "DELETE"],
  ]);
  assert.deepEqual(sent[1].body, { key: "synthetic-personal-key-000", voice: false, writes: true });
  assert.equal(sent[1].headers["x-csrf-token"], undefined);
  assert.deepEqual(sent[2].body, {});
});
