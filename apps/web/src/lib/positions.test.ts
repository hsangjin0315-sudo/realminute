import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { initSync } from "@rhwp/core";
import { strFromU8, unzipSync, zipSync, strToU8 } from "fflate";
import { sample, inspect, fill } from "./hangul/index.ts";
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
test("replace only inline values and keep styles", async () => {
  const form = await inspect(append("○ 장소 : OLD", "참석자", ""));
  assert.ok(!xml(form.bytes).includes("OLD"));
  assert.deepEqual(form.slots.slice(3).map(s => s.label), ["장소", "참석자"]);
  const result = await fill(form, ["", "", "", "가상홀", "가상팀"]);
  assert.ok(xml(result).includes(para("○ 장소 : 가상홀")));
  assert.ok(xml(result).includes(para("참석자")+para("가상팀")));
});
test("merged label and actual address", async () => {
  const form = await inspect(change(s => s.replace('colCnt="2"', 'colCnt="3"')
    .replaceAll('colAddr="1"', 'colAddr="2"')
    .replaceAll(/colAddr="0"([^>]*>.*?)colSpan="1"/g, 'colAddr="0"$1colSpan="2"')));
  assert.match(form.slots[1].position, /3열/);
  assert.equal(form.slots[2].repeatable,false);
  form.slots[1].position = "다른 위치";
  await assert.rejects(fill(form, ["", "값", ""]));
});
import { pending, recommend, resolve } from "../features/workspace/form-rules.ts";
import { restorePositions } from "./hangul/index.ts";
test("repeated labels and missing ranges stay unresolved", async () => {
  const form = await inspect(append("장소:", "장소:", "안건", "안건", "참석자"));
  assert.equal(form.holds.length,3);
  assert.deepEqual(recommend(form.slots.map(s => s.label)),["date","title","body",undefined,undefined]);
  assert.deepEqual(pending(["장소","장소"],["place","custom"],[]),[0,1]);
  assert.deepEqual(pending(["장소","장소"],["place","empty"],[0,1]),[]);
  assert.deepEqual(resolve(["when","people","place"],"일시: 09:00\n참석자: 가상팀\n장소: 가상실\n장소: 별실",{}),["09:00","가상팀",""]);
  await assert.rejects(inspect(append("서명", "장소:")));
  await assert.rejects(inspect(append("장소: 로고")));
  await assert.rejects(inspect(append("장소: 가상실 참석자: 가상팀")));
});
for(const format of ["hwp","hwpx"] as const) {
  test(format+" reviewed rules and legacy positions", async () => {
    const form=await inspect(sample(format));
    const legacy=JSON.parse(JSON.stringify(form));
    legacy.bytes=form.bytes;
    legacy.engine="0.2.1+rhwp.0.9.3";
    for(const s of legacy.slots) delete s.position;
    delete legacy.holds;
    const restored=await restorePositions(legacy);
    assert.deepEqual(restored.slots,form.slots);
    const rules=recommend(restored.slots.map(s=>s.label));
    assert.deepEqual(rules,["date","title","body"]);
    for(const name of ["가상 A","가상 B"]) {
      const result=await fill(restored,resolve(["date","title","body"],"# "+name,{}));
      assert.ok(xml(result).includes(name));
    }
    legacy.slots[1].label="서명";
    await assert.rejects(restorePositions(legacy));
  });
}
test("a held heading also blocks bulk acceptance of the same label", async () => {
  const form = await inspect(append("장소:", "장소"));
  const labels = form.slots.map(s => s.label);
  assert.equal(recommend(labels, form.holds)[3], undefined);
  assert.deepEqual(pending(labels, ["date","title","body","place"], [], form.holds), [3]);
});
