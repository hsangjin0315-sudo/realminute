import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { initSync } from "@rhwp/core";
import { strFromU8, unzipSync, zipSync, strToU8 } from "fflate";
import { sample, inspect } from "./hangul/index.ts";
initSync({ module: readFileSync(new URL("rhwp_bg.wasm", import.meta.resolve("@rhwp/core"))) });
const path = "Contents/section0.xml";
const xml = (input: Uint8Array) => strFromU8(unzipSync(input)[path]);
function change(edit: (s: string) => string) {
  const data = sample();
  return zipSync({ ...unzipSync(data), [path]: strToU8(edit(xml(data))) });
}
const para = (s: string) =>
  '<hp:p id="0" paraPrIDRef="0" styleIDRef="0"><hp:run charPrIDRef="0"><hp:t>' + s + '</hp:t></hp:run><hp:linesegarray><hp:lineseg textpos="0" vertpos="0" vertsize="1000" textheight="1000" baseline="850" spacing="600" horzpos="0" horzsize="40000" flags="393216"/></hp:linesegarray></hp:p>';
const append = (...texts: string[]) => change(s => s.replace("</hs:sec>", texts.map(para).join("") + "</hs:sec>"));
for (const value of [
  "가상실   /   참석자 (가상팀)", "가상실   /   장소 (가상홀)", "가상실 참석자 (가상팀)",
  "가상실 참석자: 가상팀", "가상실 | 예산 (가상값)", "가상실　장 소 (가상홀)",
]) {
  test("block uncertain suffix "+value, async () => {
    const input = append("장소: "+value);
    const before = input.slice();
    await assert.rejects(inspect(input));
    assert.deepEqual(input,before);
  });
}
for (const attr of ['pageBreak="1"', 'columnBreak="1"', 'pageBreak="true"', 'sectionBreak="1"']) {
  test("hold next paragraph at "+attr, async () => {
    const input = change(s=>s.replace("</hs:sec>", para("장소")+para("").replace("<hp:p ", "<hp:p "+attr+" ")+"</hs:sec>"));
    const form=await inspect(input);
    assert.equal(form.slots.length,3);
    assert.equal(form.holds.length,1);
  });
}
test("ignore formatting whitespace only", async () => {
  const input = change(s=>s.replace("</hs:sec>", para("장소")+"\n  "+para("")+"</hs:sec>"));
  assert.equal((await inspect(input)).slots[3].label,"장소");
});
