import { useEffect } from "react";
import { createStore, useStore } from "../../lib/store.ts";
import { getJSON } from "../../lib/api.ts";
import { TZ_CHOICES, dateInZone, detectTimeZone, isValidZone, zoneLabel } from "../../lib/format.ts";
import { normalizeSpeechLanguage } from "../../lib/speech-languages.ts";
import type { Session } from "../../types.ts";
import { PROJECT_ETC, isEmptyProjectText, type NoteInfo } from "../note/note-store.ts";
import { projectOptions } from "../note/options.ts";
import { PARTICIPANTS_PLANNED } from "../note/info-sync.ts";
import { trashPolicy } from "../past/trash-copy.ts";
import { flowStore, setFloatState } from "./flow-store.ts";

const TZ_PREF_KEY = "ax-meetings-tz";
const REC_KEY = "ax-meetings-rec-setup";
const LEGACY_KEY = "ax-meetings-draft";

export const AUDIENCE_OPTIONS = [
  { id: "internal", label: "내부 기록" },
  { id: "domestic", label: "국내 기업·파트너 공유" },
  { id: "public", label: "공공기관 제출" },
  { id: "global", label: "해외 파트너·국제기구 공유" },
] as const;

export { TZ_CHOICES };

export interface RecSetupFields {
  speechLanguage: string;
  audience: string;
  language: string;
  extraPaths: string;
}

export interface RecSetupState extends RecSetupFields {
  tzMode: "auto" | "manual";
  tzManual: string;
  tzDetected: string;
}

export const EMPTY_REC_SETUP: RecSetupFields = {
  speechLanguage: "ko",
  audience: "internal",
  language: "ko",
  extraPaths: "",
};

export const recSetupStore = createStore<RecSetupState>({
  ...EMPTY_REC_SETUP,
  tzMode: "auto",
  tzManual: "",
  tzDetected: detectTimeZone(),
});

export function recSetupFields(): RecSetupFields {
  const { speechLanguage, audience, language, extraPaths } = recSetupStore.get();
  return { speechLanguage, audience, language, extraPaths };
}

export function audienceValue(): string {
  return recSetupStore.get().audience || "internal";
}

export function languageValue(): string {
  return recSetupStore.get().language || "ko";
}

export function speechLanguageValue(): string {
  return normalizeSpeechLanguage(recSetupStore.get().speechLanguage);
}

export function currentZone(): string {
  const s = recSetupStore.get();
  return s.tzMode === "manual" && isValidZone(s.tzManual) ? s.tzManual : s.tzDetected;
}

export function setRecSetup(patch: Partial<RecSetupFields>): void {
  recSetupStore.set(patch);
  try { localStorage.setItem(REC_KEY, JSON.stringify(recSetupFields())); } catch {}
}

export function restoreRecSetup(): void {
  let saved: Record<string, unknown> | null = null;
  try {
    saved = JSON.parse(localStorage.getItem(REC_KEY) ?? "null") as Record<string, unknown> | null;
    if (!saved) saved = (JSON.parse(localStorage.getItem(LEGACY_KEY) ?? "null") as { form?: Record<string, unknown> } | null)?.form ?? null;
  } catch { saved = null; }
  if (!saved || typeof saved !== "object") return;
  recSetupStore.set({
    ...(typeof saved.speechLanguage === "string" ? { speechLanguage: normalizeSpeechLanguage(saved.speechLanguage) } : {}),
    ...(typeof saved.audience === "string" && AUDIENCE_OPTIONS.some((a) => a.id === saved!.audience) ? { audience: saved.audience } : {}),
    ...(typeof saved.language === "string" ? { language: saved.language } : {}),
    ...(typeof saved.extraPaths === "string" ? { extraPaths: saved.extraPaths } : {}),
  });
}

let profileOptionsRequest: Promise<void> | undefined;

export async function loadProfileOptions(): Promise<void> {
  if (trashPolicy.get().automaticPurge !== null) return;
  await (profileOptionsRequest ??= fetchProfileOptions().finally(() => {
    profileOptionsRequest = undefined;
  }));
}

export function useTrashPurgePolicy(open: boolean): boolean {
  const automaticPurge = useStore(trashPolicy, (policy) => policy.automaticPurge === true);
  useEffect(() => {
    if (open) void loadProfileOptions();
  }, [open]);
  return automaticPurge;
}

async function fetchProfileOptions(): Promise<void> {
  try {
    const data = await getJSON<{ audiences?: unknown; short_confirm_sec?: unknown; manual_trash_purge?: unknown }>(
      "/api/meetings/profile-options",
    );
    if (Array.isArray(data?.audiences)) {
      const manual = data.manual_trash_purge;
      if (manual === undefined || typeof manual === "boolean") {
        trashPolicy.set({ automaticPurge: manual !== true });
      }
    }
    if (typeof data?.short_confirm_sec === "number" && Number.isFinite(data.short_confirm_sec) && data.short_confirm_sec > 0) {
      flowStore.set({ shortConfirmSec: data.short_confirm_sec });
    }
  } catch {}
}

