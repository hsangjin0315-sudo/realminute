import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { initSync } from "@rhwp/core";
import { strFromU8, unzipSync, zipSync, strToU8 } from "fflate";
import { sample, inspect, fill } from "./hangul/index.ts";

initSync({ module: readFileSync(new URL("rhwp_bg.wasm", import.meta.resolve("@rhwp/core"))) });
const section = "Contents/section0.xml";
const xml = (bytes: Uint8Array) => strFromU8(unzipSync(bytes)[section]);
function grid(label: string, damaged = false) {
  const files = unzipSync(sample());
  const source = strFromU8(files[section])
    .replace('colCnt="2"', 'colCnt="3"')
    .replaceAll('colAddr="1"', damaged ? 'colAddr="1"' : 'colAddr="2"')
    .replaceAll(/colAddr="0"([^>]*>.*?)colSpan="1"/g, 'colAddr="0"$1colSpan="2"')
    .replace("회의명", label)
    .replace("회의록", "주요 내용");
  return zipSync({ ...files, [section]: strToU8(source) });
}

test("hold repeated headings in a fixed grid and preserve spans and numeric values", async () => {
  const form = await inspect(grid("주요 내용"));
  assert.deepEqual(form.slots.map(s => s.label), ["date"]);
  assert.equal(form.holds.length, 2);
  const table = (bytes: Uint8Array) => xml(bytes).match(/<hp:tbl .*?<\/hp:tbl>/s)?.[0];
  assert.ok(table(form.bytes)?.includes('colSpan="2"'));
  for (const value of ["2026-12-01", "2026-12-02"]) {
    const result = await fill(form, [value]);
    assert.equal(table(result), table(form.bytes));
    assert.ok(xml(result).includes(value));
  }
});

test("fixed grids cannot hide stale numbers or overlapping cells", async () => {
  await assert.rejects(inspect(grid("주요 내용", true)));
  await assert.rejects(inspect(grid("결재")));
  await assert.rejects(inspect(grid("990012")));
});
