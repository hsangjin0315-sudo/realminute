import { ensureIntakeKey } from "./lib/intake.ts";
import { getNativeBridge } from "./lib/native-bridge.ts";
import { liveStore } from "./lib/live.ts";
import { startNotificationRoutes } from "./lib/notification-routes.ts";
import { clearAlertHistory } from "./lib/completion-alerts.ts";
import { initTimeZone, loadProfileOptions, restoreRecSetup } from "./features/new/rec-setup.ts";
import { loadAuthorChoices, loadProjectOptions } from "./features/note/options.ts";
import { importLegacyDraft } from "./features/note/local-note.ts";
import { keepAccountText } from "./features/presence/account-text.ts";
import { installUnloadGuards, resumeNativeRecording } from "./features/new/flow.ts";

let started = false;

export async function syncNativeAccountOnVisible(bridge = getNativeBridge()): Promise<boolean> {
  if (!bridge) return false;
  if (!await bridge.hasCapability("serverSegmentUpload")) return false;
  const res = await bridge.syncAccount();
  return res?.ok === true;
}

function refetchIntakeKeyOnReconnect(): void {
  let wasUp = liveStore.get().link === "up";
  liveStore.subscribe(() => {
    const up = liveStore.get().link === "up";
    if (up && !wasUp) { void ensureIntakeKey(); void loadAuthorChoices(); }
    wasUp = up;
  });
  window.addEventListener("online", () => void ensureIntakeKey());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      void ensureIntakeKey();
      void syncNativeAccountOnVisible();
    }
  });
}

export function initApp(): void {
  if (started) return;
  started = true;
  startNotificationRoutes(clearAlertHistory);
  initTimeZone();
  installUnloadGuards();
  Object.assign(window, { realminuteKeepAccountText: keepAccountText });
  restoreRecSetup();
  importLegacyDraft();
  void loadProfileOptions();
  void ensureIntakeKey();
  refetchIntakeKeyOnReconnect();
  void syncNativeAccountOnVisible();
  void resumeNativeRecording();
  void loadProjectOptions();
  void loadAuthorChoices();
}
