import { useState } from "react";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { Field, Select } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { closeHandover, handOver, handoverStore } from "./handover.ts";

export function HandoverDialog() {
  const { sid, accounts, busy, error } = useStore(handoverStore);
  const [chosen, setChosen] = useState({ sid: "", account: "" });
  const account = chosen.sid === sid ? chosen.account : "";
  return <Dialog open={!!sid} onOpenChange={(open) => { if (!open) closeHandover(); }}
    title="녹음을 맡길 계정"
    description="게스트 계정은 녹음한 회의를 볼 수 없습니다. 회의를 맡을 계정을 골라 주세요."
    footer={<Button variant="primary" disabled={busy} onClick={() => void handOver(account)}>확인</Button>}>
    <Field label="계정" htmlFor="handover-account">
      <Select id="handover-account" value={account} disabled={busy} onChange={(ev) => setChosen({ sid, account: ev.target.value })}>
        <option value="">관리자에게</option>
        {accounts.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
      </Select>
    </Field>
    {error ? <p role="alert" className="mt-3 text-(length:--rm-size-control) text-fg-muted">{error}</p> : null}
  </Dialog>;
}
