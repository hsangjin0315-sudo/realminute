// 소리 없는 녹음은 머리글 안내의 「메모만으로 작성」이, 녹음·준비 중인 회의와 휴지통 회의는 이 단추가 맡지 않는다.
import { useSend } from "../note/press.ts";
import { useEffect, useRef, useState } from "react";
import { FilePenLine } from "lucide-react";
import { useStore } from "../../lib/store.ts";
import { fmtKoDuration } from "../../lib/format.ts";
import { canFinalizeReceived } from "../../lib/policy.ts";
import { Button } from "../../ui/button.tsx";
import { Sheet } from "../../ui/sheet.tsx";
import { isSilentAudio } from "./audio-check.ts";
import { recordingFinishReady } from "../new/recording-finish.ts";
import { finalizeReceived, pastStore, retryDetail } from "./past-store.ts";
import type { Session } from "../../types.ts";

export type MinutesBasis = "wholeRecording" | "receivedBeforeLastAudioConfirmed" | "confirmedKeptOnly";

export function minutesBasis(s: Session | null | undefined): MinutesBasis | null {
  if (!s) return null;
  if (s.status === "deleted" || s.status_bucket === "deleted") return null;
  if (s.status === "preparing" || s.status === "recording" || s.metadata_damaged) return null;
  if (isSilentAudio(s)) return null;
  if (canFinalizeReceived(s)) return "receivedBeforeLastAudioConfirmed";
  if (!recordingFinishReady(s)) return null;
  const partial = !!s.recording_finish_unverified || (s.backup_sources ?? []).some((source) => source.recording_finish_unverified);
  return s.recording_finish_requested && partial ? "confirmedKeptOnly" : "wholeRecording";
}

export const RECEIVED_AUDIO_LABEL = "받은 음성으로 회의록 만들기";

export function useMeetingConfirm(sid: string, run: (sid: string) => Promise<unknown>) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const sidRef = useRef(sid);
  sidRef.current = sid;
  useEffect(() => { setConfirming(false); setBusy(false); }, [sid]);
  const go = async () => {
    setBusy(true);
    await run(sid);
    if (sidRef.current !== sid) return;
    setBusy(false);
    setConfirming(false);
  };
  return { confirming, busy, ask: () => setConfirming(true), cancel: () => setConfirming(false), go };
}

export function useReceivedConfirm(session: Session) {
  return {
    ...useMeetingConfirm(session.session_id, finalizeReceived),
    label: useSend(session.session_id, session.author_model).label,
    text: `지금까지 받은 ${fmtKoDuration(session.duration_seconds ?? 0)} 음성으로 회의록을 만듭니다. 아직 도착하지 않은 음성은 회의록에 들어가지 않습니다. 만들기 시작한 뒤에는 녹음한 기기가 남은 음성을 보내도 받지 않습니다.`,
  };
}

function ReceivedAudioMake({ session, size }: { session: Session; size: "sm" | "md" }) {
  const confirm = useReceivedConfirm(session);
  const send = useSend(session.session_id, session.author_model);
  return (
    <>
      <Button variant="primary" size={size} data-make-minutes onClick={confirm.ask}>
        <FilePenLine />{send.label(RECEIVED_AUDIO_LABEL)}
      </Button>
      <ReceivedConfirmSheet confirm={confirm} />
    </>
  );
}

export function ReceivedConfirmSheet({ confirm }: { confirm: ReturnType<typeof useReceivedConfirm> }) {
  return (
    <Sheet
      open={confirm.confirming}
      onOpenChange={(open) => { if (!open && !confirm.busy) confirm.cancel(); }}
      title="받은 음성으로 회의록을 만들까요?"
      description={confirm.text}
      footer={<>
        <Button variant="secondary" autoFocus className="h-11 lg:h-8" disabled={confirm.busy} onClick={confirm.cancel}>그대로 두기</Button>
        <Button variant="dangerSolid" className="min-h-11 flex-1 lg:min-h-8" disabled={confirm.busy} data-make-minutes onClick={() => void confirm.go()}>
          {confirm.busy ? "시작하는 중…" : confirm.label("받은 음성으로 만들기")}
        </Button>
      </>}
    />
  );
}

export function MakeMinutesButton({ session, failed, size = "md" }: { session: Session | null | undefined; failed: boolean; size?: "sm" | "md" }) {
  const { retrying } = useStore(pastStore);
  const basis = minutesBasis(session);
  const send = useSend(session?.session_id, session?.author_model);
  if (!session || !basis) return null;
  if (basis === "receivedBeforeLastAudioConfirmed") return <ReceivedAudioMake session={session} size={size} />;
  return (
    <Button variant="primary" size={size} className="max-sm:min-h-11 pointer-coarse:min-h-11" disabled={retrying} data-make-minutes onClick={() => void retryDetail()}>
      <FilePenLine />{send.label(send.noAi ? (basis === "confirmedKeptOnly" ? "받은 음성으로 녹취록 만들기" : "녹취록 만들기")
        : failed ? "다시 작성" : basis === "confirmedKeptOnly" ? RECEIVED_AUDIO_LABEL : "회의록 만들기")}
    </Button>
  );
}
