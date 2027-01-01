import type { Session } from "../../types.ts";
import type { JoinDevice } from "../../lib/recording-join.ts";
import type { LinkState } from "../../lib/live-core.ts";

export type NoteView =
  | { kind: "none" }
  | { kind: "meeting"; sid: string }
  | { kind: "local" };

export type DevicePhase = "preparing" | "recording" | "finishing";

export type DeviceMeeting =
  | { at: "none" }
  | { at: "meeting"; sid: string; phase: DevicePhase; backupOf: string | null; sending?: boolean }
  | { at: "local"; phase: DevicePhase; sending?: boolean };

export interface DeviceFacts {
  recording: boolean;
  recordingSid: string | null;
  preparedSid: string | null;
  backupOf: string | null;
  held: { sid: string | null; backupOf: string | null; sending: boolean } | null;
  local: boolean;
}

export function deviceMeeting(f: DeviceFacts): DeviceMeeting {
  if (f.recording) {
    if (f.backupOf) return { at: "meeting", sid: f.backupOf, phase: "recording", backupOf: f.backupOf };
    const sid = f.recordingSid ?? f.preparedSid;
    return sid ? { at: "meeting", sid, phase: "recording", backupOf: null } : { at: "local", phase: "recording" };
  }
  if (f.held) {
    const { sending } = f.held;
    if (f.held.backupOf) return { at: "meeting", sid: f.held.backupOf, phase: "finishing", backupOf: f.held.backupOf, sending };
    if (f.held.sid) return { at: "meeting", sid: f.held.sid, phase: "finishing", backupOf: null, sending };
    if (f.local) return { at: "local", phase: "finishing", sending };
  }
  if (f.preparedSid) return { at: "meeting", sid: f.preparedSid, phase: "preparing", backupOf: null };
  if (f.local) return { at: "local", phase: "preparing" };
  return { at: "none" };
}

export function joinDevice(d: DeviceMeeting, link: string): JoinDevice {
  const recordsAny = d.at !== "none" && d.phase === "recording";
  return { recordsAny, recordsSid: d.at === "meeting" && d.phase !== "preparing" ? d.sid : null, link };
}

export function viewOf(viewSid: string | null, localView: boolean): NoteView {
  if (localView) return { kind: "local" };
  return viewSid ? { kind: "meeting", sid: viewSid } : { kind: "none" };
}

export function isDeviceView(d: DeviceMeeting, v: NoteView): boolean {
  if (d.at === "local") return v.kind === "local";
  return d.at === "meeting" && v.kind === "meeting" && v.sid === d.sid;
}

export function dockShown(d: DeviceMeeting, v: NoteView, joinable = false): boolean {
  return joinable || isDeviceView(d, v) || (d.at === "none" && v.kind === "none");
}

export function isFollowerRecording(d: DeviceMeeting, s: Session | null | undefined): boolean {
  return !!s && s.status === "recording" && !(d.at === "meeting" && d.sid === s.session_id);
}

export function noticesOnPage(o: { dock: boolean; desktop: boolean; mobileView: "list" | "detail" }): boolean {
  return !o.dock || (!o.desktop && o.mobileView === "list");
}

export function ownsNote(d: DeviceMeeting, bound: { mode: "meeting" | "local"; sid: string | null }): boolean {
  if (d.at === "local") return bound.mode === "local";
  return d.at === "meeting" && !d.backupOf && bound.mode === "meeting" && bound.sid === d.sid;
}

export type DeleteCap =
  | { via: "trash" }
  | { via: "cancel-recording" }
  | { via: "clear-local" }
  | { via: "none"; reason: string };

export const DELETE_WHILE_RECORDING = "녹음 기기에서 녹음을 끝내거나 취소한 뒤 지울 수 있습니다.";
export const DELETE_WHILE_SENDING = "녹음을 서버로 보내는 중입니다. 다 보낸 뒤 지울 수 있습니다.";

export function deleteCap(s: Session | null, d: DeviceMeeting, v: NoteView): DeleteCap {
  if (v.kind === "local") {
    if (d.at === "local" && d.phase === "recording") return { via: "cancel-recording" };
    if (d.at === "local" && d.phase === "finishing" && d.sending) return { via: "none", reason: DELETE_WHILE_SENDING };
    return { via: "clear-local" };
  }
  if (v.kind !== "meeting") return { via: "none", reason: "" };
  if (d.at === "meeting" && d.sid === v.sid) {
    if (d.backupOf) return { via: "none", reason: DELETE_WHILE_RECORDING };
    if (d.phase === "recording") return { via: "cancel-recording" };
    if (d.phase === "finishing" && d.sending) return { via: "none", reason: DELETE_WHILE_SENDING };
  }
  if (s?.session_id === v.sid && s.status === "recording") return { via: "none", reason: DELETE_WHILE_RECORDING };
  return { via: "trash" };
}

export interface LocalNoteBanner {
  lines: string[];
  upload: boolean;
  noticeKey: string | null;
}

export function localNoteBanner(o: {
  link: LinkState;
  phase: DevicePhase;
  sending: boolean;
  blocking: { key: string; label: string } | null;
  uploading?: boolean;
  waitsForRecording?: boolean;
}): LocalNoteBanner {
  const down = o.link === "down" || o.link === "net";
  if (o.phase === "finishing" && !o.sending && o.blocking) {
    return {
      lines: [`이 노트는 「${o.blocking.label}」 녹음의 노트입니다. 그 녹음을 정리하면 새 회의를 만들 수 있습니다.`],
      upload: false,
      noticeKey: o.blocking.key,
    };
  }
  if (o.phase === "preparing" && !o.waitsForRecording) {
    return {
      lines: [down
        ? "서버에 연결되지 않아 이 기기에만 적어 둡니다. 연결되면 「지금 올리기」로 회의 목록에 올립니다."
        : "아직 회의 목록에 올리지 않은 노트입니다. 「지금 올리기」로 회의 목록에 올립니다."],
      upload: true,
      noticeKey: null,
    };
  }
  return {
    lines: [
      down
        ? "서버에 연결되지 않아 이 기기에만 적어 둡니다. 서버가 녹음을 받으면 이 노트를 그 회의로 옮깁니다."
        : "서버가 녹음을 받으면 이 노트를 그 회의로 옮깁니다. 그때까지 이 기기에 적어 둡니다.",
      `${o.uploading ? "이 파일이" : "이 녹음이"} 회의 목록에 올라가면 새 회의를 만들 수 있습니다.`,
    ],
    upload: false,
    noticeKey: null,
  };
}
