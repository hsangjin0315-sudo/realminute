import { useState } from "react";
import {
  Bot, FileText, FolderCog, Globe, HardDriveDownload, KeyRound, LogOut, Moon,
  Server, ShieldCheck, Smartphone, UserCog, UserPlus, Wand2,
} from "lucide-react";
import { config, has } from "../../lib/config.ts";
import { getNativeBridge } from "../../lib/native-bridge.ts";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { DynamicMenu } from "../../ui/dynamic-menu.tsx";
import { PaneState } from "../../ui/status.tsx";
import { PropRow } from "../../ui/field.tsx";
import { Segmented } from "../../ui/segmented.tsx";
import { ThemeSwitch, THEME_PREFERENCE_KEY } from "../../ui/brand.tsx";
import { RecSetupBody } from "../new/RecSetupSheet.tsx";
import { SettingsContent, useSettingsContent } from "../onboarding/SettingsDialog.tsx";
import { PhoneLinkDialog } from "../phone/PhoneLinkDialog.tsx";
import { ProjectsDialog } from "../access/ProjectsDialog.tsx";
import { ChoiceSettingsDialog } from "../note/ChoiceSettingsDialog.tsx";
import { MyAccountDialog } from "../access/MyAccountDialog.tsx";
import { MyKeyDialog } from "../access/MyKeyDialog.tsx";
import { BackupDialog } from "../access/BackupDialog.tsx";
import { SharedMinutesDialog } from "../access/SharedMinutesDialog.tsx";
import { RemoteAccessDialog } from "../access/RemoteAccessDialog.tsx";
import { PHONE_LINK_CLOSED_REASON } from "../access/remote-access.ts";
import { accessStore } from "../access/access-store.ts";
import { optionsStore } from "../note/options.ts";
import { openFirstRun } from "../onboarding/first-run.ts";
import { settingsTabs, visibleSettings, type SettingsEntry, type SettingsTab } from "./settings-tabs.ts";
import type { LogoutHandler } from "./use-app-logout.ts";

type ColorMode = "light" | "dark" | "system";

