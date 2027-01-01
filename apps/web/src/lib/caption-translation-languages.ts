import { filterLanguages } from "./speech-lang-pick.ts";
import { SPEECH_LANGUAGES } from "./speech-languages.ts";

export type TranslationLanguage = readonly [code: string, name: string];

export const TRANSLATION_LANGUAGES: readonly TranslationLanguage[] = [...SPEECH_LANGUAGES].sort((a, b) =>
  a[1].localeCompare(b[1], "ko"),
);

const LABEL_BY_CODE = new Map<string, string>(TRANSLATION_LANGUAGES);

export function translationLanguageName(code: string | null | undefined): string | null {
  if (!code) return null;
  return LABEL_BY_CODE.get(code) ?? null;
}

export function filterTranslationLanguages(query: string): TranslationLanguage[] {
  return filterLanguages(query, TRANSLATION_LANGUAGES);
}
