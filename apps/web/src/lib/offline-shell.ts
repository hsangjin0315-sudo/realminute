import { accountRound, currentAccountRound, eraseAccountRecord, PROFILE, PROFILE_USER } from "./account-record.ts";
import { ApiError, getJSON } from "./api.ts";
import { config, has } from "./config.ts";
import { askPageAccount, isAccountNumber, PAGE_ACCOUNT_KEY, pageFetch, RECORDING_USER_ID, session } from "./csrf.ts";
import { forgetIntake } from "./intake.ts";
import { tellTabsSignedOut } from "./live.ts";
import { getNativeBridge, type NativeBridge } from "./native-bridge.ts";

const PRINCIPAL_OF_EMPTY_ID = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
let liveProfile: Promise<string | null> | undefined;
let refused = false;
let leaving = false;

const read = (key: string): string | null => {
  try { return localStorage.getItem(key); } catch { return null; }
};

export const offlineScreen = () => config.offline || config.deviceOffline;

if (offlineScreen()) session();

export const openedAs: { user: string; principal: string | null | undefined } = {
  user: (offlineScreen() && read(PROFILE_USER)) || "",
  principal: offlineScreen() ? read(PROFILE) : undefined,
};
let verifiedPrincipal: string | undefined;
let verifiedUser = "";

const signInChanged = (principal: string | null): boolean =>
  offlineScreen() && openedAs.principal !== undefined && principal !== openedAs.principal;

export const pageUser = (): string => session().userId || config.userEmail;

async function askProfile(): Promise<string | null> {
  refused = false;
  if (leaving || navigator.onLine === false || config.offline) return null;
  const account = read(PAGE_ACCOUNT_KEY);
  const round = currentAccountRound();
  try {
    const { principal } = await getJSON<{ principal?: unknown }>("/api/meetings/device-profile", AbortSignal.timeout(3000));
    const now = read(PAGE_ACCOUNT_KEY);
    const forgotten = accountRound() !== round;
    const signedOut = forgotten || (now !== account && !!now?.startsWith("signed-out:"));
    if (leaving || signedOut) {
      refused = signedOut;
      return null;
    }
    if (typeof principal !== "string" || !/^[a-f0-9]{64}$/.test(principal)) return null;
    if (signInChanged(principal) || (has("accounts") && !offlineScreen() && verifiedPrincipal && principal !== verifiedPrincipal)) {
      refused = true;
      return null;
    }
    verifiedPrincipal = principal;
    verifiedUser = pageUser() || openedAs.user;
    try {
      localStorage.removeItem(RECORDING_USER_ID);
      localStorage.setItem(PROFILE, principal);
      localStorage.setItem(PROFILE_USER, verifiedUser);
      const { userId } = session();
      if (isAccountNumber(userId)) localStorage.setItem(RECORDING_USER_ID, userId);
    } catch {}
    return principal;
  } catch (err) {
    refused = err instanceof ApiError && err.status === 401;
    return null;
  }
}

export async function recordingPrincipal(): Promise<string | null> {
  liveProfile ??= askProfile();
  const asked = liveProfile;
  const verified = await asked;
  if (verified) return verified;
  if (refused) void getNativeBridge()?.withholdOfflineShell();
  if (liveProfile === asked) liveProfile = undefined;
  if (leaving) return null;
  const user = pageUser();
  const kept = read(PROFILE_USER);
  const principal = read(PROFILE);
  return signInChanged(principal) || (user && kept && user !== kept && kept !== emailNoteAccount()) ? null : principal;
}

export function rememberedRecordingOwner(): string | undefined {
  const user = pageUser();
  return user && user === verifiedUser ? verifiedPrincipal : undefined;
}

export function noteAccount(): string {
  const user = pageUser() || (offlineScreen() && openedAs.user);
  if (user || has("accounts")) return user || "";
  const principal = read(PROFILE);
  return principal && principal !== PRINCIPAL_OF_EMPTY_ID ? principal : "";
}

export function emailNoteAccount(): string {
  const { userId } = session();
  return has("accounts") && !config.localAuth && userId && config.userEmail !== userId ? config.userEmail : "";
}

export const jobsNeedOwner = (): boolean => has("accounts") && (offlineScreen() || pageUser() !== "");

export const needsTemporaryId = () => offlineScreen() && read(PROFILE) === null;

export const noteAuthorKnown = (): boolean => noteAccount() !== "" || (!has("accounts") && !needsTemporaryId());

