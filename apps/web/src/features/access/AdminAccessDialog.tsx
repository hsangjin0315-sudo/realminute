import { useEffect, useRef, useState } from "react";
import { getJSON } from "../../lib/api.ts";
import { cn } from "../../lib/cn.ts";
import { Button } from "../../ui/button.tsx";
import { Field, Input } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { Segmented } from "../../ui/segmented.tsx";
import { Badge, PaneState } from "../../ui/status.tsx";
import { config } from "../../lib/config.ts";
import { AccessDialog } from "./AccessDialog.tsx";
import { AdminAccountsTab } from "./AdminAccountsTab.tsx";
import { UnassignedTab } from "./UnassignedTab.tsx";
import { auditLine, meetingLine, personName, type AccessNames } from "./access-labels.ts";
import { loadAccountUsers } from "./accounts-api.ts";
import { loadManagedProjects } from "./projects-api.ts";
import {
  currentUtcMonth,
  formatAccessError,
  formatAuditResult,
  formatTimestamp,
  isSelf,
  isValidMonth,
  loadAdminMeetings,
  loadAuditLog,
  managerId,
  type AdminMeetingRow,
  type AuditEvent,
} from "./access-store.ts";

type AdminTab = "meetings" | "unassigned" | "audit" | "accounts";

function resultTone(result?: string): "brand" | "danger" | "warn" | "neutral" {
  if (result === "allowed") return "brand";
  if (result === "denied") return "danger";
  if (result === "failed") return "warn";
  return "neutral";
}

const LIST = "flex flex-col divide-y divide-line rounded-md border border-line bg-surface text-(length:--rm-size-control)";
const MUTED = "text-(length:--rm-size-label) text-fg-muted";

async function loadNames(rows: AdminMeetingRow[], developer: boolean): Promise<AccessNames> {
  const [readable, projects, users] = await Promise.all([
    getJSON<{ sessions?: Array<{ session_id: string; title?: string; meeting_date?: string }> }>("/api/meetings/sessions")
      .then((data) => data.sessions ?? []).catch(() => []),
    loadManagedProjects().catch(() => null),
    config.localAuth ? loadAccountUsers().catch(() => []) : [],
  ]);
  const date = (iso: string | null) => (iso ? formatTimestamp(iso).slice(0, 10) : "");
  const created = new Map(rows.map((row) => [row.session_id, date(row.created_at)]));
  return {
    readable: new Map(readable.map((s) => [s.session_id, { title: s.title ?? "", date: s.meeting_date || created.get(s.session_id) || "" }])),
    allRows: new Map(rows.map((row) => [row.session_id, {
      date: date(row.created_at),
      recorder: personName(row.owner, row.owner_name, developer),
    }])),
    people: new Map(users.map((u) => [u.id, u.name])),
    projects: new Map(projects?.projects.map((p) => [p.id, p.label]) ?? []),
  };
}

const NO_NAMES: AccessNames = { readable: new Map(), allRows: new Map(), people: new Map(), projects: new Map() };

