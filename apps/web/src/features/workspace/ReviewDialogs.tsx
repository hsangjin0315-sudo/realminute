// 머리글의 「⋯」 메뉴 항목이 여는 대화상자들. 메뉴 밖(형제)에 그려야 메뉴가 닫혀도 화면이 잠기지 않는다.
import { useSend } from "../note/press.ts";
import { useEffect, useState } from "react";
import { AudioLines } from "lucide-react";
import { normalizeSpeechLanguage } from "../../lib/speech-languages.ts";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { SpeechLanguagePicker } from "../../ui/SpeechLanguagePicker.tsx";
import { pastStore, retryDetail } from "../past/past-store.ts";
import { outboundNote, firstRunStore } from "../onboarding/first-run.ts";
import { closeDialog, useReviewUi } from "./review-ui.ts";

/** 다시 전사: 녹음을 고른 대화 언어로 처음부터 다시 읽고 새 판본을 만든다. */
function RetranscribeDialog({ open }: { open: boolean }) {
  const { selected, retrying } = useStore(pastStore);
  const outbound = useStore(firstRunStore, outboundNote);
  const saved = normalizeSpeechLanguage(selected?.speech_language);
  const send = useSend(selected?.session_id, selected?.author_model);
  const [lang, setLang] = useState(saved);
  useEffect(() => { if (open) setLang(saved); }, [open, saved, selected?.session_id]);
  return (
    <Dialog
      open={open}
      onOpenChange={(o) => { if (!o) closeDialog(); }}
      title="다시 전사"
      description="새 판본을 만듭니다. 이전 판본은 남습니다."
      footer={(<>
        <Button variant="ghost" onClick={closeDialog}>취소</Button>
        <Button
          variant="primary"
          disabled={retrying}
          onClick={() => { void retryDetail({ speechLanguage: lang, retranscribe: true }); closeDialog(); }}
        >
          <AudioLines />{send.label("다시 전사")}
        </Button>
      </>)}
    >
      <div className="flex flex-col gap-1 text-(length:--rm-size-control)">
        <label id="past-speech-lang-label" onClick={() => document.getElementById("past-speech-lang")?.click()} className="cursor-pointer text-fg-muted">대화 언어</label>
        <SpeechLanguagePicker id="past-speech-lang" labelledBy="past-speech-lang-label" value={lang} onChange={setLang} disabled={retrying} />
        {lang !== saved ? <p className="mt-1 text-fg-faint">다시 전사해야 바뀐 언어가 적용됩니다.</p> : null}
        {outbound ? <p className="mt-1 font-medium text-fg">{outbound}</p> : null}
      </div>
    </Dialog>
  );
}

export function ReviewDialogs() {
  const { dialog } = useReviewUi();
  return <RetranscribeDialog open={dialog === "retranscribe"} />;
}
