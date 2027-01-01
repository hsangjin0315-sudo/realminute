import { useState, type ReactNode } from "react";
import { createStore, useStore } from "../../lib/store.ts";
import { liveStore } from "../../lib/live.ts";
import { joinRefusal } from "../../lib/recording-join.ts";
import { flowStore } from "../new/flow-store.ts";
import { IDLE_HINTS } from "../new/RecorderDock.tsx";
import { Button } from "../../ui/button.tsx";
import { AppStrip } from "../../ui/status.tsx";
import { outboundNote, firstRunStore } from "../onboarding/first-run.ts";
import { deviceNotices, noticeView } from "../new/device-notices.ts";
import { answerClaim, reviewLeftNote } from "../new/flow.ts";
import { reloadStore } from "../presence/reload-watch.tsx";
import { useDesktop } from "../workspace/review-ui.ts";
import { UPLOAD_NOWHERE, uploadNotice } from "./notice-host.ts";
import { openDetail, openLocal, pastStore } from "./past-store.ts";
import { renderedRowBadge, STALL_BADGE } from "./row-badge.ts";

const dismissed = createStore<{ ids: string[] }>({ ids: [] });

type Room = { sid: string } | "local";

type GlobalItem = { id: string; tone: "neutral" | "warn"; text: ReactNode } & ({ room: Room } | { room?: undefined; action?: ReactNode });

export const UNLISTED_LABEL = "목록에 없는 회의";
const DEVICE_BADGE = "이 기기 확인 필요";

interface MeetingAlert { label: string; text: string; badge: string }

function useDeviceAlerts(): Map<string, MeetingAlert> {
  const items = useStore(deviceNotices, (d) => d.items);
  const upload = useStore(uploadNotice);
  const restoreSid = useStore(pastStore, (p) => p.restoreOffer?.sid ?? null);
  const refusedSid = useStore(joinRefusal, (r) => (r.reason ? r.sid : ""));
  const outcomeSid = useStore(flowStore, (f) => (f.recordingSid && f.mode === "idle" && !f.jobActive && !IDLE_HINTS.has(f.stateText) ? f.recordingSid : null));
  const alerts = new Map<string, MeetingAlert>();
  for (const sid of [restoreSid, refusedSid, outcomeSid]) if (sid) alerts.set(sid, { label: UNLISTED_LABEL, text: `${UNLISTED_LABEL}에 확인할 일이 있습니다.`, badge: DEVICE_BADGE });
  if (upload.sid && upload.sid !== UPLOAD_NOWHERE) alerts.set(upload.sid, { label: UNLISTED_LABEL, text: upload.text, badge: DEVICE_BADGE });
  for (const n of Object.values(items)) {
    if (!n.meeting.sid || !noticeView(n).needsPerson) continue;
    const label = n.meeting.label || n.what;
    alerts.set(n.meeting.sid, { label, text: `「${label}」 녹음이 이 기기에 남아 있습니다. 확인이 필요합니다.`, badge: DEVICE_BADGE });
  }
  return alerts;
}

export const useDeviceAlert = (sid: string): boolean => useDeviceAlerts().has(sid);

function useStalledRecordings(): { sid: string; label: string; text: string }[] {
  const sessions = useStore(liveStore, (l) => l.sessions);
  return Object.values(sessions)
    .filter((s) => s.status === "recording" && s.recording_stalled && !s.recording_finish_requested)
    .map((s) => {
      const label = (s.title ?? "").trim() || "제목 없는 회의";
      return { sid: s.session_id, label, text: `「${label}」 녹음 업로드가 끊겼습니다. 녹음한 기기를 확인하세요.` };
    });
}

export function useUnlistedAlerts(): ({ sid: string } & MeetingAlert)[] {
  const device = useDeviceAlerts();
  const stalled = useStalledRecordings();
  const { sessions, loading } = useStore(pastStore);
  if (loading && sessions.length === 0) return [];
  const listed = new Set(sessions.map((x) => x.session_id));
  const alerts = new Map<string, MeetingAlert>(stalled.map((s) => [s.sid, { label: s.label, text: s.text, badge: STALL_BADGE }]));
  for (const [sid, a] of device) if (!alerts.has(sid)) alerts.set(sid, a);
  return [...alerts].filter(([sid]) => !listed.has(sid)).map(([sid, a]) => ({ sid, ...a }));
}

export function useLocalAlerts(): number {
  const loose = useStore(deviceNotices, (d) => Object.values(d.items).filter((n) => n.meeting.sid == null && noticeView(n).needsPerson).length);
  const upload = useStore(uploadNotice, (u) => u.sid === UPLOAD_NOWHERE);
  return loose + (upload ? 1 : 0);
}

export function OtherAlertsDot({ current }: { current: string | null }) {
  const sessions = useStore(pastStore, (p) => p.sessions);
  const marked = useDeviceAlerts();
  const unlisted = useUnlistedAlerts();
  const local = useLocalAlerts();
  const inLocal = useStore(pastStore, (p) => p.localView);
  const count = sessions.filter((s) => s.session_id !== current
    && (marked.has(s.session_id) || ["warn", "danger"].includes(renderedRowBadge(s).tone))).length
    + unlisted.filter((u) => u.sid !== current).length
    + (local && !inLocal ? 1 : 0);
  if (count === 0) return null;
  return (
    <>
      <span aria-hidden data-other-alerts={count} className="-ml-2.5 -mt-5 size-2 shrink-0 rounded-full bg-warn" />
      <span className="sr-only">다른 회의 {count}곳에 확인할 일이 있습니다</span>
    </>
  );
}

