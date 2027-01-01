import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { initSync, HwpDocument } from "@rhwp/core";
import { strFromU8, strToU8, unzipSync, zipSync } from "fflate";
import { sample, inspect, fill } from "./hangul/index.ts";

initSync({ module: readFileSync(new URL("rhwp_bg.wasm", import.meta.resolve("@rhwp/core"))) });
const section = "Contents/section0.xml";
const xml = (bytes: Uint8Array) => strFromU8(unzipSync(bytes)[section]);
const cells = (bytes: Uint8Array) => xml(bytes).match(/<hp:tc[ >].*?<\/hp:tc>/gs)!;
const lineWidths = (bytes: Uint8Array) => cells(bytes).map((cell) => /horzsize="(\d+)"/.exec(cell)?.[1]);
const refused = /셀 줄 배치 확인에 실패/;
const labelled = (_: number, c: number) => (c % 2 ? "" : "항목");

function table(cols: number, text: (r: number, c: number) => string = labelled, format = "hwpx") {
  const d = HwpDocument.createEmpty();
  try {
    d.createBlankDocument();
    const { paraIdx, controlIdx } = JSON.parse(d.createTable(0, 0, 0, 4, cols));
    for (let r = 0; r < 4; r++)
      for (let c = 0; c < cols; c++)
        if (text(r, c)) d.insertTextInCell(0, paraIdx, controlIdx, r * cols + c, 0, 0, text(r, c));
    return format === "hwp" ? d.exportHwp() : d.exportHwpx();
  } finally {
    d.free();
  }
}
function editBlankCell(edit: (cell: string) => string) {
  const bytes = table(4);
  const blank = cells(bytes)[1];
  const changed = edit(blank);
  assert.notEqual(changed, blank);
  return zipSync({ ...unzipSync(bytes), [section]: strToU8(xml(bytes).replace(blank, () => changed)) });
}

for (const format of ["hwp", "hwpx"])
  for (const cols of [4, 6])
    test(`${format} blank ${cols} column table registers with lines sized to its cells`, async () => {
      const form = await inspect(table(cols, labelled, format));
      assert.equal(form.slots.length, 2 * cols);
      assert.deepEqual(lineWidths(form.bytes), lineWidths(table(cols, () => "가")));
      await fill(form, form.slots.map(() => "값"));
    });

test("a table without any text still has no input position", async () => {
  await assert.rejects(inspect(table(4, () => "")), /입력 위치 확인에 실패/);
});

test("a label that may wrap in a narrow cell is not given a single line", async () => {
  const long = (_: number, c: number) => (c % 2 ? "" : "가나다라마바사아자차카타");
  await assert.rejects(inspect(table(4, long, "hwp")), refused);
});

for (const [name, edit] of [
  ["narrower than one character", (cell: string) => cell.replace(/cellSz width="\d+"/, 'cellSz width="1500"')],
  ["wider than its table", (cell: string) => cell.replace(/cellSz width="\d+"/, 'cellSz width="99999"')],
  ["without a width", (cell: string) => cell.replace(/cellSz width="\d+"/, "cellSz")],
  ["with vertical text", (cell: string) => cell.replace('textDirection="HORIZONTAL"', 'textDirection="VERTICAL"')],
  ["with a negative margin", (cell: string) => cell.replace('hasMargin="0"', 'hasMargin="1"').replace('left="510"', 'left="-510"')],
  ["with another character shape", (cell: string) => cell.replace('charPrIDRef="0"', 'charPrIDRef="1"')],
  ["with another paragraph shape", (cell: string) => cell.replace('paraPrIDRef="0"', 'paraPrIDRef="1"')],
  ["with two paragraphs", (cell: string) => cell.replace(/<hp:p [^>]*>.*<\/hp:p>/s, "$&$&")],
] as const)
  test(`a narrow cell ${name} is refused`, async () => {
    await assert.rejects(inspect(editBlankCell(edit)), refused);
  });

test("a cell's own margin applies only when the cell says it has one", async () => {
  const wider = (cell: string) => cell.replace('<hp:cellMargin left="510"', '<hp:cellMargin left="1510"');
  assert.equal(lineWidths((await inspect(editBlankCell(wider))).bytes)[1], "9468");
  const own = (cell: string) => wider(cell).replace('hasMargin="0"', 'hasMargin="1"');
  assert.equal(lineWidths((await inspect(editBlankCell(own))).bytes)[1], "8468");
});

const long = "합성 자료이며 외부배포금지";
const short = "가상 확인";
function lineCounts(bytes: Uint8Array, values: string[]) {
  return values.map((value) => {
    const cell = cells(bytes).find((c) => c.includes(`>${value}<`));
    assert.ok(cell, value);
    return cell.match(/<hp:lineseg /g)?.length ?? 0;
  });
}

test("a value too long for one line leaves its line layout to the editor", async () => {
  const form = await inspect(table(4));
  const values = form.slots.map((_, i) => (i % 2 ? short + i : long + i));
  const output = await fill(form, values.map((v) => v.slice(0, 14)));
  assert.deepEqual(
    lineCounts(output, values.map((v) => v.slice(0, 14))),
    values.map((_, i) => (i % 2 ? 1 : 0)),
  );
  assert.deepEqual(lineCounts(output, ["항목"]), [1]);
});

test("the two column sample keeps every line with 14 character values", async () => {
  const form = await inspect(sample());
  const output = await fill(form, ["2026-12-23", long, long]);
  const count = (bytes: Uint8Array) => xml(bytes).match(/<hp:lineseg /g)!.length;
  assert.equal(count(output), count(form.bytes));
});

test("repeated narrow rows drop the line only where the value overflows", async () => {
  const bytes = table(2);
  const narrow = xml(bytes).replaceAll(/cellSz width="\d+"/g, 'cellSz width="10488"')
    .replaceAll(/<hp:tc[ >].*?<\/hp:tc>/gs, (cell) =>
      cell.includes("<hp:t>") ? cell.replace(/horzsize="\d+"/, 'horzsize="9468"') : cell.replace(/<hp:linesegarray>.*?<\/hp:linesegarray>/s, ""));
  const form = await inspect(zipSync({ ...unzipSync(bytes), [section]: strToU8(narrow) }));
  for (const rows of [[long, short, "가상의 긴 후속 조치 항목"], [short, long, "짧은 값"]]) {
    const output = await fill(form, ["a", "b", "c", rows.join("\n")], 3);
    assert.deepEqual(lineCounts(output, rows), rows.map((v) => (v.length > 9 ? 0 : 1)));
  }
});

test("a line missing for another reason is still refused", async () => {
  const bytes = table(4);
  const damaged = xml(bytes).replace(/<hp:linesegarray>.*?<\/hp:linesegarray>/s, "<hp:linesegarray/>");
  const form = await inspect(zipSync({ ...unzipSync(bytes), [section]: strToU8(damaged) }));
  await assert.rejects(fill(form, form.slots.map(() => long)), /출력 구조 확인에 실패/);
});
