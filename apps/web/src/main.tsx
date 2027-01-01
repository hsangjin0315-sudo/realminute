import { StrictMode, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import "./app.css";
import { eraseRecordOfEndedSession } from "./lib/account-record.ts";

const root = document.getElementById("app");
if (root) void mount(root).catch((error: unknown) => { root.dataset.crashed = ""; console.error(error); });

async function mount(el: HTMLElement) {
  // A crashed screen empties #app too; mark it so the loading skeleton does not come back over it.
  const onUncaughtError = (error: unknown) => { el.dataset.crashed = ""; console.error(error); };
  const render = (node: ReactNode) => createRoot(el, { onUncaughtError }).render(<StrictMode>{node}</StrictMode>);
  await eraseRecordOfEndedSession().catch(() => {});
  const { authScreen, next, reset, resetCommand } = el.dataset;
  if (authScreen) {
    const { AuthScreen, isAuthKind, resetWayOf } = await import("./features/access/AuthScreen.tsx");
    if (isAuthKind(authScreen)) {
      render(<AuthScreen kind={authScreen} next={next ?? "/"} reset={resetWayOf(reset)} command={resetCommand ?? ""} />);
    }
    return;
  }
  const [{ App }, { prepareOfflineShell }] = await Promise.all([import("./App.tsx"), import("./lib/offline-shell.ts")]);
  render(<App />);
  void prepareOfflineShell().catch(() => {});
}
