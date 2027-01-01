// 「⋯」 더 보기 메뉴. 무겁고 드문 일을 이름 붙은 묶음으로 모은다. 항목이 대화상자를 열면 대화상자는 메뉴 밖(형제)에 그린다.
import { Ellipsis } from "lucide-react";
import type { ComponentProps, ReactNode } from "react";
import { cn } from "../lib/cn.ts";
import { Button } from "./button.tsx";
import { Dot } from "./status.tsx";
import { Menu, MenuContent, MenuItem as BaseItem, MenuLabel, MenuSeparator, MenuTrigger } from "./overlay.tsx";

export function OverflowMenu({ label = "더 보기", children, className, variant = "secondary", recommended = false, focusFallback }: {
  label?: string; children: ReactNode; className?: string; variant?: "secondary" | "ghost"; recommended?: boolean; focusFallback?: string;
}) {
  const name = recommended ? `${label} 다시 만들기 추천 있음` : label;
  return (
    <Menu modal={false}>
      <MenuTrigger asChild>
        <Button data-focus-fallback={focusFallback} variant={variant} size="md" aria-label={name} title={name} className={cn("relative max-sm:size-11 max-sm:px-0", className)}>
          <Ellipsis />
          {recommended ? <Dot tone="danger" className="absolute top-1.5 right-1.5" /> : null}
        </Button>
      </MenuTrigger>
      <MenuContent className="w-64">{children}</MenuContent>
    </Menu>
  );
}

/** 이름 붙은 묶음. 첫 묶음이 아니면 위에 구분선을 둔다. */
export function MenuGroup({ label, first, children }: { label: string; first?: boolean; children: ReactNode }) {
  return (
    <>
      {first ? null : <MenuSeparator />}
      <MenuLabel>{label}</MenuLabel>
      {children}
    </>
  );
}

/** 폰에서는 손가락이 닿게 44px로 키운 항목. */
export function MenuItem({ className, ...props }: ComponentProps<typeof BaseItem>) {
  return <BaseItem className={cn("max-sm:h-11", className)} {...props} />;
}

/** 지우기처럼 되돌리기 어려운 항목. 붉은 글씨로 구분한다. */
export function DangerMenuItem({ className, ...props }: ComponentProps<typeof MenuItem>) {
  return <MenuItem className={cn("text-danger data-[highlighted]:bg-danger/10 [&_svg]:text-danger", className)} {...props} />;
}
