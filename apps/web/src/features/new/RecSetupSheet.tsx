import { CalendarDays, FolderOpen, Globe, MessagesSquare, Share2 } from "lucide-react";
import { has } from "../../lib/config.ts";
import { dateInZone, zoneLabel } from "../../lib/format.ts";
import { useStore } from "../../lib/store.ts";
import { useTick } from "../../lib/use-tick.ts";
import { Button } from "../../ui/button.tsx";
import { Input, PropRow, Select, Textarea } from "../../ui/field.tsx";
import { DynamicMenu } from "../../ui/dynamic-menu.tsx";
import { SpeechLanguagePicker } from "../../ui/SpeechLanguagePicker.tsx";
import { CompletionAlerts } from "./CompletionAlerts.tsx";
import { flowStore } from "./flow-store.ts";
import { AUDIENCE_OPTIONS, TZ_CHOICES, currentZone, onTzChange, recSetupStore, setRecSetup } from "./rec-setup.ts";

export function RecSetupSheet({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  return (
    <DynamicMenu
      open={open}
      onOpenChange={onOpenChange}
      title="녹음 설정"
      width={440}
      description="녹음할 때만 쓰는 설정입니다. 회의 제목·참석자·메모는 회의 노트에서 고칩니다."
      footer={<Button variant="secondary" className="h-11 flex-1 lg:h-8 lg:flex-none" onClick={() => onOpenChange(false)}>닫기</Button>}
    >
      <RecSetupBody active={open} />
    </DynamicMenu>
  );
}

export function RecSetupBody({ active = true }: { active?: boolean }) {
  const rec = useStore(recSetupStore);
  const f = useStore(flowStore);
  const now = useTick(active, 15000);
  const zone = currentZone();
  const today = dateInZone(now, zone);
  const tzValue = rec.tzMode === "manual" ? rec.tzManual : "auto";
  const showManualFirst = rec.tzMode === "manual" && rec.tzManual && !TZ_CHOICES.some(([z]) => z === rec.tzManual);
  return (
    <>
      <PropRow icon={<CalendarDays />} label="회의 날짜" htmlFor="rec-date">
        <Input quiet id="rec-date" type="date" className="w-auto" disabled={f.isRecording}
          value={f.meetingDate || today}
          onChange={(e) => flowStore.set({ meetingDate: e.target.value === today ? "" : e.target.value })} />
      </PropRow>
      <PropRow
        icon={<MessagesSquare />}
        label="대화 언어"
        labelId="rec-speech-lang-label"
        onLabelClick={() => document.getElementById("rec-speech-lang")?.click()}
      >
        <SpeechLanguagePicker
          id="rec-speech-lang"
          labelledBy="rec-speech-lang-label"
          value={rec.speechLanguage}
          onChange={(speechLanguage) => setRecSetup({ speechLanguage })}
        />
      </PropRow>
      <PropRow icon={<Share2 />} label="공유 대상" htmlFor="rec-audience">
        <Select quiet id="rec-audience" value={rec.audience} onChange={(e) => setRecSetup({ audience: e.target.value })}>
          {AUDIENCE_OPTIONS.map((a) => <option key={a.id} value={a.id}>{a.label}</option>)}
        </Select>
      </PropRow>
      <PropRow icon={<Globe />} label="시간대" htmlFor="rec-tz">
        <Select quiet id="rec-tz" value={tzValue} onChange={(e) => onTzChange(e.target.value)}>
          <option value="auto">{`자동 감지 · ${zoneLabel(rec.tzDetected)}`}</option>
          {showManualFirst ? <option value={rec.tzManual}>{zoneLabel(rec.tzManual)}</option> : null}
          {TZ_CHOICES.map(([z]) => <option key={z} value={z}>{zoneLabel(z)}</option>)}
        </Select>
      </PropRow>
      {!has("local-paths") ? null : (
        <PropRow icon={<FolderOpen />} label="로컬 경로" htmlFor="rec-extra-paths">
          <Textarea quiet id="rec-extra-paths" rows={2} placeholder={"\\\\공유폴더\\사전자료"}
            value={rec.extraPaths} onChange={(e) => setRecSetup({ extraPaths: e.target.value })} />
        </PropRow>
      )}
      <div className="mt-3"><CompletionAlerts /></div>
    </>
  );
}
