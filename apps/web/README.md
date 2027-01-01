# RealMinute web app

The meeting screen: record (with a resumable upload outbox), upload, attach files and photos, take timestamped memos,
answer the writer's questions, read and edit the minutes, compare versions and export. React + Tailwind, built with
Vite into an app, stylesheet, AudioWorklet and font assets that a server can serve without Node.

Screen changes follow [`docs/design-principles.md`](../../docs/design-principles.md).

```bash
cd apps/web
npm ci              # once; node_modules is not committed
npm run build       # typography lint, type check and build into dist/
npm run test:typography # typography browser checks on the built app
npm test            # fast default tests
npm run test:integration  # Python receiver contract
npm run test:full    # all web tests
```

Use Node 22 or newer and a POSIX shell such as WSL for these commands.
See [웹 시험 실행](../../docs/testing/web-test-tiers.md) for focused runs and the tier partition.

## Hosting

The page that loads the app provides an element `<div id="app">` with `data-*` settings (`src/lib/config.ts`):
`data-features` (space-separated names from `Feature` in `src/lib/config.ts`: what this server can do; a host that sends none is treated as the internal portal screen; it changes the screen only, so the host must restrict the requests itself), `data-admin` (`1` for an administrator), `data-product`
(the name shown, default `RealMinute`), `data-user-email` (the signed-in account; a host with several accounts must set it, or a stable `data-user-id`, because on a page that names nobody, notes left from an earlier visit are not attached to a recording), `data-logout-csrf` and `data-logout` (`none` when the host has no login, hides the logout item). The app talks to the meeting API
under `/api/meetings/*` on the same origin (`realminute.web` on the server side).

A host that commits the built files builds with:

- `REALMINUTE_WEB_OUT` — where to write the build output (default `dist/`);
- `REALMINUTE_WEB_EXTRA_SOURCES` — extra files or folders, separated by `:`, that Tailwind scans for class names,
  such as the host's own server-rendered sign-in or admin pages that reuse the app's styles.

Serve each `meetings-font-*.woff2` in the same URL directory as `meetings-app.css` with
`Content-Type: font/woff2`. The stylesheet uses relative URLs and the font files are content-hashed.
Publish them with the CSS and include `LICENSE-Pretendard.md` in the distribution.

`SOURCE_HASH` is a hash of `package-lock.json`, `vite.config.ts` and `src/` (tests excluded). A host compares it with
the source it pinned to catch a source change that shipped without a rebuild.

Browser storage names such as `enp-minute-outbox` (IndexedDB) and `enp-minute:edit:*` (drafts) use an older prefix.
Keep them: renaming them would strand recordings and drafts that are still waiting on users' devices.


### Recovery behavior

- Usable partial transcripts continue automatically with recording warnings and missing ranges. Empty or no-speech transcripts remain blocked; an old acknowledgement does not invent usable content.
- Starting a recording offers memo participation when another device is recording the same project. Separate recording remains available; overlapping audio is not merged. Browser completion/question alerts are opt-in and permission-gated.
- Cloud acceptance is separate from server handoff. Keep the device file/chunks until the authenticated handoff marker is confirmed. Failed intake remains visible with retry and, for uploaded files, original-file download. A sealed, unpulled item has no automatic expiry by default and is kept until the server pulls it; setting a positive INTAKE_RETAIN_DAYS enables expiry, and the Worker then deletes its payload on the next authenticated device-status or puller read once that many days have passed since sealing. This retention setting is separate from the intake-key lifetime (the signed device key expires after about 30 days and only limits authentication, not stored audio). Operators can revoke one key with `python3 -m realminute.intake revoke-key` using standard input; credentials are never printed.
- Source connectivity is recorded per authoring job and shown in the meeting note. A provider failure differs from an empty successful result or a deliberately disabled source. Optional vocabulary failure does not stop transcription.
- Binary download responses use the mixin HTTP writer and optional host security headers, avoiding differences in host `_write` positional signatures.
