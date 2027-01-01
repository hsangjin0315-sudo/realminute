import { useStore } from "../../lib/store.ts";
import { shortRecordingChoice } from "../../lib/attachment-submission.ts";
import { noteStore } from "../note/note-store.ts";
import { pastStore } from "../past/past-store.ts";
import { useSend } from "../note/press.ts";
import { Button } from "../../ui/button.tsx";

export const SHORT_RECORDING_WARNING = "녹음이 매우 짧아 내용이 부족할 수 있습니다. 그래도 회의록을 만들까요?";

const focusInPlace = (button: HTMLButtonElement | null) => button?.focus({ preventScroll: true });

export function ShortRecordingActions({ onMake, onKeep, onDiscard, upload = false, dialog = false,
  keepLabel = dialog ? "돌아가기" : upload ? "나중에 만들기" : "녹음만 보관",
  discardLabel = upload ? "선택 취소" : "삭제",
}: {
  onMake: () => void;
  onKeep: () => void;
  onDiscard?: () => void;
  upload?: boolean;
  dialog?: boolean;
  keepLabel?: string;
  discardLabel?: string;
}) {
  const saved = useStore(noteStore, (n) => n.info.authorModel);
  const selected = useStore(pastStore, (p) => p.selected);
  const pending = useStore(shortRecordingChoice, (s) => s.pending);
  const meeting = dialog && pending?.sessionId && selected?.session_id === pending.sessionId ? selected : null;
  const send = useSend(meeting?.session_id, meeting ? meeting.author_model : saved);
  return <>
    <Button variant="primary" data-short-make className={dialog ? undefined : "h-11 flex-1 lg:h-8 lg:flex-none"} onClick={onMake}>
      {send.label(dialog ? "그래도 만들기" : send.noAi ? "녹취록 만들기" : "회의록 만들기")}
    </Button>
    <Button variant="secondary" className={dialog ? undefined : "h-11 flex-1 lg:h-8 lg:flex-none"}
      ref={!dialog && !upload ? focusInPlace : undefined} onClick={onKeep}>
      {keepLabel}
    </Button>
    {onDiscard ? <Button variant="danger" className="h-11 flex-1 lg:h-8 lg:flex-none" onClick={onDiscard}>
      {discardLabel}
    </Button> : null}
  </>;
}
