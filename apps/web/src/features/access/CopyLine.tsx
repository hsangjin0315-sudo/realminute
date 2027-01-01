import { useState } from "react";
import { Button } from "../../ui/button.tsx";
import { copyToClipboard } from "./accounts-api.ts";

export function CopyLine({ text, label, copy = "복사", copied = "복사함" }: {
  text: string; label: string; copy?: string; copied?: string;
}) {
  const [done, setDone] = useState(false);
  return (
    <div className="flex items-center gap-2">
      <code className="min-w-0 flex-1 rounded-md bg-hover px-2.5 py-2 font-mono break-all">{text}</code>
      <Button variant="secondary" className="h-11 lg:h-8" aria-label={label} onClick={() => void copyToClipboard(text).then(setDone)}>
        {done ? copied : copy}
      </Button>
    </div>
  );
}
