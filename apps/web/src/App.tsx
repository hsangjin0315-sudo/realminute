import { GlobalNotices } from "./features/past/GlobalNotices.tsx";
import { ConfirmHost } from "./ui/confirm.tsx";
import { ReferenceConsentHost } from "./ui/ReferenceConsentHost.tsx";
import { RecordingJoinDialog } from "./features/new/RecordingJoinDialog.tsx";
import { MissingAttachmentsDialog } from "./features/new/MissingAttachmentsDialog.tsx";
import { HandoverDialog } from "./features/new/HandoverDialog.tsx";
import { ShortRecordingDialog } from "./features/new/ShortRecordingDialog.tsx";
import { Toaster } from "./ui/toast.tsx";
import { Theme } from "@astryxdesign/core/theme";
import { realminuteTheme } from "./realminute-theme.ts";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Circle, LogOut, Pause, Settings, ShieldCheck, SlidersHorizontal } from "lucide-react";
import { config, has } from "./lib/config.ts";
import { cn } from "./lib/cn.ts";
import { fmtElapsed, fmtTimer } from "./lib/format.ts";
import { STAGE_META } from "./lib/policy.ts";
import { useStore } from "./lib/store.ts";
import { useTick } from "./lib/use-tick.ts";
import { liveStore, startLive } from "./lib/live.ts";
import { reg } from "./registry.ts";
import { initApp } from "./init.ts";
import { notificationsReady } from "./lib/notification-routes.ts";
import { flowStore } from "./features/new/flow-store.ts";
import { restorePrepared } from "./features/new/prepared.ts";
import { RecSetupSheet } from "./features/new/RecSetupSheet.tsx";
import { CancelRecordingSheet } from "./features/new/DeviceControls.tsx";
import { useDevice, useDockJoin, useRecorderDock, useNoteView } from "./features/new/device-hooks.ts";
import { MeetingList, NoteScreen } from "./features/past/MeetingList.tsx";
import { EMPTY_LIST_STATUS, pastStore, watchAccess } from "./features/past/past-store.ts";
import { activateNoteSkip, focusNotePanel } from "./features/past/note-announce.ts";
import { NoteLiveRegion } from "./features/past/note-live-region.ts";
import { noteStore } from "./features/note/note-store.ts";
import { readLocalNote } from "./features/note/local-note.ts";
import { isDeviceView, viewOf } from "./features/note/device.ts";
import { useDesktop } from "./features/workspace/review-ui.ts";
import { DeleteDialog } from "./features/past/DeleteDialog.tsx";
import { PresenceBar, startPresence } from "./features/presence/presence.tsx";
import { startReloadWatch } from "./features/presence/reload-watch.tsx";
import { startSessionWatch } from "./features/presence/session-watch.ts";
import { Dot, ProgressRing } from "./ui/status.tsx";
import { LevelMeter } from "./features/new/LevelMeter.tsx";
import { leavingWarns, openDevice, pauseRecording, resumeDeviceJobs, resumeRecording } from "./features/new/flow.ts";
import { Logo, THEME_PREFERENCE_KEY, ThemeSwitch } from "./ui/brand.tsx";
import { Button } from "./ui/button.tsx";
import { Menu, MenuContent, MenuItem, MenuLabel, MenuSeparator, MenuTrigger } from "./ui/overlay.tsx";
import { accessStore, cancelAccessModeRetry, detectAccessMode } from "./features/access/access-store.ts";
import { AdminAccessDialog } from "./features/access/AdminAccessDialog.tsx";
import { StatusTitle } from "./status-title.ts";
import { FirstRunDialog } from "./features/onboarding/FirstRunDialog.tsx";
import { firstRunStore, productName } from "./features/onboarding/first-run.ts";
import { SettingsSheet } from "./features/settings/SettingsSheet.tsx";
import { useAppLogout, type LogoutHandler } from "./features/settings/use-app-logout.ts";

type ColorMode = "light" | "dark" | "system";

