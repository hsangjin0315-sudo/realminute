import type { LeftNote } from "../note/local-note.ts";
import { createStore } from "../../lib/store.ts";
import { formatMeetingWhen } from "../../lib/when-format.ts";

export interface MeetingRef { label: string; sid: string | null }
export type ServerCopy =
  | "checking" | "offline" | "no-answer" | "login" | "server-busy" | "undecidable" | "absent" | "ambiguous"
  | { match: "session"; sid: string; title: string; hasEveryPiece: boolean }
  | { match: "candidate"; sid: string; title: string };
export type NoticeState =
  | { kind: "sending"; resending?: number }
  | { kind: "offline" }
  | { kind: "retained" }
  | { kind: "kept-parts" }
  | { kind: "store-failed" }
  | { kind: "key-wait" }
  | { kind: "login" }
  | { kind: "server-busy"; status: number }
  | { kind: "stuck"; minutes: number; status: number }
  | { kind: "cloud-wait"; minutes: boolean }
  | { kind: "minutes-requested" }
  | { kind: "cloud-refused"; reason: string }
  | { kind: "cloud-lost"; server: ServerCopy }
  | { kind: "cancelled-lost" }
  | { kind: "gone"; deleteFailed?: boolean }
  | { kind: "stop-unconfirmed" }
  | { kind: "failed"; reason: string; kept: boolean }
  | { kind: "halted"; text: string; tone: "warn" | "danger"; kept: boolean; detail?: string; retry?: boolean }
  | { kind: "done"; text: string };
export interface DeviceNotice {
  key: string;
  what: "녹음" | "취소한 녹음" | "파일";
  meeting: MeetingRef;
  wholeAudio: "file" | "chunks" | null;
  state: NoticeState;
}
export type NoticeAction = "open" | "retry" | "recheck" | "save" | "discard";
export interface NoticeView {
  tone: "neutral" | "warn" | "danger";
  body: string;
  detail?: string;
  actions: NoticeAction[];
  needsPerson: boolean;
}

export const ACTION_LABEL: Record<NoticeAction, string> = {
  open: "회의 열기",
  retry: "다시 보내기",
  recheck: "다시 확인",
  save: "음성 파일 저장",
  discard: "이 기기의 음성 지우기",
};

export const deviceNotices = createStore<{
  items: Record<string, DeviceNotice>; others: boolean; leftNotes: Omit<LeftNote, "note">[]; claims: { key: string; id: string }[];
}>({ items: {}, others: false, leftNotes: [], claims: [] });

export const temporaryAccount = createStore({ id: "" });

const DONE_MS = 30000;

export function setNotice(n: DeviceNotice): void {
  deviceNotices.set({ items: { ...deviceNotices.get().items, [n.key]: n } });
  if (n.state.kind === "done") window.setTimeout(() => { if (deviceNotices.get().items[n.key] === n) clearNotice(n.key); }, DONE_MS);
}

export function clearNotice(key: string): void {
  if (!(key in deviceNotices.get().items)) return;
  const { [key]: _gone, ...rest } = deviceNotices.get().items;
  deviceNotices.set({ items: rest });
}

export const sendingBehind = (items: Record<string, DeviceNotice>) =>
  Object.values(items).some((n) => ["sending", "offline", "key-wait", "login", "server-busy", "stuck"].includes(n.state.kind));

function sidStart(sid: string | null | undefined): { date: string; time: string } | null {
  const m = /^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})/.exec(sid ?? "");
  return m ? { date: `${m[1]}-${m[2]}-${m[3]}`, time: `${m[4]}:${m[5]}` } : null;
}

export function meetingLabel(o: {
  title?: string | null; startedAt?: string | null; meetingDate?: string | null; timeZone?: string | null;
  sid?: string | null; fileName?: string | null;
}): string {
  if (o.fileName) return `파일 「${o.fileName}」`;
  const title = o.title?.trim() || "제목 없는 회의";
  const fromSid = sidStart(o.sid);
  let when = formatMeetingWhen({ meetingDate: o.meetingDate ?? fromSid?.date, startedAt: o.startedAt, timeZone: o.timeZone });
  if (fromSid && when && !/\d\d:\d\d$/.test(when)) when = `${when} ${fromSid.time}`;
  return when ? `${when} · ${title}` : title;
}

const KEPT = "음성은 이 기기에 있습니다.";

export const GONE_DELETE_FAILED_TEXT = "이 기기의 음성을 지우지 못했습니다. 저장 공간을 확인한 뒤 목록에서 다시 지우세요. 음성은 이 기기에 있습니다.";

export const noticeFor = (items: Record<string, DeviceNotice>, owner: string | null): boolean =>
  owner != null && Object.values(items).some((n) => n.key === owner || n.meeting.sid === owner);

