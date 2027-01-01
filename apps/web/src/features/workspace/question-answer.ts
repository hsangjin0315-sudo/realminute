import type { Question } from "../../types.ts";

export function suggestedAnswer(question: Question): string {
  const suggestion = question?.suggested_answer;
  return typeof suggestion === "string" ? suggestion.trim().replace(/\s*\n\s*/g, " ") : "";
}

export function questionAnswer(question: Question, drafts: Record<string, string>): string {
  const draft = drafts[String(question?.id ?? "")] ?? "";
  return draft === "" ? suggestedAnswer(question) : draft.trim();
}
