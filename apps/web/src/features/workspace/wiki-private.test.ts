import { test } from "node:test";
import assert from "node:assert/strict";
import { confirmStore } from "../../lib/confirm.ts";
import {
  wikiPrivateProjectChanged, wikiPrivateRead, wikiPrivateRefused, wikiPrivateStore, wikiPrivateView, withdrawFromWiki,
} from "./wiki-private.ts";

const view = () => wikiPrivateView(wikiPrivateStore.get());

async function answer(ok: boolean): Promise<string> {
  for (let i = 0; i < 20 && !confirmStore.get().ask; i++) await new Promise((r) => setTimeout(r, 0));
  const ask = confirmStore.get().ask!;
  ask.resolve(ok);
  await new Promise((r) => setTimeout(r, 1));
  return ask.confirmLabel;
}

function server(status: number, body: object): string[] {
  const asked: string[] = [];
  globalThis.fetch = (async (input: string | URL | Request) => {
    asked.push(String(input));
    return Response.json(body, { status });
  }) as typeof fetch;
  return asked;
}

test("what each state of a meeting on the wiki offers", () => {
  const sid = "table";
  const cases: [Record<string, boolean>, boolean, string | null | undefined][] = [
    [{}, false, undefined],
    [{ withdraw_button: true }, false, "위키에서 내리고 비공개로 바꾸기"],
    [{}, true, "위키에서 내리고 비공개로 바꾸기"],
    [{ private_leftover: true, withdraw_button: true }, false, "위키에서 내리기"],
    [{ private_leftover: true }, false, null],
  ];
  for (const [status, refused, button] of cases) {
    wikiPrivateRead("other", {});
    wikiPrivateRead(sid, status);
    if (refused) wikiPrivateRefused(sid);
    assert.equal(view()?.button, button, JSON.stringify([status, refused]));
  }
});

test("a refusal stays while the meeting keeps its project", () => {
  wikiPrivateRead("other", {});
  wikiPrivateRefused("moved");
  assert.equal(wikiPrivateProjectChanged("moved", "fixed/p1"), false);
  assert.equal(wikiPrivateProjectChanged("moved", "fixed/p1"), false);
  assert.equal(wikiPrivateStore.get().refused, true);
  assert.equal(wikiPrivateProjectChanged("moved", "/"), true);
  assert.equal(wikiPrivateStore.get().refused, false);
});

test("nothing is sent until the person confirms", async () => {
  wikiPrivateRefused("cancel");
  const asked = server(200, { ok: true });
  const run = withdrawFromWiki("cancel", () => assert.fail("not withdrawn"));
  await answer(false);
  await run;
  assert.deepEqual(asked, []);
  assert.equal(wikiPrivateStore.get().refused, true);
});

test("a withdrawal clears the notice and hands back the meeting", async () => {
  wikiPrivateRefused("done");
  const asked = server(200, { ok: true, made_private: true, session: { session_id: "done" } });
  let got: unknown;
  const run = withdrawFromWiki("done", (session) => { got = session; });
  assert.equal(await answer(true), "내리고 비공개");
  await run;
  assert.equal(asked.length, 1);
  assert.deepEqual(got, { session_id: "done" });
  assert.equal(view(), null);
});

test("a document that could not be withdrawn stays listed, private, and can be tried again", async () => {
  wikiPrivateRead("left", { withdraw_button: true });
  wikiPrivateRefused("left");
  server(200, { ok: true, made_private: true, remaining: true, documents: ["meetings/a.md"] });
  const run = withdrawFromWiki("left", () => {});
  await answer(true);
  await run;
  const state = wikiPrivateStore.get();
  assert.deepEqual([state.leftover, state.documents, state.busy], [true, ["meetings/a.md"], false]);
  assert.equal(view()?.button, "위키에서 내리기");
  wikiPrivateRead("left", { private_leftover: true, withdraw_button: false, leftover_documents: ["meetings/a.md"] });
  assert.equal(view()?.button, null);
  assert.match(view()!.desc, /직접 지우거나/);
});

test("a request that fails says why and keeps the button", async () => {
  wikiPrivateRead("stuck", { private_leftover: true, withdraw_button: true });
  server(409, { ok: false, block: "busy", error: "합성 사유" });
  const run = withdrawFromWiki("stuck", () => assert.fail("not withdrawn"));
  assert.equal(await answer(true), "위키에서 내리기");
  await run;
  assert.equal(wikiPrivateStore.get().error, "합성 사유");
  assert.equal(view()?.button, "위키에서 내리기");
});

test("an answer that arrives after another meeting opened is not written over it", async () => {
  wikiPrivateRefused("first");
  server(409, { ok: false, error: "합성 사유" });
  const run = withdrawFromWiki("first", () => assert.fail("not withdrawn"));
  await answer(true);
  wikiPrivateRead("second", {});
  await run;
  assert.deepEqual([wikiPrivateStore.get().sid, wikiPrivateStore.get().error], ["second", ""]);
});