export type RecordingGate = "ok" | "signed-out" | "temporary";

export async function recordingGate(): Promise<RecordingGate> {
  liveProfile = undefined;
  const principal = await recordingPrincipal();
  if (leaving || refused || signInChanged(read(PROFILE))) return "signed-out";
  return !principal && offlineScreen() ? "temporary" : "ok";
}

export async function forgetRecordingAccount(): Promise<void> {
  liveProfile = undefined;
  leaving = true;
  void getNativeBridge()?.notificationRoute("clear").catch(() => {});
  void getNativeBridge()?.withholdOfflineShell();
  eraseAccountRecord();
}

export async function forgetIfSignedOut(): Promise<void> {
  const { status } = await askPageAccount();
  if (status !== 401) return;
  tellTabsSignedOut();
  forgetIntake();
  await forgetRecordingAccount();
}

export async function prepareOfflineShell(): Promise<void> {
  const app = getNativeBridge();
  if ((!app && !navigator.serviceWorker) || config.deviceOffline || config.offline || navigator.onLine === false) return;
  const script = document.querySelector<HTMLScriptElement>('script[src*="/meetings-app.js"]')?.src;
  const style = document.querySelector<HTMLLinkElement>('link[rel="stylesheet"][href*="/meetings-app.css"]')?.href;
  const withheld = app?.withheld;
  liveProfile = undefined;
  const principal = script && style ? await recordingPrincipal() : null;
  if (!script || !style || !principal) return;
  const confirmed = () => !leaving && app?.withheld === withheld && verifiedPrincipal === principal
    && read(PROFILE) === principal && read(PROFILE_USER) === verifiedUser;
  if (app) await keepShellInApp(app, script, style, confirmed).catch(() => {});
  if (!navigator.serviceWorker) return;
  await navigator.serviceWorker.register("/api/meetings/offline-worker.js", { scope: "/" });
  // Browsers use the most specific scope, so a leftover /meetings registration would override "/".
  const old = await navigator.serviceWorker.getRegistration("/meetings");
  if (old?.scope.endsWith("/meetings")) await old.unregister();
  const worker = (await navigator.serviceWorker.ready).active;
  worker?.postMessage({ type: "prepare-recording", script, style, features: config.features.join(" ") });
}

const APP_SHELL_SENT = "realminute:app-offline-shell";

async function keepShellInApp(app: NativeBridge, scriptUrl: string, styleUrl: string, confirmed: () => boolean): Promise<void> {
  if (!await app.hasCapability("offlineStart")) return;
  const [script, style] = await Promise.all([scriptUrl, styleUrl].map(async (url) => {
    const reply = await pageFetch(url);
    if (!reply.ok) throw new Error("Offline assets unavailable");
    return reply.text();
  }));
  const html = await appShell(script, style);
  const version = await sha256(html);
  const sent = `${performance.timeOrigin}:${app.withheld}:${version}`;
  if (!confirmed() || read(APP_SHELL_SENT) === sent) return;
  if (await app.saveOfflineShell(version, html)) localStorage.setItem(APP_SHELL_SENT, sent);
}

async function sha256(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return btoa(String.fromCharCode(...new Uint8Array(digest)));
}

async function appShell(script: string, style: string): Promise<string> {
  // The parser normalizes line ends, and "</script" or "<!--" would end or swallow the element.
  const code = script.replace(/\r\n?/g, "\n").replace(/<\/(script)/gi, "<\\/$1").replaceAll("<!--", "<\\x21--");
  const listed = config.features.join(" ");
  return '<!doctype html><html lang="ko"><head><meta charset="utf-8">' +
    '<meta http-equiv="Content-Security-Policy" content="default-src \'self\'; script-src \'sha256-' + await sha256(code) +
    '\'; style-src \'self\' \'unsafe-inline\'; font-src \'self\'; img-src \'self\' blob: data:; media-src \'self\' blob:; ' +
    'connect-src \'self\'; base-uri \'none\'; form-action \'self\'">' +
    '<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1.0, user-scalable=no"><title>RealMinute</title>' +
    "<style>" + style.replace(/<\/(style)/gi, "<\\/$1") + "</style></head>" +
    '<body><div id="app" data-device-offline="1" data-logout="none"' + 
    (/^[a-z0-9 -]*$/.test(listed) ? ' data-features="' + listed + '"' : "") +
    '></div><script type="module">' + code + "</script></body></html>";
}
