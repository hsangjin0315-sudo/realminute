import { useState, type FormEvent } from "react";
import { askConfirm } from "../../lib/confirm.ts";
import { config } from "../../lib/config.ts";
import { toast } from "../../lib/toast.ts";
import { Button } from "../../ui/button.tsx";
import { Field, Input } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import {
  changeMyPassword,
  formatAccountError,
  logoutAllDevices,
  readAccountLang,
  saveAccountLang,
  type AccountLang,
} from "./accounts-api.ts";

const TEXT = {
  ko: {
    title: "내 계정",
    description: "비밀번호를 변경하거나 모든 기기에서 로그아웃할 수 있습니다.",
    emailLabel: "로그인 계정",
    pwSection: "비밀번호 변경",
    currentPw: "현재 비밀번호",
    newPw: "새 비밀번호",
    confirmPw: "새 비밀번호 확인",
    pwHint: "12자 이상. 변경하면 모든 기기의 로그인이 풀리고 다시 로그인해야 합니다.",
    changePwBtn: "비밀번호 변경",
    changing: "변경 중…",
    logoutAllTitle: "전체 로그아웃",
    logoutAllDesc: "현재 기기를 포함해 이 계정으로 로그인된 모든 기기에서 로그아웃합니다.",
    logoutAllBtn: "모든 기기에서 로그아웃",
    close: "닫기",
    errMinLen: "새 비밀번호는 12자 이상이어야 합니다.",
    errMismatch: "새 비밀번호 확인이 일치하지 않습니다.",
    errChange: "비밀번호를 변경하지 못했습니다.",
    errLogoutAll: "전체 로그아웃에 실패했습니다.",
    okChange: "비밀번호가 변경되었습니다. 다시 로그인하세요.",
    confirmLogoutTitle: "모든 기기에서 로그아웃할까요?",
    confirmLogoutBody: "열려 있는 다른 기기와 브라우저의 세션이 즉시 종료됩니다.",
    confirmLogoutOk: "전체 로그아웃",
  },
  en: {
    title: "My account",
    description: "Change your password or sign out of all devices.",
    emailLabel: "Signed in as",
    pwSection: "Change password",
    currentPw: "Current password",
    newPw: "New password",
    confirmPw: "Confirm new password",
    pwHint: "At least 12 characters. Changing it signs out all devices.",
    changePwBtn: "Update password",
    changing: "Updating…",
    logoutAllTitle: "Sign out everywhere",
    logoutAllDesc: "Sign out from this device and every other active session.",
    logoutAllBtn: "Sign out all devices",
    close: "Close",
    errMinLen: "New password must be at least 12 characters.",
    errMismatch: "New passwords do not match.",
    errChange: "Could not update password.",
    errLogoutAll: "Could not sign out all devices.",
    okChange: "Password updated. Please sign in again.",
    confirmLogoutTitle: "Sign out of all devices?",
    confirmLogoutBody: "All active sessions on other devices and browsers will end immediately.",
    confirmLogoutOk: "Sign out all",
  },
} as const;

export function MyAccountDialog({
  open,
  onOpenChange,
  signOut,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  signOut: (endSession: () => Promise<void>) => Promise<void>;
}) {
  const [lang, setLang] = useState<AccountLang>(() => readAccountLang());
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const t = TEXT[lang];

  const toggleLang = () => {
    const next: AccountLang = lang === "ko" ? "en" : "ko";
    setLang(next);
    saveAccountLang(next);
  };

  const resetForm = () => {
    setCurrentPassword("");
    setNewPassword("");
    setConfirmPassword("");
    setError("");
  };

  const handleOpenChange = (next: boolean) => {
    if (!next) resetForm();
    onOpenChange(next);
  };

  const handlePasswordSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError("");
    if (newPassword.length < 12) {
      setError(t.errMinLen);
      return;
    }
    if (newPassword !== confirmPassword) {
      setError(t.errMismatch);
      return;
    }
    setBusy(true);
    try {
      await signOut(async () => {
        await changeMyPassword(currentPassword, newPassword);
        toast(t.okChange, "ok");
      });
    } catch (err) {
      setError(formatAccountError(err, t.errChange));
    } finally {
      setBusy(false);
    }
  };

  const handleLogoutAll = async () => {
    const ok = await askConfirm({
      title: t.confirmLogoutTitle,
      description: t.confirmLogoutBody,
      confirmLabel: t.confirmLogoutOk,
      danger: true,
    });
    if (!ok) return;
    setError("");
    setBusy(true);
    try {
      await signOut(logoutAllDevices);
    } catch (err) {
      setError(formatAccountError(err, t.errLogoutAll));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={handleOpenChange}
      title={t.title}
      description={t.description}
      footer={
        <>
          <Button variant="ghost" size="sm" className="min-h-11 mr-auto" onClick={toggleLang}>
            {lang === "ko" ? "EN" : "KO"}
          </Button>
          <Button variant="secondary" size="sm" className="min-h-11" onClick={() => handleOpenChange(false)}>
            {t.close}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-5">
        {config.userEmail ? (
          <div className="rounded-md border border-line bg-surface px-3 py-2.5 text-(length:--rm-size-control)">
            <span className="block text-(length:--rm-size-label) text-fg-muted">{t.emailLabel}</span>
            <span className="font-mono text-fg wrap-anywhere">{config.userEmail}</span>
          </div>
        ) : null}

        <form onSubmit={(e) => void handlePasswordSubmit(e)} className="flex flex-col gap-3">
          <h3 className="text-(length:--rm-size-body) font-semibold text-fg">{t.pwSection}</h3>
          <Field label={t.currentPw} htmlFor="my-current-password">
            <Input
              id="my-current-password"
              type="password"
              autoComplete="current-password"
              required
              className="min-h-11"
              value={currentPassword}
              onChange={(e) => setCurrentPassword(e.target.value)}
            />
          </Field>
          <Field label={t.newPw} htmlFor="my-new-password" hint={t.pwHint}>
            <Input
              id="my-new-password"
              type="password"
              autoComplete="new-password"
              minLength={12}
              required
              className="min-h-11"
              value={newPassword}
              onChange={(e) => setNewPassword(e.target.value)}
            />
          </Field>
          <Field label={t.confirmPw} htmlFor="my-confirm-password">
            <Input
              id="my-confirm-password"
              type="password"
              autoComplete="new-password"
              minLength={12}
              required
              className="min-h-11"
              value={confirmPassword}
              onChange={(e) => setConfirmPassword(e.target.value)}
            />
          </Field>
          {error ? (
            <p role="alert" className="rounded-md border border-danger/30 bg-rec-soft px-3 py-2 text-(length:--rm-size-label) text-fg">
              {error}
            </p>
          ) : null}
          <div>
            <Button type="submit" variant="primary" className="min-h-11 w-full sm:w-auto" disabled={busy}>
              {busy ? t.changing : t.changePwBtn}
            </Button>
          </div>
        </form>

        <div className="border-t border-line pt-4 flex flex-col gap-2">
          <h3 className="text-(length:--rm-size-body) font-semibold text-fg">{t.logoutAllTitle}</h3>
          <p className="text-(length:--rm-size-label) text-fg-muted">{t.logoutAllDesc}</p>
          <div>
            <Button
              type="button"
              variant="danger"
              className="min-h-11 border border-danger/30"
              disabled={busy}
              onClick={() => void handleLogoutAll()}
            >
              {t.logoutAllBtn}
            </Button>
          </div>
        </div>
      </div>
    </Dialog>
  );
}
