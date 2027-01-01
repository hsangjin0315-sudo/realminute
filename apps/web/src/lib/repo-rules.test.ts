import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import test from "node:test";
import { allowed, browserDialogLines, modelNameLines, rawFetchLines, retiredWordLines, retiredWords, sourceReadLines, taskRefLines, unguardedWriteLines } from "./repo-rules.ts";

const WEB_SRC = join(import.meta.dirname, "..");
const INTAKE_SRC = join(WEB_SRC, "..", "..", "intake", "src");
const REPO = join(WEB_SRC, "..", "..", "..");
const SELF = new Set(["apps/web/src/lib/repo-rules.ts", "apps/web/src/lib/repo-rules.test.ts"]);
const PRINCIPLES = join(REPO, "docs", "design-principles.md");
const MEETING_SCREENS = ["features/workspace", "features/past", "features/note"].map((dir) => join(WEB_SRC, dir));

const TASK_REF_BASELINE: Record<string, number> = {
  "apps/intake/src/index.ts": 3,
  "apps/web/src/features/new/RecStatusBar.tsx": 1,
  "apps/web/src/features/new/flow-store.ts": 2,
  "apps/web/src/features/new/flow.ts": 15,
  "apps/web/src/features/new/pending-audio-353.test.ts": 1,
  "apps/web/src/features/new/pending-review-353.test.ts": 1,
  "apps/web/src/features/note/NoteInfo.tsx": 1,
  "apps/web/src/features/note/memo-core.ts": 2,
  "apps/web/src/features/note/memo-room.test.ts": 1,
  "apps/web/src/features/note/memo-room.ts": 6,
  "apps/web/src/features/note/memo-save-cause-617.test.ts": 1,
  "apps/web/src/features/note/note-discard-593.test.ts": 1,
  "apps/web/src/features/note/note-store.test.ts": 1,
  "apps/web/src/features/note/note-store.ts": 3,
  "apps/web/src/features/note/row-undo-470.test.ts": 1,
  "apps/web/src/features/past/audio-check.ts": 1,
  "apps/web/src/features/past/delete-edit-warning-803.test.ts": 1,
  "apps/web/src/features/past/filter-refresh-609.test.ts": 1,
  "apps/web/src/features/past/live-refresh-619.test.ts": 1,
  "apps/web/src/features/past/past-queue.test.ts": 1,
  "apps/web/src/features/past/past-store.ts": 4,
  "apps/web/src/features/past/prepared-discard.test.ts": 1,
  "apps/web/src/features/past/recording-issues.ts": 1,
  "apps/web/src/features/past/restore-broadcast-597.test.ts": 1,
  "apps/web/src/features/past/restore-lifecycle.test.ts": 1,
  "apps/web/src/features/past/restore-refresh-race-597.test.ts": 1,
  "apps/web/src/features/past/trashed-delete-error-543.test.ts": 1,
  "apps/web/src/features/past/trashed-note.test.ts": 1,
  "apps/web/src/features/workspace/backfill.ts": 1,
  "apps/web/src/features/workspace/coedit-core.test.ts": 1,
  "apps/web/src/features/workspace/edit-session.test.ts": 1,
  "apps/web/src/features/workspace/edit-stale-room-707.test.ts": 1,
  "apps/web/src/features/workspace/edit-stale-room-reconnect-707.test.ts": 1,
  "apps/web/src/features/workspace/edit-start-fail-540.test.ts": 1,
  "apps/web/src/features/workspace/edit-store.ts": 5,
  "apps/web/src/features/workspace/review-changes-488.test.ts": 1,
  "apps/web/src/features/workspace/workspace-store.ts": 1,
  "apps/web/src/lib/cancel-guard.ts": 1,
  "apps/web/src/lib/live-core.ts": 2,
  "apps/web/src/lib/live-socket322.test.ts": 1,
  "apps/web/src/lib/outbox.ts": 2,
  "apps/web/src/lib/policy.ts": 8,
  "apps/web/src/types.ts": 2,
};

