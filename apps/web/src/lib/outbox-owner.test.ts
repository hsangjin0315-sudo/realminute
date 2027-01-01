import { beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { config } from "./config.ts";
import { session, setPageAccount } from "./csrf.ts";
import { openedAs, recordingGate } from "./offline-shell.ts";
import { outbox, temporaryPrincipal, type OutJob } from "./outbox.ts";
import { storeJobsIn } from "./outbox-fake.ts";
import { asProductPage } from "./product-page.ts";

const PRINCIPAL = "realminute:device-recording-principal";
const [ownerPrincipal, otherPrincipal] = ["a".repeat(64), "b".repeat(64)];
const store = new Map<string, string>();
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: {
  getItem: (key: string) => store.get(key) ?? null,
  setItem: (key: string, value: string) => { store.set(key, value); },
  removeItem: (key: string) => { store.delete(key); },
} });
const jobs = new Map<string, OutJob>();
storeJobsIn(() => jobs);
Object.defineProperty(globalThis, "window", { configurable: true, value: new EventTarget() });

const profileAnswers = (answer: () => Response) => { globalThis.fetch = async () => answer(); };
const fails = () => Response.json({ ok: false }, { status: 503 });
const keep = (key: string, owner: Partial<OutJob>) => jobs.set(key, {
  key, origin: "recording", sid: key, step: "recording", produced: 3, elapsedSec: 3, stopBody: {},
  forceShort: false, extraPaths: [], attachments: [], updatedAt: 0, ...owner,
});
const keys = (list: OutJob[]) => list.map((j) => j.key).sort();

beforeEach(async () => {
  jobs.clear(); store.clear(); setPageAccount("confirmed");
  Object.assign(openedAs, { user: "", principal: undefined });
  asProductPage(true); config.deviceOffline = false; config.userEmail = ""; session().userId = "local:a";
  profileAnswers(fails);
  keep("named", { pageAccount: "local:a" });
  keep("named-and-verified", { pageAccount: "local:a", devicePrincipal: ownerPrincipal });
  keep("verified", { devicePrincipal: ownerPrincipal });
  keep("temporary", { devicePrincipal: temporaryPrincipal("local:a") });
  keep("nobody", {});
});

for (const [account, answer, own] of [
  ["local:a", () => Response.json({ principal: ownerPrincipal }), ["named", "named-and-verified", "verified"]],
  ["local:a", fails, ["named", "named-and-verified"]],
  ["local:a", () => { throw new DOMException("Synthetic timeout", "TimeoutError"); }, ["named", "named-and-verified"]],
  ["local:a", () => Response.json({ ok: false }, { status: 401 }), []],
  ["local:b", () => Response.json({ principal: otherPrincipal }), []],
  ["local:b", fails, []],
] as const) {
  test(`a page of ${account} takes exactly its own recordings when the profile answers ${answer}`, async () => {
    session().userId = account;
    profileAnswers(answer);
    await recordingGate();
    assert.deepEqual(keys(await outbox.jobs()), [...own].sort());
    assert.deepEqual(keys(await outbox.others()), [...jobs.keys()].filter((key) => !own.some((o) => o === key)).sort());
  });
}

test("a page known only by e-mail takes its own recordings back too", async () => {
  session().userId = "";
  config.userEmail = "a@example.com";
  keep("by-mail", { pageAccount: "a@example.com" });
  assert.deepEqual(keys(await outbox.jobs()), ["by-mail"]);
  config.userEmail = "b@example.com";
  assert.deepEqual(keys(await outbox.jobs()), []);
});

test("an offline screen takes only recordings of its device profile, until another tab changes the sign-in", async () => {
  config.deviceOffline = true;
  store.set(PRINCIPAL, ownerPrincipal);
  Object.assign(openedAs, { user: "local:a", principal: ownerPrincipal });
  assert.deepEqual(keys(await outbox.jobs()), ["named-and-verified", "verified"]);
  assert.ok(keys(await outbox.others()).includes("named"));
  store.set(PRINCIPAL, otherPrincipal);
  assert.deepEqual(keys(await outbox.jobs()), []);
});
