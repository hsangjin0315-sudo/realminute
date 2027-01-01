// Pure logic of the spoken-language picker: search, the 선택됨 / remaining split, and toggling.
// Stored values stay the historical "ko-uz" wire format (normalizeSpeechLanguage).
import { SPEECH_LANGUAGES, normalizeSpeechLanguage } from "./speech-languages.ts";

type Lang = readonly [code: string, name: string];

const englishNames = new Intl.DisplayNames(["en"], { type: "language" });

/** Lower-cased haystack for one language: Korean name, English name and code. */
function haystack([code, name]: Lang): string {
  return `${name} ${englishNames.of(code) ?? ""} ${code}`.toLowerCase();
}

/** Languages matching the query by Korean name, English name or code. An empty query matches all. */
export function filterLanguages(query: string, languages: readonly Lang[] = SPEECH_LANGUAGES): Lang[] {
  const q = query.trim().toLowerCase();
  if (!q) return [...languages];
  return languages.filter((l) => haystack(l).includes(q));
}

/**
 * The picker's two lists. `selected` always shows every chosen language (in stored order);
 * `rest` is the not-chosen languages that match the query, so choosing one moves it up into 선택됨.
 */
export function splitLanguages(value: string, query = "", languages: readonly Lang[] = SPEECH_LANGUAGES): { selected: Lang[]; rest: Lang[] } {
  const codes = normalizeSpeechLanguage(value).split("-");
  const selected = languages.filter(([c]) => codes.includes(c));
  const rest = filterLanguages(query, languages).filter(([c]) => !codes.includes(c));
  return { selected, rest };
}

/** Add or remove one language. The last chosen language cannot be removed. */
export function toggleLanguage(value: string, code: string): string {
  const codes = normalizeSpeechLanguage(value).split("-");
  if (codes.includes(code)) return codes.length === 1 ? codes[0] : normalizeSpeechLanguage(codes.filter((c) => c !== code).join("-"));
  return normalizeSpeechLanguage([...codes, code].join("-"));
}

/** Short chip labels for the field: 「한국어」, 「한국어」「영어」. */
export function languageChips(value: string, languages: readonly Lang[] = SPEECH_LANGUAGES): string[] {
  return splitLanguages(value, "", languages).selected.map(([, name]) => name);
}

export function resolveHeaderSpeechLanguage(infoLanguage: unknown, sessionLanguage: unknown): string {
  return normalizeSpeechLanguage(infoLanguage ?? sessionLanguage);
}

export function headerLanguageDisabledReason(editable: boolean): string | null {
  return editable ? null : "회의 정보를 읽는 중입니다. 잠시 후 다시 시도해 주세요.";
}