export function recBody(atMs = Date.now()): Record<string, unknown> {
  const rec = recSetupValues();
  const picked = flowStore.get().meetingDate;
  return {
    speech_language: rec.speechLanguage,
    audience: rec.audience,
    time_zone: rec.timeZone,
    meeting_date: picked || dateInZone(atMs, rec.timeZone),
  };
}

export type RepeatSeed = Pick<NoteInfo, "title" | "projectValue" | "projectEtc" | "venue" | "agenda" | "meetingPurpose" | "participantsText" | "participantsStatus">;

export interface RepeatPastForm extends RepeatSeed {
  speechLanguage: string;
  audience: string;
}

function projectFromSessionRow(s: Session): { projectValue: string; projectEtc: string } {
  const source = (s.project_source ?? "").trim();
  const id = typeof s.project_id === "string" ? s.project_id : "";
  if (source === "fixed" && id) return { projectValue: id, projectEtc: "" };
  const text = (s.project ?? "").trim();
  if (isEmptyProjectText(text)) return { projectValue: "", projectEtc: "" };
  const match = projectOptions().find((p) => p.label === text);
  if (match) return { projectValue: match.id, projectEtc: "" };
  return { projectValue: PROJECT_ETC, projectEtc: text };
}

export function repeatFormFromPast(s: Session, note?: RepeatSeed | null, noteLoaded?: boolean): RepeatPastForm {
  const known = noteLoaded && note ? note : null;
  const project = known ? { projectValue: known.projectValue, projectEtc: known.projectEtc } : projectFromSessionRow(s);
  const venue = known ? known.venue : (typeof s.venue === "string" ? s.venue : "");
  const title = known ? known.title : s.title ?? "";
  const agenda = known ? known.agenda : s.agenda ?? "";
  const meetingPurpose = known ? known.meetingPurpose : s.meeting_purpose ?? "auto";
  const participantsText = known ? known.participantsText : "";
  const speechLanguage = normalizeSpeechLanguage(typeof s.speech_language === "string" && s.speech_language ? s.speech_language : "ko");
  const audience = typeof s.audience === "string" && AUDIENCE_OPTIONS.some((a) => a.id === s.audience) ? s.audience : "internal";
  const participantsStatus = participantsText.trim() ? PARTICIPANTS_PLANNED : "";
  return { ...project, title, venue, agenda, meetingPurpose, participantsText, participantsStatus, speechLanguage, audience };
}

export function recSetupValues() {
  const audience = audienceValue();
  return {
    timeZone: currentZone(),
    speechLanguage: speechLanguageValue(),
    audience,
    language: audience === "global" ? languageValue() : "ko",
    extraPaths: recSetupStore.get().extraPaths.split("\n").map((s) => s.trim()).filter(Boolean),
  };
}

function loadTzPref() {
  try {
    const pref = JSON.parse(localStorage.getItem(TZ_PREF_KEY) ?? "null") as { mode?: string; zone?: string } | null;
    if (pref && pref.mode === "manual" && isValidZone(pref.zone)) {
      recSetupStore.set({ tzMode: "manual", tzManual: pref.zone as string });
    }
  } catch {}
}

function saveTzPref() {
  try {
    const s = recSetupStore.get();
    localStorage.setItem(TZ_PREF_KEY, JSON.stringify({ mode: s.tzMode, zone: s.tzManual }));
  } catch {}
}

export function onTzChange(value: string) {
  if (value === "auto") recSetupStore.set({ tzMode: "auto", tzManual: "" });
  else recSetupStore.set({ tzMode: "manual", tzManual: value });
  saveTzPref();
}

export function checkZoneChange() {
  const zone = detectTimeZone();
  const s = recSetupStore.get();
  if (zone === s.tzDetected) return;
  recSetupStore.set({ tzDetected: zone });
  if (recSetupStore.get().tzMode !== "auto") return;
  const note = `기기 시간대가 ${zoneLabel(zone)}로 바뀌어 반영했습니다.`;
  const f = flowStore.get();
  if (!f.isRecording && !f.jobActive) setFloatState(note);
}

let tzInitDone = false;
export function initTimeZone() {
  if (tzInitDone) return;
  tzInitDone = true;
  loadTzPref();
  window.setInterval(checkZoneChange, 30000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) checkZoneChange(); });
  window.addEventListener("focus", checkZoneChange);
  window.addEventListener("pageshow", checkZoneChange);
}
