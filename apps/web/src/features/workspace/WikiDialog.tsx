// 위키 반영·회의록 확정 확인 대화상자(내부판 전용). 옛 화면의 openWikiDialog·onWikiConfirm을 옮겼다.
// 확정 모드(wikiDlgMode === "confirm")는 같은 항목을 보여 주고 확정 요청을 보낸다.
// 위키 기능을 못 쓰는 화면(WIKI_FEATURES)에서는 그리지 않는다.
import { useRef } from "react";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { Field, Input } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { wsOp, wsStore } from "./workspace-store.ts";

export function WikiDialog() {
  const s = useStore(wsStore());
  const op = wsOp();
  const opener = useRef<Element | null>(null);
  return (
    <Dialog
      open={s.wikiOpen}
      onOpenChange={(open) => op.setWikiOpen(open)}
      title={s.wikiDlgMode === "confirm" ? "이 판본을 최종본으로 확정할까요?" : "위키에 반영할까요?"}
      description={s.wikiHead}
      onOpenAutoFocus={() => { opener.current = document.activeElement; }}
      onCloseAutoFocus={(event) => {
        const from = opener.current;
        const usable = from instanceof HTMLElement && from !== document.body && from.isConnected && !from.matches(":disabled");
        const to = usable ? from : document.querySelector<HTMLElement>('[data-focus-fallback="meeting-more"]');
        if (!to) return;
        event.preventDefault();
        to.focus({ preventScroll: true });
      }}
      footer={
        <>
          <Button variant="secondary" size="sm" onClick={() => op.setWikiOpen(false)}>
            취소
          </Button>
          <Button variant="primary" size="sm" disabled={s.wikiConfirmBusy} onClick={() => void op.onWikiConfirm()}>
            {s.wikiDlgMode === "confirm" ? "확정" : "반영 요청"}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-4">
        {s.wikiDlgMode !== "confirm" || s.autoPublish ? <p className="text-(length:--rm-size-control)">위키에 반영하면 모두가 볼 수 있게 됩니다.</p> : null}
        <dl className="grid grid-cols-[112px_1fr] gap-x-3 gap-y-2 text-(length:--rm-size-control)">
          <dt className="text-fg-muted">판본</dt>
          <dd>{s.wikiPreview.version ? `판본 v${s.wikiPreview.version}` : "-"}</dd>
          <dt className="text-fg-muted">제목</dt>
          <dd>{s.wikiPreview.title ?? "-"}</dd>
          <dt className="text-fg-muted">원본 보관 위치</dt>
          <dd className="tabular-nums break-all">{s.wikiPreview.store_path ?? "-"}</dd>
        </dl>
        <Field label="회의 날짜" htmlFor="wiki-date">
          <Input
            id="wiki-date"
            type="date"
            value={s.wikiDate}
            onChange={(e) => op.setWikiDate(e.target.value)}
          />
        </Field>
        <Field label="사업 (비워 두면 운영회의)" htmlFor="wiki-project">
          <Input
            id="wiki-project"
            value={s.wikiProject}
            maxLength={200}
            autoComplete="off"
            placeholder="예: 메콩 수자원 역량강화"
            onChange={(e) => op.setWikiProject(e.target.value)}
          />
        </Field>
        {s.wikiDlgStatus ? <p role="status" className="text-(length:--rm-size-label) leading-snug text-fg-muted">{s.wikiDlgStatus}</p> : null}
      </div>
    </Dialog>
  );
}
