import type { AccountLang } from "./accounts-api.ts";

export type AuthKind = "login" | "signup" | "forgot" | "reset" | "promote" | "setup";
export type ResetWay = "mail" | "code" | "promote" | "";
export type AuthFieldName = "token" | "email" | "name" | "password";

type FormText = {
  title: string;
  badge: string;
  hint: string;
  submit: string;
  labels: Partial<Record<AuthFieldName, string>>;
  emailHint?: string;
  passwordHint?: string;
  loaded?: string;
  done?: string;
};

type AuthForm = { action: string; fields: readonly AuthFieldName[] } & Record<AccountLang, FormText>;

export const AUTH_FORMS: Record<AuthKind, AuthForm> = {
  login: {
    action: "/auth/login",
    fields: ["email", "password"],
    ko: {
      title: "로그인", badge: "팀 서버", hint: "운영자에게 받은 이메일과 비밀번호로 들어갑니다.", submit: "로그인",
      labels: { email: "이메일", password: "비밀번호" },
    },
    en: {
      title: "Sign in", badge: "Team server", hint: "Sign in with the email and password provided by your operator.",
      submit: "Sign in", labels: { email: "Email", password: "Password" },
    },
  },
  signup: {
    action: "/auth/signup",
    fields: ["token", "email", "name", "password"],
    ko: {
      title: "초대로 가입", badge: "1회용 초대", hint: "운영자에게 받은 초대 링크로 계정을 만듭니다.", submit: "가입하기",
      labels: { token: "초대 코드", email: "이메일", name: "표시 이름", password: "새 비밀번호" },
      emailHint: "비밀번호를 잊으면 이 이메일로 재설정 링크를 보냅니다.",
      passwordHint: "12자 이상. 가입 직후에는 본인 회의와 부여받은 회의만 보입니다.",
      loaded: "초대 링크에서 코드를 불러왔습니다.", done: "가입이 완료되었습니다. 이제 로그인할 수 있습니다.",
    },
    en: {
      title: "Join by invite", badge: "One-time invite",
      hint: "Create your account using the invite link from your operator.", submit: "Create account",
      labels: { token: "Invite code", email: "Email", name: "Display name", password: "New password" },
      emailHint: "If you forget your password, the reset link goes to this email.",
      passwordHint: "At least 12 characters. You will only see your own and granted meetings.",
      loaded: "Invite code loaded from your link.", done: "Account created. You can sign in now.",
    },
  },
  forgot: {
    action: "/auth/forgot",
    fields: ["email"],
    ko: {
      title: "비밀번호 재설정 링크 받기", badge: "이메일", hint: "가입할 때 쓴 이메일로 재설정 링크를 보냅니다.",
      submit: "링크 보내기", labels: { email: "이메일" },
      done: "가입된 이메일이면 재설정 링크를 보냈습니다. 링크는 60분 동안 쓸 수 있고, 그동안 다시 요청해도 새로 보내지 않습니다. "
        + "메일이 없으면 스팸함을 확인하고, 그래도 없으면 서버를 관리하는 사람에게 문의하세요.",
    },
    en: {
      title: "Get a reset link", badge: "Email", hint: "The reset link goes to the email you signed up with.",
      submit: "Send link", labels: { email: "Email" },
      done: "If this email has an account, a reset link is on its way. It works for 60 minutes, and asking again within that time "
        + "sends nothing new. Check your spam folder, then ask whoever runs this server.",
    },
  },
  promote: {
    action: "/auth/promote",
    fields: ["token", "email"],
    ko: {
      title: "다른 사람을 관리자로 올리기", badge: "복구 코드",
      hint: "복구 코드로 사용 중인 일반 계정 하나를 관리자로 올립니다. 비밀번호는 바뀌지 않습니다.",
      submit: "관리자로 올리기", labels: { token: "복구 코드", email: "올릴 사람의 이메일" },
      done: "관리자로 올렸습니다. 그 사람은 쓰던 비밀번호로 로그인하면 됩니다. 이 복구 코드는 다시 쓸 수 없습니다.",
    },
    en: {
      title: "Make someone else an admin", badge: "Recovery code",
      hint: "The recovery code makes one active regular account an admin. No password changes.",
      submit: "Make admin", labels: { token: "Recovery code", email: "Their email" },
      done: "They are now an admin and sign in with their current password. This recovery code no longer works.",
    },
  },
  reset: {
    action: "/auth/reset",
    fields: ["token", "password"],
    ko: {
      title: "비밀번호 재설정", badge: "1회용 코드", hint: "메일로 받은 링크나 복구 코드로 비밀번호를 바꿉니다.",
      submit: "비밀번호 변경", labels: { token: "재설정 코드 또는 복구 코드", password: "새 비밀번호" },
      passwordHint: "12자 이상. 변경하면 기존 모든 기기의 로그인이 풀립니다.",
      loaded: "재설정 링크에서 코드를 불러왔습니다.", done: "비밀번호가 변경되었습니다. 새 비밀번호로 로그인하세요.",
    },
    en: {
      title: "Reset password", badge: "One-time code",
      hint: "Set a new password using the emailed link or your recovery code.", submit: "Update password",
      labels: { token: "Reset or recovery code", password: "New password" },
      passwordHint: "At least 12 characters. Changing your password signs out all other devices.",
      loaded: "Reset code loaded from your link.", done: "Password updated. Please sign in with your new password.",
    },
  },
  setup: {
    action: "/auth/setup",
    fields: ["token", "email", "name", "password"],
    ko: {
      title: "초기 관리자 설정", badge: "초기화", hint: "서버 콘솔에 표시된 1회용 초기화 코드로 첫 관리자를 만듭니다.",
      submit: "관리자 만들기", labels: { token: "초기화 코드", email: "관리자 이메일", name: "표시 이름", password: "새 비밀번호" },
      passwordHint: "12자 이상.", done: "첫 관리자 계정이 만들어졌습니다. 이제 로그인할 수 있습니다.",
    },
    en: {
      title: "Initial admin setup", badge: "Bootstrap",
      hint: "Create the first admin using the one-time setup code printed in the server console.", submit: "Create admin",
      labels: { token: "Setup code", email: "Admin email", name: "Display name", password: "New password" },
      passwordHint: "At least 12 characters.", done: "First admin account created. You can sign in now.",
    },
  },
};

