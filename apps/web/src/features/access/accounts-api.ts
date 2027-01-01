import { config } from "../../lib/config.ts";
import { deleteJSON, errMsg, getJSON, postJSON } from "../../lib/api.ts";

export type AccountLang = "ko" | "en";

const LANG_KEY = "realminute:auth-lang";

export function readAccountLang(): AccountLang {
  try {
    return localStorage.getItem(LANG_KEY) === "en" ? "en" : "ko";
  } catch {
    return "ko";
  }
}

export function saveAccountLang(lang: AccountLang): void {
  try {
    localStorage.setItem(LANG_KEY, lang);
  } catch {}
}

export type AccountUser = {
  id: string;
  name: string;
  email: string;
  groups: string[];
  status: "active" | "suspended" | "deleted";
  session_version: number;
  created_at: string;
  updated_at: string;
};

export type AccountInvite = {
  id: string;
  kind: "invite" | "reset" | "setup";
  target_user_id: string | null;
  email_hint: string;
  name_hint: string;
  groups: string[];
  created_by: string;
  created_at: string;
  expires_at: string;
  used_at: string | null;
  revoked_at: string | null;
};

export type CreateInviteInput = {
  email?: string;
  name?: string;
  groups: string[];
  ttl_sec: number;
};

export type CreateInviteResult = {
  ok: true;
  invite: AccountInvite;
  link: string;
};

export function absoluteAuthLink(path: string): string {
  if (/^https?:\/\//i.test(path)) return path;
  const origin = config.publicOrigin || (typeof location !== "undefined" ? location.origin : "");
  if (origin) return `${origin}${path}`;
  return path;
}

export const isThisPcOnlyLink = (url: string) =>
  /^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(?=[:/]|$)/i.test(url);

export function formatAccountError(err: unknown, fallback: string): string {
  const msg = errMsg(err);
  return msg || fallback;
}

export function activeAdminCount(users: AccountUser[]): number {
  return users.filter((u) => u.status === "active" && u.groups.includes("admin")).length;
}

export function isLastActiveAdmin(users: AccountUser[], user: AccountUser): boolean {
  return user.status === "active" && user.groups.includes("admin") && activeAdminCount(users) <= 1;
}

export function inviteState(invite: AccountInvite, nowMs: number = Date.now()): "used" | "revoked" | "expired" | "pending" {
  if (invite.used_at) return "used";
  if (invite.revoked_at) return "revoked";
  const exp = Date.parse(invite.expires_at);
  if (Number.isFinite(exp) && exp <= nowMs) return "expired";
  return "pending";
}

export async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {}
  return false;
}

export async function changeMyPassword(currentPassword: string, newPassword: string): Promise<void> {
  await postJSON("/auth/password", {
    current_password: currentPassword,
    new_password: newPassword,
  });
}

export async function logoutAllDevices(): Promise<void> {
  await postJSON("/auth/logout-all", {});
}

export async function loadAccountUsers(): Promise<AccountUser[]> {
  const data = await getJSON<{ ok: true; users: AccountUser[] }>("/auth/users");
  return Array.isArray(data.users) ? data.users : [];
}

export async function loadAccountInvites(): Promise<AccountInvite[]> {
  const data = await getJSON<{ ok: true; invites: AccountInvite[] }>("/auth/invites");
  return Array.isArray(data.invites) ? data.invites : [];
}

export async function createAccountInvite(input: CreateInviteInput): Promise<CreateInviteResult> {
  return postJSON<CreateInviteResult>("/auth/invites", input);
}

export async function revokeAccountInvite(inviteId: string): Promise<void> {
  await deleteJSON(`/auth/invites/${encodeURIComponent(inviteId)}`, {}, "초대를 취소하지 못했습니다.");
}

export async function suspendAccountUser(userId: string): Promise<AccountUser> {
  const data = await postJSON<{ ok: true; user: AccountUser }>(
    `/auth/users/${encodeURIComponent(userId)}/suspend`,
    {},
  );
  return data.user;
}

export async function reactivateAccountUser(userId: string): Promise<AccountUser> {
  const data = await postJSON<{ ok: true; user: AccountUser }>(
    `/auth/users/${encodeURIComponent(userId)}/reactivate`,
    {},
  );
  return data.user;
}

export async function deleteAccountUser(userId: string): Promise<AccountUser> {
  const data = await postJSON<{ ok: true; user: AccountUser }>(
    `/auth/users/${encodeURIComponent(userId)}/delete`,
    {},
  );
  return data.user;
}
