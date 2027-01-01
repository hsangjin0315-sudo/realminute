import { useEffect, useMemo, useRef } from "react";
import qrcode from "qrcode-generator";
import { askConfirm } from "../../lib/confirm.ts";
import { useStore } from "../../lib/store.ts";
import { Button } from "../../ui/button.tsx";
import { DynamicMenu } from "../../ui/dynamic-menu.tsx";
import { PaneState } from "../../ui/status.tsx";
import {
  closePhoneLink, openPhoneLink, phoneLinkStore, refreshPhoneLink, revokePhone, showPhoneQr, turnPhoneLinkOff,
  type PhoneDevice, type PhoneQr,
} from "./phone-link.ts";
import { outboundNote, firstRunStore } from "../onboarding/first-run.ts";

const POLL_MS = 2000;
const clock = new Intl.DateTimeFormat("ko-KR", { hour: "2-digit", minute: "2-digit" });
const day = new Intl.DateTimeFormat("ko-KR", { dateStyle: "medium", timeStyle: "short" });

export function PhoneLinkDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const { loaded, enabled, canDisable, devices, qr, notice, busy, error } = useStore(phoneLinkStore);
  const close = useRef<HTMLButtonElement>(null);
  const outbound = useStore(firstRunStore, outboundNote);
  useEffect(() => {
    if (!open) return;
    void openPhoneLink();
    return closePhoneLink;
  }, [open]);
  useEffect(() => {
    if (!qr) return;
    const timer = setInterval(() => void refreshPhoneLink(), POLL_MS);
    return () => clearInterval(timer);
  }, [qr]);
  const disconnect = async (button: HTMLButtonElement, phone?: { id: string; name: string }) => {
    const ok = await askConfirm(phone ? {
      title: `${phone.name}의 연결을 해제할까요?`,
      description: "이 휴대폰만 해제합니다. 보내지 않은 녹음이 있으면 먼저 보내세요. 다시 연결하려면 새 QR 코드를 찍어야 합니다.",
      confirmLabel: "연결 해제",
      danger: true,
    } : {
      title: "모든 휴대폰에서 녹음 받기를 중지할까요?",
      description: "모든 휴대폰의 접속이 끊기고 사용하지 않은 QR 코드가 만료됩니다. 등록은 유지됩니다. 다시 받으려면 「켜고 QR 코드 보기」를 누르세요.",
      confirmLabel: "전체 수신 끄기",
    });
    if (!button.isConnected) return;
    if (ok) await (phone ? revokePhone(phone.id) : turnPhoneLinkOff());
    (button.isConnected ? button : close.current)?.focus();
  };
  return (
    <DynamicMenu
      open={open}
      onOpenChange={onOpenChange}
      title="휴대폰 연결"
      width={440}
      description="휴대폰에서 녹음한 음성을 이 기기로 보낼 수 있게 연결합니다."
      footer={<>
        {loaded && enabled && canDisable ? (
          <Button variant="secondary" className="h-11" disabled={busy} onClick={(event) => void disconnect(event.currentTarget)}>전체 수신 끄기</Button>
        ) : null}
        <Button ref={close} variant="secondary" className="ml-auto h-11" onClick={() => onOpenChange(false)}>닫기</Button>
      </>}
    >
      {outbound ? <p className="px-2 pb-2 text-(length:--rm-size-control) font-medium text-fg">{outbound}</p> : null}
      {error ? <PaneState kind="error" className="px-2" onRetry={loaded ? undefined : () => void refreshPhoneLink()}>{error}</PaneState> : null}
      {busy || notice ? <p role="status" className="px-2 py-2 text-(length:--rm-size-control) text-fg">{busy ? "요청을 처리하고 있습니다." : notice}</p> : null}
      {!loaded ? (error ? null : <PaneState kind="loading" className="px-2">연결 상태를 확인하고 있습니다.</PaneState>) : (
        <div className="px-2 text-(length:--rm-size-control) leading-relaxed">
          <p role="status" className="py-1 font-medium text-fg">{enabled ? "휴대폰 수신이 켜져 있습니다." : "휴대폰 수신이 꺼져 있습니다."}</p>
          {qr ? <QrCode qr={qr} /> : (
            <>
              <p className="text-fg-muted">
                {enabled
                  ? "같은 네트워크에 있는 기기가 접속할 수 있습니다. 등록한 휴대폰만 녹음을 보낼 수 있습니다."
                  : "수신을 켜면 같은 네트워크에 있는 기기가 접속할 수 있습니다. 등록한 휴대폰은 다시 녹음을 보낼 수 있습니다."}
              </p>
              <p className="pt-2 text-fg-muted">Windows 방화벽 허용 창이 뜨면 「액세스 허용」을 누르세요. 카페처럼 여럿이 함께 쓰는 네트워크에서는 켜지 마세요.</p>
              <Button variant="primary" className="mt-3 h-11 w-full" disabled={busy} onClick={() => void showPhoneQr()}>
                {enabled ? "QR 코드 보기" : "켜고 QR 코드 보기"}
              </Button>
            </>
          )}
          {!canDisable ? <p className="pt-2 text-fg-muted">내 계정의 휴대폰만 한 대씩 해제할 수 있습니다. 마지막 휴대폰을 해제해도 전체 수신 설정은 바뀌지 않습니다.</p> : null}
          <DeviceList devices={devices} busy={busy} account={!canDisable} revoke={disconnect} />
        </div>
      )}
    </DynamicMenu>
  );
}

