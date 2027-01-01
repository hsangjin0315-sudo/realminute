import { TextInput } from "@astryxdesign/core/TextInput";
import { needsTemporaryId } from "../../lib/offline-shell.ts";
import { useStore } from "../../lib/store.ts";
import { temporaryAccount } from "./device-notices.ts";

export function TemporaryIdField() {
  const id = useStore(temporaryAccount, (s) => s.id);
  if (!needsTemporaryId()) return null;
  return (
    <div className="astryx-workspace min-w-0 basis-48">
      <TextInput label="아이디" value={id} onChange={(v) => temporaryAccount.set({ id: v })} placeholder="임시 녹음할 아이디" />
    </div>
  );
}
