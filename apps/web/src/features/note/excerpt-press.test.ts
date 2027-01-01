import { afterEach, beforeEach, describe, it, mock } from "node:test";
import assert from "node:assert/strict";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import { optionsStore } from "./options.ts";
import { askToSendExcerpts } from "./press.ts";

const choice = { id: "claude", name: "Claude", sends_to: ["claude"], asks_excerpts: true, excerpts_for: "connection-a" };
const press = { choice: "claude", sends_to: ["claude"] };
let posts: any[] = [];
let stop = () => {};
let asked = 0;

const answer = (ok: boolean, checked = false) => {
  stop = answerConfirms((ask) => { asked += 1; ask.check?.onConfirm(checked); return ok; });
};

beforeEach(() => {
  posts = [];
  asked = 0;
  optionsStore.set({ authorListing: { voice: [], choices: [{ ...choice }] } });
  mock.method(globalThis, "fetch", async (_url: string, init?: RequestInit) => {
    if (typeof init?.body === "string") posts.push(JSON.parse(init.body));
    return Response.json({ ok: true, voice: [], choices: [{ ...choice, asks_excerpts: false }] });
  });
});
afterEach(() => {
  stop();
  mock.restoreAll();
  optionsStore.set({ authorListing: null });
});

describe("company excerpts are sent only after a yes", () => {
  it("leaves the press unmarked when declined", async () => {
    answer(false, true);
    assert.deepEqual(await askToSendExcerpts(press), press);
    assert.deepEqual([asked, posts], [1, []]);
  });

  it("marks only this press when agreed", async () => {
    answer(true);
    assert.deepEqual(await askToSendExcerpts(press), { ...press, excerpts: true, excerpts_for: "connection-a" });
    assert.deepEqual(posts, []);
  });

  it("stops asking once told to", async () => {
    answer(true, true);
    assert.equal((await askToSendExcerpts(press))?.excerpts, true);
    assert.deepEqual(posts, [{ remember_send: "claude", excerpts_for: "connection-a", consent: true }]);
    assert.deepEqual(await askToSendExcerpts(press), press);
    assert.equal(asked, 1);
  });

  it("answers for the connection the box was opened on", async () => {
    stop = answerConfirms((ask) => {
      optionsStore.set({ authorListing: { voice: [], choices: [{ ...choice, excerpts_for: "connection-b" }] } });
      ask.check?.onConfirm(true);
      return true;
    });
    assert.equal((await askToSendExcerpts(press))?.excerpts_for, "connection-a");
    assert.equal(posts[0].excerpts_for, "connection-a");
  });

  it("does not ask when nothing would be written outside", async () => {
    answer(true);
    assert.deepEqual(await askToSendExcerpts({ choice: "claude", sends_to: [] }), { choice: "claude", sends_to: [] });
    assert.equal(asked, 0);
  });
});
