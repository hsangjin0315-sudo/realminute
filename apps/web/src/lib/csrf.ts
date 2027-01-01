type Session = {
  csrf: string;
  userId: string;
};

export const RECORDING_USER_ID = "realminute:device-recording-user-id";
export const PAGE_ACCOUNT_KEY = "realminute:page-account";

let current: Session | undefined;

export function session(): Session {
  if (!current) {
    const data = typeof document === "undefined" ? undefined : document.getElementById?.("app")?.dataset;
    const userId = data?.deviceOffline === "1" ? keptUserId() : data?.userId;
    current = { csrf: data?.logoutCsrf ?? "", userId: userId ?? "" };
  }
  return current;
}

export const isAccountNumber = (id: string): boolean => /^[\w:-]+$/.test(id);

function keptUserId(): string {
  try {
    const kept = localStorage.getItem(RECORDING_USER_ID) ?? "";
    return isAccountNumber(kept) ? kept : "";
  } catch {
    return "";
  }
}

type PageAccount = "confirmed" | "checking" | "rejected";
let pageAccount: PageAccount = "confirmed";
const waiting = new Set<() => void>();

export const pageAccountState = (): PageAccount => pageAccount;
export const pageAccountBlocked = (): boolean => pageAccount !== "confirmed";

export function setPageAccount(next: PageAccount): void {
  pageAccount = next;
  if (next === "checking") return;
  for (const resume of waiting) resume();
  waiting.clear();
}

export async function pageAccountConfirmed(signal?: AbortSignal | null): Promise<boolean> {
  while (pageAccount === "checking") {
    await new Promise<void>((resolve, reject) => {
      waiting.add(resolve);
      signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
    });
  }
  return pageAccount === "confirmed";
}

function pageAccountHeaders(): Record<string, string> {
  const { userId } = session();
  return userId ? { "X-RealMinute-Page-User": encodeURIComponent(userId) } : {};
}

function observePageSession(response: Response): Response {
  if (session().userId && (response.status === 401 || response.type === "opaqueredirect")) {
    if (typeof window !== "undefined") {
      setPageAccount("rejected");
      window.dispatchEvent?.(new Event("minutes-session-ended"));
    }
    if (response.type === "opaqueredirect") return answer(OTHER_ACCOUNT);
  }
  return response;
}

export async function pageFetch(url: string, init: RequestInit & { headers?: Record<string, string> } = {},
  isCurrent?: () => boolean): Promise<Response> {
  if (!session().userId) return fetch(url, init);
  if (pageAccountBlocked() && !await pageAccountConfirmed(init.signal)) return answer(OTHER_ACCOUNT);
  const response = await fetch(url, {
    ...init, redirect: "manual", headers: { ...init.headers, ...pageAccountHeaders() },
  });
  if (isCurrent && !isCurrent()) throw new DOMException("Stale request", "AbortError");
  return observePageSession(response);
}

export type AccountCheck = { status: number; user: string | null };

export async function askPageAccount(): Promise<AccountCheck> {
  const response = await fetch("/auth/session", { cache: "no-store", redirect: "manual", headers: { Accept: "application/json" } });
  if (response.type === "opaqueredirect") return { status: WAIT_FOR_LOGIN, user: null };
  const body: unknown = response.ok ? await response.json().catch(() => null) : null;
  const user = body && typeof body === "object" && "user" in body && typeof body.user === "string" ? body.user : null;
  return { status: response.status, user };
}

function csrfHeaders(): Record<string, string> {
  const { csrf } = session();
  return csrf ? { "X-CSRF-Token": csrf } : {};
}

type Refusal = { status: number; body: string };

const WAIT_FOR_LOGIN = 401;

const OTHER_ACCOUNT: Refusal = {
  status: WAIT_FOR_LOGIN,
  body: JSON.stringify({
    ok: false,
    error: "다른 계정으로 로그인되어 있습니다. 이 화면을 연 계정으로 다시 로그인하면 이어서 보냅니다.",
  }),
};

let renewing: Promise<Refusal | null> | undefined;

const answer = ({ status, body }: Refusal) =>
  new Response(body, { status, headers: { "Content-Type": "application/json" } });

async function stale(response: Response): Promise<boolean> {
  if (response.status !== 403) return false;
  try {
    return (await response.clone().json()).block === "csrf-stale";
  } catch {
    return false;
  }
}

async function fetchToken(): Promise<Refusal | null> {
  const response = await fetch("/auth/session", {
    cache: "no-store",
    headers: { Accept: "application/json" },
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) return { status: response.status, body: await response.text() };
  const answered = await response.json();
  const page = session();
  if (!page.userId || answered.user !== page.userId) return OTHER_ACCOUNT;
  page.csrf = answered.csrf;
  return null;
}

export function renewCsrf(): Promise<Refusal | null> {
  renewing ??= fetchToken().finally(() => { renewing = undefined; });
  return renewing;
}

export async function writeFetch(url: string, init: RequestInit & { headers: Record<string, string> }): Promise<Response> {
  const send = () => pageFetch(url, { ...init, headers: { ...init.headers, ...csrfHeaders() } });
  const first = await send();
  if (!await stale(first)) return first;
  const refused = await renewCsrf();
  if (refused) return observePageSession(answer(refused));
  const second = await send();
  return await stale(second) ? observePageSession(answer(OTHER_ACCOUNT)) : second;
}
