import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { askConfirm } from "../../lib/confirm.ts";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { DynamicMenu } from "../../ui/dynamic-menu.tsx";
import { Field, Input } from "../../ui/field.tsx";
import { Segmented } from "../../ui/segmented.tsx";
import { PaneState } from "../../ui/status.tsx";
import { flowStore } from "../new/flow-store.ts";
import { CopyLine } from "./CopyLine.tsx";
import {
  ADMIN_FIELDS, checkAccess, createAdmin, newRecoveryCode, openRemoteAccess,
  remoteAccessStore, restartApp, saveAddress, turnAccessOff, type AdminDraft,
} from "./remote-access.ts";

const touch = "h-11 lg:h-8";
const NO_DRAFT: AdminDraft = { email: "", name: "", password: "" };

export function RemoteAccessDialog({ open, onOpenChange, invite = false }: {
  open: boolean; onOpenChange: (open: boolean) => void; invite?: boolean;
}) {
  const { state, recoveryCode, resetCommand, busy, error, status } = useStore(remoteAccessStore);
  useEffect(() => { if (open) void openRemoteAccess(); }, [open]);
  return (
    <DynamicMenu
      open={open}
      onOpenChange={onOpenChange}
      title={invite ? "사람 초대" : "다른 기기 접속"}
      width={480}
      description={invite
        ? "초대하려면 먼저 관리자 계정을 만듭니다."
        : "휴대폰이나 다른 PC의 브라우저에서는 로그인이 기본 14일간 유지됩니다. 개인용 앱(공용 PC 설정 제외)은 로그인 만료 전에 완전히 종료하고 다시 실행하면 그때부터 400일로 연장됩니다. 숨긴 창만 다시 열면 연장되지 않습니다."}
      notice={error ? <PaneState kind="error">{error}</PaneState> : null}
      footer={<Button variant="secondary" className={`ml-auto ${touch}`} onClick={() => onOpenChange(false)}>닫기</Button>}
    >
      <div className="flex flex-col gap-5 px-2 text-(length:--rm-size-control) leading-relaxed">
        {status ? <p role="status" className="text-fg">{status}</p> : null}
        {recoveryCode ? <RecoveryCode code={recoveryCode} command={resetCommand} firstTime={!state?.accounts} /> : null}
        {!state ? (error ? null : <PaneState kind="loading">접속 상태를 확인하고 있습니다.</PaneState>) : (
          <>
            {recoveryCode && !state.accounts ? null : <AdminStep accounts={state.accounts} paired={state.paired_phones} busy={busy} />}
            <ConnectSteps enabled={state.accounts} url={state.public_url} command={state.command} busy={busy} />
          </>
        )}
      </div>
    </DynamicMenu>
  );
}

function Step({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-2">
      <h3 className="text-(length:--rm-size-body) font-semibold text-fg">{title}</h3>
      {children}
    </section>
  );
}

function RecoveryCode({ code, command, firstTime }: { code: string; command: string; firstTime: boolean }) {
  return (
    <Step title="복구 코드를 적어 두세요">
      <p className="text-fg-muted">
        관리자 비밀번호를 잊으면 이 PC의 로그인 화면에서 한 번 쓸 수 있습니다. 지금만 보여 주니 안전한 곳에 두세요.
        계정이 하나일 때만 이 코드로 비밀번호를 바꿉니다. 둘 이상이면 다른 사람을 관리자로 올리는 데만 씁니다.
      </p>
      <CopyLine text={code} label="복구 코드 복사" />
      {command ? (
        <>
          <p className="text-fg-muted">
            비밀번호는 이 PC의 명령으로도 다시 정할 수 있습니다. 앱을 완전히 끈 뒤 PowerShell에서 「이메일」을 계정의 이메일로 바꿔 실행하세요.
          </p>
          <CopyLine text={command} label="재설정 명령 복사" />
        </>
      ) : null}
      {firstTime ? (
        <>
          <p className="text-fg">로그인이 켜졌습니다. 앱을 다시 시작한 뒤 방금 만든 계정으로 로그인하세요.</p>
          <Button variant="primary" className="h-11 w-full" onClick={() => void restartApp()}>앱 다시 시작</Button>
        </>
      ) : null}
    </Step>
  );
}

