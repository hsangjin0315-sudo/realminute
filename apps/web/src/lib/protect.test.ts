import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { initSync } from "@rhwp/core";
import { strFromU8, unzipSync, zipSync, strToU8 } from "fflate";
import { sample, inspect, fill, restorePositions } from "./hangul/index.ts";

initSync({ module: readFileSync(new URL("rhwp_bg.wasm", import.meta.resolve("@rhwp/core"))) });
const section = "Contents/section0.xml";
const hash = async (data: Uint8Array) =>
  Buffer.from(await crypto.subtle.digest("SHA-256", data.slice())).toString("hex");

function change(data: Uint8Array, edit: (s: string) => string) {
  const files = unzipSync(data);
  files[section] = strToU8(edit(strFromU8(files[section])));
  return zipSync(files);
}

function flag(xml: string, value: string | null) {
  let index = 0;
  return xml.replace(/<hp:tc\b[^>]*>/g, tag => ++index === 2
    ? tag.replace(' protect="0"', value === null ? "" : ' protect="' + value + '"')
    : tag);
}

function merge(xml: string) {
  return xml.replace('colCnt="2"', 'colCnt="3"')
    .replaceAll('colAddr="1"', 'colAddr="2"')
    .replaceAll(/colAddr="0"([^>]*>.*?)colSpan="1"/g, 'colAddr="0"$1colSpan="2"');
}

for (const merged of [false, true]) {
  const data = merged ? change(sample(), merge) : sample();
  for (const value of ["true", "1", "TRUE", " 0", "", "unknown", null]) {
    test("reject protection " + value + " merged " + merged, async () => {
      const bytes = change(data, s => flag(s, value));
      await assert.rejects(inspect(bytes));
    });
  }
  for (const value of ["0", "false"]) {
    test("allow unprotected " + value + " merged " + merged, async () => {
      const form = await inspect(change(data, s => flag(s, value)));
      await fill(form, ["", "가상제목", ""]);
    });
  }
  for (const action of ["restore", "write"]) {
    test(action + " refuses protected cached targets merged " + merged, async () => {
      const form = await inspect(data);
      const bytes = change(form.bytes, s => flag(s, "true"));
      const stored = { ...form, bytes, digest: await hash(bytes) };
      if (action === "restore") {
        await assert.rejects(restorePositions(stored));
        await assert.rejects(restorePositions({ ...stored, engine: "0.3.0+rhwp.0.9.3" }));
      } else await assert.rejects(fill(stored, ["", "직접지정", ""]));
    });
  }
}
const para = (text: string) =>
  '<hp:p id="0" paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0"><hp:t>' + text +
  '</hp:t></hp:run></hp:p>';
function paragraph(text: string) {
  return change(sample(), s => s.replace("</hs:sec>", para("장소: 가상실" + text) + "</hs:sec>"));
}
for (const suffix of [
  " ※ 유의사항 변경 금지", "※안내", " ‣ 안내", " ＊ 삭제 불가", " ㈜ 보존", "※", " 안내문",
  " [비고]", "  주의사항", "※ 변경금지", "유의사항", " (인)", " \t※ 고정값",
  '</hp:t><hp:t>※ 안내', '</hp:t></hp:run><hp:run charPrIDRef="1"><hp:t>※ 안내',
]) {
  test("never erase adjacent fixed text " + suffix, async () => {
    const bytes = paragraph(suffix);
    const original = bytes.slice();
    await assert.rejects(inspect(bytes));
    assert.deepEqual(bytes, original);
  });
}
test("reject a seal label", async () => {
  await assert.rejects(inspect(change(sample(), s => s.replace("회의명", "(인)"))));
});
test("require the original for older inline templates with an unverifiable suffix", async () => {
  const safe = await inspect(paragraph(""));
  await assert.rejects(restorePositions({ ...safe, engine: "0.3.0+rhwp.0.9.3" }));
});
test("legacy table-only templates can still be reopened", async () => {
  const safe = await inspect(sample());
  const restored = await restorePositions({ ...safe, engine: "0.3.0+rhwp.0.9.3" });
  await fill(restored, ["", "가상제목", ""]);
});
test("conflicting protection attributes cannot be interpreted as writable", async () => {
  const bytes = change(sample(), s => flag(s, '0" hp:protect="true'));
  await assert.rejects(inspect(bytes));
});
