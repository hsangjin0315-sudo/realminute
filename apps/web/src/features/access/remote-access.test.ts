import assert from "node:assert/strict";
import test from "node:test";
import { absoluteAuthLink } from "./accounts-api.ts";
import { createAdmin, openRemoteAccess, reasonToKeepSignInOff, remoteAccessStore, restartApp, saveAddress, turnAccessOff } from "./remote-access.ts";

const DRAFT = { email: "admin@example.com", name: "관리자", password: "synthetic-password-9" };

let countsBehindCachedConnection = { jobs: 0, chunks: 0 };

function fakeDevice(counts: { jobs: number; chunks: number }, notes: Record<string, string> = {}) {
  countsBehindCachedConnection = counts;
  const database = {
    close() {},
    transaction(store: "jobs" | "chunks") {
      const tx = { objectStore: () => ({ count: () => ({ result: countsBehindCachedConnection[store] }) }), oncomplete: () => {} };
      queueMicrotask(() => tx.oncomplete());
      return tx;
    },
  };
  Object.defineProperty(globalThis, "indexedDB", { configurable: true, value: {
    open() {
      const req = { result: database, onsuccess: () => {} };
      queueMicrotask(() => req.onsuccess());
      return req;
    },
  } });
  const keys = Object.keys(notes);
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
    length: keys.length, key: (i: number) => keys[i] ?? null, getItem: (k: string) => notes[k] ?? null,
  } });
}

function fakeServer(reply: (body: any) => Response) {
  const sent: any[] = [];
  globalThis.fetch = (async (_url: string, init?: RequestInit) => {
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (body) sent.push(body);
    return reply(body);
  }) as typeof fetch;
  return sent;
}

const solo = { ok: true, accounts: false, public_url: "", command: "tailscale serve --bg http://127.0.0.1:18877", paired_phones: false };

test("sign-in stays off while this window holds something only it can send", async () => {
  const note = { "ax-meetings-local-note:owner": JSON.stringify({ v: 1, info: { title: "합성 회의" }, blocks: [] }) };

  fakeDevice({ jobs: 0, chunks: 0 });
  assert.match(await reasonToKeepSignInOff(true), /녹음 중/);
  assert.equal(await reasonToKeepSignInOff(false), "");
  for (const counts of [{ jobs: 1, chunks: 0 }, { jobs: 0, chunks: 3 }]) {
    fakeDevice(counts);
    assert.match(await reasonToKeepSignInOff(false), /보내지 않은 녹음/);
  }
  fakeDevice({ jobs: 0, chunks: 0 }, note);
  assert.match(await reasonToKeepSignInOff(false), /작성 중인 노트/);
});

test("a blocked request sends nothing and says why; an allowed one shows the recovery code", async () => {
  const sent = fakeServer((body) => Response.json(body ? { ok: true, recovery_code: "synthetic-code" } : solo));
  fakeDevice({ jobs: 1, chunks: 1 });
  await openRemoteAccess();

  assert.equal(await createAdmin(DRAFT, false), false);
  assert.deepEqual(sent, []);
  assert.match(remoteAccessStore.get().error, /보내지 않은 녹음/);

  fakeDevice({ jobs: 0, chunks: 0 });
  assert.equal(await createAdmin(DRAFT, false), true);
  assert.deepEqual(sent, [{ action: "admin", ...DRAFT }]);
  assert.equal(remoteAccessStore.get().recoveryCode, "synthetic-code");
  assert.equal(remoteAccessStore.get().state?.accounts, false);
});

test("the server's refusal is shown and the saved state is kept", async () => {
  fakeServer((body) => body
    ? Response.json({ ok: false, error: "녹음 중인 회의가 있습니다." }, { status: 409 })
    : Response.json({ ...solo, accounts: true }));
  await openRemoteAccess();

  assert.equal(await saveAddress("https://pc.tailnet.example"), false);
  assert.equal(remoteAccessStore.get().error, "녹음 중인 회의가 있습니다.");
  assert.equal(remoteAccessStore.get().state?.public_url, "");
});

test("invite links follow the address as soon as it is saved or cleared", async () => {
  fakeServer((body) => Response.json({ ...solo, accounts: true, public_url: body?.action === "address" ? body.url : "" }));
  await openRemoteAccess();

  await saveAddress("https://pc.tailnet.example");
  assert.equal(absoluteAuthLink("/signup#token=t"), "https://pc.tailnet.example/signup#token=t");
  await turnAccessOff();
  assert.doesNotMatch(absoluteAuthLink("/signup#token=t"), /tailnet/);
});

test("the app is restarted only when the server agrees, and a browser is told to reopen it", async () => {
  let restarts = 0;
  const desktop = { restart: async () => { restarts++; return { ok: true }; } };
  let recording = true;
  const sent = fakeServer((body) => !body ? Response.json({ ...solo, accounts: true })
    : recording ? Response.json({ ok: false, error: "녹음 중인 회의가 있습니다." }, { status: 409 })
      : Response.json({ ok: true }));
  try {
    Object.defineProperty(globalThis, "window", { configurable: true, value: { realminuteDesktop: desktop } });
    await openRemoteAccess();
    await restartApp();
    assert.equal(restarts, 0);
    assert.equal(remoteAccessStore.get().error, "녹음 중인 회의가 있습니다.");

    recording = false;
    await restartApp();
    assert.equal(restarts, 1);
    assert.deepEqual(sent.at(-1), { action: "restart" });

    Object.defineProperty(globalThis, "window", { configurable: true, value: {} });
    await restartApp();
    assert.match(remoteAccessStore.get().error, /앱을 다시 여세요/);
  } finally {
    Reflect.deleteProperty(globalThis, "window");
  }
});