function AdminStep({ accounts, paired, busy }: { accounts: boolean; paired: boolean; busy: boolean }) {
  const [draft, setDraft] = useState(NO_DRAFT);
  if (accounts) {
    return (
      <Step title="1. 관리자 계정">
        <p className="text-fg-muted">관리자 계정이 있습니다. 사람은 「접근 권한 관리」에서 초대합니다.</p>
        <Button variant="secondary" className={`${touch} self-start`} disabled={busy} onClick={() => void newRecoveryCode()}>복구 코드 새로 만들기</Button>
      </Step>
    );
  }
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const ok = await askConfirm({
      title: "계정 로그인을 켤까요?",
      description: "이제부터 이 PC에서도 로그인해야 회의가 보입니다. 로그인은 접속을 꺼도 남습니다."
        + (paired ? " 기존 휴대폰 연결이 끊깁니다. 보내지 않은 녹음이 있으면 먼저 보내세요." : ""),
      confirmLabel: "로그인 켜기",
    });
    if (ok) await createAdmin(draft, flowStore.get().isRecording);
  };
  return (
    <Step title="1. 관리자 계정 만들기">
      <form className="flex flex-col gap-3" onSubmit={(event) => void submit(event)}>
        {ADMIN_FIELDS.map((field) => (
          <Field key={field.key} label={field.label} htmlFor={`remote-admin-${field.key}`}>
            <Input
              id={`remote-admin-${field.key}`}
              type={field.type}
              autoComplete={field.autoComplete}
              minLength={field.key === "password" ? 12 : undefined}
              required
              className="min-h-11"
              value={draft[field.key]}
              onChange={(event) => setDraft({ ...draft, [field.key]: event.target.value })}
            />
          </Field>
        ))}
        {paired ? <p className="text-fg-muted">기존 휴대폰은 자동으로 등록되지 않습니다. 앱을 다시 시작하고 로그인한 뒤 「휴대폰 연결」에서 새 QR 코드를 찍으세요.</p> : null}
        <Button type="submit" variant="primary" className="h-11 w-full" disabled={busy}>관리자 만들기</Button>
      </form>
    </Step>
  );
}

function ConnectSteps({ enabled, url, command, busy }: { enabled: boolean; url: string; command: string; busy: boolean }) {
  const [method, setMethod] = useState<"tailscale" | "vpn">("tailscale");
  const [typed, setAddress] = useState<string | null>(null);
  const address = typed ?? url;
  const off = !enabled || busy;
  return (
    <fieldset disabled={!enabled} className="flex min-w-0 flex-col gap-5 disabled:opacity-50">
      <Step title="2. 연결 방식">
        <Segmented
          label="연결 방식"
          value={method}
          onChange={setMethod}
          options={[{ value: "tailscale", label: "Tailscale" }, { value: "vpn", label: "회사 VPN" }]}
        />
        <p className="text-fg-muted">
          {method === "tailscale"
            ? "이 PC와 휴대폰에 Tailscale을 설치하고 같은 계정으로 로그인한 뒤, Tailscale 관리 화면에서 HTTPS 인증서를 켭니다. 무료 Personal 요금제는 6명까지이며 비상업용입니다. 회사는 유료 요금제나 기존 VPN을 쓰세요. HTTPS를 켜면 이 PC의 이름이 공개 인증서 기록에 남으니, 이름에 회사나 사람 이름이 있으면 먼저 바꾸세요."
            : "VPN만으로는 휴대폰에서 녹음할 수 없습니다. 회사 IT에 이 PC에 둘 HTTPS 프록시와 인증서를 요청하세요."}
        </p>
      </Step>
      <Step title="3. 접속 주소 저장">
        <form
          className="flex gap-2"
          onSubmit={(event) => { event.preventDefault(); void saveAddress(address); }}
        >
          <Input
            aria-label="접속 주소"
            placeholder="https://my-pc.tail1234.ts.net"
            inputMode="url"
            required
            className="min-h-11 flex-1"
            value={address}
            onChange={(event) => setAddress(event.target.value)}
          />
          <Button type="submit" variant="primary" className="h-11" disabled={off}>저장</Button>
        </form>
      </Step>
      <Step title="4. 이 PC에서 연결하기">
        {method === "tailscale" ? (
          <>
            <p className="text-fg-muted">명령 프롬프트나 PowerShell에 붙여 넣어 실행합니다. 앱이 대신 실행하지 않습니다.</p>
            <CopyLine text={command} label="명령 복사" />
          </>
        ) : (
          <p className="text-fg-muted">
            프록시는 이 PC에서 돌고, 받은 주소(Host)를 그대로 넘기고, X-Forwarded-Proto: https를 붙이고, WebSocket을 넘겨야 합니다.
            넘길 곳은 {command.split(" ").at(-1)}입니다.
          </p>
        )}
      </Step>
      <Step title="5. 연결 확인">
        <div className="flex flex-wrap gap-2">
          <Button variant="secondary" className={touch} disabled={off || !url} onClick={() => void checkAccess()}>연결 확인</Button>
          {url ? (
            <>
              <Button variant="secondary" className={touch} disabled={off} onClick={() => void turnAccessOff()}>웹 접속 끄기</Button>
              <Button variant="secondary" className={touch} disabled={off} onClick={() => void restartApp()}>앱 다시 시작</Button>
            </>
          ) : null}
        </div>
        <p className="text-fg-muted">이 PC가 절전이거나 Windows에서 로그아웃하면 다른 기기에서 접속할 수 없습니다.</p>
      </Step>
      <p className="text-fg-muted">외부 로그인(회사 계정, Google 계정)은 개발중입니다.</p>
    </fieldset>
  );
}
