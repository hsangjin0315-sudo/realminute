import { Trash2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { getNativeBridge } from "../../lib/native-bridge.ts";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { Sheet } from "../../ui/sheet.tsx";
import { isDeviceView, type NoteView } from "../note/device.ts";
import { TRASH_RESTORE_HINT } from "../past/trash-copy.ts";
import { flowStore, type SystemAudioFeedback } from "./flow-store.ts";
import { InputButton } from "./RecorderDock.tsx";
import { MicSheet, useMics } from "./MicPicker.tsx";
import { cancelRecording, startRecording } from "./flow.ts";
import { useDevice } from "./device-hooks.ts";
import { DeviceFinishControl } from "./RecordingFinishControls.tsx";
import { useTrashPurgePolicy } from "./rec-setup.ts";

export function RecordingSlot({ view }: { view: NoteView }) {
  const d = useDevice();
  if (!isDeviceView(d, view) || d.at === "none" || d.phase !== "recording") return null;
  return <DeviceFinishControl />;
}

export function RecordingCancelButton() {
  if (useStore(flowStore).discardBlocked) return null;
  return (
    <Button variant="ghost" size="sm" className="shrink-0 text-danger max-sm:px-2"
      aria-label="녹음 취소" title="녹음 취소" onClick={() => flowStore.set({ cancelAsk: true })}
    ><Trash2 aria-hidden /><span className="max-sm:sr-only">녹음 취소</span></Button>
  );
}

function SystemAudioRecovery({ fault }: { fault: Extract<SystemAudioFeedback, { kind: "fault" }> }) {
  const f = useStore(flowStore);
  const [open, setOpen] = useState(false);
  const [opener, setOpener] = useState<HTMLElement | null>(null);
  const mics = useMics(open);
  if (mics.current.input.kind !== "system") return null;
  return (
    <div className="sticky bottom-0 z-10 flex justify-end px-5 pb-3 sm:px-8">
      <InputButton alert expanded={open} onClick={(el) => {
        if (open) { setOpen(false); return; }
        setOpener(el);
        setOpen(true);
      }} />
      <MicSheet
        open={open}
        onOpenChange={setOpen}
        opener={opener}
        recording={null}
        mics={mics}
        feedback={fault}
        shortGate={f.mode === "short-gate"}
        retryDisabled={f.recStartDisabled}
        onShareAgain={() => void startRecording(fault.alongWith, { kind: "system" })}
      />
    </div>
  );
}

export function DockOutcome({ view, dock }: { view: NoteView; dock: boolean }) {
  const f = useStore(flowStore);
  if (dock || view.kind !== "meeting") return null;
  const fault = f.systemAudioFeedback;
  const faultHere = fault?.kind === "fault"
    && (f.recordingSid === view.sid || fault.alongWith === view.sid);
  return (
    <>
      {faultHere ? <SystemAudioRecovery fault={fault} /> : null}
    </>
  );
}

export function CancelRecordingSheet() {
  const f = useStore(flowStore);
  const backup = !!f.backupOf;
  const open = f.cancelAsk && f.isRecording && !f.discardBlocked;
  const local = getNativeBridge()?.localRecording;
  const automaticPurge = useTrashPurgePolicy(open && !backup && !local);
  const close = () => flowStore.set({ cancelAsk: false });
  const wasRecording = useRef(f.isRecording);
  useEffect(() => {
    if (wasRecording.current && !f.isRecording && f.cancelAsk) close();
    wasRecording.current = f.isRecording;
  }, [f.isRecording, f.cancelAsk]);
  return (
    <Sheet
      open={open}
      onOpenChange={(next) => { if (!next) close(); }}
      title={backup ? "예비 녹음을 취소할까요?" : "녹음을 취소할까요?"}
      description={local
        ? "이 기기에서 지금 녹음한 음성을 삭제합니다. 삭제한 음성은 복원할 수 없습니다."
        : backup
        ? "이 기기의 예비 녹음만 버립니다. 그 회의의 녹음은 그대로 계속됩니다."
        : automaticPurge
          ? "녹음을 멈추고 이 회의를 휴지통으로 옮깁니다. 30일 안에 복원할 수 있습니다."
          : `녹음을 멈추고 이 회의를 휴지통으로 옮깁니다. ${TRASH_RESTORE_HINT}`}
      footer={<>
        <Button variant="secondary" autoFocus className="h-11 flex-1 lg:h-8 lg:flex-none" onClick={close}>계속 녹음</Button>
        <Button variant="dangerSolid" className="h-11 flex-1 lg:h-8 lg:flex-none" onClick={() => { close(); void cancelRecording(); }}>
          {backup ? "예비 녹음 취소" : "녹음 취소"}
        </Button>
      </>}
    />
  );
}
