import { useEffect, useRef, useState, type FormEvent } from "react";
import { Copy, Plus, RotateCw } from "lucide-react";
import { cn } from "../../lib/cn.ts";
import { config } from "../../lib/config.ts";
import { askConfirm } from "../../lib/confirm.ts";
import { toast } from "../../lib/toast.ts";
import { Button } from "../../ui/button.tsx";
import { Field, Input, Select } from "../../ui/field.tsx";
import { Badge, PaneState } from "../../ui/status.tsx";
import { formatTimestamp } from "./access-store.ts";
import { personName } from "./access-labels.ts";
import {
  absoluteAuthLink,
  copyToClipboard,
  createAccountInvite,
  deleteAccountUser,
  formatAccountError,
  inviteState,
  isLastActiveAdmin,
  isThisPcOnlyLink,
  loadAccountInvites,
  loadAccountUsers,
  reactivateAccountUser,
  readAccountLang,
  revokeAccountInvite,
  saveAccountLang,
  suspendAccountUser,
  type AccountInvite,
  type AccountLang,
  type AccountUser,
} from "./accounts-api.ts";

const LIST = "flex flex-col divide-y divide-line rounded-md border border-line bg-surface text-(length:--rm-size-control)";
const MUTED = "text-(length:--rm-size-label) text-fg-muted";