export function GlobalNotices() {
  const live = useStore(liveStore);
  const { stale } = useStore(reloadStore);
  const { items, others, leftNotes, claims } = useStore(deviceNotices);
  const upload = useStore(uploadNotice);
  const outbound = useStore(firstRunStore, outboundNote);
  const unlisted = useUnlistedAlerts();
  const stalled = useStalledRecordings();
  const desktop = useDesktop();
  const { viewSid, localView, mobileView } = useStore(pastStore);
  const hidden = useStore(dismissed, (x) => x.ids);
  const [skip, setSkip] = useState(0);
  const inRoom = desktop || mobileView !== "list";
  const openSid = inRoom && !localView ? viewSid : null;
  const inLocal = inRoom && localView;
  const offline = live.link === "net" || live.link === "down";
  const reload = <Button variant="secondary" size="sm" onClick={() => location.reload()}>새로 고침</Button>;
  const here = (room: Room) => (room === "local" ? inLocal : room.sid === openSid);
  const enter = (room: Room) => room === "local"
    ? <Button variant="secondary" size="sm" onClick={() => void openLocal()}>녹음 열기</Button>
    : <Button variant="secondary" size="sm" onClick={() => void openDetail(room.sid, "push")}>회의 열기</Button>;

  const all: GlobalItem[] = [];
  for (const s of stalled) all.push({ id: `stall:${s.sid}`, tone: "warn", text: s.text, room: { sid: s.sid } });
  if (live.backAfterOffline && !offline) all.push({ id: "back", tone: "neutral", text: "서버에 다시 연결됐습니다. 새로 고치면 회의 목록이 보입니다.", action: reload });
  for (const u of unlisted) if (u.badge !== STALL_BADGE) all.push({ id: `meeting:${u.sid}:${u.text}`, tone: "warn", text: u.text, room: { sid: u.sid } });
  for (const n of Object.values(items)) {
    if (n.meeting.sid || !noticeView(n).needsPerson) continue;
    all.push({ id: `device:${n.key}`, tone: "warn", text: `「${n.meeting.label || n.what}」 녹음이 이 기기에 남아 있습니다. 확인이 필요합니다.`, room: "local" });
  }
  for (const c of claims) {
    all.push({
      id: `claim:${c.key}`, tone: "warn", text: `「${c.id}」 아이디로 임시 녹음한 것이 있습니다. 내 녹음인가요?`,
      action: <>
        <Button variant="secondary" size="sm" onClick={() => void answerClaim(c.key, true)}>내 녹음입니다</Button>
        <Button variant="secondary" size="sm" onClick={() => void answerClaim(c.key, false)}>아니요</Button>
      </>,
    });
  }
  if (others) all.push({ id: "other-account", tone: "neutral", text: "다른 계정의 녹음이 남아 있습니다. 녹음한 계정으로 로그인하면 올립니다." });
  for (const { at, fromTab, fromRecording } of leftNotes) {
    all.push({
      id: `left-note:${at}`, tone: "neutral", text: fromRecording ? "회의에 실리지 않은 녹음 메모가 이 기기에 남아 있습니다." : fromTab ? "두 탭에서 따로 적은 글 중 하나를 이 기기에 보관했습니다." : "누가 적었는지 확인할 수 없는 글이 이 기기에 남아 있습니다.",
      action: <Button variant="secondary" size="sm" onClick={() => void reviewLeftNote(at)}>글 보기</Button>,
    });
  }
  if (upload.sid === UPLOAD_NOWHERE) all.push({ id: `upload:${upload.text}`, tone: "warn", text: upload.text, room: "local" });
  if (stale !== "fresh") {
    all.push({
      id: `stale:${stale}`, tone: "neutral",
      text: stale === "auto" ? "새 버전이 있어 곧 새로 고칩니다." : "새 버전이 있습니다. 새로 고쳐 주세요.",
      action: stale === "manual" ? reload : undefined,
    });
  }
  const queue = all.filter((x) => !(x.room && here(x.room)) && !hidden.includes(x.id));
  const item = queue.length ? queue[skip % queue.length] : null;
  return (
    <>
      {offline ? <AppStrip tone="warn" testId="offline-strip">오프라인 모드</AppStrip> : null}
      {outbound ? <AppStrip testId="sends-audio-strip">{outbound}</AppStrip> : null}
      {item ? (
        <AppStrip tone={item.tone} testId="global-notice" action={item.room ? enter(item.room) : item.action}
          end={<>
            {queue.length > 1 ? (
              <Button variant="ghost" size="sm" aria-label={`다음 알림 보기, ${queue.length - 1}건 더 있음`} onClick={() => setSkip((n) => n + 1)}>+{queue.length - 1}</Button>
            ) : null}
            {item.room ? <Button variant="ghost" size="sm" onClick={() => dismissed.set(({ ids }) => ({ ids: [...ids, item.id] }))}>닫기</Button> : null}
          </>}>
          {item.text}
        </AppStrip>
      ) : null}
    </>
  );
}