export function AdminAccessDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const [tab, setTab] = useState<AdminTab>("meetings");
  const [meetings, setMeetings] = useState<AdminMeetingRow[]>([]);
  const [me, setMe] = useState<string | null>(null);
  const [meetingsLoading, setMeetingsLoading] = useState(false);
  const [meetingsError, setMeetingsError] = useState("");
  const [month, setMonth] = useState(() => currentUtcMonth());
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [truncated, setTruncated] = useState(false);
  const [auditLoading, setAuditLoading] = useState(false);
  const [auditError, setAuditError] = useState("");
  const [targetSid, setTargetSid] = useState<string | null>(null);
  const [names, setNames] = useState<AccessNames>(NO_NAMES);
  const developer = config.developer;
  const reqSeq = useRef(0);

  const fetchMeetings = async () => {
    const seq = ++reqSeq.current;
    setMeetingsLoading(true);
    setMeetingsError("");
    try {
      const data = await loadAdminMeetings();
      const nextNames = await loadNames(data.meetings, developer);
      if (seq !== reqSeq.current) return;
      setNames(nextNames);
      setMe(data.me);
      setMeetings(data.meetings);
    } catch (err) {
      if (seq !== reqSeq.current) return;
      setMeetingsError(formatAccessError(err, "회의 목록을 불러오지 못했습니다."));
    } finally {
      if (seq === reqSeq.current) setMeetingsLoading(false);
    }
  };

  const fetchAudit = async (targetMonth: string) => {
    if (!isValidMonth(targetMonth)) {
      setAuditError("조회할 달을 YYYY-MM 형식으로 입력하세요.");
      return;
    }
    const seq = ++reqSeq.current;
    setAuditLoading(true);
    setAuditError("");
    try {
      const data = await loadAuditLog(targetMonth);
      const rows = await loadAdminMeetings();
      const nextNames = await loadNames(rows.meetings, developer);
      if (seq !== reqSeq.current) return;
      setNames(nextNames);
      setEvents(data.events);
      setTruncated(data.truncated);
    } catch (err) {
      if (seq !== reqSeq.current) return;
      setAuditError(formatAccessError(err, "권한 사용 기록을 불러오지 못했습니다."));
    } finally {
      if (seq === reqSeq.current) setAuditLoading(false);
    }
  };

  useEffect(() => {
    if (!open || tab === "accounts" || tab === "unassigned") return;
    if (tab === "meetings") void fetchMeetings();
    else void fetchAudit(month);
    return () => {
      reqSeq.current += 1;
    };
  }, [open, tab, month]);

  return (
    <>
      <Dialog
        open={open}
        onOpenChange={onOpenChange}
        wide
        title="접근 권한 관리"
        description="회의 내용은 접근 권한이 부여된 인원만 볼 수 있습니다. 관리자도 이 규칙에 포함됩니다. 권한 변경과 승인은 기록에 남습니다."
        footer={<Button variant="secondary" size="sm" onClick={() => onOpenChange(false)}>닫기</Button>}
      >
        <div className="flex flex-col gap-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Segmented
              label="관리 화면 전환"
              value={tab}
              onChange={(v) => setTab(v)}
              options={[
                { value: "meetings", label: "회의 권한" },
                { value: "unassigned", label: "주인 미지정 녹음" },
                { value: "audit", label: "권한 사용 기록" },
                ...(config.localAuth ? [{ value: "accounts" as const, label: "계정·초대" }] : []),
              ]}
            />
            {tab === "audit" ? (
              <div className="flex items-end gap-2">
                <Field label="조회 월 (UTC)" htmlFor="audit-month">
                  <Input
                    id="audit-month"
                    type="month"
                    value={month}
                    onChange={(e) => setMonth(e.target.value)}
                  />
                </Field>
                <Button variant="secondary" size="sm" onClick={() => void fetchAudit(month)}>
                  새로고침
                </Button>
              </div>
            ) : tab === "meetings" ? (
              <Button variant="secondary" size="sm" onClick={() => void fetchMeetings()}>
                새로고침
              </Button>
            ) : null}
          </div>

          {developer && me && tab !== "accounts" && tab !== "unassigned" ? (
            <p className={cn(MUTED, "wrap-anywhere")}>
              내 계정 ID: <span className="font-mono text-fg">{me}</span>
            </p>
          ) : null}

          {tab === "accounts" && config.localAuth ? (
            <AdminAccountsTab open={open} />
          ) : tab === "unassigned" ? (
            <UnassignedTab />
          ) : tab === "meetings" ? (
            meetingsLoading ? (
              <PaneState kind="loading">회의 목록을 불러오는 중입니다.</PaneState>
            ) : meetingsError ? (
              <PaneState kind="error" onRetry={() => void fetchMeetings()}>{meetingsError}</PaneState>
            ) : meetings.length === 0 ? (
              <PaneState kind="empty">등록된 회의가 없습니다.</PaneState>
            ) : (
              <ul className={LIST}>
                {meetings.map((row) => {
                  const rowManagerId = managerId(row.owner, row.prepared_by);
                  const manager = row.prepared_by?.id
                    ? personName(row.prepared_by.id, row.prepared_by.name, developer)
                    : personName(row.owner, row.owner_name, developer);
                  return (
                    <li key={row.session_id} className="flex flex-col gap-2 px-3 py-2.5 sm:flex-row sm:items-center sm:justify-between">
                      <div className="min-w-0 wrap-anywhere">
                        <p className="font-medium text-fg">{meetingLine(row.session_id, names)}</p>
                        <p className={MUTED}>
                          관리 {manager}{isSelf(me, rowManagerId) ? " (나)" : ""}
                          {" · "}녹음 {personName(row.owner, row.owner_name, developer)}{isSelf(me, row.owner) ? " (나)" : ""}
                        </p>
                        {developer ? <p className={cn(MUTED, "font-mono")}>{row.session_id}</p> : null}
                      </div>
                      <Button variant="secondary" size="sm" className="self-end sm:self-auto" onClick={() => setTargetSid(row.ref)}>
                        권한 관리
                      </Button>
                    </li>
                  );
                })}
              </ul>
            )
          ) : auditLoading ? (
            <PaneState kind="loading">권한 사용 기록을 불러오는 중입니다.</PaneState>
          ) : auditError ? (
            <PaneState kind="error" onRetry={() => void fetchAudit(month)}>{auditError}</PaneState>
          ) : events.length === 0 ? (
            <PaneState kind="empty">이 달의 권한 사용 기록이 없습니다.</PaneState>
          ) : (
            <div className="flex flex-col gap-2">
              {truncated ? <p className={MUTED}>최근 1,000건만 표시합니다.</p> : null}
              <ul className={LIST}>
                {[...events].reverse().map((event, idx) => {
                  const key = `${event.at ?? ""}-${event.actor ?? ""}-${idx}`;
                  if (event.unreadable) return <li key={key} className={cn("px-3 py-2", MUTED)}>읽을 수 없는 기록</li>;
                  const line = auditLine(event, names, developer);
                  return (
                    <li key={key} className="flex flex-col gap-0.5 px-3 py-2.5 wrap-anywhere">
                      <div className="flex items-start justify-between gap-2">
                        <p className="min-w-0 font-medium text-fg">{[line.action, ...line.detail].join(" · ")}</p>
                        <Badge tone={resultTone(event.result)}>{formatAuditResult(event.result)}</Badge>
                      </div>
                      {line.target ? <p className="text-fg">{line.target}</p> : null}
                      <p className={cn(MUTED, "tabular-nums")}>{line.who} · {formatTimestamp(event.at).slice(0, 16)}</p>
                      {line.ids ? <p className={cn(MUTED, "font-mono")}>{line.ids}</p> : null}
                    </li>
                  );
                })}
              </ul>
            </div>
          )}
        </div>
      </Dialog>

      {targetSid ? (
        <AccessDialog
          open={true}
          onOpenChange={(next) => { if (!next) setTargetSid(null); }}
          sessionId={targetSid}
          title={meetingLine(meetings.find((row) => row.ref === targetSid)?.session_id ?? targetSid, names)}
          onChanged={() => void fetchMeetings()}
        />
      ) : null}
    </>
  );
}
