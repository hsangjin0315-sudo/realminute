import { useEffect, useRef, useState } from "react";
import { errMsg } from "../../lib/api.ts";
import { config } from "../../lib/config.ts";
import { useStore } from "../../lib/store.ts";
import { toast } from "../../lib/toast.ts";
import { Button } from "../../ui/button.tsx";
import { Field, Input, Select } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { Badge, PaneState } from "../../ui/status.tsx";
import { openFirstRun } from "../onboarding/first-run.ts";
import { loadAuthorChoices, optionsStore, saveChoiceSettings, type ChoiceSetting, type ChoiceSettings } from "./options.ts";

const CHECK = "flex min-h-11 cursor-pointer items-center gap-2 lg:min-h-8";

export function ChoiceSettingsDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const saved = useStore(optionsStore, (o) => o.authorListing?.settings);
  const [edited, setEdited] = useState<ChoiceSettings | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const visitGen = useRef(0);
  useEffect(() => {
    visitGen.current += 1;
    if (!open) return;
    setBusy(false);
    setEdited(null);
    setError("");
    void loadAuthorChoices();
  }, [open]);
  const draft = edited ?? saved;
  if (!draft) return null;

  const change = (id: string, patch: Partial<ChoiceSetting>) =>
    setEdited({ ...draft, items: draft.items.map((item) => (item.id === id ? { ...item, ...patch } : item)) });
  const selectable = draft.items.filter((item) => item.on && (item.connected || (item.url && item.model)));
  const save = async () => {
    const openedGen = visitGen.current;
    setBusy(true);
    setError("");
    try {
      await saveChoiceSettings(draft);
      if (openedGen !== visitGen.current) return;
      toast("작성 AI 설정을 저장했습니다.");
      onOpenChange(false);
    } catch (err) {
      if (openedGen !== visitGen.current) return;
      setError(errMsg(err));
    }
    if (openedGen === visitGen.current) setBusy(false);
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="작성 AI 관리"
      description="회의마다 고를 수 있는 작성 AI와 기본값, 목록에 보이는 이름을 정합니다. 「외부 전송」 표시는 앱이 붙입니다."
      footer={(
        <>
          <Button variant="secondary" size="sm" onClick={() => onOpenChange(false)}>취소</Button>
          <Button variant="primary" size="sm" disabled={busy || !draft.readable} onClick={() => void save()}>저장</Button>
        </>
      )}
    >
      <div className="flex flex-col gap-4 text-(length:--rm-size-control)">
        {error ? <PaneState kind="error">{error}</PaneState> : null}
        {draft.readable ? null : (
          <PaneState kind="error">설정 파일을 읽지 못해 작성 AI를 불러오지 못했습니다. 회의 제목과 날짜를 운영자에게 알려 주세요.</PaneState>
        )}
        <Field label="기본값" htmlFor="choice-default">
          <Select id="choice-default" value={draft.default} onChange={(e) => setEdited({ ...draft, default: e.target.value })}>
            {selectable.some((item) => item.id === draft.default) ? null : <option value={draft.default}>다시 골라 주세요</option>}
            {selectable.map((item) => <option key={item.id} value={item.id}>{item.alias.trim() || item.builtin}</option>)}
          </Select>
        </Field>
        {draft.items.length ? null : <p className="text-fg-muted">연결한 작성 AI가 없습니다.</p>}
        {draft.items.map((item) => (
          <section key={item.id} aria-label={item.builtin} className="flex flex-col gap-2 rounded-md border border-line p-3">
            <div className="flex items-center justify-between gap-2">
              <h3 className="font-semibold">{item.builtin}</h3>
              <Badge tone={item.connected ? "brand" : "neutral"}>{item.connected ? "연결됨" : "연결 안 됨"}</Badge>
            </div>
            <label className={CHECK}>
              <input type="checkbox" checked={item.on} onChange={(e) => change(item.id, { on: e.target.checked })} />
              목록에 보이기
            </label>
            <Field label="목록에 보일 이름" htmlFor={`choice-alias-${item.id}`}>
              <Input id={`choice-alias-${item.id}`} maxLength={40} placeholder={item.builtin} value={item.alias}
                onChange={(e) => change(item.id, { alias: e.target.value })} />
            </Field>
            {item.excerpts === undefined ? null : (
              <label className={CHECK}>
                <input type="checkbox" checked={item.excerpts} onChange={(e) => change(item.id, { excerpts: e.target.checked })} />
                사내 자료 발췌문을 보낼 수 있음
              </label>
            )}
            {item.url === undefined ? null : (
              <>
                <Field label="로컬 AI 주소" htmlFor="choice-local-url" hint="서버 컴퓨터에서 켠 Ollama나 llama.cpp 서버의 주소입니다. 예: http://127.0.0.1:11434">
                  <Input id="choice-local-url" maxLength={200} value={item.url} onChange={(e) => change(item.id, { url: e.target.value })} />
                </Field>
                <Field label="모델 이름" htmlFor="choice-local-model">
                  <Input id="choice-local-model" maxLength={200} value={item.model ?? ""} onChange={(e) => change(item.id, { model: e.target.value })} />
                </Field>
              </>
            )}
            {!item.connected && item.id === "gemini" ? <p className="text-fg-muted">서버에 GEMINI_API_KEY를 설정하면 연결됩니다.</p> : null}
          </section>
        ))}
        {draft.personal && config.onboarding ? (
          <Button variant="secondary" className="h-11" onClick={() => { onOpenChange(false); void openFirstRun(); }}>첫 설정에서 AI 연결 바꾸기</Button>
        ) : null}
      </div>
    </Dialog>
  );
}
