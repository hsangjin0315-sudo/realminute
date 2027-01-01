import { test } from "node:test";
import assert from "node:assert/strict";
import { deleteJSON, postBinary, postJSON, retryable } from "./api.ts";
import { setCaptionTranslation } from "./caption-results.ts";
import { session } from "./csrf.ts";

type Sent = { url: string; token: string | undefined };

function server(signedIn: { user: string; csrf: string } | number) {
  const sent: Sent[] = [];
  let lookups = 0;
  globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
    const token = (init.headers as Record<string, string>)["X-CSRF-Token"];
    if (url === "/auth/session") {
      lookups++;
      return typeof signedIn === "number"
        ? Response.json({ ok: false, error: "로그인한 뒤 다시 시도하세요." }, { status: signedIn })
        : Response.json({ ok: true, ...signedIn });
    }
    sent.push({ url, token });
    return typeof signedIn !== "number" && token === signedIn.csrf
      ? Response.json({ ok: true })
      : Response.json({ ok: false, block: "csrf-stale" }, { status: 403 });
  }) as typeof fetch;
  return { sent, lookups: () => lookups };
}

function openPage() {
  Object.assign(session(), { userId: "u-1", csrf: "old" });
}

const writes = {
  postJSON: () => postJSON("/api/meetings/memo", { text: "메모" }),
  postBinary: () => postBinary("/api/meetings/chunk?seq=1", new Blob(["a"]), "올리기 실패"),
  deleteJSON: () => deleteJSON("/api/meetings/photo", {}, "지우지 못했습니다."),
};

for (const [name, write] of Object.entries(writes)) {
  test(`${name} sends again with the new token after the same account logs in again`, async () => {
    openPage();
    const fake = server({ user: "u-1", csrf: "new" });
    await write();
    assert.deepEqual(fake.sent.map((s) => s.token), ["old", "new"]);
    assert.equal(session().csrf, "new");
  });

  test(`${name} waits, and takes no token, when another account is signed in`, async () => {
    openPage();
    const fake = server({ user: "u-2", csrf: "theirs" });
    await assert.rejects(write(), (err) => retryable(err) && /다른 계정/.test((err as Error).message));
    assert.deepEqual(fake.sent.map((s) => s.token), ["old"]);
    assert.equal(session().csrf, "old");
  });
}

test("a write waits when nobody is signed in any more", async () => {
  openPage();
  server(401);
  await assert.rejects(writes.postBinary(), (err) => retryable(err));
});

test("simultaneous writes look the session up once", async () => {
  openPage();
  const fake = server({ user: "u-1", csrf: "new" });
  await Promise.all([writes.postJSON(), writes.postBinary()]);
  assert.equal(fake.lookups(), 1);
});

test("caption writes recover the same way", async () => {
  openPage();
  const fake = server({ user: "u-1", csrf: "new" });
  assert.equal((await setCaptionTranslation("s", "r", "en")).ok, true);
  assert.deepEqual(fake.sent.map((s) => s.token), ["old", "new"]);
});