export function App() {
  const [mode, setMode] = useState<ColorMode>(() => {
    if (!has("app-header")) {
      const current = document.documentElement.dataset.theme;
      return current === "dark" || current === "light" ? current : "system";
    }
    try {
      const saved = localStorage.getItem(THEME_PREFERENCE_KEY);
      if (saved === "light" || saved === "dark") return saved;
    } catch {}
    return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
  });
  return (
    <Theme theme={realminuteTheme} mode={mode}>
      <AppShell mode={mode} onMode={setMode} />
    </Theme>
  );
}

function AppShell({ mode, onMode }: { mode: ColorMode; onMode: (mode: ColorMode) => void }) {
  const { mobileView, listStatus } = useStore(pastStore);
  const product = useStore(firstRunStore, productName) || config.product;
  const view = useNoteView();
  const dock = useRecorderDock(useDevice(), view, useDockJoin() !== null);
  const desktop = useDesktop();
  const startingOrFileSelected = useStore(flowStore, (f) => f.isStarting || f.selectedFile != null);
  const showDockOnMobileList = mobileView === "list" && view.kind === "none" && dock
    && (listStatus === EMPTY_LIST_STATUS || startingOrFileSelected);
  useLayoutEffect(() => { initApp(); }, []);

  const [reloading, setReloading] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [adminAccessOpen, setAdminAccessOpen] = useState(false);
  const logout = useAppLogout();
  // Back from the next page can restore this one from the cache with the skeleton still up.
  useEffect(() => {
    const restore = () => setReloading(false);
    window.addEventListener("pageshow", restore);
    return () => window.removeEventListener("pageshow", restore);
  }, []);

  // 좁은 화면: 목록에서 회의를 열었다가 「목록으로」 돌아오면 보던 자리와 고른 줄을 그대로 둔다.
  // 목록이 숨으면 브라우저가 스크롤을 0으로 당기므로, 목록을 보는 동안 위치를 따로 적어 둔다(레이아웃 단계에서 떼어 그 당김을 적지 않는다).
  const listScroll = useRef(0);
  const prevView = useRef(mobileView);
  useLayoutEffect(() => {
    if (mobileView !== "list") return;
    const on = () => { listScroll.current = window.scrollY; };
    window.addEventListener("scroll", on, { passive: true });
    return () => window.removeEventListener("scroll", on);
  }, [mobileView]);
  useEffect(() => {
    const was = prevView.current;
    prevView.current = mobileView;
    if (was !== "detail" || mobileView !== "list") return;
    const frame = requestAnimationFrame(() => {
      window.scrollTo(0, listScroll.current);
      const list = document.getElementById("panel-meeting-list");
      const active = document.activeElement;
      if (desktop || (active !== document.body && active?.getClientRects().length)) return;
      const target = list?.querySelector<HTMLElement>('button[aria-current="true"]') ?? list;
      target?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [desktop, mobileView]);

  // 내부 포털: 포털 머리글(sticky) 높이를 --app-top으로 넘겨 목록·대화 패널이 그 아래에 붙게 한다.
  useEffect(() => {
    const header = has("app-header") ? null : document.querySelector(".ax-header");
    if (!header) return;
    const ro = new ResizeObserver(() =>
      document.documentElement.style.setProperty("--app-top", `${header.getBoundingClientRect().height}px`));
    ro.observe(header);
    return () => ro.disconnect();
  }, []);

  useEffect(() => {
    let mounted = true;
    const startupHash = location.hash;
    const onPopState = () => { void reg.past?.restoreFromHash(false); };
    window.addEventListener("popstate", onPopState);
    void (async () => {
      const handled = await reg.past?.restoreFromHash();
      if (!mounted) return;
      // 목록은 늘 보이므로 해시가 없어도 처음에 읽는다.
      if (!handled) {
        void reg.past?.refreshFacets();
        void reg.past?.refreshSessions(true);
      }
      const openOwn = () => {
        const st = pastStore.get();
        if (!mounted || handled || location.hash !== startupHash || st.viewSid || st.localView) return;
        if (reg.flow?.device().at !== "none") void openDevice();
        else if (readLocalNote()) void reg.past?.openLocal();
      };
      void restorePrepared().then(openOwn);
      const recovering = reg.flow?.recoverLast(!!handled || location.hash !== startupHash);
      openOwn();
      await recovering;
      if (mounted) notificationsReady();
    })();
    return () => {
      mounted = false;
      window.removeEventListener("popstate", onPopState);
    };
  }, []);

  return (
    // --app-top: 고정 머리글 높이(외부판 48px, 내부판은 위 효과가 포털 머리글을 잰다). 목록·대화 패널의 sticky 기준.
    <div className={cn("min-h-dvh bg-canvas text-fg", has("app-header") && "[--app-top:calc(3rem+env(safe-area-inset-top))]")}>
      <a
        href="#panel-note"
        onClick={(e) => {
          e.preventDefault();
          const narrow = typeof window !== "undefined" && typeof window.matchMedia === "function"
            && window.matchMedia("(max-width: 1023.5px)").matches;
          const listView = pastStore.get().mobileView === "list";
          if (!narrow || !listView) {
            focusNotePanel();
            return;
          }
          activateNoteSkip({
            narrow,
            listView,
            preventDefault: () => e.preventDefault(),
            revealNote: () => pastStore.set({ mobileView: "detail" }),
            defer: (fn) => {
              if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(() => fn());
              else fn();
            },
          });
        }}
        className="sr-only focus:not-sr-only focus:absolute focus:left-3 focus:top-3 focus:z-50 focus:rounded-md focus:bg-raised focus:px-4 focus:py-2 focus:text-(length:--rm-size-body) focus:font-medium"
      >
        노트로 건너뛰기
      </a>
      <NoteLiveRegion />
      <StatusTitle />
      {/* 내부판은 포털 머리글을 쓴다. 외부판만 제품 머리글(로고·계정)을 둔다. */}
      {reloading ? <div role="status" aria-label="불러오는 중" className="rm-loading" /> : null}
      {has("app-header") ? (
        <header className="sticky top-[env(safe-area-inset-top)] z-30 border-b border-line bg-canvas">
          <div className="mx-auto flex h-12 max-w-[1680px] items-center gap-3 px-4 sm:gap-5 sm:px-6">
            <a href="/meetings" className="flex min-w-0 items-center gap-2 rounded-sm max-sm:min-h-11" aria-label={`${product} 처음 화면`}
              onClick={(e) => { if (!e.defaultPrevented && !e.metaKey && !e.ctrlKey && !e.shiftKey && !leavingWarns()) setReloading(true); }}>
              <Logo className="shrink-0" />
              <span className="truncate text-(length:--rm-size-body) font-semibold tracking-tight">{product}</span>
            </a>
            <div className="ml-auto flex shrink-0 items-center gap-3">
              {!config.offline ? <PresenceBar /> : null}
              <ThemeSwitch
                dark={mode === "dark"}
                onToggle={() => {
                  const next: ColorMode = mode === "dark" ? "light" : "dark";
                  try { localStorage.setItem(THEME_PREFERENCE_KEY, next); } catch {}
                  onMode(next);
                }}
              />
              <Button variant="ghost" size="iconSm" aria-label="환경설정" title="환경설정"
                className="rounded-full bg-hover hover:bg-press"
                onClick={() => setSettingsOpen(true)}>
                <Settings aria-hidden />
              </Button>
              <AccountMenu logout={logout} onAdminAccess={() => setAdminAccessOpen(true)} />
            </div>
          </div>
        </header>
      ) : null}
      <ServerNotice />
      <main
        id="main"
        data-view={mobileView}
        className="group mx-auto grid w-full max-w-[1680px] grid-cols-1 lg:grid-cols-[280px_minmax(0,1fr)] xl:grid-cols-[300px_minmax(0,1fr)]"
      >
        <MeetingList showDockOnMobileList={showDockOnMobileList} />
        <section id="panel-note" tabIndex={-1} aria-label={view.kind === "none" ? "회의 노트" : "선택한 회의 노트"} className={cn("min-w-0", !showDockOnMobileList && "group-data-[view=list]:max-lg:hidden")}>
          <NoteScreen showDockOnMobileList={showDockOnMobileList} />
        </section>
      </main>
      <NoteReturnPill />
      <CancelRecordingSheet />
      <DeleteDialog />
      <MissingAttachmentsDialog />
      <HandoverDialog />
      <ShortRecordingDialog inlineGateVisible={dock && (desktop || mobileView === "detail" || showDockOnMobileList)} />
      <RecordingJoinDialog />
      <FirstRunDialog />
      <SettingsSheet
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        mode={mode}
        onMode={onMode}
        logout={logout}
        onAdminAccess={() => setAdminAccessOpen(true)}
      />
      <AdminAccessDialog open={adminAccessOpen} onOpenChange={setAdminAccessOpen} />
      <Toaster />
      <ConfirmHost />
      <ReferenceConsentHost />
    </div>
  );
}

function NoteReturnPill() {
  const f = useStore(flowStore);
  const st = useStore(pastStore);
  const n = useStore(noteStore);
  const d = useDevice();
  const view = viewOf(st.viewSid, st.localView);
  const mobileView = st.mobileView;
  const target = d.at === "meeting" ? d.sid : d.at === "local" ? null : f.recordingSid;
  const liveRow = useStore(liveStore).sessions[target ?? ""];
  const row = st.sessions.find((s) => s.session_id === target);
  const fromNote = (d.at === "local" ? n.mode === "local" : n.sid === target) ? n.info.title.trim() : "";
  const title = fromNote || row?.title?.trim() || liveRow?.title?.trim() || (d.at === "local" ? readLocalNote()?.info.title.trim() ?? "" : "");
  const now = useTick(f.jobActive && !f.isRecording && f.jobStartedAt != null && f.stage !== "awaiting_answer");
  const finishing = d.at !== "none" && d.phase === "finishing" && !!d.sending;
  if (!f.isRecording && !finishing && (!f.jobActive || f.recordingSid)) return null;
  const hiddenOnWide = d.at !== "none" ? isDeviceView(d, view) : view.kind === "meeting" && view.sid === f.recordingSid;
  if (hiddenOnWide && mobileView === "detail") return null;
  const back = () => { void openDevice(); };
  // 재생 막대(--player-h)가 있으면 그 위로 얹고, 폰의 아래 안전 영역을 비킨다. 막대·내용을 가리지 않게 같은 높이만큼 아래를 비워 둔다.
  return (
    <>
      <div aria-hidden className={cn("h-14", hiddenOnWide && "lg:hidden")} />
      <div
        style={{ bottom: "calc(var(--player-h, 0px) + 0.75rem + env(safe-area-inset-bottom))" }}
        className={cn(
          "pointer-events-none fixed inset-x-0 z-40 flex justify-center px-3 lg:left-[280px] xl:left-[300px]",
          // 폰의 목록 화면: 녹음 중이면 「새 회의」 막대 자리를 이 알약이 대신한다. 그 밖의 작업은 막대 위로 얹는다.
          mobileView === "list" && !f.isRecording && "max-lg:mb-[4.5rem]",
          hiddenOnWide && "lg:hidden",
        )}
      >
      {f.isRecording ? (
        // 녹음 중 알약: 몸통을 누르면 녹음 노트로, 오른쪽 작은 버튼은 일시정지·다시 녹음.
        <div className="pointer-events-auto flex h-12 max-w-full items-center rounded-full border border-line bg-raised shadow-pop">
          <button
            type="button"
            onClick={back}
            className="flex h-full min-w-0 cursor-pointer items-center gap-2 whitespace-nowrap rounded-l-full pl-4 pr-2 text-(length:--rm-size-label) font-medium text-fg hover:bg-hover"
          >
            {f.paused ? <Dot tone="neutral" className="size-2" /> : <Dot tone="rec" pulse className="size-2" />}
            <span className={f.paused ? "text-fg-muted" : undefined}>{f.paused ? "일시정지 중" : "녹음 중"}</span>
            <span className="font-mono tabular-nums text-fg-muted">{fmtTimer(f.elapsedSec)}</span>
            <LevelMeter bars={8} idle={f.paused} />
            {title ? <span className="min-w-0 max-w-40 truncate text-fg-muted max-sm:hidden">· {title}</span> : null}
            <span className="text-fg-muted">· 돌아가기</span>
          </button>
          <button
            type="button"
            aria-label={f.paused ? "다시 녹음" : "일시정지"}
            title={f.paused ? "다시 녹음" : "일시정지"}
            onClick={() => (f.paused ? resumeRecording() : pauseRecording())}
            className="mr-1 inline-flex size-11 shrink-0 cursor-pointer items-center justify-center rounded-full hover:bg-hover"
          >
            {f.paused ? <Circle className="size-5 text-rec" fill="currentColor" strokeWidth={0} /> : <Pause className="size-4" fill="currentColor" />}
          </button>
        </div>
      ) : (
      <button
        type="button"
        onClick={back}
        className="pointer-events-auto flex h-11 max-w-full items-center gap-2 whitespace-nowrap rounded-full border border-line bg-raised px-3.5 text-(length:--rm-size-label) font-medium text-fg shadow-pop hover:bg-hover"
      >
        <>
          {f.stage === "awaiting_answer" ? <Dot tone="warn" /> : <ProgressRing mode="spin" className="size-3.5" />}
          <span className="max-w-40 truncate sm:max-w-56">{(f.stage === "awaiting_answer" ? f.stageText : STAGE_META[f.stage]?.text) || "작업 중"}</span>
          {f.jobStartedAt != null && f.stage !== "awaiting_answer" ? (
            <span aria-hidden className="font-mono tabular-nums text-fg-muted max-sm:hidden">{fmtElapsed((now - f.jobStartedAt) / 1000)}</span>
          ) : null}
        </>
        {title ? <span className="min-w-0 max-w-40 truncate text-fg-muted max-sm:hidden">· {title}</span> : null}
        <span className="text-fg-muted">· 돌아가기</span>
      </button>
      )}
      </div>
    </>
  );
}

function AccountMenu({ logout, onAdminAccess }: {
  logout: { current: LogoutHandler };
  onAdminAccess: () => void;
}) {
  const displayName = useStore(firstRunStore, (s) => s.saved?.display_name ?? "");
  const email = displayName || config.userEmail;
  const canLogout = !config.offline && config.canLogout;
  const showAdminAccess = useStore(accessStore, (a) => (a.mode === "on" && a.isAdmin) || (!config.offline && config.localAuth && config.admin));
  const menuLabel = config.offline ? "설정 메뉴" : "계정 메뉴";
  const [recSetupOpen, setRecSetupOpen] = useState(false);
  return (
    <>
      <Menu>
        <MenuTrigger
          aria-label={menuLabel}
          title={menuLabel}
          className="flex size-7 max-sm:size-11 max-sm:bg-clip-content max-sm:p-2 items-center justify-center rounded-full bg-hover text-(length:--rm-size-label) font-semibold text-fg-muted uppercase hover:bg-press"
        >
          {config.offline ? <SlidersHorizontal className="size-4" aria-hidden /> : (email || "?").slice(0, 1)}
        </MenuTrigger>
        <MenuContent>
          {email ? <MenuLabel>{email}</MenuLabel> : null}
          {email ? <MenuSeparator /> : null}
          <MenuItem onSelect={() => setRecSetupOpen(true)}><SlidersHorizontal />녹음 설정</MenuItem>
          {showAdminAccess ? <MenuItem onSelect={onAdminAccess}><ShieldCheck />접근 권한 관리</MenuItem> : null}
          {canLogout ? <MenuItem onSelect={() => { void logout.current(); }}><LogOut />로그아웃</MenuItem> : null}
        </MenuContent>
      </Menu>
      <RecSetupSheet open={recSetupOpen} onOpenChange={setRecSetupOpen} />
    </>
  );
}

function ServerNotice() {
  useEffect(() => {
    startSessionWatch();
    startLive();
    startPresence();
    startReloadWatch();
    void detectAccessMode();
    const stopWatchingAccess = watchAccess();
    const visible = () => {
      if (!document.hidden) {
        resumeDeviceJobs();
        void detectAccessMode();
      }
    };
    const online = () => {
      resumeDeviceJobs();
      void detectAccessMode();
    };
    window.addEventListener("online", online);
    window.addEventListener("pageshow", resumeDeviceJobs);
    document.addEventListener("visibilitychange", visible);
    return () => {
      cancelAccessModeRetry();
      stopWatchingAccess();
      window.removeEventListener("online", online);
      window.removeEventListener("pageshow", resumeDeviceJobs);
      document.removeEventListener("visibilitychange", visible);
    };
  }, []);
  return <GlobalNotices />;
}
