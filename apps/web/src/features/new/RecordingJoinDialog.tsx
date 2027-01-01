import { useStore } from "../../lib/store.ts";
import { activeBackup, backupReady, joinRowLabels, recordingJoinChoice } from "../../lib/recording-join.ts";
import { optionsStore } from "../note/options.ts";
import { outsideLabel } from "../note/press.ts";
import { Dialog } from "../../ui/overlay.tsx";
import { Button } from "../../ui/button.tsx";
export function RecordingJoinDialog() {
  const { pending } = useStore(recordingJoinChoice);
  const record = useStore(optionsStore, (s) => s.authorListing?.record);
  const labels = joinRowLabels(pending?.meetings ?? []);
  return <Dialog open={!!pending} onOpenChange={(open) => { if (!open) pending?.choose(null); }}
    title="녹음 중인 회의가 있습니다"
    description="진행 중인 회의에 메모로 참여하거나, 함께 녹음하거나, 별도 회의를 녹음할 수 있습니다."
    footer={<><Button variant="secondary" onClick={() => pending?.choose(null)}>돌아가기</Button>
      <Button variant="primary" onClick={() => pending?.choose("separate")}>{outsideLabel("별도 녹음 시작", record)}</Button></>}>
    <ul className="space-y-3">{pending?.meetings.map((m, i) => {
      const taken = activeBackup(m);
      const backupOpen = backupReady(m);
      return <li key={m.session_id} className="space-y-1.5">
        <p className="text-(length:--rm-size-body) font-medium text-fg">{labels[i]}</p>
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" onClick={() => pending?.choose(m.session_id)}>메모로 참여</Button>
          {backupOpen ? <Button variant="secondary" onClick={() => pending?.choose({ record: m.session_id })}>{outsideLabel("함께 녹음", record)}</Button> : null}
        </div>
        {taken ? <p className="text-(length:--rm-size-control) text-fg-muted">{`${taken.owner_name || "다른 기기"}님이 이미 함께 녹음하고 있습니다.`}</p> : null}
      </li>;
    })}</ul>
    <p className="mt-3 text-(length:--rm-size-control) text-fg-muted">메모로 참여하면 이 기기에서는 녹음하지 않습니다. 함께 녹음하면 이 기기의 녹음이 그 회의의 예비 녹음으로 붙고, 메모는 그 회의 노트에 씁니다. 기존 입력은 이 기기 노트에 보관됩니다.</p>
  </Dialog>;
}
