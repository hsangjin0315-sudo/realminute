import assert from "node:assert/strict";
import { before, it } from "node:test";
import type { InfoRead } from "./info-sync.ts";
import type { NoteInfoHost } from "./note-info.ts";
import type { NoteInfo } from "./note-store.ts";
import { testCodec } from "./info-sync-fake.ts";

let info: typeof import("./note-info.ts");
const doc = { activeElement: null as unknown, addEventListener: () => {}, getElementById: () => null, querySelector: () => null };

before(async () => {
  Object.assign(globalThis, {
    window: { setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {}, addEventListener: () => {} },
    document: doc,
  });
  info = await import("./note-info.ts");
});

const unitRead = (venue: string, token: string): InfoRead => ({
  title: { value: "주간 회의", token: "t-title" },
  venue: { value: venue, token },
  agenda: { value: "", token: "t-agenda" },
  meeting_purpose: { value: "auto", token: "t-purpose" },
  author_model: { value: "spark", token: "t-model" },
  participants: { value: { text: "", status: "" }, token: "t-people" },
  project: { value: { project: "", project_source: "", project_id: "" }, token: "t-project" },
});

function venueBox(value: string) {
  const el = {
    dataset: { infoField: "venue" }, value, selectionStart: value.length, selectionEnd: value.length,
    setSelectionRange(a: number, b: number) { el.selectionStart = a; el.selectionEnd = b; },
  };
  doc.activeElement = el;
  return el;
}

async function peerSavesFirst(start: string, typed: string, caret: number, peer: string) {
  globalThis.fetch = (async () => new Response(JSON.stringify({
    ok: true, info_results: { venue: { status: "conflict", value: peer, token: "t-peer" } }, info_rev: "r1", info_rev_before: "r1",
  }))) as typeof fetch;
  const retained: Partial<NoteInfo>[] = [];
  const host: NoteInfoHost = {
    sid: "demo-caret", revision: "r", codec: testCodec, writable: () => true, shown: () => true, show: () => {},
    retain: (changes) => { retained.push(changes); }, status: () => {}, writeStart: () => () => {}, gone: () => {}, changed: () => {},
  };
  const link = info.openNoteInfo(host, { info: unitRead(start, "t-start"), rev: "r0" });
  const el = venueBox(typed);
  el.setSelectionRange(caret, caret);
  info.typeInfo(link, "venue", el);
  info.sendPendingInfo(link);
  while (link.inflight.size) await Promise.all([...link.inflight]);
  info.closeNoteInfo(link);
  return { el, retained };
}

it("my text sent to retention while I type: the caret goes after the teammate's text, not inside it", async () => {
  const { el, retained } = await peerSavesFirst("Hall [v1] north [v2]", "Hall [b2] [v1] north [v2]", 10, "[a7]");
  assert.equal(retained.at(-1)?.venue, "Hall [b2] [v1] north [v2]", "my text was kept");
  assert.equal(el.value, "[a7]");
  assert.deepEqual([el.selectionStart, el.selectionEnd], [4, 4], "the next key lands after [a7], not inside it");
});

it("a teammate's edit merged with mine keeps the caret after what I typed", async () => {
  const { el, retained } = await peerSavesFirst("Hall [v1]", "Hall x [v1]", 6, "Hall [v1] [p]");
  assert.deepEqual(retained, []);
  assert.equal(el.value, "Hall x [v1] [p]");
  assert.deepEqual([el.selectionStart, el.selectionEnd], [6, 6]);
});
