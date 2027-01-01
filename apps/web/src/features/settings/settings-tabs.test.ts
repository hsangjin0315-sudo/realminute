import { test } from "node:test";
import assert from "node:assert/strict";
import { settingsTabs, visibleSettings, type SettingsContext, type SettingsEntry } from "./settings-tabs.ts";

const FULL: SettingsContext = {
  offline: false,
  onboarding: true,
  localAuth: true,
  admin: true,
  guest: false,
  canLogout: true,
  personalKey: true,
  canLinkPhone: true,
  phoneLinkClosed: false,
  backup: true,
  nativeBridge: true,
  accessOn: true,
  canManageChoices: true,
  canManageProjects: true,
  showAdminAccess: true,
};

const ROLES: Record<string, SettingsContext> = {
  admin: FULL,
  member: { ...FULL, admin: false, showAdminAccess: false, canManageProjects: false },
  guest: { ...FULL, admin: false, guest: true, localAuth: false, canLogout: false, personalKey: false,
    showAdminAccess: false, canManageProjects: false, canManageChoices: false, accessOn: false, backup: false },
  offline: { ...FULL, offline: true, canLogout: false, localAuth: false, personalKey: false,
    showAdminAccess: false, canManageProjects: false, accessOn: false, backup: false },
  signedOut: { ...FULL, offline: true, onboarding: false, canLogout: false, localAuth: false,
    personalKey: false, showAdminAccess: false, canManageProjects: false, accessOn: false,
    backup: false, canLinkPhone: false, nativeBridge: false, canManageChoices: false },
};

const TABS = ["general", "meeting", "data", "account"] as const;
const ALL_ENTRIES: SettingsEntry[] = [
  "darkMode", "alerts", "recSetup", "choices", "firstRun", "dataSettings", "backup",
  "phoneLink", "remoteAccess", "invite", "serverSettings", "myAccount", "myKey",
  "adminAccess", "projects", "sharedMinutes", "logout",
];

test("the setting decision table has no empty cells and preserves role invariants", () => {
  assert.deepEqual(settingsTabs().map((t) => t.value), [...TABS]);
  for (const [role, ctx] of Object.entries(ROLES)) {
    const visible = visibleSettings(ctx);
    assert.deepEqual(Object.keys(visible).sort(), [...TABS].sort(), `${role}: every tab has an entry list`);
    for (const tab of TABS) assert.ok(Array.isArray(visible[tab]), `${role}/${tab} is decided`);
    for (const id of ["darkMode", "alerts", "recSetup"] as SettingsEntry[]) {
      assert.ok(visible.general.includes(id), `${role}: ${id} is always available`);
    }
    if (role === "guest" || role === "offline" || role === "signedOut") {
      assert.equal(visible.account.includes("adminAccess"), false, `${role} cannot manage access`);
      assert.equal(visible.account.includes("projects"), false, `${role} cannot manage projects`);
      assert.equal(visible.account.includes("myAccount"), false, `${role} has no account management`);
      assert.equal(visible.account.includes("myKey"), false, `${role} has no personal key`);
    }
    if (role === "offline" || role === "signedOut") {
      assert.equal(visible.account.includes("logout"), false, `${role} cannot sign out`);
      assert.equal(visible.account.includes("sharedMinutes"), false, `${role} has no shared minutes`);
    }
    if (role === "signedOut") {
      assert.equal(visible.meeting.length, 0, "signed out exposes no meeting or AI settings");
      assert.equal(visible.data.length, 0, "signed out exposes no data or connection settings");
    }
  }
  const admin = visibleSettings(FULL);
  const union = new Set([...Object.values(admin).flat(), ...Object.values(visibleSettings({ ...FULL, localAuth: false })).flat()]);
  for (const id of ALL_ENTRIES) assert.ok(union.has(id), `full admin view covers ${id}`);
  assert.equal(new Set(ALL_ENTRIES).size, union.size, "each setting appears in exactly one tab");
});

test("conditions on onboarding, phone link, backup, native bridge and consent gate their entries", () => {
  const base = visibleSettings({ ...FULL, onboarding: false, canLinkPhone: false, backup: false, nativeBridge: false });
  assert.equal(base.meeting.includes("firstRun"), false);
  assert.equal(base.data.includes("dataSettings"), false);
  assert.equal(base.data.includes("remoteAccess"), false);
  assert.equal(base.data.includes("invite"), false);
  assert.equal(base.data.includes("phoneLink"), false);
  assert.equal(base.data.includes("backup"), false);
  assert.equal(base.data.includes("serverSettings"), false);

  const closed = visibleSettings({ ...FULL, phoneLinkClosed: true });
  assert.equal(closed.data.includes("phoneLink"), true, "closed phone link is shown disabled with its reason");
  const local = visibleSettings({ ...FULL, localAuth: true });
  assert.equal(local.data.includes("invite"), false, "local auth does not invite people");
});
