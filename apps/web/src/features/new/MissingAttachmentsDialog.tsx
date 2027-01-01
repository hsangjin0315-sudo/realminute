import { useStore } from "../../lib/store.ts";
import { missingAttachmentChoice } from "../../lib/attachment-submission.ts";
import { outsideLabel } from "../note/press.ts";
import { Dialog } from "../../ui/overlay.tsx";
import { Button } from "../../ui/button.tsx";

export function MissingAttachmentsDialog() {
  const { pending } = useStore(missingAttachmentChoice);
  return <Dialog open={!!pending} onOpenChange={(open) => { if (!open) pending?.choose(false); }}
    title="참고 파일이 빠져 있습니다"
    description="아래 파일은 삭제되었거나 읽을 수 없어 회의록 작성에서 제외됩니다. 빠진 파일을 제외하고 진행하시겠습니까?"
    footer={<>
      <Button variant="secondary" onClick={() => pending?.choose(false)}>돌아가기</Button>
      <Button variant="primary" onClick={() => pending?.choose(true)}>{outsideLabel("제외하고 강제 진행", pending?.sendsTo)}</Button>
    </>}>
    <ul className="list-disc pl-5 text-(length:--rm-size-control)">{pending?.files.map((f) => <li key={f.id}>{f.name}</li>)}</ul>
    <p className="mt-3 text-(length:--rm-size-control) text-fg-muted">나머지 첨부와 입력은 그대로 사용합니다. 돌아가면 파일을 다시 선택할 수 있습니다.</p>
  </Dialog>;
}
