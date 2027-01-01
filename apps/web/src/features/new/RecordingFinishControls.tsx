import { useSend } from "../note/press.ts";
import { useEffect, useState } from "react";
import { errMsg } from "../../lib/api.ts";
import { liveStore, onLive, sendLive } from "../../lib/live.ts";
import { getNativeBridge } from "../../lib/native-bridge.ts";
import { useStore } from "../../lib/store.ts";
import type { Session } from "../../types.ts";
import { Button } from "../../ui/button.tsx";
import { Sheet } from "../../ui/sheet.tsx";
import { noteStore } from "../note/note-store.ts";
import { finishMeetingRecordings, pastStore } from "../past/past-store.ts";
import { flowStore } from "./flow-store.ts";
import { recordingAuthorModel, stopRecording } from "./flow.ts";
import { recordingSources } from "./recording-finish.ts";

export function DeviceFinishControl() {
  const f = useStore(flowStore);
  const sid = f.backupOf ?? f.recordingSid ?? f.preparedSid;
  const cached = useStore(pastStore, (s) => s.selected?.session_id === sid ? s.selected : null);
  const row = useStore(liveStore, (s) => sid ? s.sessions[sid] : undefined);
  const link = useStore(liveStore, (s) => s.link);
  const meeting = cached?.recording_finish_requested && !row?.recording_finish_requested ? cached : row ?? cached;
  const local = getNativeBridge()?.localRecording;
  const plan = recordingSources(local ? null : meeting, { id: f.recordingSourceSid ?? f.recordingSid, backup: !!f.backupOf, paused: f.paused }, link);
  const targets = JSON.stringify([sid, f.recordingSourceSid, plan.scope, ...plan.affected.map((source) => source.id).sort()]);
  const [ask, setAsk] = useState<string | null>(null);
  useEffect(() => { if (!f.isRecording) setAsk(null); }, [f.isRecording]);
  const saved = useStore(noteStore, () => recordingAuthorModel());
  const send = useSend(null, saved);
  if (plan.requested) return null;
  const finishesMeeting = plan.scope === "meeting" && link === "up";
  const confirmLabel = finishesMeeting ? send.label(send.noAi ? "마치고 녹취록 만들기" : "마치고 회의록 만들기") : "마치기";
  const detail = local ? "음성을 이 기기에만 저장합니다. 서버로 보내거나 회의록을 만들지 않습니다."
    : plan.scope === "backup" ? "이 기기의 예비 녹음을 마치고 보관합니다."
    : plan.scope === "device" ? "이 기기의 녹음을 마칩니다. 다른 기기의 상태는 연결되면 확인할 수 있습니다."
      : "이 회의의 녹음을 마칩니다.";
  return (
    <>
      <Button variant="primary" size="sm" className="rounded-full px-4 max-lg:h-11"
        disabled={f.recStopDisabled} title={f.recStopTitle || undefined}
        onClick={() => setAsk(targets)}
      >마치기</Button>
      <Sheet
        open={ask !== null && f.isRecording}
        onOpenChange={(open) => { if (!open) setAsk(null); }}
        title="녹음을 마칠까요?"
        description={detail}
        footer={<>
          <Button variant="secondary" autoFocus className="h-11 lg:h-8" onClick={() => setAsk(null)}>돌아가기</Button>
          <Button variant="primary" className="min-h-11 flex-1 lg:min-h-8" disabled={f.recStopDisabled || ask !== targets}
            onClick={() => { setAsk(null); void stopRecording(finishesMeeting); }}
          >{confirmLabel}</Button>
        </>}
      >
        {ask !== targets ? <p role="status" className="text-(length:--rm-size-control) text-fg-muted">마칠 녹음이 바뀌었습니다. 돌아가서 다시 확인해 주세요.</p> : null}
      </Sheet>
    </>
  );
}

interface Admission {
  request: string;
  token: string;
}

let admissionRequest = 0;

export function useNoteAdmission(sid: string, revision: string, enabled: boolean): string | null {
  const [admission, setAdmission] = useState<Admission | null>(null);
  const [request, setRequest] = useState<string | null>(null);
  useEffect(() => {
    if (!enabled) return;
    const next = String(++admissionRequest);
    setRequest(next);
    const unsubscribe = onLive((message) => {
      if (message.t === "closed") {
        setAdmission(null);
      } else if (message.t === "note.edit.admitted" && message.sid === sid && message.revision === revision
        && message.request === next && typeof message.admission === "string" && message.admission) {
        setAdmission({ request: next, token: message.admission });
      }
    });
    const sent = sendLive({ t: "note.edit.join", sid, revision, request: next });
    return () => {
      unsubscribe();
      if (sent) sendLive({ t: "note.edit.leave", sid, request: next });
    };
  }, [sid, revision, enabled]);
  return enabled && admission?.request === request ? admission.token : null;
}

export function RemoteFinishControl({ selected, visible }: { selected: Session; visible: boolean }) {
  const sid = selected.session_id;
  const { note_revision: revision = "" } = selected;
  const row = useStore(liveStore, (s) => s.sessions[sid]);
  const link = useStore(liveStore, (s) => s.link);
  const principal = useStore(liveStore, (s) => s.me?.id);
  const loaded = useStore(noteStore, (s) => s.mode === "meeting" && s.sid === sid && s.loaded && !s.inputsError);
  const subject = selected.recording_finish_requested && !row?.recording_finish_requested ? selected : row ?? selected;
  const marked = subject.recording_finish_requested;
  const plan = recordingSources(subject, null, link);
  const eligible = visible && loaded && !!principal && principal === subject.owner && link === "up"
    && (row?.note_revision == null || row.note_revision === revision)
    && plan.affected.length > 0 && subject.recording_source === "portal_recording" && !marked;
  const admission = useNoteAdmission(sid, revision, eligible);
  const [open, setOpen] = useState(false);
  const [targets, setTargets] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => { if (!admission) setOpen(false); }, [admission]);
  if (!eligible || !admission) return null;
  const currentTargets = plan.affected.map((source) => source.id).sort();
  const sameTargets = targets.length === currentTargets.length && targets.every((target, i) => target === currentTargets[i]);
  async function finish() {
    if (!admission || busy || !sameTargets) return;
    setBusy(true);
    setError("");
    try {
      await finishMeetingRecordings(sid, admission, targets);
      setOpen(false);
    } catch (err) {
      setError(errMsg(err));
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <Button variant="primary" size="sm" className="rounded-full px-4 max-lg:h-11"
        onClick={() => { setError(""); setTargets(currentTargets); setOpen(true); }}
      >마치기</Button>
      <Sheet
        open={open && !!admission}
        onOpenChange={(next) => { if (!busy) setOpen(next); }}
        title="녹음을 마칠까요?"
        description="이 회의의 녹음을 마칩니다. 연결이 끊긴 기기는 다시 연결되면 녹음을 마칩니다."
        footer={<>
          <Button variant="secondary" autoFocus className="h-11 lg:h-8" disabled={busy} onClick={() => setOpen(false)}>돌아가기</Button>
          <Button variant="primary" className="min-h-11 flex-1 lg:min-h-8" disabled={busy || !admission || !sameTargets} onClick={() => void finish()}>
            {busy ? "마치는 중…" : "마치기"}
          </Button>
        </>}
      >
        {!sameTargets ? <p role="status" className="text-(length:--rm-size-control) text-fg-muted">종료 대상이 바뀌었습니다. 돌아가서 다시 확인해 주세요.</p> : null}
        {error ? <p role="alert" className="mt-2 text-(length:--rm-size-control) text-danger">{error}</p> : null}
      </Sheet>
    </>
  );
}
