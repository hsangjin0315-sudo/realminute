import { Theme } from "@astryxdesign/core/theme";
import { useEffect, useState, useSyncExternalStore, type ComponentProps, type FormEvent } from "react";
import { ApiError, postJSON } from "../../lib/api.ts";
import { forgetIfSignedOut } from "../../lib/offline-shell.ts";
import { realminuteTheme } from "../../realminute-theme.ts";
import { Logo, THEME_PREFERENCE_KEY, ThemeSwitch } from "../../ui/brand.tsx";
import { Button, buttonClass } from "../../ui/button.tsx";
import { Field, Input } from "../../ui/field.tsx";
import { Badge, Callout, PaneState } from "../../ui/status.tsx";
import { readAccountLang, saveAccountLang, type AccountLang } from "./accounts-api.ts";
import {
  AUTH_FORMS, AUTH_TEXT, RESET_PAGE, isAuthKind, resetWayOf, tokenFromHash, type AuthFieldName, type AuthKind, type ResetWay,
} from "./auth-forms.ts";
import { CopyLine } from "./CopyLine.tsx";

export { isAuthKind, resetWayOf };

type ColorMode = "light" | "dark" | "system";

const INPUT: Record<AuthFieldName, ComponentProps<"input">> = {
  token: { autoComplete: "one-time-code", className: "font-mono" },
  email: { type: "email", autoComplete: "email" },
  name: { autoComplete: "name" },
  password: { type: "password", autoComplete: "new-password", minLength: 12 },
};

const DARK_QUERY = "(prefers-color-scheme: dark)";

function subscribeDark(onChange: () => void) {
  const query = matchMedia(DARK_QUERY);
  query.addEventListener("change", onChange);
  return () => query.removeEventListener("change", onChange);
}

