import { useRef } from "react";
import { logoutHandler, restoreProgress, signOutInApp } from "../../lib/logout.ts";
import { config } from "../../lib/config.ts";
import { getNativeBridge } from "../../lib/native-bridge.ts";
import { renewCsrf, session } from "../../lib/csrf.ts";
import { toast } from "../../lib/toast.ts";
import { tellTabsSignedOut, liveStore } from "../../lib/live.ts";
import { forgetAccountOnDevice } from "../../features/presence/session-watch.ts";
import { keepAccountText } from "../../features/presence/account-text.ts";
import { editStore } from "../../features/workspace/edit-store.ts";
import { noteHoldsSignOut, noteUnsaved } from "../../features/note/note-store.ts";
import { flowStore } from "../../features/new/flow-store.ts";
import { allowUnload, forgetOpenMeeting, logoutBlocked } from "../../features/new/flow.ts";

export type LogoutHandler = (endSession?: () => Promise<void>) => Promise<void>;

export function useAppLogout() {
  const logout = useRef<LogoutHandler>(() => Promise.resolve());
  logout.current = logoutHandler({
    async safeToLeave() {
      if (config.localAuth) await renewCsrf().catch(() => {});
      return true;
    },
    work() {
      const pending = noteHoldsSignOut(liveStore.get().link === "up") || noteUnsaved().memo || logoutBlocked() || editStore().get().open;
      return { recording: flowStore.get().isRecording, pending };
    },
    warn(text) {
      const status = document.getElementById("logout-status");
      if (!status) {
        toast(text, "warn");
        return;
      }
      status.textContent = text;
      const retry = document.createElement("button");
      retry.textContent = "다시 시도";
      retry.onclick = () => { void logout.current(); };
      status.append(document.createElement("br"), retry);
      retry.focus();
    },
    cover() {
      const status = document.getElementById("logout-status");
      if (status) return restoreProgress(status);
      const screen = document.createElement("dialog");
      screen.id = "logout-status";
      screen.setAttribute("aria-label", "로그아웃");
      screen.setAttribute("aria-live", "polite");
      restoreProgress(screen);
      screen.addEventListener("cancel", event => event.preventDefault());
      document.body.append(screen);
      screen.showModal();
      window.addEventListener("pageshow", event => {
        if (event.persisted) location.replace("/");
      });
    },
    uncover() {
      document.getElementById("logout-status")?.remove();
    },
    async send() {
      const app = getNativeBridge();
      const inApp = !!app && await app.hasCapability("logout");
      tellTabsSignedOut();
      await forgetAccountOnDevice();
      forgetOpenMeeting();
      if (inApp) return signOutInApp(app, session().csrf);
      allowUnload();
      if (/\bElectron\//.test(navigator.userAgent)) keepAccountText();
      if (!session().csrf) {
        location.href = "/cdn-cgi/access/logout";
        return;
      }
      const form = document.createElement("form");
      form.method = "post";
      form.action = "/logout";
      const input = Object.assign(document.createElement("input"), { type: "hidden", name: "csrf", value: session().csrf });
      form.append(input);
      document.body.append(form);
      form.submit();
    },
  });
  return logout;
}
