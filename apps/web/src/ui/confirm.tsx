import { useState } from "react";
import { useStore } from "../lib/store.ts";
import { confirmStore } from "../lib/confirm.ts";
import { Button } from "./button.tsx";
import { Sheet } from "./sheet.tsx";

export function ConfirmHost() {
  const { ask } = useStore(confirmStore);
  const [checkedFor, setCheckedFor] = useState<object | null>(null);
  const checked = ask !== null && checkedFor === ask;
  const confirm = () => { ask?.check?.onConfirm(checked); ask?.resolve(true); };
  return (
    <Sheet
      open={ask !== null}
      onOpenChange={(open) => { if (!open) ask?.resolve(false); }}
      title={ask?.title ?? ""}
      description={<span className="block max-h-[50dvh] overflow-auto whitespace-pre-line">{ask?.description}
        {ask?.check && <label className="mt-3 flex min-h-11 items-center gap-2 lg:min-h-8">
          <input type="checkbox" checked={checked} onChange={(event) => setCheckedFor(event.currentTarget.checked ? ask : null)} />
          {ask.check.label}
        </label>}
      </span>}
      footer={<>
        <Button variant="secondary" autoFocus className="h-11 lg:h-8" onClick={() => ask?.resolve(false)}>{ask?.cancelLabel ?? "그대로 두기"}</Button>
        <Button variant={ask?.danger ? "dangerSolid" : "primary"} className="min-h-11 flex-1 lg:min-h-8" onClick={confirm}>{ask?.confirmLabel}</Button>
      </>}
    />
  );
}
