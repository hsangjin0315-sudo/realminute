import { RECORDING_USER_ID } from "./csrf.ts";
import { forgetMeetingHistory } from "./meeting-history.ts";
import { getNativeBridge } from "./native-bridge.ts";

export const PROFILE = "realminute:device-recording-principal";
export const PROFILE_USER = "realminute:device-recording-user";
export const INTAKE_KEY = "realminute-intake";
const ACCOUNT_ROUND = "realminute:device-recording-round";
const SIGNED_OUT_CACHE = "realminute-signed-out";

export function accountRound(): string | null {
  try { return localStorage.getItem(ACCOUNT_ROUND); } catch { return null; }
}

export function currentAccountRound(): string | null {
  try {
    if (!localStorage.getItem(ACCOUNT_ROUND)) {
      localStorage.setItem(ACCOUNT_ROUND, Date.now().toString(36) + Math.random().toString(36).slice(2, 10));
    }
  } catch {}
  return accountRound();
}

export function eraseAccountRecord(): void {
  forgetMeetingHistory();
  try {
    for (const key of [ACCOUNT_ROUND, PROFILE, PROFILE_USER, RECORDING_USER_ID, INTAKE_KEY]) localStorage.removeItem(key);
  } catch {}
}

export async function eraseRecordOfEndedSession(): Promise<void> {
  if (typeof caches === "undefined" || !await caches.has(SIGNED_OUT_CACHE)) return;
  eraseAccountRecord();
  await getNativeBridge()?.notificationRoute("clearPrevious");
  await caches.delete(SIGNED_OUT_CACHE);
}
