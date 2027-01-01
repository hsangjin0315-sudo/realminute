import { test } from "node:test";
import assert from "node:assert/strict";

Object.defineProperty(globalThis, "document", {
  configurable: true,
  value: { getElementById: () => ({ dataset: { features: "app-header accounts upload-90mb wiki wiki-menu", admin: "1" } }), addEventListener: () => {} },
});
const { wikiNotice, wsOp, wsStore } = await import("./workspace-store.ts");
const { wikiPrivateStore, wikiPrivateView } = await import("./wiki-private.ts");
Reflect.deleteProperty(globalThis, "document");

const PUBLISH_OFF = { reference: { connected: true }, publish: { connected: false, state: "off" } };

test("a product server admin sees no recovery notice for an absent publisher", async (t) => {
  wsStore().set({ sid: "meeting-a", currentVersion: 2 });
  t.mock.method(globalThis, "fetch", async () => Response.json({
    phase: "ingest_unknown",
    reason_code: "ingest_backend_missing",
    action: "none",
    wiki_directions: PUBLISH_OFF,
    action_detail: "위키 등록이 연결되지 않았습니다. 회의록은 저장돼 있으니 내려받기·복사로 이용하세요.",
  }));
  await wsOp().refreshRecoveryStatus();
  assert.equal(wsStore().get().recoveryLine, "");
});

test("a publish-off refusal does not become a recurring recovery warning", async (t) => {
  wsStore().set({ sid: "meeting-a", currentVersion: 2 });
  t.mock.method(globalThis, "fetch", async () => Response.json({
    phase: "ingest_failed",
    reason_code: "ingest_runner_missing",
    action: "wiki_resume",
    wiki_directions: PUBLISH_OFF,
    action_detail: "위키 등록이 연결되지 않았습니다. — 위키에 반영을 다시 요청하세요.",
  }));
  await wsOp().refreshRecoveryStatus();
  assert.equal(wsStore().get().recoveryLine, "");
  assert.equal(wsStore().get().recovery?.reason_code, "ingest_runner_missing");
});

test("a product server admin still sees guidance for an actual wiki ingest failure", async (t) => {
  const line = "위키 반영에 실패했습니다. 반영을 이어하세요.";
  wsStore().set({ sid: "meeting-a", currentVersion: 2 });
  t.mock.method(globalThis, "fetch", async () => Response.json({
    phase: "ingest_failed",
    reason_code: "ingest_submit_failed",
    action: "wiki_resume",
    wiki_directions: { reference: { connected: true }, publish: { connected: true, state: "connected" } },
    action_detail: line,
  }));
  await wsOp().refreshRecoveryStatus();
  assert.equal(wsStore().get().recoveryLine, line);
  assert.equal(wsStore().get().wikiBtnLabel, "반영 이어하기");
});

test("only an actual publish attempt shows the two directions separately", async (t) => {
  const message = "자료 참고(읽기): 연결됨 · 위키 올리기(쓰기): 꺼짐. 회의록은 내려받기·복사로 이용하세요.";
  wsStore().set({ sid: "meeting-a", currentVersion: 2, wikiLine: "", wikiStatusError: false, wikiErrorRetry: null, wikiBlocked: false });
  t.mock.method(globalThis, "fetch", async (input: string | URL | Request) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.pathname : input.url;
    if (url.includes("/api/meetings/wiki/request")) {
      return Response.json({ ok: false, block: "wiki-publish-off", error: message, wiki_directions: PUBLISH_OFF }, { status: 503 });
    }
    return Response.json({ ok: true, wiki_directions: PUBLISH_OFF });
  });
  await wsOp().onWikiReflect();
  const cur = wsStore().get();
  assert.match(cur.wikiLine, /참고\(읽기\).*연결됨/);
  assert.match(cur.wikiLine, /올리기\(쓰기\).*꺼짐/);
  assert.equal(cur.wikiErrorRetry, null);
  assert.equal(cur.wikiBlocked, true);
  const notice = wikiNotice(cur);
  assert.equal(notice?.alert, true);
  assert.equal(notice?.retry, null);
});

test("a delayed status query does not clear the publish refusal just shown", async (t) => {
  const message = "자료 참고(읽기): 연결됨 · 위키 올리기(쓰기): 연결 안 됨. 회의록은 내려받기·복사로 이용하세요.";
  wsStore().set({ sid: "meeting-a", currentVersion: 2, wikiLine: "", wikiStatusError: false, wikiErrorRetry: null, wikiBlocked: false });
  let settle!: (response: Response) => void;
  const status = new Promise<Response>((resolve) => { settle = resolve; });
  t.mock.method(globalThis, "fetch", (input: string | URL | Request) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.pathname : input.url;
    if (url.includes("/api/meetings/wiki/request")) {
      return Promise.resolve(Response.json({ ok: false, block: "wiki-publish-unconnected", error: message, wiki_directions: PUBLISH_OFF }, { status: 503 }));
    }
    if (url.includes("/api/meetings/wiki/status")) return status;
    return Promise.resolve(Response.json({ ok: true, wiki_directions: PUBLISH_OFF }));
  });
  const pending = wsOp().refreshWikiStatus();
  await wsOp().onWikiReflect();
  const afterClick = wikiNotice(wsStore().get());
  assert.equal(afterClick?.line, message);
  assert.equal(afterClick?.alert, true);
  settle(Response.json({ ok: true, version: 2, request: null, wiki_directions: PUBLISH_OFF }));
  await pending;
  assert.deepEqual(wikiNotice(wsStore().get()), afterClick);
});

for (const status of [200, 503]) {
  test(`a delayed ${status} wiki read keeps the private refusal and shows remaining documents`, async (t) => {
    const sid = `private-${status}`;
    wsStore().set({ sid, currentVersion: 1, recovery: null });
    let finish!: (response: Response) => void;
    const read = new Promise<Response>((resolve) => { finish = resolve; });
    const error = "비공개 회의록은 위키에 반영할 수 없습니다.";
    t.mock.method(globalThis, "fetch", async (url: string) => {
      if (url.includes("/wiki/status")) return read;
      assert.equal(url, "/api/meetings/wiki/request");
      return Response.json({ ok: false, block: "private", error }, { status: 409 });
    });
    const pending = wsOp().refreshWikiStatus();
    await wsOp().onWikiReflect();
    const refusal = wikiNotice(wsStore().get());
    assert.ok(refusal?.alert && refusal.line.includes(error));
    finish(Response.json({
      ...(status === 200 ? { ok: true, request: { status: "done" } } : { ok: false, block: "wiki-unconnected" }),
      private_leftover: true, leftover_documents: ["meetings/demo.md"], withdraw_button: status === 200,
    }, { status }));
    await pending;
    assert.deepEqual(wikiNotice(wsStore().get()), refusal);
    const state = wikiPrivateStore.get();
    const notice = wikiPrivateView(state);
    assert.match(notice?.title ?? "", /비공개.*남아/);
    assert.deepEqual(state.documents, ["meetings/demo.md"]);
    assert.equal(notice?.button, status === 200 ? "위키에서 내리기" : null);
  });
}
