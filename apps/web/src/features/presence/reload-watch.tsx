import { onLive } from "../../lib/live.ts";
import { outbox } from "../../lib/outbox.ts";
import { SCREEN_PROTOCOL } from "../../lib/live-core.ts";
import { createStore } from "../../lib/store.ts";
import { unloadBlocked } from "../new/flow.ts";
import { flowStore } from "../new/flow-store.ts";
import { noteUnsaved } from "../note/note-store.ts";
import { editStore } from "../workspace/edit-store.ts";
import { RECHECK_MS, canReload, staleness, type ReloadState, type Staleness } from "./reload-core.ts";
import { composingNow, lastInputAt } from "./typing.ts";

const RELOADED_KEY = "realminute-screen-reloaded-for";

export const reloadStore = createStore<{ stale: Staleness }>({ stale: "fresh" });

let watch: number | null = null;
let started = false;
let checking = false;
let round = 0;

function reloadedFor(): string | null | undefined {
  try { return sessionStorage.getItem(RELOADED_KEY); } catch { return undefined; }
}

function markReloaded(server: number): boolean {
  try {
    sessionStorage.setItem(RELOADED_KEY, String(server));
    return sessionStorage.getItem(RELOADED_KEY) === String(server);
  } catch {
    return false;
  }
}

async function outboxHasChunks(): Promise<boolean> {
  try {
    for (const j of await outbox.jobs()) {
      if (j.origin !== "recording" || j.step === "kept") continue;
      for (const key of new Set([j.key, j.sid].filter((k): k is string => !!k))) {
        const chunks = await outbox.chunkInventory(key);
        if (!chunks || chunks.length) return true;
      }
    }
    return false;
  } catch {
    return true;
  }
}

function screenState(outboxChunks: boolean): ReloadState {
  const f = flowStore.get();
  const note = noteUnsaved();
  return {
    outboxChunks,
    recording: unloadBlocked() || f.isStarting || f.creating || f.mode === "file-ready" || f.mode === "uploading" || f.mode === "short-gate",
    composing: composingNow(),
    unsavedInfo: note.info,
    unsavedMemo: note.memo,
    minutesEdit: editStore().get().open,
    dialogOpen: !!document.querySelector('[role="dialog"], [role="alertdialog"]'),
    lastInputAt: lastInputAt(),
    now: Date.now(),
  };
}

function stopWatch(): void {
  if (watch !== null) window.clearInterval(watch);
  watch = null;
}

async function check(server: number, mine: number): Promise<void> {
  if (checking || !canReload(screenState(false))) return;
  checking = true;
  let chunks: boolean;
  try { chunks = await outboxHasChunks(); } finally { checking = false; }
  if (mine !== round || !canReload(screenState(chunks))) return;
  stopWatch();
  if (!markReloaded(server)) { reloadStore.set({ stale: "manual" }); return; }
  location.reload();
}

export function startReloadWatch(): void {
  if (started) return;
  started = true;
  onLive((msg) => {
    if (msg.t !== "hello") return;
    const stale = staleness(msg.screen, SCREEN_PROTOCOL, reloadedFor());
    reloadStore.set({ stale });
    stopWatch();
    const mine = ++round;
    if (stale !== "auto") return;
    const server = msg.screen as number;
    watch = window.setInterval(() => void check(server, mine), RECHECK_MS);
    void check(server, mine);
  });
}