const TEXT = {
  ko: {
    policy: "가입 정책: 관리자 초대만 · 모든 변경은 권한 사용 기록에 남습니다.",
    newInviteBtn: "초대 링크 만들기",
    refresh: "새로고침",
    emailHint: "이메일 (선택)",
    nameHint: "이름 (선택)",
    roleLabel: "권한",
    ttlLabel: "유효기간",
    roleUser: "일반",
    roleAdmin: "관리자",
    roleApprover: "승인자",
    roleGuest: "게스트",
    ttl24h: "24시간",
    ttl72h: "72시간 (기본)",
    ttl7d: "7일",
    ttl14d: "14일",
    createBtn: "발급",
    cancelBtn: "닫기",
    copy: "복사",
    copied: "링크를 복사했습니다.",
    copyFail: "링크를 직접 선택해 복사하세요.",
    thisPcOnly: "이 링크는 이 PC에서만 열립니다. 다른 사람에게 보내려면 「다른 기기 접속」에서 접속 주소를 저장한 뒤 링크를 새로 만드세요.",
    onceInvitePrefix: "새 초대 링크가 만들어졌습니다 (한 번만 표시):",
    usersHeading: "사용자",
    invitesHeading: "초대 목록",
    statusActive: "사용 중",
    statusSuspended: "정지됨",
    statusDeleted: "삭제됨",
    invPending: "대기 중",
    invUsed: "사용됨",
    invRevoked: "취소됨",
    invExpired: "만료됨",
    lastAdmin: "마지막 관리자 · 정지/삭제 불가",
    suspend: "계정 정지",
    reactivate: "다시 사용",
    expires: "만료",
    remove: "삭제",
    revoke: "취소",
    loading: "계정 정보를 불러오는 중입니다.",
    emptyUsers: "등록된 계정이 없습니다.",
    emptyInvites: "발급된 초대가 없습니다.",
    deletedNote: "계정을 삭제해도 기존 회의와 권한 사용 기록은 남습니다. 같은 이메일로 다시 가입하면 새 계정이 만들어져 이전 회의는 보이지 않습니다.",
    confirmSuspendTitle: "계정을 정지할까요?",
    confirmSuspendBody: "정지하면 이 계정의 모든 로그인 세션과 실시간 연결이 즉시 종료됩니다.\n기기에 남은 안 올린 녹음은 지우지 않으니, 가능하면 먼저 올린 뒤 정지하세요.\n기기를 잃어버렸다면 휴대폰의 잠금·찾기 기능을 사용하세요.",
    confirmDeleteTitle: "계정을 삭제할까요?",
    confirmDeleteBody: "삭제된 계정은 다시 로그인할 수 없습니다. 기존 회의와 권한 사용 기록은 유지됩니다.",
    confirmRevokeTitle: "초대를 취소할까요?",
    confirmRevokeBody: "취소된 초대 링크는 더 이상 가입에 사용할 수 없습니다.",
    errLoad: "계정 정보를 불러오지 못했습니다.",
    errAction: "요청을 처리하지 못했습니다.",
    okSuspended: "계정을 정지했습니다.",
    okReactivated: "계정을 다시 사용할 수 있게 했습니다.",
    okDeleted: "계정을 삭제했습니다.",
    okRevoked: "초대를 취소했습니다.",
    noHint: "지정 안 함",
  },
  en: {
    policy: "Signup policy: Admin invite only · All changes are recorded in the permission activity log.",
    newInviteBtn: "Create invite link",
    refresh: "Refresh",
    emailHint: "Email (optional)",
    nameHint: "Display name (optional)",
    roleLabel: "Role",
    ttlLabel: "Expires in",
    roleUser: "User",
    roleAdmin: "Admin",
    roleApprover: "Approver",
    roleGuest: "Guest",
    ttl24h: "24 hours",
    ttl72h: "72 hours (default)",
    ttl7d: "7 days",
    ttl14d: "14 days",
    createBtn: "Issue invite",
    cancelBtn: "Cancel",
    copy: "Copy",
    copied: "Link copied.",
    copyFail: "Copy the link manually.",
    thisPcOnly: "This link only opens on this PC. To send it to someone else, save the access address under 「다른 기기 접속」, then create a new link.",
    onceInvitePrefix: "Invite link created (shown once):",
    usersHeading: "Users",
    invitesHeading: "Invites",
    statusActive: "Active",
    statusSuspended: "Suspended",
    statusDeleted: "Deleted",
    invPending: "Pending",
    invUsed: "Used",
    invRevoked: "Revoked",
    invExpired: "Expired",
    lastAdmin: "Last admin · cannot suspend or delete",
    suspend: "Suspend",
    reactivate: "Reactivate",
    expires: "Expires",
    remove: "Delete",
    revoke: "Revoke",
    loading: "Loading accounts…",
    emptyUsers: "No accounts found.",
    emptyInvites: "No invites issued yet.",
    deletedNote: "Deleting an account preserves existing meetings and activity records. Re-joining with the same email creates a new account with no access to prior meetings.",
    confirmSuspendTitle: "Suspend this account?",
    confirmSuspendBody: "All active sessions and live connections for this account will end immediately.\nRecordings still on the device are not deleted; upload them before suspending if you can.\nFor a lost device, use the phone's lock and find features.",
    confirmDeleteTitle: "Delete this account?",
    confirmDeleteBody: "Deleted accounts cannot sign in again. Existing meetings and activity records stay intact.",
    confirmRevokeTitle: "Revoke this invite?",
    confirmRevokeBody: "Revoked invite links can no longer be used to sign up.",
    errLoad: "Could not load accounts.",
    errAction: "Could not complete the action.",
    okSuspended: "Account suspended.",
    okReactivated: "Account reactivated.",
    okDeleted: "Account deleted.",
    okRevoked: "Invite revoked.",
    noHint: "Any email",
  },
} as const;

