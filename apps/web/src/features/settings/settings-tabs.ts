export type SettingsTab = "general" | "meeting" | "data" | "account";

export type SettingsEntry =
  | "darkMode" | "alerts" | "recSetup"
  | "choices" | "firstRun"
  | "dataSettings" | "backup" | "phoneLink" | "remoteAccess" | "invite" | "serverSettings"
  | "myAccount" | "myKey" | "adminAccess" | "projects" | "sharedMinutes" | "logout";

export interface SettingsContext {
  offline: boolean;
  onboarding: boolean;
  localAuth: boolean;
  admin: boolean;
  guest: boolean;
  canLogout: boolean;
  personalKey: boolean;
  canLinkPhone: boolean;
  phoneLinkClosed: boolean;
  backup: boolean;
  nativeBridge: boolean;
  accessOn: boolean;
  canManageChoices: boolean;
  canManageProjects: boolean;
  showAdminAccess: boolean;
}

export function settingsTabs(): { value: SettingsTab; label: string }[] {
  return [
    { value: "general", label: "일반" },
    { value: "meeting", label: "회의·AI" },
    { value: "data", label: "자료·연결" },
    { value: "account", label: "계정" },
  ];
}

export function visibleSettings(ctx: SettingsContext): Record<SettingsTab, SettingsEntry[]> {
  return {
    general: ["darkMode", "alerts", "recSetup"],
    meeting: [
      ...(ctx.canManageChoices && !ctx.guest && !ctx.offline ? ["choices" as const] : []),
      ...(ctx.onboarding ? ["firstRun" as const] : []),
    ],
    data: [
      ...(ctx.onboarding ? ["dataSettings" as const] : []),
      ...(ctx.backup ? ["backup" as const] : []),
      ...(ctx.canLinkPhone || ctx.phoneLinkClosed ? ["phoneLink" as const] : []),
      ...(ctx.onboarding ? ["remoteAccess" as const] : []),
      ...(ctx.onboarding && !ctx.localAuth ? ["invite" as const] : []),
      ...(ctx.nativeBridge ? ["serverSettings" as const] : []),
    ],
    account: [
      ...(!ctx.offline && ctx.localAuth ? ["myAccount" as const] : []),
      ...(ctx.personalKey && !ctx.offline ? ["myKey" as const] : []),
      ...(ctx.showAdminAccess && !ctx.guest ? ["adminAccess" as const] : []),
      ...(ctx.canManageProjects && !ctx.guest && !ctx.offline ? ["projects" as const] : []),
      ...(ctx.accessOn && !ctx.offline ? ["sharedMinutes" as const] : []),
      ...(!ctx.offline && ctx.canLogout ? ["logout" as const] : []),
    ],
  };
}
