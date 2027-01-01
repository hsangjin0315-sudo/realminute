import assert from "node:assert/strict";
import { test } from "node:test";
import { loadProjectOptions, optionsStore } from "../note/options.ts";
import { ambiguousIds, NAMELESS, removalWarning } from "./projects-api.ts";

test("people who share a name or have none are left to an admin", () => {
  const people = [{ id: "a", name: "Seojin" }, { id: "b", name: "Twin" }, { id: "c", name: "Twin" }, { id: "d", name: NAMELESS }];
  assert.deepEqual([...ambiguousIds(people)].sort(), ["b", "c", "d"]);
});

test("removing yourself warns that only an admin can bring you back", () => {
  const me = { id: "me", name: "Yuna", meetings: 2 };
  assert.match(removalWarning(me, "me", false), /회의 2건[\s\S]*서버 관리자만 다시 넣을 수 있습니다/);
  assert.doesNotMatch(removalWarning(me, "me", true), /서버 관리자만/);
  assert.doesNotMatch(removalWarning(me, "other", false), /서버 관리자만/);
});

test("the project menu follows what the server says", async (t) => {
  let reply: Record<string, unknown> = { projects: [], can_manage: true };
  t.mock.method(globalThis, "fetch", async () => Response.json({ ok: true, ...reply }));
  await loadProjectOptions();
  assert.equal(optionsStore.get().canManage, true);
  reply = { projects: [] };
  await loadProjectOptions();
  assert.equal(optionsStore.get().canManage, false);
});

test("a failed project list keeps the menu of someone who may manage", async (t) => {
  t.mock.method(globalThis, "fetch", async () => Response.json({ ok: false, error: "x", can_manage: true }, { status: 503 }));
  optionsStore.set({ canManage: false });
  await loadProjectOptions();
  assert.equal(optionsStore.get().canManage, true);
});
