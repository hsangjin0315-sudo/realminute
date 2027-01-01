import { useStore } from "../lib/store.ts";
import { referenceConsentChoice } from "../lib/reference-consent.ts";
import { Dialog } from "./overlay.tsx";
import { Button } from "./button.tsx";

export function ReferenceConsentHost() {
  const { pending } = useStore(referenceConsentChoice);
  return (
    <Dialog
      open={pending !== null}
      onOpenChange={(open) => {
        if (!open) pending?.choose({ kind: "cancel" });
      }}
      title="사내 자료를 AI에 보낼까요?"
      description="작성·검토 AI가 사내 자료를 읽습니다. 문서 전체가 보내질 수 있습니다."
      footer={
        <>
          <Button
            variant="ghost"
            onClick={() => pending?.choose({ kind: "decide", decision: "without", places: pending.places })}
          >
            자료 없이 만들기
          </Button>
          <Button
            variant="secondary"
            onClick={() => pending?.choose({ kind: "decide", decision: "always", places: pending.places })}
          >
            보내고 다시 묻지 않기
          </Button>
          <Button
            variant="primary"
            autoFocus
            onClick={() => pending?.choose({ kind: "decide", decision: "once", places: pending.places })}
          >
            보내기
          </Button>
        </>
      }
    >
      <p className="text-(length:--rm-size-control) text-fg-muted">
        보내는 곳: {pending?.places.join(", ")}
      </p>
    </Dialog>
  );
}