function savedMode(): ColorMode {
  try {
    const saved = localStorage.getItem(THEME_PREFERENCE_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch {}
  return "system";
}

function ResetGuide({ way, command, lang }: { way: ResetWay; command: string; lang: AccountLang }) {
  const t = AUTH_TEXT[lang];
  const page = RESET_PAGE[way];
  return (
    <div className="flex flex-col gap-2 text-(length:--rm-size-control) text-fg-muted">
      {command ? (
        <>
          <p>{t.runCommand}</p>
          <CopyLine text={command} label={t.copyCommand} copy={t.copy} copied={t.copied} />
        </>
      ) : <p>{way === "mail" ? t.useMail : t.askServer}</p>}
      {page ? <a href={`/${page}`} className={buttonClass({ variant: "link", className: "min-h-11 self-start" })}>{t.links[page]}</a> : null}
    </div>
  );
}

export function AuthScreen({ kind, next, reset, command }: { kind: AuthKind; next: string; reset: ResetWay; command: string }) {
  const [lang, setLang] = useState<AccountLang>(readAccountLang);
  const [mode, setMode] = useState<ColorMode>(savedMode);
  const [linkToken] = useState(() => tokenFromHash(location.hash));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState(false);
  const [guide, setGuide] = useState(false);
  const systemDark = useSyncExternalStore(subscribeDark, () => matchMedia(DARK_QUERY).matches);
  const dark = mode === "system" ? systemDark : mode === "dark";
  const t = AUTH_TEXT[lang];
  const form = AUTH_FORMS[kind];
  const text = form[lang];
  const noCodeToEnter = kind === "reset" && !linkToken && reset !== "code";
  const hints: Partial<Record<AuthFieldName, string>> = {
    password: text.passwordHint, email: reset === "mail" ? text.emailHint : undefined,
  };

  useEffect(() => {
    document.documentElement.lang = lang;
    document.title = `RealMinute ${text.title}`;
  }, [lang, text.title]);

  useEffect(() => {
    if (kind !== "login") return;
    void forgetIfSignedOut().catch(() => {});
  }, [kind]);

  useEffect(() => {
    if (location.hash) history.replaceState(null, "", location.pathname + location.search);
  }, []);

  const toggleLang = () => {
    const other: AccountLang = lang === "ko" ? "en" : "ko";
    saveAccountLang(other);
    setLang(other);
  };

  const toggleTheme = () => {
    const other = dark ? "light" : "dark";
    try { localStorage.setItem(THEME_PREFERENCE_KEY, other); } catch {}
    setMode(other);
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    setBusy(true);
    setError("");
    try {
      const answer = await postJSON<{ next?: string }>(form.action, kind === "login" ? { ...values, next } : values);
      if (kind === "login") {
        location.assign(answer.next ?? "/");
        return;
      }
      setDone(true);
    } catch (err) {
      setError(err instanceof ApiError && err.data.error ? err.message : t.failed);
    }
    setBusy(false);
  };

  return (
    <Theme theme={realminuteTheme} mode={mode}>
      <div className="min-h-dvh bg-canvas text-fg">
        <header className="border-b border-line">
          <div className="mx-auto flex h-12 max-w-[1680px] items-center gap-2 px-4 sm:px-6">
            <a href="/login" className="flex min-h-11 items-center gap-2 rounded-sm">
              <Logo />
              <span className="text-(length:--rm-size-body) font-semibold tracking-tight">RealMinute</span>
            </a>
            <Button variant="ghost" size="sm" className="ml-auto min-h-11" aria-label={t.otherLanguage} onClick={toggleLang}>
              {lang === "ko" ? "EN" : "KO"}
            </Button>
            <ThemeSwitch dark={dark} onToggle={toggleTheme} label={t.darkMode} title={dark ? t.toLight : t.toDark} />
          </div>
        </header>
        <main className="mx-auto w-full max-w-md px-4 py-6 sm:py-16">
          <div className="flex flex-col gap-4 rounded-md border border-line bg-raised p-5 shadow-xs sm:p-6">
            <div className="flex flex-col items-start gap-2">
              <Badge tone="brand">{text.badge}</Badge>
              <h1 className="type-title">{text.title}</h1>
              {noCodeToEnter ? null : <p className="text-(length:--rm-size-body) text-fg-muted">{text.hint}</p>}
            </div>
            {noCodeToEnter ? <ResetGuide way={reset} command={command} lang={lang} /> : done ? (
              <>
                <Callout tone="brand">{text.done}</Callout>
                <a href="/login" className={buttonClass({ variant: "primary", size: "lg", className: "min-h-11" })}>{t.signIn}</a>
              </>
            ) : (
              <>
                {linkToken && text.loaded ? <Callout tone="brand">{text.loaded}</Callout> : null}
                <form onSubmit={(event) => void submit(event)} className="flex flex-col gap-2">
                  {form.fields.map((name) => (
                    <Field key={name} label={text.labels[name]} htmlFor={`auth-${name}`}
                      hint={hints[name]}>
                      <Input
                        {...INPUT[name]}
                        {...(kind === "login" && name === "password" ? { autoComplete: "current-password", minLength: undefined } : {})}
                        {...(kind === "login" && name === "email" ? { autoComplete: "username" } : {})}
                        id={`auth-${name}`}
                        name={name}
                        defaultValue={name === "token" ? linkToken : undefined}
                        required
                        className={`h-11 ${INPUT[name].className ?? ""}`}
                      />
                    </Field>
                  ))}
                  {error ? <PaneState kind="error" className="px-0">{error}</PaneState> : null}
                  <Button type="submit" variant="primary" size="lg" className="mt-2 min-h-11" disabled={busy}>
                    {text.submit}
                  </Button>
                </form>
              </>
            )}
            {kind === "setup" ? null : (
              <nav className="flex flex-wrap gap-x-4 border-t border-line pt-2">
                {kind === "login" && command ? (
                  <Button variant="link" className="min-h-11" aria-expanded={guide} onClick={() => setGuide(!guide)}>{t.links.forgot}</Button>
                ) : null}
                {(kind !== "login" ? (["login"] as const) : reset === "mail" ? (["forgot", "signup"] as const) : (["signup"] as const)).map((to) => (
                  <a key={to} href={`/${to}`} className={buttonClass({ variant: "link", className: "min-h-11" })}>
                    {t.links[to]}
                  </a>
                ))}
              </nav>
            )}
            {kind === "login" && (command ? guide : reset === "") ? <ResetGuide way={reset} command={command} lang={lang} /> : null}
          </div>
        </main>
      </div>
    </Theme>
  );
}