const UNGUARDED_WRITE_BASELINE: Record<string, number> = {
  "apps/web/src/features/note/NoteInfo.tsx": 2,
  "apps/web/src/features/note/options.ts": 1,
  "apps/web/src/features/past/DetailHeader.tsx": 7,
  "apps/web/src/features/past/MeetingList.tsx": 2,
  "apps/web/src/features/past/past-store.ts": 6,
  "apps/web/src/features/workspace/ExportPopover.tsx": 2,
  "apps/web/src/features/workspace/Materials.tsx": 1,
  "apps/web/src/features/workspace/SpeakerMapping.tsx": 3,
  "apps/web/src/features/workspace/workspace-store.ts": 10,
};

const RAW_FETCH_BASELINE: Record<string, number> = {
  "apps/web/src/lib/csrf.ts": 4,
  "apps/web/src/lib/intake.ts": 1,
  "apps/web/src/lib/live.ts": 1,
};

const SOURCE_READ_BASELINE: Record<string, number> = {
  "apps/web/src/features/new/flow.test.ts": 1,
  "apps/web/src/features/new/recording-cancel-856.test.ts": 4,
  "apps/web/src/features/new/recording-live-775.test.ts": 1,
  "apps/web/src/features/past/delete-confirm-868.test.ts": 2,
  "apps/web/src/features/past/delete-edit-warning-803.test.ts": 2,
  "apps/web/src/features/past/detail-error-retry-643.test.ts": 2,
  "apps/web/src/features/past/make-minutes-focus-864.test.ts": 2,
  "apps/web/src/features/past/stalled-notice-798.test.ts": 1,
  "apps/web/src/features/past/trashed-delete-error-543.test.ts": 1,
  "apps/web/src/features/past/trashed-note.test.ts": 1,
  "apps/web/src/features/workspace/chat-settled-712.test.ts": 1,
  "apps/web/src/features/workspace/photos-598.test.ts": 1,
  "apps/web/src/features/workspace/photos-mutation-602.test.ts": 1,
  "apps/web/src/features/workspace/recovery-status-400.test.ts": 1,
  "apps/web/src/features/workspace/review-gate-785.test.ts": 1,
  "apps/web/src/features/workspace/transcript-low-hold-624.test.ts": 2,
};

const MODEL_NAME_BASELINE: Record<string, number> = {
  "apps/web/src/features/note/ChoiceSettingsDialog.tsx": 1,
  "apps/web/src/features/note/info-sync-fake.ts": 4,
  "apps/web/src/features/note/local-note.ts": 1,
  "apps/web/src/features/note/note-store.ts": 2,
  "apps/web/src/features/note/options.ts": 2,
  "apps/web/src/features/onboarding/FirstRunDialog.tsx": 1,
  "apps/web/src/features/onboarding/first-run.ts": 9,
};

function files(root: string): string[] {
  return readdirSync(root, { withFileTypes: true }).flatMap((entry) => {
    const path = join(root, entry.name);
    return entry.isDirectory() ? files(path) : /\.tsx?$/.test(entry.name) ? [path] : [];
  });
}

function overBaseline(paths: string[], baseline: Record<string, number>, scan: (source: string) => number[]): string[] {
  const over: string[] = [];
  for (const path of paths) {
    const name = relative(REPO, path).replaceAll("\\", "/");
    if (SELF.has(name)) continue;
    const lines = scan(readFileSync(path, "utf8"));
    if (lines.length > (baseline[name] ?? 0)) over.push(`${name}: lines ${lines.join(", ")}`);
  }
  return over;
}

test("comments do not add task numbers", () => {
  const over = overBaseline([...files(WEB_SRC), ...files(INTAKE_SRC)], TASK_REF_BASELINE, taskRefLines);
  assert.deepEqual(over, [], "A comment names a task number. Delete the number and state the constraint, or link the external issue by full URL.");
});

