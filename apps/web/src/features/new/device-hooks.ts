import { useStore } from "../../lib/store.ts";
import { pastStore } from "../past/past-store.ts";
import { localNoteStore } from "../note/local-note.ts";
import { liveStore } from "../../lib/live.ts";
import { dockJoin, joinRefusal, standingRefusal, type DockJoin } from "../../lib/recording-join.ts";
import { deviceMeeting, dockShown, joinDevice, viewOf, type DeviceMeeting, type NoteView } from "../note/device.ts";
import { deviceNotices, minutesHandoff } from "./device-notices.ts";
import { flowStore } from "./flow-store.ts";

export function useDevice(): DeviceMeeting {
  const recording = useStore(flowStore, (s) => s.isRecording);
  const recordingSid = useStore(flowStore, (s) => s.recordingSid);
  const preparedSid = useStore(flowStore, (s) => s.preparedSid);
  const backupOf = useStore(flowStore, (s) => s.backupOf);
  const held = useStore(flowStore, (s) => s.held);
  const local = useStore(localNoteStore, (s) => s.active);
  return deviceMeeting({ recording, recordingSid, preparedSid, backupOf, held, local });
}

export function useNoteView(): NoteView {
  const { viewSid, localView } = useStore(pastStore);
  return viewOf(viewSid, localView);
}

export function useDockJoin(): DockJoin | null {
  const view = useNoteView();
  const device = useDevice();
  const sessions = useStore(liveStore, (s) => s.sessions);
  const link = useStore(liveStore, (s) => s.link);
  const refusal = useStore(joinRefusal);
  if (view.kind !== "meeting") return null;
  const row = sessions[view.sid];
  return dockJoin(row, joinDevice(device, link), standingRefusal(refusal, view.sid, row));
}


export function useMinutesHandoff(sid: string | null) {
  return useStore(deviceNotices, (s) => minutesHandoff(s.items, sid));
}

export function useRecorderDock(device: DeviceMeeting, view: NoteView, joinable: boolean) {
  const handoff = useMinutesHandoff(view.kind === "meeting" ? view.sid : null);
  return !handoff && dockShown(device, view, joinable);
}
