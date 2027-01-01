import { Moon, Sun } from "lucide-react";
import { cn } from "../lib/cn.ts";
import { Button } from "./button.tsx";

export const THEME_PREFERENCE_KEY = "realminute:color-scheme";

export function Logo({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 20 20" aria-hidden className={cn("size-5", className)}>
      <rect width="20" height="20" rx="5" fill="var(--c-inverse)" />
      <rect x="4.5" y="8" width="2" height="4" rx="1" fill="var(--c-inverse-fg)" />
      <rect x="8" y="5" width="2" height="10" rx="1" fill="var(--c-brand)" />
      <rect x="11.5" y="6.5" width="2" height="7" rx="1" fill="var(--c-inverse-fg)" />
      <rect x="15" y="9" width="1.5" height="2" rx="0.75" fill="var(--c-inverse-fg)" />
    </svg>
  );
}

export function ThemeSwitch({ dark, onToggle, label = "다크 모드", title }: {
  dark: boolean; onToggle: () => void; label?: string; title?: string;
}) {
  return (
    <Button
      variant="ghost"
      size="iconSm"
      role="switch"
      aria-label={label}
      aria-checked={dark}
      title={title ?? (dark ? "라이트 모드로 전환" : "다크 모드로 전환")}
      onClick={onToggle}
    >
      {dark ? <Sun aria-hidden /> : <Moon aria-hidden />}
    </Button>
  );
}
