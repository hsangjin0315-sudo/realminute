import { useEffect, useRef, useState } from "react";
import { Button } from "../../ui/button.tsx";
import { Field, Textarea } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { Badge, PaneState } from "../../ui/status.tsx";
import {
  approvalStateMeta,
  createDialogBusyGate,
  decideApproval,
  formatAccessError,
  formatTimestamp,
  isApprovalChangedError,
  loadApproval,
  type ApprovalData,
  type ApprovalDecision,
} from "./access-store.ts";

export function ApprovalDialog({
  open,
  onOpenChange,
  sessionId,
  version,
  onDecided,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sessionId: string;
  version: number | "current";
  onDecided?: () => void;
}) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [data, setData] = useState<ApprovalData | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const gate = useRef(createDialogBusyGate());

  const reload = async () => {
    const loadSeq = gate.current.startLoad();
    setLoading(true);
    setError("");
    try {
      const found = await loadApproval(sessionId, version);
      if (!gate.current.isLoadCurrent(loadSeq)) return;
      setData(found);
    } catch (err) {
      if (!gate.current.isLoadCurrent(loadSeq)) return;
      setError(formatAccessError(err, "승인 상태를 불러오지 못했습니다."));
    } finally {
      if (gate.current.isLoadCurrent(loadSeq)) setLoading(false);
    }
  };

  useEffect(() => {
    if (!open || !sessionId) return;
    setBusy(false);
    setStatus("");
    setReason("");
    void reload();
    return () => {
      gate.current.reset();
      setBusy(false);
    };
  }, [open, sessionId, version]);

  const submit = async (decision: ApprovalDecision) => {
    if (!data) return;
    if (decision === "rejected" && !reason.trim()) {
      setStatus("반려할 때는 사유를 적어 주세요.");
      return;
    }
    const openSeq = gate.current.startOpen();
    setBusy(true);
    setStatus("");
    try {
      await decideApproval(sessionId, data.version, data.sha256, decision, reason);
      if (!gate.current.isOpenCurrent(openSeq)) return;
      setReason("");
      setStatus(decision === "approved" ? "이 판본을 승인했습니다." : "이 판본을 반려했습니다.");
      await reload();
      if (!gate.current.isOpenCurrent(openSeq)) return;
      onDecided?.();
    } catch (err) {
      if (!gate.current.isOpenCurrent(openSeq)) return;
      setStatus(formatAccessError(err, "승인 결과를 저장하지 못했습니다."));
      if (isApprovalChangedError(err)) {
        await reload();
      }
    } finally {
      if (gate.current.isOpenCurrent(openSeq)) setBusy(false);
    }
  };

  const meta = data ? approvalStateMeta(data.state) : null;

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="필수 승인"
      description="필수 승인 전에는 확정과 위키 반영만 막습니다. 권한이 있는 사람의 열람·내려받기·편집은 그대로입니다."
      footer={<Button variant="secondary" size="sm" onClick={() => onOpenChange(false)}>닫기</Button>}
    >
      <div className="flex flex-col gap-4">
        {loading ? (
          <PaneState kind="loading">승인 상태를 불러오는 중입니다.</PaneState>
        ) : error ? (
          <PaneState kind="error" onRetry={() => void reload()}>{error}</PaneState>
        ) : !data ? null : !data.required ? (
          <PaneState kind="empty">이 설치에서는 필수 승인이 켜져 있지 않습니다.</PaneState>
        ) : (
          <>
            <dl className="grid grid-cols-[88px_1fr] items-center gap-x-3 gap-y-2 text-(length:--rm-size-control)">
              <dt className="text-fg-muted">판본</dt>
              <dd className="tabular-nums">{`v${data.version}`}</dd>
              <dt className="text-fg-muted">상태</dt>
              <dd>{meta ? <Badge tone={meta.tone}>{meta.label}</Badge> : null}</dd>
              <dt className="text-fg-muted">본문 해시</dt>
              <dd className="font-mono text-(length:--rm-size-label) text-fg-muted">{data.sha256.slice(0, 12)}</dd>
            </dl>

            {data.can_decide ? (
              <div className="flex flex-col gap-3 rounded-md border border-line bg-surface p-3">
                <p className="text-(length:--rm-size-label) leading-snug text-fg-muted">
                  이 판본 내용을 확인한 뒤 승인하거나 사유를 적어 반려하세요. 본문이 바뀌면 다시 받아야 합니다.
                </p>
                <Field label="반려 사유 (반려 시 필수, 최대 500자)" htmlFor="approval-reason">
                  <Textarea
                    id="approval-reason"
                    maxLength={500}
                    value={reason}
                    placeholder="수정이 필요한 내용을 적어 주세요."
                    onChange={(e) => setReason(e.target.value)}
                  />
                </Field>
                <div className="flex justify-end gap-2">
                  <Button
                    variant="danger"
                    size="sm"
                    disabled={busy || !reason.trim()}
                    onClick={() => void submit("rejected")}
                  >
                    반려
                  </Button>
                  <Button
                    variant="primary"
                    size="sm"
                    disabled={busy}
                    onClick={() => void submit("approved")}
                  >
                    승인
                  </Button>
                </div>
              </div>
            ) : (
              <p className="rounded-md border border-line bg-surface px-3 py-2.5 text-(length:--rm-size-label) leading-relaxed text-fg-muted">
                승인 그룹에 속하고 이 회의의 작성(녹음·준비·수정)에 참여하지 않은 사람만 승인할 수 있습니다. 승인 담당자는
                이 프로젝트의 구성원이어야 합니다. 비공개 회의는 회의 정보에서 프로젝트를 고르면 담당자가 승인할 수 있습니다.
              </p>
            )}

            <div className="flex flex-col gap-2">
              <h3 className="text-(length:--rm-size-label) font-medium text-fg-muted">승인 기록</h3>
              {data.decisions.length === 0 ? (
                <PaneState kind="empty">아직 승인이나 반려 기록이 없습니다.</PaneState>
              ) : (
                <ul className="flex flex-col divide-y divide-line rounded-md border border-line bg-surface">
                  {[...data.decisions].reverse().map((item, idx) => {
                    const current = item.sha256 === data.sha256;
                    const itemMeta = approvalStateMeta(item.decision);
                    return (
                      <li key={`${item.at ?? ""}-${item.approver}-${idx}`} className="flex flex-col gap-1 px-3 py-2">
                        <div className="flex flex-wrap items-center gap-2">
                          <Badge tone={itemMeta.tone}>{itemMeta.label}</Badge>
                          <span className="text-(length:--rm-size-control) font-medium wrap-anywhere">{item.approver}</span>
                          {!current ? <Badge tone="neutral">이전 내용</Badge> : null}
                          {item.at ? (
                            <span className="ml-auto font-mono text-(length:--rm-size-small) text-fg-faint tabular-nums">
                              {formatTimestamp(item.at)}
                            </span>
                          ) : null}
                        </div>
                        {item.reason ? (
                          <p className="text-(length:--rm-size-label) leading-snug text-fg-muted">{item.reason}</p>
                        ) : null}
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
          </>
        )}

        {status ? <p role="status" className="text-(length:--rm-size-label) leading-snug text-fg-muted">{status}</p> : null}
      </div>
    </Dialog>
  );
}
