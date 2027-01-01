import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const srcDir = join(dirname(fileURLToPath(import.meta.url)), "..");
const src = (rel: string) => readFileSync(join(srcDir, rel), "utf8");

const FORM_ROW_SITES = [
  { file: "features/new/RecSetupSheet.tsx", pickerId: "rec-speech-lang" },
  { file: "features/workspace/ReviewDialogs.tsx", pickerId: "past-speech-lang" },
];

const SCREEN_READER_LABEL_SITES = [
  { file: "features/workspace/TranscriptDecision.tsx", pickerId: "transcript-language-past" },
];

const INLINE_VALUE_ONLY_SITES = [
  { file: "features/new/RecorderDock.tsx", pickerId: "dock-speech-lang" },
  { file: "features/note/NoteInfo.tsx", pickerId: "header-past-speech-lang" },
];

const ALL_SITES = [...FORM_ROW_SITES, ...SCREEN_READER_LABEL_SITES, ...INLINE_VALUE_ONLY_SITES];

describe("speech language picker labelling", () => {
  it("never points a label htmlFor at the picker summary", () => {
    for (const { file, pickerId } of ALL_SITES) {
      assert.doesNotMatch(
        src(file),
        new RegExp(`htmlFor="${pickerId}"`),
        `${file}: label must not use htmlFor="${pickerId}" (summary is not labelable)`,
      );
    }
  });

  it("names the picker summary with aria-labelledby", () => {
    assert.match(
      src("ui/SpeechLanguagePicker.tsx"),
      /<button[^>]*\n?[^>]*aria-labelledby/,
      "the trigger must carry aria-labelledby so a screen reader announces the label",
    );
  });

  it("wires every call-site label to its picker and keeps inline dock/header labels non-clickable", () => {
    for (const { file, pickerId } of ALL_SITES) {
      const text = src(file);
      const ref =
        text.match(new RegExp(`<SpeechLanguagePicker[^>]*labelledBy="([^"]+)"[^>]*id="${pickerId}"`)) ??
        text.match(new RegExp(`<SpeechLanguagePicker[^>]*id="${pickerId}"[^>]*labelledBy="([^"]+)"`));
      assert.ok(ref, `${file}: SpeechLanguagePicker ${pickerId} must receive labelledBy`);
      const labelId = ref[1];
      assert.match(
        text,
        new RegExp(`(labelId|\\bid)="${labelId}"`),
        `${file}: an element with id="${labelId}" must exist for the picker to name itself by`,
      );
    }
    for (const { file, pickerId } of FORM_ROW_SITES) {
      const text = src(file);
      assert.match(
        text,
        new RegExp(`on(Label)?Click=\\{[^}]*getElementById\\("${pickerId}"\\)\\?\\.click\\(\\)`),
        `${file}: form row label must forward a click to the picker summary`,
      );
    }
    for (const { file, pickerId } of SCREEN_READER_LABEL_SITES) {
      const text = src(file);
      const labelId = text.match(new RegExp(`<SpeechLanguagePicker[^>]*id="${pickerId}"[^>]*labelledBy="([^"]+)"`))?.[1];
      assert.ok(labelId, `${file}: SpeechLanguagePicker ${pickerId} must receive labelledBy`);
      assert.match(
        text,
        new RegExp(`<span id="${labelId}" className="sr-only">[^<]+</span>`),
        `${file}: the picker's label is read by screen readers`,
      );
    }
    for (const { file, pickerId } of INLINE_VALUE_ONLY_SITES) {
      const text = src(file);
      assert.doesNotMatch(
        text,
        new RegExp(`getElementById\\("${pickerId}"\\)\\?\\.click\\(\\)`),
        `${file}: inline label for ${pickerId} must not forward clicks so only the value button reacts`,
      );
    }
  });
});
