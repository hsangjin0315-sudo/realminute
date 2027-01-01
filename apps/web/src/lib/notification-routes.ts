import { reg } from "../registry.ts";
import { accountRound, currentAccountRound } from "./account-record.ts";
import { ApiError, getJSON, retryable } from "./api.ts";
import { config } from "./config.ts";
import { pageAccountBlocked, session } from "./csrf.ts";
import { onLive } from "./live.ts";
import { getNativeBridge, type NativeBridge } from "./native-bridge.ts";

let ready = false;
let signedOut: "expired" | "logout" | null = null;
let page = 0;
let draining = false;
let requested = false;
let retry: number | undefined;

function current(generation: number, round: string | null): boolean {
  return generation === page && !signedOut && !pageAccountBlocked() && !document.getElementById("logout-status")
    && !!round && accountRound() === round;
}

export async function notificationPrincipal(app: NativeBridge): Promise<string | null> {
  if (signedOut || config.offline || config.deviceOffline || !session().userId || pageAccountBlocked()) return null;
  const generation = page;
  const round = currentAccountRound();
  const [profile, sync] = await Promise.all([
    getJSON<{ principal?: string }>("/api/meetings/device-profile", AbortSignal.timeout(5000), () => generation === page),
    app.syncAccount(),
  ]);
  if (!current(generation, round)) return null;
  if (!sync?.ok || !sync.scoped || sync.offline) throw new Error("account_unverified");
  return typeof profile.principal === "string" && /^[a-f0-9]{64}$/.test(profile.principal) ? profile.principal : null;
}

async function drain(app: NativeBridge): Promise<void> {
  const generation = page;
  if (await app.notificationRoute("pending") !== true || generation !== page) return;
  const principal = await notificationPrincipal(app);
  const round = accountRound();
  if (!principal) return;
  const verify = async (action: "next" | "confirm", requestId?: string) => {
    const reply = await app.notificationRoute(action, principal, requestId);
    if (generation === page && reply === "login_expired") app.notificationSessionExpired();
    return reply;
  };
  while (ready && current(generation, round)) {
    const route = await verify("next");
    if (!current(generation, round) || !route || typeof route !== "object"
        || !("requestId" in route) || typeof route.requestId !== "string" || !route.requestId
        || !("sessionId" in route) || typeof route.sessionId !== "string") return;
    const { requestId, sessionId } = route;
    if (!/^[\p{L}\p{N}_][\p{L}\p{N}_.-]{0,127}$/u.test(sessionId)) return;
    let readable = false;
    try {
      const result = await getJSON<{ ok: boolean; session?: { session_id: string; status?: string } }>(
        `/api/meetings/session?id=${encodeURIComponent(sessionId)}&part=access`, AbortSignal.timeout(5000), () => generation === page);
      readable = result.ok === true && result.session?.session_id === sessionId && result.session.status !== "deleted";
    } catch (error) {
      if (!(error instanceof ApiError) || retryable(error)) throw error;
    }
    if (!current(generation, round)) return;
    if (readable && await verify("confirm", requestId) !== true) return;
    if (!current(generation, round) || !reg.past) return;
    const opened = readable ? reg.past.openDetail(sessionId) : null;
    const consumed = await app.notificationRoute("consume", principal, requestId);
    await opened;
    if (consumed !== true) return;
  }
}

function retryLater(): void {
  if (signedOut || !ready) return;
  window.clearTimeout(retry);
  retry = window.setTimeout(wake, 5000);
}

async function wake(): Promise<void> {
  const app = getNativeBridge();
  if (!ready || !app || signedOut) return;
  requested = true;
  if (draining) return;
  draining = true;
  try {
    if (!await app.hasCapability("notificationRoutes")) return;
    window.clearTimeout(retry);
    while (requested && ready && !signedOut) {
      requested = false;
      const generation = page;
      try {
        await drain(app);
      } catch (error) {
        if (generation === page) throw error;
      }
    }
  } catch {
    retryLater();
  } finally {
    draining = false;
  }
}

export function startNotificationRoutes(clearHistory: () => void): void {
  const app = getNativeBridge();
  if (!app) return;
  const invalidate = () => {
    page++;
    clearHistory();
  };
  const clear = (reason: "expired" | "logout") => {
    if (signedOut === "logout" || signedOut === reason) return;
    signedOut = reason;
    invalidate();
    void app.notificationRoute(reason === "expired" ? "expire" : "clear").catch(() => {});
  };
  window.addEventListener("minutes-logout", () => clear("logout"));
  window.addEventListener("minutes-native-session-ended", invalidate);
  window.addEventListener("minutes-native-account-unverified", () => {
    page++;
    if (draining) retryLater();
  });
  window.addEventListener("minutes-session-ended", () => clear("expired"));
  window.addEventListener("pagehide", () => { page++; ready = false; });
  window.addEventListener("pageshow", (event) => { if (event.persisted) notificationsReady(); });
  window.addEventListener("online", wake);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) void wake(); });
  onLive((message) => {
    if (message.t === "signed-out") clear("expired");
    if (message.t === "session-open" && signedOut === "expired"
        && message.user === session().userId && !pageAccountBlocked()) signedOut = null;
    if (message.t === "session-open" || message.t === "hello") void wake();
  });
  app.onNotificationOpen(wake);
}

export function notificationsReady(): void {
  ready = true;
  void wake();
}
