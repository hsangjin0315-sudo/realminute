import assert from "node:assert/strict";
import test from "node:test";
import { findRawComponents, formatGuardReason, isGuardedPath } from "./astryx-guard.ts";

test("raw elements that Astryx provides are reported", () => {
  const found = findRawComponents('<div><button type="button">저장</button><input /></div>');
  assert.deepEqual(found.map((v) => [v.tag, v.line]), [["button", 1], ["input", 1]]);
});

test("Astryx components and plain layout elements are not reported", () => {
  assert.deepEqual(findRawComponents("<Button><TextInput /></Button><div><span>글</span></div>"), []);
});

test("tag-like text in strings, template literals and comments is ignored", () => {
  const source = [
    'const a = "<button>";',
    "const b = `<input />`;",
    "// <select>",
    "/* <textarea> */",
  ].join("\n");
  assert.deepEqual(findRawComponents(source), []);
});

test("a comparison is not a JSX tag", () => {
  assert.deepEqual(findRawComponents("const ok = count < input.length;\nconst also = items[i] < buttonCount;"), []);
});

test("JSX after return or an arrow is reported", () => {
  const source = "function f() {\n  return <button>저장</button>;\n}\nconst g = () => <input />;";
  assert.deepEqual(findRawComponents(source).map((v) => v.line), [2, 4]);
});

test("an astryx-allow comment on or just above the line suppresses the warning", () => {
  const source = [
    "{/* astryx-allow: 포커스 이동을 직접 제어해야 함 */}",
    "<button>저장</button>",
    "<input />",
  ].join("\n");
  assert.deepEqual(findRawComponents(source).map((v) => v.tag), ["input"]);
});

test("an astryx-allow comment farther above does not suppress the warning", () => {
  const source = [
    "{/* astryx-allow: 이유 */}",
    "",
    "",
    "<button>저장</button>",
  ].join("\n");
  assert.deepEqual(findRawComponents(source).map((v) => v.tag), ["button"]);
});

test("only frontend TSX outside the primitive layer and tests is guarded", () => {
  assert.equal(isGuardedPath("apps/web/src/features/past/Detail.tsx"), true);
  assert.equal(isGuardedPath("apps/web/src/features/past/Detail.ts"), false);
  assert.equal(isGuardedPath("apps/web/src/ui/button.tsx"), false);
  assert.equal(isGuardedPath("apps/web/src/lib/astryx-guard.test.ts"), false);
  assert.equal(isGuardedPath("server/src/realminute/app.py"), false);
});

test("the reason names the file, the raw tags and the escape hatch", () => {
  const reason = formatGuardReason("apps/web/src/features/demo/Foo.tsx", findRawComponents("<button />"));
  assert.match(reason, /Foo\.tsx/);
  assert.match(reason, /<button> → Astryx Button 또는 IconButton/);
  assert.match(reason, /astryx-allow: 필요한 이유/);
});
