import { pastStore } from "../past/past-store.ts";
import { useSend } from "../note/press.ts";
import { useEffect, useState } from "react";
import { useStore } from "../../lib/store.ts";
import { normalizeSpeechLanguage } from "../../lib/speech-languages.ts";
import { SpeechLanguagePicker } from "../../ui/SpeechLanguagePicker.tsx";
import { Button } from "../../ui/button.tsx";
import { NOTICE_CONTROL, NoticeCard } from "../past/NoticeCard.tsx";
import { wsOp, wsStore } from "./workspace-store.ts";

interface LowWindow { start_sec?: number; end_sec?: number; low?: boolean }

export function lowWindowText(check: unknown): string {
  const windows = (check as { windows?: LowWindow[] } | null | undefined)?.windows;
  if (!Array.isArray(windows)) return "";
  return windows
    .filter((w) => w?.low && Number.isFinite(Number(w.start_sec)) && Number.isFinite(Number(w.end_sec)))
    .slice(0, 4)
    .map((w) => `${Math.floor(Number(w.start_sec) / 60)}~${Math.floor(Number(w.end_sec) / 60)}분`)
    .join(", ");
}

export function TranscriptDecision() {
  const ws = useStore(wsStore());
  const op = wsOp();
  const selected = useStore(pastStore, (p) => p.selected);
  const send = useSend(ws.sid, selected?.session_id === ws.sid ? selected?.author_model : undefined);
  const saved = normalizeSpeechLanguage(ws.recovery?.speech_language);
  const [speechLanguage, setSpeechLanguage] = useState(saved);
  useEffect(() => { setSpeechLanguage(saved); }, [ws.sid, saved]);
  const unusable = ws.recovery?.transcript_check?.usable === false;
  const empty = lowWindowText(ws.recovery?.transcript_check);
  return (
    <NoticeCard
      tone="warn"
      label="전사 분량 확인"
      title="전사된 내용이 적어 회의록 작성을 멈췄습니다"
      desc={unusable
        ? `읽을 수 있는 말이 없어 이 녹취로는 작성할 수 없습니다. ${send.noAi ? "대화 언어를 바꿔 다시 전사해 보세요." : "대화 언어를 바꿔 다시 전사하거나 메모만으로 작성해 주세요."}`
        : "다른 언어가 섞인 회의라면 대화 언어를 바꿔 다시 전사해 보세요. 말이 실제로 적었던 회의라면 이 녹취로 작성할 수 있습니다."}
      detail={empty || ws.recoveryStatusError ? (
        <div className="mt-1 leading-snug">
          {empty ? <p className="text-fg-muted">{`${empty} 구간은 전사된 말이 거의 없습니다. 녹취에서 확인할 수 있습니다.`}</p> : null}
          {ws.recoveryStatusError ? (
            <p className="text-fg-muted">{ws.recoveryStatusMessage} <button type="button" className="cursor-pointer underline underline-offset-2 hover:text-fg" onClick={() => void op.refreshRecoveryStatus()}>다시 확인</button></p>
          ) : null}
        </div>
      ) : null}
      noMake
      actions={<>
        <span id="transcript-language-past-label" className="sr-only">대화 언어</span>
        <span className="w-36 max-w-full">
          <SpeechLanguagePicker id="transcript-language-past" labelledBy="transcript-language-past-label" value={speechLanguage} onChange={setSpeechLanguage} disabled={ws.transcriptBusy} />
        </span>
        <Button variant="primary" size="sm" className={NOTICE_CONTROL} disabled={ws.transcriptBusy}
          onClick={() => void op.onTranscriptDecision({ speechLanguage, retranscribe: true })}>{send.label("언어 바꿔 다시 전사")}</Button>
        {send.noAi ? null : <><Button variant="secondary" size="sm" className={NOTICE_CONTROL} disabled={ws.transcriptBusy || unusable}
          title="지금 전사된 녹취 그대로 회의록을 씁니다"
          onClick={() => void op.onTranscriptDecision({ acceptLow: true })}>{send.label("이 녹취로 작성", { voice: false })}</Button>
        <Button variant="secondary" size="sm" className={NOTICE_CONTROL} disabled={ws.transcriptBusy}
          title="전사 없이 메모·참석자·참고 자료만으로 회의록을 씁니다"
          onClick={() => void op.onTranscriptDecision({ memoOnly: true })}>{send.label("메모만으로 작성", { voice: false })}</Button></>}
      </>}
      quiet={(
        <Button variant="ghost" size="sm" className={NOTICE_CONTROL} disabled={ws.cancelBusy || ws.transcriptBusy}
          title="회의록 작성을 취소합니다. 나중에 다시 만들 수 있습니다"
          onClick={() => void op.onWorkspaceCancel()}>{ws.cancelBusy ? "취소하는 중…" : "작성 취소"}</Button>
      )}
    />
  );
}