function QrCode({ qr }: { qr: PhoneQr }) {
  const { size, path } = useMemo(() => {
    const code = qrcode(0, "M");
    code.addData(qr.text);
    code.make();
    const count = code.getModuleCount();
    let d = "";
    for (let y = 0; y < count; y += 1) {
      for (let x = 0; x < count; x += 1) if (code.isDark(y, x)) d += `M${x + 4} ${y + 4}h1v1h-1z`;
    }
    return { size: count + 8, path: d };
  }, [qr.text]);
  return (
    <div className="flex flex-col items-center gap-2 py-1">
      <svg role="img" aria-label="휴대폰 연결 QR 코드" viewBox={`0 0 ${size} ${size}`} shapeRendering="crispEdges"
        className="aspect-square w-full max-w-64 rounded-lg bg-white">
        <path d={path} fill="#000" />
      </svg>
      <p className="text-center text-fg">휴대폰의 RealMinute 앱에서 이 QR 코드를 찍으세요.</p>
      <p className="text-center text-fg-muted">{`${clock.format(qr.expires * 1000)}까지 쓸 수 있습니다. 휴대폰은 이 기기와 같은 네트워크에 있어야 합니다.`}</p>
    </div>
  );
}

function DeviceList({ devices, busy, account, revoke }: {
  devices: PhoneDevice[];
  busy: boolean;
  account: boolean;
  revoke: (button: HTMLButtonElement, phone: { id: string; name: string }) => Promise<void>;
}) {
  const heading = account ? "내 계정에 등록한 휴대폰" : "등록한 휴대폰";
  return (
    <section aria-label={heading} className="mt-3 border-t border-line pt-2">
      <h3 className="py-1 text-(length:--rm-size-label) font-semibold text-fg-muted">{heading}</h3>
      {devices.length === 0 ? <p className="py-1 text-fg-muted">등록한 휴대폰이 없습니다. 연결하려면 휴대폰에서 QR 코드를 찍으세요.</p> : (
        <ul>
          {devices.map((device, index) => {
            const name = `휴대폰 ${index + 1}`;
            return (
              <li key={device.device_id} className="flex items-center gap-2 py-1">
                <span className="min-w-0 flex-1">
                  <span className="block text-fg">{name}</span>
                  <span className="block text-(length:--rm-size-label) text-fg-muted">{`${day.format(device.paired_at * 1000)} 연결`}</span>
                </span>
                <Button variant="secondary" className="h-11" aria-label={`${name} 연결 해제`} disabled={busy}
                  onClick={(event) => void revoke(event.currentTarget, { id: device.device_id, name })}>해제</Button>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
