import { it } from "node:test";
import assert from "node:assert/strict";
import { noteHttp } from "../../../tests/note-http.ts";

it("the receiver barrier waits for decoding and the API/saver continuation after raw fetch ends", async () => {
  let release!: () => void;
  const gate = new Promise<void>((done) => { release = done; });
  const response = Response.json({ ok: true });
  const json = response.json.bind(response);
  response.json = async () => { await gate; return json(); };
  const http = noteHttp((async () => response) as typeof fetch, "https://realminute.example");
  const received = await http.fetch("/api/meetings/memo");
  let saved = false;
  const consumer = (async () => {
    const parse = async () => received.json();
    const api = async () => parse();
    await api();
    saved = true;
  })();
  let settled = false;
  const settling = http.settle().then(() => { settled = true; });
  await new Promise<void>((done) => setImmediate(done));
  assert.equal(saved, false);
  assert.equal(settled, false, "raw fetch alone cannot release the fixture barrier");
  release();
  await settling;
  assert.equal(saved, true, "the saver ran before the barrier returned");
  await consumer;
});
