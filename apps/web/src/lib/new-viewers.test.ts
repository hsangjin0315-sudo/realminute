import assert from "node:assert/strict";
import { afterEach, beforeEach, it } from "node:test";
import { changeMeetingGrant } from "../features/access/access-store.ts";
import type { InfoCasBody } from "../features/note/info-sync.ts";
import { createInfoServer, testCodec, unitsOf } from "../features/note/info-sync-fake.ts";
import { closeNoteInfo, openNoteInfo, putInfo, type NoteInfoHost } from "../features/note/note-info.ts";
import { undoInfoChange } from "../features/workspace/info-adapter.ts";
import { confirmStore } from "./confirm.ts";

const realFetch = globalThis.fetch;
const realWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
let posts: { url: string; body: Record<string, unknown> }[];
let answer: (url: string, body: Record<string, unknown>) => { status: number; data: unknown };

const refusal = { status: 409, data: { ok: false, block: "new_viewers", error: "확인 필요" } };
const until = async (done: () => boolean) => {
  for (let i = 0; i < 200 && !done(); i += 1) await new Promise((resolve) => setTimeout(resolve, 5));
  assert.ok(done());
};
const decide = async (ok: boolean) => {
  await until(() => confirmStore.get().ask !== null);
  confirmStore.get().ask!.resolve(ok);
};

beforeEach(() => {
  posts = [];
  Object.defineProperty(globalThis, "window", { configurable: true, value: { setTimeout, clearTimeout, location: { origin: "http://localhost" } } });
  globalThis.fetch = (async (url: string | URL | Request, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
    posts.push({ url: String(url), body });
    const { status, data } = answer(String(url), body);
    return new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
});

afterEach(() => {
  globalThis.fetch = realFetch;
  if (realWindow) Object.defineProperty(globalThis, "window", realWindow);
  else delete (globalThis as { window?: unknown }).window;
});

const confirmed = () => posts.map((p) => p.body.confirm_viewers === true);

for (const ok of [true, false]) {
  it(`a share that adds a viewer is sent again only after a yes (${ok})`, async () => {
    answer = (_url, body) => body.confirm_viewers ? { status: 200, data: { ok: true, grants: [{ user: "u2", role: "viewer" }] } } : refusal;
    const change = changeMeetingGrant("s1", "user", "u2", "viewer");
    await decide(ok);
    assert.deepEqual(await change, ok ? [{ user: "u2", role: "viewer" }] : null);
    assert.deepEqual(confirmed(), ok ? [false, true] : [false]);
  });

  it(`an undone project change is sent again only after a yes (${ok})`, async () => {
    answer = (_url, body) => body.confirm_viewers ? { status: 200, data: { ok: true } } : refusal;
    const change = undoInfoChange("s1", "c1", "undo");
    await decide(ok);
    await change;
    assert.deepEqual(confirmed(), ok ? [false, true] : [false]);
  });

  it(`a move in the note is stored only after a yes, and the other fields do not wait (${ok})`, async () => {
    const server = createInfoServer(unitsOf(), {}, () => {});
    answer = (_url, body) => {
      const cas = body as unknown as InfoCasBody;
      const asks = cas.info_cas.project && !cas.confirm_viewers;
      const { project, ...rest } = cas.info_cas;
      const { data } = server.cas({ ...cas, info_cas: asks ? rest : cas.info_cas });
      if (asks) {
        const now = server.read().info.project;
        data.info_results.project = { status: "invalid", reason: "new_viewers", ...now };
      }
      return { status: 200, data: { ok: true, ...data } };
    };
    const said: string[] = [];
    const host: NoteInfoHost = {
      sid: "s1", revision: "", codec: testCodec, writable: () => true, shown: () => true, show: () => {}, retain: () => {},
      status: (msg) => { said.push(msg.kind === "failed" ? msg.reason : msg.kind); },
      writeStart: () => () => {}, gone: () => {}, changed: () => {},
    };
    const read = server.read();
    const link = openNoteInfo(host, { info: read.info, rev: read.info_rev });
    putInfo(link, { projectValue: "p2", venue: "본사" });
    await decide(ok);
    await until(() => link.inflight.size === 0 && said.length > 1);
    closeNoteInfo(link);
    assert.equal(server.units.venue, "본사");
    assert.equal((server.units.project as { project_id: string }).project_id, ok ? "p2" : "");
    assert.equal(said.some((line) => line.startsWith("프로젝트를 바꾸지 않았습니다")), !ok);
  });
}
