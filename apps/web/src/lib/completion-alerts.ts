import { getNativeBridge } from "./native-bridge.ts";
import { notificationPrincipal } from "./notification-routes.ts";

const KEY = "realminute-completion-alerts";
const seen = new Set<string>();
let historyGeneration = 0;

function alertTag(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(8));
  return "rm-" + Array.from(bytes, (n) => n.toString(16).padStart(2, "0")).join("");
}

export function alertsEnabled(): boolean {
  try { return localStorage.getItem(KEY) === "on"; } catch { return false; }
}
export function completionCoverageLine(): string {
  return "회의록 작성 완료·확인 질문·실패·녹음 업로드 끊김·녹음 소리 없음을 알립니다.";
}

export function clearAlertHistory(): void {
  historyGeneration++;
  seen.clear();
  stalledSeen.clear();
}

function nativeAlerts() {
  const app = getNativeBridge();
  return app?.knows("localNotifications") ? app : null;
}

async function showNative(title: string, body: string, open?: () => void, sid?: string): Promise<boolean> {
  const app = nativeAlerts();
  if (!app) return false;
  const tag = alertTag();
  if (app.knows("notificationRoutes")) {
    const principal = await notificationPrincipal(app).catch(() => null);
    return !!principal && app.showNotification(title, body, tag, sid, principal);
  }
  if (!open) return app.showNotification(title, body, tag);
  const page = window;
  const stop = app.onNotificationOpen((received) => {
    if (received !== tag) return;
    stop();
    page.removeEventListener("minutes-logout", stop);
    open();
  });
  page.addEventListener("minutes-logout", stop, { once: true });
  const posted = await app.showNotification(title, body, tag);
  if (!posted) {
    stop();
    page.removeEventListener("minutes-logout", stop);
  }
  return posted;
}

export function alertsMessageStale(message: string): boolean {
  if (!message) return false;
  if (!message.includes("브라우저 설정") && !message.includes("지원하지 않습니다") && !message.includes("요청하지 못했습니다")) return false;
  try {
    return typeof Notification !== "undefined" && Notification.permission === "granted";
  } catch {
    return false;
  }
}

export async function setAlerts(enabled: boolean): Promise<string> {
  if (!enabled) { try { localStorage.removeItem(KEY); } catch { /* unavailable */ } return "작업 알림을 껐습니다."; }
  const app = getNativeBridge();
  if (app && await app.hasCapability("localNotifications")) {
    const reply = await app.requestNotifications();
    if (reply?.ok && reply.granted) {
      try { localStorage.setItem(KEY, "on"); } catch { return "알림 설정을 저장하지 못했습니다."; }
      return `${completionCoverageLine()} 이 기기에서 알립니다.`;
    }
    if (reply?.ok && reply.granted === false) {
      const settings = (await app.getCapabilities())?.platform === "android" ? "Android 설정" : "iOS 설정";
      return `${settings}에서 알림을 허용한 뒤 다시 켜 주세요. 허용하면 ${completionCoverageLine()}`;
    }
    return "알림 권한을 요청하지 못했습니다. 잠시 뒤 다시 켜 주세요.";
  }
  if (typeof Notification === "undefined") return "이 화면에서는 작업 알림을 보낼 수 없습니다. 회의 목록과 상단 상태로 진행 상황을 확인해 주세요.";
  let permission: NotificationPermission;
  try { permission = await Notification.requestPermission(); } catch { return "알림 권한을 요청하지 못했습니다."; }
  if (permission !== "granted") return `브라우저 설정에서 알림을 허용한 뒤 다시 켜 주세요. 허용하면 ${completionCoverageLine()}`;
  try { localStorage.setItem(KEY, "on"); } catch { return "알림 설정을 저장하지 못했습니다."; }
  return `${completionCoverageLine()} 이 브라우저에서 알립니다.`;
}

export function notifyJobStage(jobId: string, stage: string, open: () => void, firstTranscript = false, sessionId?: string): void {
  const titles: Record<string, string> = { done: "회의록 작성 완료", review_pending: "회의록 검토 준비 완료",
    awaiting_answer: "회의록 확인 질문이 있습니다", failed: "회의록 작업을 확인해 주세요",
    unclear_retry_needed: "중단된 회의록 작업을 확인해 주세요", transcript_low: "녹음 내용을 확인해 주세요",
    transcript_completed: firstTranscript ? "녹취록을 만들었습니다" : "녹취록 다시 전사 완료" };
  const key = `${jobId}:${stage}`;
  if (!titles[stage] || !alertsEnabled() || seen.has(key)) return;
  if (nativeAlerts()) {
    const generation = historyGeneration;
    seen.add(key);
    if (seen.size > 100) seen.delete(seen.values().next().value!);
    void showNative(titles[stage], "알림을 누르면 해당 회의를 엽니다.", open, sessionId).then((posted) => {
      if (!posted && generation === historyGeneration) seen.delete(key);
    });
    return;
  }
  if (typeof Notification === "undefined" || Notification.permission !== "granted") return;
  try {
    const alert = new Notification(titles[stage], { body: "알림을 누르면 해당 회의를 엽니다.", tag: key });
    alert.onclick = () => { alert.close(); open(); };
    seen.add(key);
    if (seen.size > 100) seen.delete(seen.values().next().value!);
  } catch { /* Mobile/denied notification support must never interrupt a job. */ }
}

export function notifyRecordingSilence(text: string): void {
  if (!alertsEnabled()) return;
  if (nativeAlerts()) { void showNative("녹음에 소리가 들어오지 않습니다", text); return; }
  if (typeof Notification === "undefined" || Notification.permission !== "granted") return;
  try {
    const alert = new Notification("녹음에 소리가 들어오지 않습니다", { body: text, tag: "recording-silence" });
    alert.onclick = () => { alert.close(); window.focus(); };
  } catch { /* Mobile/denied notification support must never interrupt a recording. */ }
}

/** 끊긴 녹음은 끊김 한 번당 한 번만 알린다. 회복하면 지워 다음 끊김에 다시 알린다. */
const stalledSeen = new Set<string>();
export function notifyStall(sessionId: string, open: () => void): void {
  if (!alertsEnabled() || stalledSeen.has(sessionId)) return;
  if (nativeAlerts()) {
    const generation = historyGeneration;
    stalledSeen.add(sessionId);
    void showNative("녹음 업로드가 끊겼습니다", "알림을 누르면 해당 회의를 엽니다.", open, sessionId)
      .then((posted) => { if (!posted && generation === historyGeneration) stalledSeen.delete(sessionId); });
    return;
  }
  if (typeof Notification === "undefined" || Notification.permission !== "granted") return;
  try {
    const alert = new Notification("녹음 업로드가 끊겼습니다", { body: "알림을 누르면 해당 회의를 엽니다.", tag: `stall:${sessionId}` });
    alert.onclick = () => { alert.close(); open(); };
    stalledSeen.add(sessionId);
  } catch { /* Mobile/denied notification support must never interrupt a job. */ }
}
export function clearStallAlert(sessionId: string): void {
  stalledSeen.delete(sessionId);
}
