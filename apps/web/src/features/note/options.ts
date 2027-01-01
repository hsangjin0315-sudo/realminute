import { ApiError, errMsg, getJSON, postJSON, untilSent } from "../../lib/api.ts";
import { createStore } from "../../lib/store.ts";
import type { ProjectOption } from "../../types.ts";

export type ReferenceConsentMode = "ask" | "always";

export interface ChoiceSetting {
  id: string;
  builtin: string;
  alias: string;
  on: boolean;
  connected: boolean;
  excerpts?: boolean;
  url?: string;
  model?: string;
}

export interface ChoiceSettings {
  personal: boolean;
  readable: boolean;
  default: string;
  items: ChoiceSetting[];
}

export interface AuthorListing {
  settings?: ChoiceSettings;
  voice: string[];
  voice_key_source?: "own" | "shared";
  default?: string;
  record?: string[];
  require_press?: boolean;
  same_as_default?: string[];
  mcp_writers?: string[];
  reference_consent_writers?: string[];
  reference_consent?: Record<string, ReferenceConsentMode>;
  choices: { id: string; name: string; sends_to: string[]; key_source?: "own" | "shared"; excerpts?: boolean; asks_excerpts?: boolean; excerpts_for?: string }[];
}

export interface OptionsState {
  projectOptions: ProjectOption[];
  projectLoadError: string;
  authorListing: AuthorListing | null;
  canManage: boolean;
  access: boolean;
}

export const optionsStore = createStore<OptionsState>({ projectOptions: [], projectLoadError: "", authorListing: null, canManage: false, access: false });

export const projectOptions = (): ProjectOption[] => optionsStore.get().projectOptions;

export const EMPTY_PROJECT_OPTION_LABEL = "선택 안 함(운영회의 등)";
export const PRIVATE_PROJECT_OPTION_LABEL = "비공개";

export function listedChoice(listing: AuthorListing | null, stored: string | undefined): string {
  if (!listing) return stored ?? "";
  return !stored || listing.same_as_default?.includes(stored) ? listing.default ?? "" : stored;
}

export function requiresReferenceConsent(listing: AuthorListing | null, stored: string | undefined): boolean {
  const writers = listing?.reference_consent_writers ?? listing?.mcp_writers ?? [];
  return writers.includes(listedChoice(listing, stored));
}

export function hasNoCompanySearch(listing: AuthorListing | null, stored: string | undefined): boolean {
  if (!listing) return false;
  const id = listedChoice(listing, stored);
  if (!id || id === "none") return false;
  const choice = listing.choices.find((c) => c.id === id);
  return choice?.excerpts === false;
}

export function referenceConsentMode(listing: AuthorListing | null, places: readonly string[]): ReferenceConsentMode {
  if (!listing?.reference_consent || places.length === 0) return "ask";
  return places.every((place) => listing.reference_consent?.[place] === "always") ? "always" : "ask";
}

export function applyLocalReferenceConsent(places: readonly string[], mode: ReferenceConsentMode): void {
  const listing = optionsStore.get().authorListing;
  if (!listing || places.length === 0) return;
  const next: Record<string, ReferenceConsentMode> = { ...(listing.reference_consent ?? {}) };
  for (const place of places) {
    if (mode === "always") next[place] = "always";
    else delete next[place];
  }
  optionsStore.set({ authorListing: { ...listing, reference_consent: next } });
}

let consentGeneration = 0;

export async function saveReferenceConsent(places: readonly string[], mode: ReferenceConsentMode): Promise<void> {
  const unique = [...new Set(places.filter((p) => p.length > 0))];
  if (unique.length === 0) return;
  const save = ++consentGeneration;
  const data = await postJSON<{ reference_consent?: Record<string, ReferenceConsentMode> }>(
    "/api/meetings/reference-consent",
    { places: unique, mode },
  );
  if (save !== consentGeneration) return;
  const listing = optionsStore.get().authorListing;
  if (!listing) return;
  if (data?.reference_consent && typeof data.reference_consent === "object") {
    optionsStore.set({ authorListing: { ...listing, reference_consent: data.reference_consent } });
  } else {
    applyLocalReferenceConsent(unique, mode);
  }
}

export function authorChoiceOptions(listing: AuthorListing | null, current: string): { id: string; label: string; title: string }[] {
  if (!listing) return [{ id: current, label: "작성 AI 확인 중", title: "" }];
  const options = listing.choices
    .map((c) => {
      const outside = c.sends_to.length + listing.voice.length > 0;
      return { id: c.id, label: outside ? `${c.name} · 외부 전송` : c.name, title: c.name };
    });
  if (options.some((c) => c.id === listedChoice(listing, current))) return options;
  return [{ id: current, label: "다시 선택해 주세요", title: current }, ...options];
}

let choiceGeneration = 0;

export function settingsPayload({ default: chosen, items }: ChoiceSettings) {
  return {
    default: chosen,
    items: items.map(({ id, alias, on, excerpts, url, model }) => ({
      id, alias: alias.trim(), on,
      ...(excerpts === undefined ? {} : { excerpts }),
      ...(url === undefined ? {} : { url: url.trim(), model: (model ?? "").trim() }),
    })),
  };
}

let settingsGen = 0;

export async function saveChoiceSettings(settings: ChoiceSettings): Promise<void> {
  const saveGen = ++settingsGen;
  const data = await postJSON<Partial<AuthorListing>>("/api/meetings/authoring-choices", settingsPayload(settings));
  if (saveGen !== settingsGen) return;
  choiceGeneration += 1;
  const listing = optionsStore.get().authorListing;
  if (listing) optionsStore.set({ authorListing: { ...listing, ...data } });
}

export async function loadAuthorChoices(): Promise<void> {
  const load = ++choiceGeneration;
  const read = () => getJSON("/api/meetings/authoring-choices");
  const data = await (optionsStore.get().authorListing ? read() : untilSent(read, () => {})).catch(() => null);
  if (load !== choiceGeneration) return;
  if (Array.isArray(data?.choices) && Array.isArray(data?.voice)) optionsStore.set({ authorListing: data as AuthorListing });
}

export async function loadProjectOptions(): Promise<void> {
  let items: ProjectOption[] = [];
  let canManage = false;
  let access = false;
  try {
    const data = await getJSON("/api/meetings/projects");
    if (!Array.isArray(data?.projects)) return;
    items = data.projects;
    canManage = data.can_manage === true;
    access = data.access === true;
  } catch (err) {
    const may = err instanceof ApiError && "can_manage" in err.data ? { canManage: err.data.can_manage === true } : {};
    optionsStore.set({ ...may, projectLoadError: `사업 목록을 불러오지 못했습니다: ${errMsg(err)} 기존 선택과 입력은 보관돼 있습니다.` });
    return;
  }
  const options = items
    .filter((p) => p && typeof p.id === "string" && p.id)
    .map((p) => ({ id: p.id, label: typeof p.label === "string" && p.label ? p.label : p.id }));
  optionsStore.set({ projectOptions: options, projectLoadError: "", canManage, access });
}
