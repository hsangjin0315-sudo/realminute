import assert from "node:assert/strict";
import { test } from "node:test";
import { settingsPayload, type ChoiceSettings } from "./options.ts";
import { alsoSendsNote, connectedWriters } from "../onboarding/first-run.ts";

const view: ChoiceSettings = {
  personal: false, readable: true, default: "gemini",
  items: [
    { id: "gemini", builtin: "Gemini", alias: " 빠른 작성 ", on: true, connected: true, excerpts: true },
    { id: "local", builtin: "로컬(보안)", alias: "", on: false, connected: false, url: "", model: "" },
    { id: "claude", builtin: "Claude Code", alias: "", on: true, connected: true },
  ],
};

test("saving sends the administrator's own source switch back and invents none", () => {
  assert.deepEqual(settingsPayload(view), {
    default: "gemini",
    items: [
      { id: "gemini", alias: "빠른 작성", on: true, excerpts: true },
      { id: "local", alias: "", on: false, url: "", model: "" },
      { id: "claude", alias: "", on: true },
    ],
  });
});

test("every connected writer that sends text outside is announced, not only the default one", () => {
  const saved = {
    step: 0, completed_at: null, skipped_steps: [], display_name: "", org_name: "",
    ai: { transcription: { mode: "local" as const } },
    authoring_consent: { provider: "local-llm", auto: false },
    connected_writers: { claude: "t", gemini: "t" },
  };
  assert.deepEqual(connectedWriters(saved), ["local-llm", "claude", "gemini"]);
  assert.match(alsoSendsNote(saved, ""), /Claude Code, Gemini/);
  assert.doesNotMatch(alsoSendsNote(saved, ""), /로컬/);
  assert.equal(alsoSendsNote({ ...saved, connected_writers: undefined }, ""), "");
});
