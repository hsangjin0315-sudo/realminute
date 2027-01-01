import { useEffect, useRef, useState } from "react";
import { ApiError } from "../../lib/api.ts";
import { askConfirm } from "../../lib/confirm.ts";
import { config } from "../../lib/config.ts";
import { useStore } from "../../lib/store.ts";
import { toast } from "../../lib/toast.ts";
import { Button } from "../../ui/button.tsx";
import { Field, Input, Select } from "../../ui/field.tsx";
import { Dialog } from "../../ui/overlay.tsx";
import { Badge, PaneState } from "../../ui/status.tsx";
import {
  accessStore,
  changeMeetingGrant,
  changeMeetingShare,
  createDialogBusyGate,
  formatAccessError,
  grantKind,
  grantSubject,
  isRecorderOfPreparedMeeting,
  isSelf,
  loadMeetingAccess,
  managerId,
  roleChoicesFor,
  roleLabel,
  SHARE_DAYS,
  shareDay,
  validateGrantRole,
  type AccessGrant,
  type AccessKind,
  type AccessRole,
  type PreparedBy,
  type ShareDays,
} from "./access-store.ts";
import { accountHint, personName } from "./access-labels.ts";
import { copyToClipboard } from "./accounts-api.ts";
import { ambiguousIds, loadManagedProjects, NAMELESS, type Person } from "./projects-api.ts";

const TYPE_ID = "type-id";

function ListenBox({ name, checked, disabled, onChange }: {
  name?: string;
  checked: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <label className="flex min-h-11 w-full items-center gap-2 text-(length:--rm-size-control)">
      <input
        type="checkbox"
        className="size-4 accent-brand"
        aria-label={name}
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
      />
      녹음 듣기 허용
    </label>
  );
}

function DaysSelect({ id, label, value, disabled, onChange }: {
  id?: string;
  label?: string;
  value: ShareDays | null;
  disabled?: boolean;
  onChange: (days: ShareDays | null) => void;
}) {
  return (
    <Select
      id={id}
      aria-label={label}
      className="w-32"
      value={value ?? ""}
      disabled={disabled}
      onChange={(e) => onChange(SHARE_DAYS.find((d) => d === Number(e.target.value)) ?? null)}
    >
      <option value="">기간 고르기</option>
      {SHARE_DAYS.map((d) => <option key={d} value={d}>{`${d}일`}</option>)}
    </Select>
  );
}