export function minutesHandoff(items: Record<string, DeviceNotice>, sid: string | null) {
  return sid ? Object.values(items).find((n) => n.what === "녹음" && n.meeting.sid === sid
    && (n.state.kind === "minutes-requested" || (n.state.kind === "cloud-wait" && n.state.minutes))) : undefined;
}

export function noticeView(n: DeviceNotice): NoticeView {
  const s = n.state;
  const open: NoticeAction[] = n.meeting.sid ? ["open"] : [];
  const save: NoticeAction[] = n.wholeAudio ? ["save"] : [];
  const keep: NoticeAction[] = [...save, "discard"];
  switch (s.kind) {
    case "sending":
      return { tone: "neutral", needsPerson: false, actions: [],
        body: s.resending ? `빠진 부분 ${s.resending}개를 다시 보내는 중입니다.` : "뒤에서 보내는 중입니다." };
    case "store-failed":
      return { tone: "danger", needsPerson: true, actions: save,
        body: "이 기기에 녹음을 모두 저장하지 못했습니다. 창을 열어 두고 저장 공간을 확인하세요." };
    case "retained":
      return { tone: "neutral", needsPerson: false, actions: save, body: "이 기기에 보관 중" };
    case "kept-parts":
      return { tone: "neutral", needsPerson: false, actions: [...save, ...open, "discard"],
        body: "손상된 구간이 있던 녹음입니다. 이 기기의 음성은 지우지 않고 보관하고 있습니다." };
    case "offline":
      return { tone: "neutral", needsPerson: false, actions: save, body: `연결되면 이어서 보냅니다. ${KEPT}` };
    case "key-wait":
      return { tone: "neutral", needsPerson: false, actions: save, body: `보낼 수 있게 되면 자동으로 보냅니다. ${KEPT}` };
    case "login":
      return { tone: "warn", needsPerson: false, actions: save, body: `로그인이 풀려 보내지 못하고 있습니다. 다시 로그인하면 이어서 보냅니다. ${KEPT}` };
    case "server-busy":
      return { tone: "neutral", needsPerson: false, actions: [], body: "서버가 받지 못해 다시 보내는 중입니다.", detail: `응답 ${s.status}` };
    case "stuck":
      return { tone: "warn", needsPerson: false, actions: [...save, ...open],
        body: `서버가 ${s.minutes}분째 받지 못하고 있습니다. 계속 다시 보냅니다. ${KEPT}`,
        detail: `응답 ${s.status} · 세션 번호 ${n.meeting.sid ?? "없음"}` };
    case "cloud-wait":
      return { tone: "neutral", needsPerson: false, actions: [...save, ...open],
        body: `보냈습니다. 서버가 받으면 ${s.minutes ? "회의록을 만듭니다" : "마무리합니다"}. 이 창을 닫아도 됩니다.` };
    case "minutes-requested":
      return { tone: "neutral", needsPerson: false, actions: open, body: "녹음을 받았습니다. 회의록 작업이 접수됐는지 확인하고 있습니다." };
    case "cloud-refused":
      return { tone: "danger", needsPerson: true, actions: ["retry", ...save, ...open, "discard"],
        body: `보내지 못했습니다: ${s.reason} ${KEPT}` };
    case "cloud-lost": {
      const server = s.server;
      if (server === "checking") {
        return { tone: "neutral", needsPerson: false, actions: [], body: "서버에 이 녹음이 들어갔는지 확인하는 중입니다." };
      }
      const unchecked = `이 ${n.what}이 들어갔는지 확인하지 못했습니다.`;
      if (server === "offline") {
        return { tone: "warn", needsPerson: true, actions: ["recheck", ...keep],
          body: `서버에 연결되지 않아 ${unchecked} 연결되면 「다시 확인」을 누르세요. ${KEPT}` };
      }
      if (server === "no-answer") {
        return { tone: "warn", needsPerson: true, actions: ["recheck", ...keep],
          body: `서버의 답을 받지 못해 ${unchecked} 잠시 뒤 「다시 확인」을 누르세요. ${KEPT}` };
      }
      if (server === "login") {
        return { tone: "warn", needsPerson: true, actions: ["recheck", ...keep],
          body: `로그인이 풀려 ${unchecked} 다시 로그인한 뒤 「다시 확인」을 누르세요. ${KEPT}` };
      }
      if (server === "server-busy") {
        return { tone: "warn", needsPerson: true, actions: ["recheck", ...keep],
          body: `서버가 지금 답하지 못해 ${unchecked} 잠시 뒤 「다시 확인」을 누르세요. ${KEPT}` };
      }
      if (server === "undecidable") {
        return { tone: "warn", needsPerson: true, actions: keep,
          body: `서버가 이 ${n.what}을 받았는지 이 기기에서는 알 수 없습니다. 회의 목록에서 찾아보고, 없으면 파일로 저장해 「올리기」의 「녹음 파일」로 올리세요. ${KEPT}` };
      }
      if (server === "ambiguous") {
        return { tone: "warn", needsPerson: true, actions: keep,
          body: `서버에 같은 시각에 시작한 회의가 있지만 이 녹음인지 알 수 없습니다. 회의 목록에서 확인하고, 없으면 파일로 저장해 「올리기」의 「녹음 파일」로 올리세요. ${KEPT}` };
      }
      if (server === "absent") {
        return { tone: "warn", needsPerson: true, actions: keep,
          body: "서버에 이 녹음이 없습니다. 음성은 이 기기에만 있습니다. 파일로 저장한 뒤 「올리기」의 「녹음 파일」로 올리세요." };
      }
      const title = server.title || "제목 없는 회의";
      if (server.match === "candidate") {
        return { tone: "warn", needsPerson: true, actions: ["open", ...keep],
          body: `서버에 회의 「${title}」가 있지만 이 녹음인지는 알 수 없습니다. 열어서 확인하고, 이 녹음이 들어 있지 않으면 파일로 저장해 「올리기」의 「녹음 파일」로 올리세요. ${KEPT}` };
      }
      return { tone: "warn", needsPerson: true, actions: ["open", ...keep],
        body: server.hasEveryPiece
          ? `서버의 회의 「${title}」가 이 기기의 음성을 모두 받았습니다. 열어서 확인한 뒤 이 기기의 음성을 지워도 됩니다.`
          : `서버에 회의 「${title}」가 있지만, 이 기기의 음성을 모두 받았는지는 확인하지 못했습니다. 파일로 저장해 두세요. ${KEPT}` };
    }
    case "cancelled-lost":
      return { tone: "neutral", needsPerson: true, actions: [...open, ...keep],
        body: "취소한 녹음입니다. 이 기기의 음성은 지워도 됩니다." };
    case "gone":
      return { tone: s.deleteFailed ? "danger" : "warn", needsPerson: true, actions: keep,
        body: s.deleteFailed ? `이 회의는 서버에서 지워졌고, ${GONE_DELETE_FAILED_TEXT}` : "이 회의는 서버에서 지워졌습니다. 서버가 받았는지 확인하지 못한 음성이 이 기기에 남아 있습니다." };
    case "stop-unconfirmed":
      return { tone: "warn", needsPerson: true, actions: ["recheck", ...open, ...keep],
        body: "서버가 녹음을 마쳤는지 아직 확인하지 못했습니다. 음성과 참고 파일은 이 기기에 있습니다." };
    case "failed":
      return s.kept
        ? { tone: "danger", needsPerson: true, actions: ["retry", ...save, ...open, "discard"], body: `보내지 못했습니다: ${s.reason} ${KEPT}` }
        : { tone: "danger", needsPerson: true, actions: open, body: `마무리하지 못했습니다: ${s.reason}` };
    case "halted":
      return { tone: s.tone, needsPerson: true, body: s.text, detail: s.detail,
        actions: s.kept ? [...(s.retry ?? s.tone === "danger" ? ["retry" as const] : []), ...save, ...open, "discard"] : open };
    case "done":
      return { tone: "neutral", needsPerson: false, actions: [], body: s.text };
  }
}

export function discardConfirmText(n: DeviceNotice): string {
  const server = n.state.kind === "cloud-lost" && typeof n.state.server === "object" ? n.state.server : null;
  if (n.what === "취소한 녹음") return `취소한 녹음 「${n.meeting.label}」의 이 기기 음성을 지울까요? 지우면 되돌릴 수 없습니다.`;
  if (server?.match === "session" && server.hasEveryPiece) {
    return `「${n.meeting.label}」의 이 기기 음성을 지울까요? 서버의 회의는 그대로 둡니다. 이 기기의 음성은 지우면 되돌릴 수 없습니다.`;
  }
  return `「${n.meeting.label}」의 음성은 이 기기에만 있을 수 있습니다. 지우면 되돌릴 수 없습니다. 지울까요?`;
}

export const discardBusyText = (n: DeviceNotice) =>
  `「${n.meeting.label}」의 이 기기 음성은 지금 보내는 중이라 지울 수 없습니다. 보내기가 멈춘 뒤 다시 누르세요.`;

export const discardElsewhereText = (n: DeviceNotice) =>
  `「${n.meeting.label}」의 이 기기 음성은 이 앱의 다른 창이 보내는 중이라 지울 수 없습니다. 그 창을 닫으면 지울 수 있습니다.`;
