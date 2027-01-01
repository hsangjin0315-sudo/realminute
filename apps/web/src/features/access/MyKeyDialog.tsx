import { useEffect, useState, type FormEvent } from "react";
import { askConfirm } from "../../lib/confirm.ts";
import { toast } from "../../lib/toast.ts";
import { Button } from "../../ui/button.tsx";
import { Checkbox, Field, Input } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { deleteMyKey, readMyKey, saveMyKey, type MyKeyStatus } from "./my-key-api.ts";

export function MyKeyDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const [status, setStatus] = useState<MyKeyStatus | null>(null);
  const [key, setKey] = useState("");
  const [voice, setVoice] = useState(false);
  const [writes, setWrites] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open) return;
    setError("");
    setKey("");
    let alive = true;
    void readMyKey().then((reply) => {
      if (!alive) return;
      setStatus(reply);
      setVoice(reply.voice === true);
      setWrites(reply.writes !== false);
    }).catch((err: unknown) => {
      if (alive) setError(err instanceof Error ? err.message : "API 키 상태를 읽지 못했습니다.");
    });
    return () => { alive = false; };
  }, [open]);

  const handleSave = async (e: FormEvent) => {
    e.preventDefault();
    setError("");
    if (!key.trim() && !status?.stored) {
      setError("API 키를 입력하세요.");
      return;
    }
    setBusy(true);
    try {
      setStatus(await saveMyKey({ key, voice, writes }));
      setKey("");
      toast("개인 API 키를 저장했습니다.", "ok");
    } catch (err) {
      setError(err instanceof Error ? err.message : "API 키를 저장하지 못했습니다.");
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async () => {
    const ok = await askConfirm({
      title: "개인 API 키를 지울까요?",
      description: "이 계정의 키가 지워집니다. 공용 키가 켜져 있어도 이 계정의 요청에는 자동으로 쓰이지 않습니다.",
      confirmLabel: "키 지우기",
      danger: true,
    });
    if (!ok) return;
    setError("");
    setBusy(true);
    try {
      setStatus(await deleteMyKey());
      setKey("");
      setVoice(false);
      setWrites(true);
      toast("개인 API 키를 지웠습니다.", "ok");
    } catch (err) {
      setError(err instanceof Error ? err.message : "API 키를 지우지 못했습니다.");
    } finally {
      setBusy(false);
    }
  };

  const supported = status?.supported !== false;

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="내 AI 키"
      description="이 계정만 쓰는 Gemini API 키입니다. 이 PC에 로그인해 설정할 수 있습니다."
      footer={<Button variant="secondary" size="sm" className="min-h-11" onClick={() => onOpenChange(false)}>닫기</Button>}
    >
      <div className="flex flex-col gap-4">
        {status?.reason ? <p role="alert" className="text-(length:--rm-size-label) text-fg-muted">{status.reason}</p> : null}
        <div className="rounded-md border border-line bg-surface px-3 py-2.5 text-(length:--rm-size-label)">
          <span className="text-fg-muted">저장 상태 · </span>
          <span className="font-medium text-fg">{status ? (status.stored ? "저장됨" : "저장되지 않음") : "확인 중…"}</span>
        </div>
        <form onSubmit={(e) => void handleSave(e)} className="flex flex-col gap-3">
          <Field label="Gemini API 키" htmlFor="my-gemini-key" hint="입력한 키는 Google에 확인을 거친 뒤 이 PC의 내 계정에 보관합니다.">
            <Input
              id="my-gemini-key"
              type="password"
              autoComplete="off"
              className="min-h-11"
              placeholder={status?.stored ? "새 키로 바꾸려면 입력하세요" : "API 키를 입력하세요"}
              disabled={busy || !supported}
              value={key}
              onChange={(e) => setKey(e.target.value)}
            />
          </Field>
          <label className="flex min-h-11 items-center gap-2.5 text-(length:--rm-size-control) text-fg">
            <Checkbox checked={voice} disabled={busy || !supported}
              onChange={(e) => setVoice(e.target.checked)} />
            <span>내 키로 전사<span className="block text-(length:--rm-size-label) text-fg-muted">기본은 꺼짐. 켜면 이 계정의 음성이 Google로 보내집니다.</span></span>
          </label>
          <label className="flex min-h-11 items-center gap-2.5 text-(length:--rm-size-control) text-fg">
            <Checkbox checked={writes} disabled={busy || !supported}
              onChange={(e) => setWrites(e.target.checked)} />
            <span>내 키로 작성<span className="block text-(length:--rm-size-label) text-fg-muted">이 계정의 회의록 초안을 Google로 보냅니다.</span></span>
          </label>
          {error ? (
            <p role="alert" className="rounded-md border border-danger/30 bg-rec-soft px-3 py-2 text-(length:--rm-size-label) text-fg">
              {error}
            </p>
          ) : null}
          <div>
            <Button type="submit" variant="primary" className="min-h-11 w-full sm:w-auto" disabled={busy || !supported}>
              {busy ? "저장 중…" : "저장"}
            </Button>
          </div>
        </form>
        {status?.stored ? (
          <div className="border-t border-line pt-4 flex flex-col gap-2">
            <Button type="button" variant="danger" className="min-h-11 w-full border border-danger/30 sm:w-auto"
              disabled={busy} onClick={() => void handleDelete()}>
              내 키 지우기
            </Button>
          </div>
        ) : null}
      </div>
    </Dialog>
  );
}