export function AccessDialog({
  open,
  onOpenChange,
  sessionId,
  title,
  currentVersion,
  onChanged,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sessionId: string;
  title?: string;
  currentVersion?: number;
  onChanged?: () => void;
}) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [forbidden, setForbidden] = useState(false);
  const [owner, setOwner] = useState<string | null>(null);
  const [ownerName, setOwnerName] = useState<string | null>(null);
  const [preparedBy, setPreparedBy] = useState<PreparedBy | null>(null);
  const [me, setMe] = useState<string | null>(null);
  const [grants, setGrants] = useState<AccessGrant[]>([]);
  const [isPrivate, setPrivate] = useState(false);
  const [subject, setSubject] = useState("");
  const [role, setRole] = useState<AccessRole>("outside");
  const [days, setDays] = useState<ShareDays | null>(null);
  const [renewDays, setRenewDays] = useState<Record<string, ShareDays>>({});
  const [listen, setListen] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [status, setStatus] = useState("");
  const gate = useRef(createDialogBusyGate());
  const [people, setPeople] = useState<Person[] | null>(null);
  const [typing, setTyping] = useState(false);
  const developer = config.developer;
  const isAdmin = useStore(accessStore, (a) => a.isAdmin);
  const ambiguous: ReadonlySet<string> = people ? ambiguousIds(people) : new Set();
  const picking = people !== null && !typing;
  const nameOf = (grant: AccessGrant) => {
    const id = grantSubject(grant);
    if (grantKind(grant) === "group") return id;
    const name = grant.name || people?.find((p) => p.id === id)?.name;
    const shown = personName(id, name, developer);
    const twin = name && name !== NAMELESS
      && (ambiguous.has(id) || grants.some((g) => g.user !== id && g.name === name));
    return twin ? `${shown} (${accountHint(id)})` : shown;
  };

  useEffect(() => {
    if (!open || developer) return;
    let live = true;
    void loadManagedProjects().then((data) => { if (live) setPeople(data.people); }, () => {});
    return () => { live = false; };
  }, [open, developer]);

  const reload = async () => {
    const loadSeq = gate.current.startLoad();
    setLoading(true);
    setError("");
    setForbidden(false);
    setStatus("");
    try {
      const data = await loadMeetingAccess(sessionId);
      if (!gate.current.isLoadCurrent(loadSeq)) return;
      setOwner(data.owner);
      setOwnerName(data.owner_name);
      setPreparedBy(data.prepared_by);
      setMe(data.me);
      setGrants(data.grants);
      setPrivate(data.private);
    } catch (err) {
      if (!gate.current.isLoadCurrent(loadSeq)) return;
      if (err instanceof ApiError && err.status === 403) {
        setForbidden(true);
        setError("이 회의의 관리자(준비한 사람, 준비 없이 녹음한 경우 녹음한 사람)나 조직 관리자만 접근 권한을 관리할 수 있습니다.");
      } else {
        setError(formatAccessError(err, "접근 권한을 불러오지 못했습니다."));
      }
    } finally {
      if (gate.current.isLoadCurrent(loadSeq)) setLoading(false);
    }
  };

  useEffect(() => {
    if (!open || !sessionId) return;
    setBusyKey(null);
    void reload();
    return () => {
      gate.current.reset();
      setBusyKey(null);
    };
  }, [open, sessionId]);

  const applyGrant = async (targetKind: AccessKind, targetSubject: string, targetRole: AccessRole | null,
    targetListen = false) => {
    const cleaned = targetSubject.trim();
    if (!cleaned) {
      setStatus(picking ? "사람을 고르세요." : "계정 ID를 입력하세요.");
      return;
    }
    const roleErr = validateGrantRole(targetKind, cleaned, targetRole, owner, preparedBy);
    if (roleErr) {
      setStatus(roleErr);
      return;
    }
    const key = `${targetKind}:${cleaned}`;
    const openSeq = gate.current.startOpen();
    setBusyKey(key);
    setStatus("");
    setError("");
    try {
      const next = await changeMeetingGrant(sessionId, targetKind, cleaned, targetRole, undefined, targetListen);
      if (!gate.current.isOpenCurrent(openSeq) || !next) return;
      setGrants(next);
      if (targetRole !== null && key === `user:${subject.trim()}`) {
        setSubject("");
        setListen(false);
      }
      setStatus(targetRole === null ? "권한을 삭제했습니다." : "권한을 저장했습니다.");
      onChanged?.();
    } catch (err) {
      if (!gate.current.isOpenCurrent(openSeq)) return;
      setStatus(formatAccessError(err, "권한을 저장하지 못했습니다."));
    } finally {
      if (gate.current.isOpenCurrent(openSeq)) setBusyKey(null);
    }
  };

  const applyShare = async (user: string, label: string, chosen: ShareDays | null) => {
    const cleaned = user.trim();
    if (!cleaned) {
      setStatus(picking ? "사람을 고르세요." : "계정 ID를 입력하세요.");
      return;
    }
    if (chosen !== null && currentVersion === undefined) return;
    if (chosen !== null) {
      const end = shareDay(new Date(Date.now() + chosen * 86_400_000));
      const ok = await askConfirm({
        title: "회의록을 공유할까요?",
        description: `${label}에게 ${currentVersion}판 회의록을 ${end}까지 보여 줍니다. 원본 녹음·녹취·첨부는 보이지 않습니다. 상대는 로그인한 뒤 메뉴의 「공유받은 회의록」에서 봅니다.`,
        confirmLabel: "공유",
      });
      if (!ok) return;
    }
    const openSeq = gate.current.startOpen();
    setBusyKey(`user:${cleaned}`);
    setStatus("");
    setError("");
    try {
      const next = await changeMeetingShare(sessionId, cleaned,
        chosen === null || currentVersion === undefined ? null : { days: chosen, version: currentVersion });
      if (!gate.current.isOpenCurrent(openSeq) || !next) return;
      setGrants(next);
      if (chosen !== null && cleaned === subject.trim()) {
        setSubject("");
        setDays(null);
      }
      setStatus(chosen === null ? "공유를 중지했습니다." : "회의록을 공유했습니다.");
      onChanged?.();
    } catch (err) {
      if (!gate.current.isOpenCurrent(openSeq)) return;
      setStatus(formatAccessError(err, "공유를 저장하지 못했습니다."));
    } finally {
      if (gate.current.isOpenCurrent(openSeq)) setBusyKey(null);
    }
  };

  const confirmStop = async (grant: AccessGrant) => {
    const ok = await askConfirm({
      title: "공유를 중지할까요?",
      description: `${nameOf(grant)}에게 더 이상 이 회의록이 보이지 않습니다. 바로 적용됩니다.`,
      confirmLabel: "공유 중지",
      danger: true,
    });
    if (ok) await applyShare(grantSubject(grant), nameOf(grant), null);
  };

  const confirmRevoke = async (grant: AccessGrant) => {
    const targetKind = grantKind(grant);
    const targetSubject = grantSubject(grant);
    const label = targetKind === "group" ? `그룹 ${targetSubject}` : nameOf(grant);
    const ok = await askConfirm({
      title: "권한을 삭제할까요?",
      description: `${label}의 이 회의 접근 권한을 삭제합니다. 바로 적용됩니다.`,
      confirmLabel: "권한 삭제",
      danger: true,
    });
    if (!ok) return;
    await applyGrant(targetKind, targetSubject, null);
  };

  const currentManagerId = managerId(owner, preparedBy);
  const hasSeparatePreparer = Boolean(preparedBy?.id && owner && preparedBy.id !== owner);
  const recorderGrant = hasSeparatePreparer
    ? grants.find((g) => grantKind(g) === "user" && grantSubject(g) === owner)
    : undefined;
  const addIsRecorder = isRecorderOfPreparedMeeting("user", subject, owner, preparedBy);
  const canShare = currentVersion !== undefined && !isPrivate;
  const adminSelf = (id: string) => isAdmin && isSelf(me, id.trim());
  const addRoleChoices: AccessRole[] = addIsRecorder
    ? ["editor"]
    : [...(canShare ? ["outside" as const] : []), "editor", ...(adminSelf(subject) ? ["viewer" as const] : [])];
  const effectiveAddRole: AccessRole = addRoleChoices.includes(role) ? role : addRoleChoices[0];
  const managerText = preparedBy?.id
    ? personName(preparedBy.id, preparedBy.name, developer)
    : owner ? personName(owner, ownerName, developer) : "지정되지 않음";

  const description = [title, developer ? sessionId : "", "권한 변경은 기록에 남습니다."].filter(Boolean).join(" · ");

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="접근 권한"
      description={description}
      footer={<Button variant="secondary" size="sm" onClick={() => onOpenChange(false)}>닫기</Button>}
    >
      <div className="flex flex-col gap-4">
        <p className="text-(length:--rm-size-label) leading-relaxed text-fg-muted">
          프로젝트 구성원은 회의를 보고 편집합니다. 프로젝트 밖 사람에게는 회의록만 기한을 두고 보여 줄 수 있습니다.
          차단한 사람은 볼 수 없습니다. 관리자도 권한을 추가해야 내용을 볼 수 있습니다.
        </p>

        {loading ? (
          <PaneState kind="loading">접근 권한을 불러오는 중입니다.</PaneState>
        ) : error ? (
          <PaneState
            kind="error"
            onRetry={forbidden ? undefined : () => void reload()}
          >
            {error}
          </PaneState>
        ) : (
          <>
            <dl className="grid grid-cols-[104px_1fr] gap-x-3 gap-y-1.5 text-(length:--rm-size-control)">
              <dt className="text-fg-muted">관리하는 사람</dt>
              <dd className="flex flex-wrap items-center gap-1.5 wrap-anywhere">
                <span>{managerText}</span>
                {isSelf(me, currentManagerId) ? <Badge tone="brand">나</Badge> : null}
              </dd>
              {hasSeparatePreparer && owner ? (
                <>
                  <dt className="text-fg-muted">녹음한 사람</dt>
                  <dd className="flex flex-wrap items-center gap-1.5 wrap-anywhere">
                    <span>{personName(owner, ownerName, developer)}</span>
                    {isSelf(me, owner) ? <Badge tone="brand">나</Badge> : null}
                    {recorderGrant?.role === "none" ? (
                      <Badge tone="neutral">차단됨</Badge>
                    ) : (
                      <Button
                        variant="danger"
                        size="sm"
                        disabled={busyKey === `user:${owner}`}
                        onClick={() => void confirmRevoke({ user: owner, role: "editor", name: personName(owner, ownerName, developer) })}
                      >
                        권한 삭제
                      </Button>
                    )}
                  </dd>
                </>
              ) : null}
              {me ? (
                <>
                  <dt className="text-fg-muted">내 계정 ID</dt>
                  <dd className="flex flex-wrap items-center gap-1.5">
                    {developer ? <span className="font-mono text-(length:--rm-size-label) wrap-anywhere">{me}</span> : null}
                    <Button variant="secondary" size="sm" onClick={() => void copyToClipboard(me).then((ok) =>
                      toast(ok ? "계정 ID를 복사했습니다." : "복사하지 못했습니다.", ok ? "ok" : "warn"))}>
                      ID 복사
                    </Button>
                  </dd>
                </>
              ) : null}
            </dl>

            <div className="flex flex-col gap-2">
              <h3 className="text-(length:--rm-size-label) font-medium text-fg-muted">권한이 있는 사람·그룹</h3>
              {grants.some((g) => g.ineffective) ? (
                <p className="text-(length:--rm-size-label) leading-snug text-fg-muted">
                  예전 열람·편집 권한은 프로젝트 밖 사람에게 더는 적용되지 않습니다. 그 권한을 삭제한 뒤 다시 공유해 주세요.
                </p>
              ) : null}
              {grants.length === 0 ? (
                <PaneState kind="empty">따로 추가한 권한이 없습니다.</PaneState>
              ) : (
                <ul className="flex flex-col divide-y divide-line rounded-md border border-line bg-surface">
                  {grants.map((grant) => {
                    const gKind = grantKind(grant);
                    const gSubject = grantSubject(grant);
                    const key = `${gKind}:${gSubject}`;
                    const busy = busyKey === key;
                    return (
                      <li key={key} className="flex flex-wrap items-center gap-2 px-3 py-2">
                        <Badge tone="neutral">{gKind === "group" ? "그룹" : "사용자"}</Badge>
                        <span className="min-w-0 flex-1 text-(length:--rm-size-control) wrap-anywhere">
                          {nameOf(grant)}
                        </span>
                        {gKind === "user" && isSelf(me, gSubject) ? <Badge tone="brand">나</Badge> : null}
                        {grant.role === "outside" ? (
                          <>
                            <Badge tone="brand">{`${grant.version}판 · ${shareDay(grant.until ?? "")}까지`}</Badge>
                            <div className="flex w-full flex-wrap items-center justify-end gap-2">
                              {canShare ? (
                                <>
                                  <DaysSelect
                                    label={`${nameOf(grant)} 공유 기간`}
                                    value={renewDays[gSubject] ?? null}
                                    disabled={busy}
                                    onChange={(next) => setRenewDays(({ [gSubject]: _, ...rest }) =>
                                      next === null ? rest : { ...rest, [gSubject]: next })}
                                  />
                                  <Button
                                    variant="secondary"
                                    size="sm"
                                    disabled={busy || !renewDays[gSubject]}
                                    onClick={() => void applyShare(gSubject, nameOf(grant), renewDays[gSubject] ?? null)}
                                  >
                                    현재 회의록으로 갱신
                                  </Button>
                                </>
                              ) : null}
                              <Button variant="danger" size="sm" disabled={busy} onClick={() => void confirmStop(grant)}>
                                공유 중지
                              </Button>
                            </div>
                          </>
                        ) : (
                          <>
                            {gKind === "user" ? (
                              <Select
                                aria-label={`${nameOf(grant)} 권한`}
                                value={grant.role}
                                disabled={busy}
                                className="w-28"
                                onChange={(e) => void applyGrant(gKind, gSubject, e.target.value as AccessRole)}
                              >
                                {grant.role === "none" ? <option value="none">차단됨</option> : null}
                                {grant.role === "viewer" && !adminSelf(gSubject) ? <option value="viewer">열람</option> : null}
                                {(adminSelf(gSubject) ? roleChoicesFor(gKind, gSubject, owner, preparedBy) : ["editor" as const]).map((choice) => (
                                  <option key={choice} value={choice}>{roleLabel(choice)}</option>
                                ))}
                              </Select>
                            ) : (
                              <span className="text-(length:--rm-size-label) text-fg-muted">{roleLabel(grant.role)}</span>
                            )}
                            <Button
                              variant="danger"
                              size="sm"
                              disabled={busy || grant.role === "none"}
                              onClick={() => void confirmRevoke(grant)}
                            >
                              권한 삭제
                            </Button>
                            {grant.role === "viewer" && gKind === "user" && adminSelf(gSubject) ? (
                              <ListenBox
                                name={`${nameOf(grant)} 녹음 듣기 허용`}
                                checked={grant.listen === true}
                                disabled={busy}
                                onChange={(next) => void applyGrant(gKind, gSubject, "viewer", next)}
                              />
                            ) : null}
                          </>
                        )}
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>

            <form
              className="flex flex-col gap-3 rounded-md border border-line bg-surface p-3"
              onSubmit={(e) => {
                e.preventDefault();
                if (effectiveAddRole === "outside") {
                  const picked = people?.find((p) => p.id === subject);
                  void applyShare(subject, personName(subject, picked?.name, developer), days);
                } else void applyGrant("user", subject, effectiveAddRole, listen);
              }}
            >
              <span className="text-(length:--rm-size-label) font-medium text-fg-muted">권한 추가</span>
              {isPrivate ? (
                <p className="text-(length:--rm-size-label) leading-snug text-fg-muted">
                  비공개 회의의 회의록은 공유할 수 없습니다. 회의 정보에서 프로젝트를 고른 뒤 공유해 주세요.
                </p>
              ) : null}
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-[minmax(0,1fr)_144px]">
                <Field
                  label={picking ? "사람" : "계정 ID"}
                  htmlFor="access-subject"
                  hint={addIsRecorder
                    ? "준비한 회의의 녹음한 사람은 편집 또는 권한 삭제만 할 수 있습니다."
                    : !picking
                      ? "메일 주소가 아닙니다. 상대가 이 창의 「ID 복사」로 보낸 값을 붙여 넣으세요."
                      : undefined}
                >
                  {picking ? (
                    <Select
                      id="access-subject"
                      value={subject}
                      onChange={(e) => {
                        const next = e.target.value;
                        setTyping(next === TYPE_ID);
                        setSubject(next === TYPE_ID ? "" : next);
                      }}
                    >
                      <option value="">사람 고르기</option>
                      {people?.map((p) => (
                        <option key={p.id} value={p.id} disabled={ambiguous.has(p.id)}>
                          {ambiguous.has(p.id) ? `${personName(p.id, p.name, developer)} - ID로 입력` : p.name}
                        </option>
                      ))}
                      <option value={TYPE_ID}>계정 ID 직접 입력</option>
                    </Select>
                  ) : (
                    <Input
                      id="access-subject"
                      value={subject}
                      maxLength={200}
                      autoComplete="off"
                      placeholder="계정 ID"
                      onChange={(e) => setSubject(e.target.value)}
                    />
                  )}
                </Field>
                <Field label="권한" htmlFor="access-role">
                  <Select
                    id="access-role"
                    value={effectiveAddRole}
                    onChange={(e) => setRole(e.target.value as AccessRole)}
                  >
                    {addRoleChoices.map((choice) => (
                      <option key={choice} value={choice}>{roleLabel(choice)}</option>
                    ))}
                  </Select>
                </Field>
              </div>
              {effectiveAddRole === "viewer" ? <ListenBox checked={listen} onChange={setListen} /> : null}
              {effectiveAddRole === "outside" ? (
                <Field label="공유 기간" htmlFor="access-days">
                  <DaysSelect id="access-days" value={days} onChange={setDays} />
                </Field>
              ) : null}
              <div className="flex items-center justify-end gap-2">
                {typing && people ? (
                  <Button type="button" variant="ghost" size="sm" onClick={() => { setTyping(false); setSubject(""); }}>
                    목록에서 고르기
                  </Button>
                ) : null}
                {me && !isSelf(me, subject.trim()) ? (
                  <Button
                    type="button"
                    variant="secondary"
                    size="sm"
                    onClick={() => {
                      setTyping(people !== null && !people.some((p) => p.id === me));
                      setSubject(me);
                    }}
                  >
                    나를 선택
                  </Button>
                ) : null}
                <Button
                  type="submit"
                  variant="primary"
                  size="sm"
                  disabled={!subject.trim() || busyKey !== null || (effectiveAddRole === "outside" && days === null)}
                >
                  {effectiveAddRole === "outside" ? "공유" : "권한 추가"}
                </Button>
              </div>
            </form>
          </>
        )}

        {status ? <p role="status" className="text-(length:--rm-size-label) leading-snug text-fg-muted">{status}</p> : null}
      </div>
    </Dialog>
  );
}
