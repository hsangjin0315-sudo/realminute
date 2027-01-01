import { postJSON } from "../../lib/api.ts";
import { askConfirm } from "../../lib/confirm.ts";
import { useStore } from "../../lib/store.ts";
import { noteStore } from "./note-store.ts";
import { listedChoice, loadAuthorChoices, optionsStore, type AuthorListing } from "./options.ts";

export interface Press { choice: string; sends_to: string[]; excerpts?: true; excerpts_for?: string; key_source?: "own" | "shared"; voice_key_source?: "own" | "shared" }

export interface Sends { write?: boolean; voice?: boolean }

export const isNoAi = (listing: AuthorListing | null, stored: string | undefined): boolean =>
  !!listing && listedChoice(listing, stored) === "none";

export function sendPlaces(listing: AuthorListing | null, stored: string | undefined, { write = true, voice = true }: Sends = {}): string[] {
  if (!listing) return [];
  const writers = write ? listing.choices.find((c) => c.id === listedChoice(listing, stored))?.sends_to ?? [] : [];
  return [...new Set([...writers, ...(voice ? listing.voice : [])])];
}

export const outsideLabel = (base: string, places: readonly string[] | undefined): string =>
  places?.length ? `${base} · 외부 전송` : base;

export const shownAuthorModel = (sid: string | null | undefined, saved: string | undefined): string => {
  const note = noteStore.get();
  return sid && note.sid === sid && note.loaded ? note.info.authorModel : saved ?? "";
};

export function authorPress(stored: string | undefined, sends: Sends = {}): Press | undefined {
  const listing = optionsStore.get().authorListing;
  if (!listing) return undefined;
  const choice = listedChoice(listing, stored);
  const keySource = sends.write !== false && listing.choices.find((item) => item.id === choice)?.key_source;
  const voiceSource = sends.voice !== false && listing.voice_key_source;
  const press: Press = {
    choice, sends_to: sendPlaces(listing, stored, sends),
    ...(keySource ? { key_source: keySource } : {}),
    ...(voiceSource ? { voice_key_source: voiceSource } : {}),
  };
  void loadAuthorChoices();
  return press;
}

export const withPress = (body: Record<string, unknown>, press: Press | undefined): Record<string, unknown> =>
  press ? { ...body, author_choice: press } : body;

async function tryRememberSend(provider: string, excerptsFor: string | undefined): Promise<boolean> {
  try {
    await postJSON("/api/database", { remember_send: provider, excerpts_for: excerptsFor, consent: true });
  } catch {
    return false;
  }
  await loadAuthorChoices();
  return true;
}

const unconfirmedExcerpts = (press: Press | undefined) => {
  const choice = optionsStore.get().authorListing?.choices.find((c) => c.id === press?.choice);
  return choice?.asks_excerpts && choice.sends_to.every((place) => press?.sends_to.includes(place)) ? choice : undefined;
};

export const mustAskExcerpts = (press: Press | undefined): boolean => !!unconfirmedExcerpts(press);

export async function askToSendExcerpts(press: Press | undefined): Promise<Press | undefined> {
  const choice = unconfirmedExcerpts(press);
  if (!press || !choice) return press;
  const excerptsFor = choice.excerpts_for;
  let remember = false;
  const agreed = await askConfirm({
    title: "사내 자료 발췌를 함께 보낼까요?",
    description: `사업·과제나 회의 이름으로 찾은 데이터베이스 발췌(최대 4건, 각 500자)를 ${choice.name}에 보냅니다. 녹취를 보내는 동의와는 따로 확인합니다.`,
    confirmLabel: "함께 보내기",
    cancelLabel: "빼고 작성",
    check: { label: "다시 묻지 않기", onConfirm: (checked) => { remember = checked; } },
  });
  if (!agreed) return press;
  if (remember) await tryRememberSend(press.choice, excerptsFor);
  return { ...press, excerpts: true, excerpts_for: excerptsFor };
}

export function useSend(sid: string | null | undefined, saved: string | undefined) {
  const listing = useStore(optionsStore, (s) => s.authorListing);
  const model = useStore(noteStore, () => shownAuthorModel(sid, saved));
  return {
    noAi: isNoAi(listing, model),
    record: listing?.record,
    requirePress: !!listing?.require_press,
    label: (base: string, sends?: Sends) => {
      const label = outsideLabel(base, sendPlaces(listing, model, sends));
      const source = sends?.voice === false ? undefined : listing?.voice_key_source;
      return source ? `${label} (음성 · ${source === "own" ? "내 키" : "공용 키"})` : label;
    },
  };
}

export function recordChoice(): { sends_to: string[] } | undefined {
  const listing = optionsStore.get().authorListing;
  return listing?.record ? { sends_to: listing.record } : undefined;
}