export function AdminAccountsTab({ open }: { open: boolean }) {
  const [lang, setLang] = useState<AccountLang>(() => readAccountLang());
  const [users, setUsers] = useState<AccountUser[]>([]);
  const [invites, setInvites] = useState<AccountInvite[]>([]);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState("");
  const [busyId, setBusyId] = useState<string | null>(null);
  const [showInviteForm, setShowInviteForm] = useState(false);
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviteName, setInviteName] = useState("");
  const [inviteRole, setInviteRole] = useState("user");
  const [inviteTtl, setInviteTtl] = useState("259200");
  const [onceLink, setOnceLink] = useState("");
  const reqSeq = useRef(0);

  const t = TEXT[lang];

  const toggleLang = () => {
    const next: AccountLang = lang === "ko" ? "en" : "ko";
    setLang(next);
    saveAccountLang(next);
  };

  const refresh = async () => {
    const seq = ++reqSeq.current;
    setLoading(true);
    setError("");
    try {
      const [u, i] = await Promise.all([loadAccountUsers(), loadAccountInvites()]);
      if (seq !== reqSeq.current) return;
      setUsers(u);
      setInvites(i);
      setLoaded(true);
    } catch (err) {
      if (seq !== reqSeq.current) return;
      setError(formatAccountError(err, t.errLoad));
    } finally {
      if (seq === reqSeq.current) setLoading(false);
    }
  };

  useEffect(() => {
    if (!open) return;
    void refresh();
    return () => {
      reqSeq.current += 1;
    };
  }, [open]);

  const roleText = (groups: string[]) => {
    if (groups.includes("guest")) return t.roleGuest;
    if (groups.includes("admin")) return t.roleAdmin;
    if (groups.includes("approver")) return t.roleApprover;
    return t.roleUser;
  };

  const handleCreateInvite = async (e: FormEvent) => {
    e.preventDefault();
    setBusyId("create-invite");
    setError("");
    try {
      const res = await createAccountInvite({
        email: inviteEmail.trim() || undefined,
        name: inviteName.trim() || undefined,
        groups: [inviteRole],
        ttl_sec: Number(inviteTtl) || 259200,
      });
      setOnceLink(absoluteAuthLink(res.link));
      setInviteEmail("");
      setInviteName("");
      setShowInviteForm(false);
      await refresh();
    } catch (err) {
      setError(formatAccountError(err, t.errAction));
    } finally {
      setBusyId(null);
    }
  };

  const handleCopy = async (url: string) => {
    const ok = await copyToClipboard(url);
    toast(ok ? t.copied : t.copyFail, ok ? "ok" : "warn");
  };

  const handleSuspend = async (user: AccountUser) => {
    const ok = await askConfirm({
      title: t.confirmSuspendTitle,
      description: `${user.name} (${user.email})\n${t.confirmSuspendBody}`,
      confirmLabel: t.suspend,
      danger: true,
    });
    if (!ok) return;
    setBusyId(`suspend:${user.id}`);
    try {
      await suspendAccountUser(user.id);
      toast(t.okSuspended, "ok");
      await refresh();
    } catch (err) {
      setError(formatAccountError(err, t.errAction));
    } finally {
      setBusyId(null);
    }
  };

  const handleReactivate = async (user: AccountUser) => {
    setBusyId(`reactivate:${user.id}`);
    try {
      await reactivateAccountUser(user.id);
      toast(t.okReactivated, "ok");
      await refresh();
    } catch (err) {
      setError(formatAccountError(err, t.errAction));
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (user: AccountUser) => {
    const ok = await askConfirm({
      title: t.confirmDeleteTitle,
      description: `${user.name} (${user.email})\n${t.confirmDeleteBody}`,
      confirmLabel: t.remove,
      danger: true,
    });
    if (!ok) return;
    setBusyId(`delete:${user.id}`);
    try {
      await deleteAccountUser(user.id);
      toast(t.okDeleted, "ok");
      await refresh();
    } catch (err) {
      setError(formatAccountError(err, t.errAction));
    } finally {
      setBusyId(null);
    }
  };

  const handleRevoke = async (invite: AccountInvite) => {
    const ok = await askConfirm({
      title: t.confirmRevokeTitle,
      description: t.confirmRevokeBody,
      confirmLabel: t.revoke,
      danger: true,
    });
    if (!ok) return;
    setBusyId(`revoke:${invite.id}`);
    try {
      await revokeAccountInvite(invite.id);
      toast(t.okRevoked, "ok");
      await refresh();
    } catch (err) {
      setError(formatAccountError(err, t.errAction));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-(length:--rm-size-label) text-fg-muted">{t.policy}</p>
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="ghost" size="sm" className="min-h-11" onClick={toggleLang}>
            {lang === "ko" ? "EN" : "KO"}
          </Button>
          <Button variant="secondary" size="sm" className="min-h-11" onClick={() => void refresh()}>
            <RotateCw aria-hidden />
            {t.refresh}
          </Button>
          <Button variant="primary" size="sm" className="min-h-11" onClick={() => setShowInviteForm((v) => !v)}>
            <Plus aria-hidden />
            {t.newInviteBtn}
          </Button>
        </div>
      </div>

      {onceLink ? (
        <div className="flex flex-wrap items-center gap-2 rounded-md border border-brand/30 bg-brand-soft px-3.5 py-2.5 text-(length:--rm-size-label)">
          <div className="min-w-0 flex-1">
            <p className="font-medium text-fg">{t.onceInvitePrefix}</p>
            <p className="mt-1 font-mono text-fg wrap-anywhere">{onceLink}</p>
            {isThisPcOnlyLink(onceLink) ? (
              <p role="alert" className="mt-2 rounded-md bg-warn-soft px-2.5 py-2 text-fg">{t.thisPcOnly}</p>
            ) : null}
          </div>
          <Button variant="secondary" size="sm" className="min-h-11 shrink-0" onClick={() => void handleCopy(onceLink)}>
            <Copy aria-hidden />
            {t.copy}
          </Button>
        </div>
      ) : null}

      {showInviteForm ? (
        <form
          onSubmit={(e) => void handleCreateInvite(e)}
          className="grid grid-cols-1 gap-3 rounded-md border border-line bg-surface p-3.5 sm:grid-cols-2"
        >
          <Field label={t.emailHint} htmlFor="invite-email">
            <Input
              id="invite-email"
              type="email"
              autoComplete="email"
              className="min-h-11"
              value={inviteEmail}
              onChange={(e) => setInviteEmail(e.target.value)}
            />
          </Field>
          <Field label={t.nameHint} htmlFor="invite-name">
            <Input
              id="invite-name"
              autoComplete="name"
              className="min-h-11"
              value={inviteName}
              onChange={(e) => setInviteName(e.target.value)}
            />
          </Field>
          <Field label={t.roleLabel} htmlFor="invite-role">
            <Select id="invite-role" className="[&_select]:min-h-11" value={inviteRole} onChange={(e) => setInviteRole(e.target.value)}>
              <option value="user">{t.roleUser}</option>
              <option value="admin">{t.roleAdmin}</option>
              <option value="approver">{t.roleApprover}</option>
                <option value="guest">{t.roleGuest}</option>
            </Select>
          </Field>
          <Field label={t.ttlLabel} htmlFor="invite-ttl">
            <Select id="invite-ttl" className="[&_select]:min-h-11" value={inviteTtl} onChange={(e) => setInviteTtl(e.target.value)}>
              <option value="86400">{t.ttl24h}</option>
              <option value="259200">{t.ttl72h}</option>
              <option value="604800">{t.ttl7d}</option>
              <option value="1209600">{t.ttl14d}</option>
            </Select>
          </Field>
          <div className="flex items-center justify-end gap-2 sm:col-span-2">
            <Button variant="ghost" size="sm" className="min-h-11" onClick={() => setShowInviteForm(false)}>
              {t.cancelBtn}
            </Button>
            <Button type="submit" variant="primary" size="sm" className="min-h-11" disabled={busyId === "create-invite"}>
              {t.createBtn}
            </Button>
          </div>
        </form>
      ) : null}

      {error ? (
        <p role="alert" className="rounded-md border border-danger/30 bg-rec-soft px-3 py-2 text-(length:--rm-size-label) text-fg">
          {error}
        </p>
      ) : null}

      {loading || (!loaded && !error) ? (
        <PaneState kind="loading">{t.loading}</PaneState>
      ) : !loaded ? null : (
        <>
          <section className="flex flex-col gap-2">
            <h3 className="text-(length:--rm-size-body) font-semibold text-fg">{t.usersHeading}</h3>
            {users.length === 0 ? (
              <PaneState kind="empty">{t.emptyUsers}</PaneState>
            ) : (
              <ul className={LIST}>
                {users.map((user) => {
                  const lastAdmin = isLastActiveAdmin(users, user);
                  const statusTone = user.status === "active" ? "brand" : user.status === "suspended" ? "warn" : "neutral";
                  const statusText = user.status === "active" ? t.statusActive : user.status === "suspended" ? t.statusSuspended : t.statusDeleted;
                  return (
                    <li key={user.id} className="flex flex-col gap-2 px-3 py-2.5 sm:flex-row sm:items-center sm:justify-between">
                      <div className="min-w-0 wrap-anywhere">
                        <p className="flex flex-wrap items-center gap-1.5 font-medium text-fg">
                          {personName(user.id, user.name, config.developer)}
                          <Badge tone={statusTone}>{statusText}</Badge>
                        </p>
                        <p className={MUTED}>{[user.email, roleText(user.groups)].filter(Boolean).join(" · ")}</p>
                        {config.developer ? <p className={cn(MUTED, "font-mono")}>{user.id}</p> : null}
                      </div>
                      {user.status === "deleted" ? null : lastAdmin ? (
                        <span className={MUTED}>{t.lastAdmin}</span>
                      ) : (
                        <div className="flex flex-wrap justify-end gap-1.5">
                          {user.status === "active" ? (
                            <Button variant="secondary" size="sm" className="min-h-11" disabled={busyId !== null}
                              onClick={() => void handleSuspend(user)}>
                              {t.suspend}
                            </Button>
                          ) : (
                            <Button variant="secondary" size="sm" className="min-h-11" disabled={busyId !== null}
                              onClick={() => void handleReactivate(user)}>
                              {t.reactivate}
                            </Button>
                          )}
                          <Button variant="danger" size="sm" className="min-h-11" disabled={busyId !== null}
                            onClick={() => void handleDelete(user)}>
                            {t.remove}
                          </Button>
                        </div>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          <section className="flex flex-col gap-2">
            <h3 className="text-(length:--rm-size-body) font-semibold text-fg">{t.invitesHeading}</h3>
            {invites.length === 0 ? (
              <PaneState kind="empty">{t.emptyInvites}</PaneState>
            ) : (
              <ul className={LIST}>
                {invites.map((inv) => {
                  const st = inviteState(inv);
                  const tone = st === "pending" ? "brand" : st === "used" ? "neutral" : "warn";
                  const label = st === "pending" ? t.invPending : st === "used" ? t.invUsed : st === "revoked" ? t.invRevoked : t.invExpired;
                  return (
                    <li key={inv.id} className="flex items-center justify-between gap-2 px-3 py-2.5">
                      <div className="min-w-0 wrap-anywhere">
                        <p className="flex flex-wrap items-center gap-1.5 font-medium text-fg">
                          {inv.email_hint || inv.name_hint || t.noHint}
                          <Badge tone={tone}>{label}</Badge>
                        </p>
                        <p className={cn(MUTED, "tabular-nums")}>{roleText(inv.groups)} · {t.expires} {formatTimestamp(inv.expires_at).slice(0, 16)}</p>
                      </div>
                      {st === "pending" ? (
                        <Button variant="danger" size="sm" className="min-h-11" disabled={busyId !== null}
                          onClick={() => void handleRevoke(inv)}>
                          {t.revoke}
                        </Button>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          <p className="text-(length:--rm-size-label) text-fg-muted">{t.deletedNote}</p>
        </>
      )}
    </div>
  );
}