test("meeting screens check the meeting before writing after an await", () => {
  const paths = MEETING_SCREENS.flatMap(files).filter((path) => !/\.test\.tsx?$/.test(path));
  const over = overBaseline(paths, UNGUARDED_WRITE_BASELINE, unguardedWriteLines);
  assert.deepEqual(over, [], "A response can land on the meeting the user switched to. Use meetingScope(store, sid) from lib/store.ts when the store has sid; otherwise compare the meeting id or a generation counter after the await and return, or check a sid ref or signal.aborted.");
});

test("web tests drive behaviour instead of reading product source", () => {
  const paths = files(WEB_SRC).filter((path) => /\.test\.tsx?$/.test(path));
  const over = overBaseline(paths, SOURCE_READ_BASELINE, sourceReadLines);
  assert.deepEqual(over, [], "A test reads a source file as text. Import the function, or render it as src/features/workspace tests do.");
});

test("product code asks through the app's own dialog", () => {
  const paths = files(WEB_SRC).filter((path) => !/\.test\.tsx?$/.test(path));
  const over = overBaseline(paths, {}, browserDialogLines);
  assert.deepEqual(over, [], "A browser dialog blocks the page and cannot be styled or answered by a test. Ask with askConfirm from lib/confirm.ts; tests answer it with answerConfirms from lib/confirm-fake.ts. Rename a local function called confirm, alert or prompt.");
});

test("requests leave through the page-account gate", () => {
  const paths = files(WEB_SRC).filter((path) => !/\.test\.tsx?$/.test(path));
  const over = overBaseline(paths, RAW_FETCH_BASELINE, rawFetchLines);
  assert.deepEqual(over, [], "A raw fetch can send or show another account's data while the sign-in is being checked. Use getJSON, postJSON and the rest from lib/api.ts, or pageFetch from lib/csrf.ts.");
  assert.deepEqual(rawFetchLines('await fetch("/a");\npageFetch("/b");\nx.fetch(c);\nwindow.fetch(d);\n// fetch(e)\n'), [1, 4]);
});

test("screens do not add model names", () => {
  const paths = [...files(WEB_SRC), ...files(INTAKE_SRC)].filter((path) => !/\.test\.tsx?$/.test(path));
  const over = overBaseline(paths, MODEL_NAME_BASELINE, modelNameLines);
  assert.deepEqual(over, [], "A screen names a model. Read the list the server sends instead.");
  assert.deepEqual(modelNameLines('a("opus");\nb(\'codex\');\nc("opus is slow"); // "gemini"\nd("local");\n'), [1, 2]);
});

test("shown text does not use a word the owner retired", () => {
  const words = retiredWords(readFileSync(PRINCIPLES, "utf8"));
  assert.ok(words.length > 0, "docs/design-principles.md lost its retired-words table.");
  const paths = [...files(WEB_SRC), ...files(INTAKE_SRC)].filter((path) => !/\.test\.tsx?$/.test(path));
  const over = overBaseline(paths, {}, (source) => retiredWordLines(source, words));
  assert.deepEqual(over, [], "Text outside a comment uses a retired word. The table under 「정한 말」 in docs/design-principles.md names the word to use instead.");
});

test("a browser dialog is found, a method or a string is not", () => {
  const source = 'if (confirm("a")) x();\nwindow.alert("b");\nsheet.confirm();\nconst c = "confirm(";\n// prompt("d")\nconst e = onConfirm();\n';
  assert.deepEqual(browserDialogLines(source), [1, 2]);
});

test("retired words come from the principles table and are found outside comments", () => {
  const words = retiredWords("x\n<!-- retired-words -->\n| 쓰지 않는 말 | 대신 쓰는 말 |\n| --- | --- |\n| 신호 끊김 | 녹음 업로드 끊김 |\n| a.b | c |\n<!-- /retired-words -->\n");
  assert.deepEqual(words, ["신호 끊김", "a.b"]);
  const source = 'const a = "신호 끊김";\n// 신호 끊김\nconst b = <p>녹음 신호 끊김</p>;\nconst c = "axb";\nconst d = `${n}분째 신호 끊김`;\n';
  assert.deepEqual(retiredWordLines(source, words), [1, 3, 5]);
});