export const AUTH_TEXT = {
  ko: {
    failed: "요청을 처리하지 못했습니다. 잠시 뒤 다시 시도하세요.",
    signIn: "로그인", otherLanguage: "English", darkMode: "다크 모드", toDark: "다크 모드로 전환", toLight: "라이트 모드로 전환",
    links: {
      login: "로그인으로 돌아가기", signup: "초대 링크가 있나요?", forgot: "비밀번호를 잊었나요?",
      reset: "복구 코드로 비밀번호 재설정", promote: "복구 코드로 다른 사람을 관리자로 올리기",
    },
    askServer: "비밀번호는 서버 PC에서 다시 정합니다. 서버를 관리하는 사람에게 요청하세요.",
    useMail: "재설정 링크는 이메일로 받습니다.",
    runCommand: "앱을 완전히 끈 뒤 이 PC의 PowerShell에서 아래 명령을 실행하면 비밀번호를 다시 정할 수 있습니다. 「이메일」은 계정의 이메일로 바꾸세요.",
    copyCommand: "재설정 명령 복사", copy: "복사", copied: "복사함",
  },
  en: {
    failed: "Could not complete the request. Please try again.",
    signIn: "Sign in", otherLanguage: "한국어", darkMode: "Dark mode", toDark: "Switch to dark mode", toLight: "Switch to light mode",
    links: {
      login: "Back to sign in", signup: "Have an invite link?", forgot: "Forgot password?",
      reset: "Reset with a recovery code", promote: "Make someone else an admin with a recovery code",
    },
    askServer: "Passwords are reset on the server PC. Ask whoever runs this server.",
    useMail: "Reset links arrive by email.",
    runCommand: "Quit the app, then run this command in PowerShell on this PC to set a new password. Replace 이메일 with the account's email.",
    copyCommand: "Copy reset command", copy: "Copy", copied: "Copied",
  },
} as const;

export const isAuthKind = (value: string): value is AuthKind => Object.hasOwn(AUTH_FORMS, value);

export const resetWayOf = (value = ""): ResetWay =>
  value === "mail" || value === "code" || value === "promote" ? value : "";

export const RESET_PAGE = { mail: "forgot", code: "reset", promote: "promote", "": "" } as const satisfies Record<ResetWay, AuthKind | "">;

export function tokenFromHash(hash: string): string {
  return new URLSearchParams(hash.replace(/^#/, "")).get("token") ?? "";
}
