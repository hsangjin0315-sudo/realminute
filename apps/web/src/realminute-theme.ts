import { defineTheme } from "@astryxdesign/core/theme";
import { neutralTheme } from "@astryxdesign/theme-neutral/built";
import "@astryxdesign/theme-neutral/theme.css";

const typographyTokens = {
  "--font-family-body": "var(--rm-font-sans)",
  "--font-family-heading": "var(--rm-font-sans)",
  "--text-body-leading": "var(--rm-leading-body)",
};
const scale = { base: 14, ratio: 1.2 };

export const realminuteTheme = defineTheme({
  name: "realminute",
  extends: neutralTheme,
  typography: { scale },
  adaptations: {
    rules: [{
      when: { pointer: "coarse", width: { below: "lg" } },
      value: { typography: { scale }, tokens: typographyTokens },
    }],
  },
  tokens: {
    "--color-accent": "var(--c-brand)",
    "--color-on-accent": "var(--c-inverse-fg)",
    "--color-accent-muted": "var(--c-brand-soft)",
    "--color-text-accent": "var(--c-brand)",
    "--color-icon-accent": "var(--c-brand)",
    "--color-warning": "var(--c-warn)",
    "--color-warning-muted": "var(--c-warn-soft)",
    "--color-on-warning-muted": "var(--c-fg)",
    "--color-error": "var(--c-danger)",
    ...typographyTokens,
  },
});