test("a Korean count is not a task number", () => {
  assert.deepEqual(taskRefLines("// 이슈 12건을 묶음\n// 이슈 345 참고\n"), [2]);
});

test("task numbers are found only in comments", () => {
  const source = 'const a = "#123";\n// see #456\n/* issue 78 */\nconst u = "x"; // https://example.com/issues/123\n';
  assert.deepEqual(taskRefLines(source), [2, 3]);
});

test("a template literal or apostrophe does not hide later comments", () => {
  const source = "const a = `x ${`y`} // #11`;\nconst b = 1 / 2; const c = /'/;\n// #12\n";
  assert.deepEqual(taskRefLines(source), [3]);
});

test("a write after an await needs a guard between them", () => {
  const bad = "async function f() {\n  const x = await g();\n  store.set({ x });\n}\n";
  assert.deepEqual(unguardedWriteLines(bad), [3]);
  const good = "async function f() {\n  const x = await g();\n  if (store.get().sid !== sid) return;\n  store.set({ x });\n}\n";
  assert.deepEqual(unguardedWriteLines(good), []);
  const scoped = "async function f() {\n  await g();\n  scope.set({ x: 1 });\n}\n";
  assert.deepEqual(unguardedWriteLines(scoped), []);
  const named = "async function f() {\n  await g();\n  pastStore.set({ x: 1 });\n}\n";
  assert.deepEqual(unguardedWriteLines(named), [3]);
  const counter = "async function f() {\n  await g();\n  if (detailGeneration === turn && currentRead()) pastStore.set({ x: 1 });\n}\n";
  assert.deepEqual(unguardedWriteLines(counter), []);
  const byId = "async function f() {\n  await g();\n  if (st.selected?.session_id !== sessionId) return;\n  store.set({ x: 1 });\n}\n";
  assert.deepEqual(unguardedWriteLines(byId), []);
  const jsx = 'async function f() {\n  await g();\n  const n = <div>{a && <B c="d" />}</div>;\n  store.set({ n });\n}\n';
  assert.deepEqual(unguardedWriteLines(jsx), [4]);
  const inExit = "async function f() {\n  await g();\n  if (bad) { store.set({ e: 1 }); return; }\n}\n";
  assert.deepEqual(unguardedWriteLines(inExit), [3]);
  const fnType = "async function f(): Promise<() => void> {\n  await g();\n  store.set({ x: 1 });\n  return h;\n}\n";
  assert.deepEqual(unguardedWriteLines(fnType), [3]);
  const timer = "async function f() {\n  await g();\n  setTimeout(h, 1);\n}\n";
  assert.deepEqual(unguardedWriteLines(timer), []);
  const exit = "async function f() {\n  if (store.get().sid !== sid) { await h(); return; }\n  store.set({ x: 1 });\n}\n";
  assert.deepEqual(unguardedWriteLines(exit), []);
});

test("reading product source in a test is found", () => {
  assert.deepEqual(sourceReadLines('const a = readFileSync("x/Comp.tsx", "utf8");\nconst b = readFileSync(fixture);\nconst c = readFileSync(fixture, "utf8").replace(".ts", "");\n'), [1]);
});

test("an expired or unattributed allowance does not count", () => {
  assert.equal(allowed("x repo-rule-allow: task-ref until=2999-01-01 by=owner reason=vendor tracker", "task-ref"), true);
  assert.equal(allowed("x repo-rule-allow: task-ref until=2000-01-01 by=owner reason=vendor tracker", "task-ref"), false);
  assert.equal(allowed("x repo-rule-allow: task-ref until=2999-01-01 reason=vendor tracker", "task-ref"), false);
  assert.equal(allowed("x repo-rule-allow: task-ref until=2999-99-99 by=owner reason=vendor tracker", "task-ref"), false);
});