export function SettingsSheet({ open, onOpenChange, mode, onMode, logout, onAdminAccess }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  mode: ColorMode;
  onMode: (mode: ColorMode) => void;
  logout: { current: LogoutHandler };
  onAdminAccess: () => void;
}) {
  const [tab, setTab] = useState<SettingsTab>("general");
  const [phoneLinkOpen, setPhoneLinkOpen] = useState(false);
  const [remoteAccess, setRemoteAccess] = useState<"connect" | "invite" | null>(null);
  const [myAccountOpen, setMyAccountOpen] = useState(false);
  const [myKeyOpen, setMyKeyOpen] = useState(false);
  const [projectsOpen, setProjectsOpen] = useState(false);
  const [backupOpen, setBackupOpen] = useState(false);
  const [sharedOpen, setSharedOpen] = useState(false);
  const [choicesOpen, setChoicesOpen] = useState(false);
  const accessOn = useStore(accessStore, (a) => a.mode === "on");
  const canManageProjects = useStore(optionsStore, (o) => o.canManage);
  const canManageChoices = useStore(optionsStore, (o) => !!o.authorListing?.settings);
  const showAdminAccess = useStore(accessStore, (a) => (a.mode === "on" && a.isAdmin) || (!config.offline && config.localAuth && config.admin));
  const showBackup = !config.offline && has("backup");
  const showMyAccount = !config.offline && config.localAuth;
  const canLogout = !config.offline && config.canLogout;
  const visible = visibleSettings({
    offline: config.offline,
    onboarding: config.onboarding,
    localAuth: config.localAuth,
    admin: config.admin,
    guest: config.guest,
    canLogout,
    personalKey: config.personalKey,
    canLinkPhone: config.canLinkPhone,
    phoneLinkClosed: config.phoneLinkClosed,
    backup: showBackup,
    nativeBridge: !!getNativeBridge(),
    accessOn,
    canManageChoices,
    canManageProjects,
    showAdminAccess,
  });
  const dataState = useSettingsContent(open && tab === "data" && visible.data.includes("dataSettings"));

  const row = (entry: SettingsEntry) => {
    switch (entry) {
      case "choices": return <Action key={entry} icon={<Bot />} label="작성 AI 관리" onClick={() => setChoicesOpen(true)} />;
      case "firstRun": return <Action key={entry} icon={<Wand2 />} label="첫 설정" onClick={() => void openFirstRun()} />;
      case "dataSettings": return null;
      case "backup": return <Action key={entry} icon={<HardDriveDownload />} label="백업" onClick={() => setBackupOpen(true)} />;
      case "phoneLink": return config.phoneLinkClosed
        ? <div key={entry}><Action disabled icon={<Smartphone />} label="휴대폰 연결" /><p className="px-2 pb-1 text-(length:--rm-size-label) leading-snug text-fg-muted">{PHONE_LINK_CLOSED_REASON}</p></div>
        : <Action key={entry} icon={<Smartphone />} label="휴대폰 연결" onClick={() => setPhoneLinkOpen(true)} />;
      case "remoteAccess": return <Action key={entry} icon={<Globe />} label="다른 기기 접속" onClick={() => setRemoteAccess("connect")} />;
      case "invite": return <Action key={entry} icon={<UserPlus />} label="사람 초대" onClick={() => setRemoteAccess("invite")} />;
      case "serverSettings": return <Action key={entry} icon={<Server />} label="서버 설정 변경" onClick={() => void getNativeBridge()?.openServerSettings()} />;
      case "myAccount": return <Action key={entry} icon={<UserCog />} label="내 계정" onClick={() => setMyAccountOpen(true)} />;
      case "myKey": return <Action key={entry} icon={<KeyRound />} label="내 AI 키" onClick={() => setMyKeyOpen(true)} />;
      case "adminAccess": return <Action key={entry} icon={<ShieldCheck />} label="접근 권한 관리" onClick={onAdminAccess} />;
      case "projects": return <Action key={entry} icon={<FolderCog />} label="프로젝트 관리" onClick={() => setProjectsOpen(true)} />;
      case "sharedMinutes": return <Action key={entry} icon={<FileText />} label="공유받은 회의록" onClick={() => setSharedOpen(true)} />;
      case "logout": return <Action key={entry} icon={<LogOut />} label="로그아웃" onClick={() => { void logout.current(); }} />;
      default: return null;
    }
  };

  return (
    <>
      <DynamicMenu
        open={open}
        onOpenChange={onOpenChange}
        title="환경설정"
        width={480}
        notice={dataState.run.error ? <PaneState kind="error">{dataState.run.error}</PaneState> : null}
        footer={<Button variant="secondary" className="ml-auto h-11 lg:h-8" onClick={() => onOpenChange(false)}>닫기</Button>}
      >
        <div className="px-2">
          <Segmented label="환경설정 항목" value={tab} onChange={setTab} className="mb-4" options={settingsTabs()} />
          {tab === "general" ? (
            <>
              <PropRow icon={<Moon />} label="다크 모드">
                <ThemeSwitch dark={mode === "dark"} onToggle={() => {
                  const next: ColorMode = mode === "dark" ? "light" : "dark";
                  try { localStorage.setItem(THEME_PREFERENCE_KEY, next); } catch {}
                  onMode(next);
                }} />
              </PropRow>
              <RecSetupBody active={open} />
            </>
          ) : null}
          {tab === "meeting" ? <div className="flex flex-col gap-1">{visible.meeting.map(row)}</div> : null}
          {tab === "data" ? (
            <div className="flex flex-col gap-1">
              {visible.data.map(row)}
              {visible.data.includes("dataSettings") ? (
                <>
                  <h3 className="px-2 pt-2 text-(length:--rm-size-label) font-semibold">자료·연결 설정</h3>
                  <SettingsContent state={dataState} />
                </>
              ) : null}
            </div>
          ) : null}
          {tab === "account" ? <div className="flex flex-col gap-1">{visible.account.map(row)}</div> : null}
        </div>
      </DynamicMenu>
      {config.canLinkPhone ? <PhoneLinkDialog open={phoneLinkOpen} onOpenChange={setPhoneLinkOpen} /> : null}
      {config.onboarding ? <RemoteAccessDialog open={remoteAccess !== null} invite={remoteAccess === "invite"} onOpenChange={() => setRemoteAccess(null)} /> : null}
      {showMyAccount ? <MyAccountDialog open={myAccountOpen} onOpenChange={setMyAccountOpen} signOut={(end) => logout.current(end)} /> : null}

      {config.personalKey ? <MyKeyDialog open={myKeyOpen} onOpenChange={setMyKeyOpen} /> : null}
      {showBackup ? <BackupDialog open={backupOpen} onOpenChange={setBackupOpen} /> : null}
      {accessOn ? <SharedMinutesDialog open={sharedOpen} onOpenChange={setSharedOpen} /> : null}
      {canManageProjects ? <ProjectsDialog open={projectsOpen} onOpenChange={setProjectsOpen} /> : null}
      {canManageChoices ? <ChoiceSettingsDialog open={choicesOpen} onOpenChange={setChoicesOpen} /> : null}
    </>
  );
}

function Action({ icon, label, onClick, disabled = false }: {
  icon: React.ReactNode; label: string; onClick?: () => void; disabled?: boolean;
}) {
  return (
    <Button variant="secondary" className="h-11 w-full justify-start" disabled={disabled} onClick={onClick}>
      {icon}
      {label}
    </Button>
  );
}
