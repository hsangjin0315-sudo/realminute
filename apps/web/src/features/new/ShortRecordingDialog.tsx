import { useEffect } from "react";
import { useStore } from "../../lib/store.ts";
import { setShortConfirmUiAvailable, shortRecordingChoice } from "../../lib/attachment-submission.ts";
import { Dialog } from "../../ui/overlay.tsx";
import { flowStore } from "./flow-store.ts";
import { pastStore } from "../past/past-store.ts";
import { isInlineShortGate } from "./short-inline.ts";
import { SHORT_RECORDING_WARNING, ShortRecordingActions } from "./ShortRecordingActions.tsx";

export function ShortRecordingDialog({ inlineGateVisible }: { inlineGateVisible: boolean }) {
  const { pending } = useStore(shortRecordingChoice);
  const flow = useStore(flowStore);
  const { retrying } = useStore(pastStore);
  const inline = isInlineShortGate(inlineGateVisible, flow.mode, flow.shortOrigin,
    pending?.sessionId, flow.recordingSid, retrying);
  useEffect(() => {
    setShortConfirmUiAvailable(true);
    return () => setShortConfirmUiAvailable(false);
  }, []);
  return <Dialog open={!!pending && !inline} onOpenChange={(open) => { if (!open) pending?.choose(false); }}
    title="짧은 녹음 확인"
    description={SHORT_RECORDING_WARNING}
    footer={<ShortRecordingActions dialog onKeep={() => pending?.choose(false)} onMake={() => pending?.choose(true)} />}>
    <p className="text-(length:--rm-size-control) text-fg-muted">돌아가면 짧은 녹음과 입력은 보관됩니다. 목록에서 이 회의를 열어 나중에 다시 만들 수 있습니다.</p>
  </Dialog>;
}
