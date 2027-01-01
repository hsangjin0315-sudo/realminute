import assert from "node:assert/strict";
import test from "node:test";
import { answerConfirms } from "../../lib/confirm-fake.ts";
import {
  connectFolder, disconnectFolder, folderStatus, isMoving, resetSourceFolderForTest, sourceStore, unreadNotice,
  type FolderState,
} from "./source-folder.ts";

const STATES: FolderState[] = ["reading", "paused", "indexing", "ready", "missing_model", "failed", "unreachable"];

test("every state of a connected folder has its own sentence", () => {
  const said = STATES.map((state) => folderStatus({ supported: true, folder: "/demo", semantic: true, state }));
  assert.equal(new Set(said).size, STATES.length);
  assert.deepEqual(STATES.filter((state) => isMoving({ supported: true, folder: "/demo", state })),
    ["reading", "paused", "indexing"]);
  assert.equal(isMoving({ supported: true, folder: "", state: "reading" }), false);
});

test("missing meaning search and an unreachable folder show different next steps", () => {
  assert.match(folderStatus({ supported: true, state: "missing_model" }), /단어로 찾습니다/);
  assert.match(folderStatus({ supported: true, state: "unreachable" }), /다시 고르세요/);
  assert.doesNotMatch(folderStatus({ supported: true, state: "unreachable" }), /단어로 찾습니다/);
});

test("unread documents are reported, with the reason a PC without a converter has", () => {
  assert.equal(unreadNotice({ supported: true, unread: 0 }), "");
  assert.match(unreadNotice({ supported: true, unread: 2, converter: false }), /문서 2개.*변환 도구가 없어/);
  assert.doesNotMatch(unreadNotice({ supported: true, unread: 2, converter: true }), /변환 도구/);
});

test("connecting posts the folder, and disconnecting asks first", async () => {
  const sent: { method: string; body: unknown }[] = [];
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (url === "/api/source-folder" && init?.method) sent.push({ method: init.method, body: JSON.parse(String(init.body)) });
    return Response.json({ ok: true, supported: true, folder: "/demo", choices: [] });
  }) as typeof fetch;
  resetSourceFolderForTest();

  await connectFolder("/demo");
  assert.equal(sourceStore.get().source?.folder, "/demo");
  let stop = answerConfirms(() => false);
  await disconnectFolder();
  stop();
  stop = answerConfirms(() => true);
  await disconnectFolder();
  stop();
  assert.deepEqual(sent.map((call) => call.method), ["POST", "DELETE"]);
});
