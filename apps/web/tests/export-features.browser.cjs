const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-export-features-'));
  let server;
  let browser;
  try {
    fs.writeFileSync(path.join(owned, 'entry.tsx'), `import { createRoot } from 'react-dom/client';
import { ExportPopover } from '../../src/features/workspace/ExportPopover.tsx';
import { wsStore } from '../../src/features/workspace/workspace-store.ts';
import '../../src/app.css';
const app = document.getElementById('app');
wsStore().set({ sid: 'synthetic-export', currentVersion: app.dataset.noVersion ? null : 1 });
createRoot(app).render(<ExportPopover />);`);
    const { createServer } = await import('vite');
    server = await createServer({
      root,
      cacheDir: path.join(owned, 'vite'),
      server: { host: '127.0.0.1', port: 0, fs: { allow: [root, fs.realpathSync(path.join(root, 'node_modules'))] } },
    });
    await server.listen();
    const url = `http://127.0.0.1:${server.httpServer.address().port}/export-features`;
    const entry = `/${path.relative(root, path.join(owned, 'entry.tsx')).split(path.sep).join('/')}`;
    browser = await chromium.launch({ headless: true });
    const page = await browser.newPage();
    await page.route('**/api/meetings/**', route => route.fulfill({ json: { ok: true, segments: [] } }));

    const scenarios = [
      { name: 'explicit opt-out', features: 'review hwpx hide-hwpx-form', form: false, hwpx: true },
      { name: 'opt-out without built-in HWPX', features: 'review hide-hwpx-form', form: false, hwpx: false },
      { name: 'personal', portal: true, features: 'review materials wiki hwpx', form: true, hwpx: true },
      { name: 'team', features: 'review materials practice-run hwpx', form: true, hwpx: true },
      { name: 'legacy host', form: true, hwpx: true },
      { name: 'host without built-in HWPX', features: 'review', form: true, hwpx: false },
      { name: 'no saved version', features: 'hwpx', noVersion: true, form: false, hwpx: true },
    ];
    for (const scenario of scenarios) {
      const product = scenario.portal ? '' : 'app-header accounts upload-90mb ';
      const features = scenario.features === undefined ? '' : ` data-features="${product}${scenario.features}"`;
      const noVersion = scenario.noVersion ? ' data-no-version="1"' : '';
      const html = `<html><body><div id="app"${features}${noVersion}></div><script type="module" src="${entry}"></script></body></html>`;
      await page.route(url, async route => route.fulfill({
        contentType: 'text/html',
        body: await server.transformIndexHtml('/export-features', html),
      }), { times: 1 });
      await page.goto(url);
      await page.getByRole('button', { name: '내보내기', exact: true }).click();
      const menu = page.getByRole('dialog', { name: '내보내기', exact: true });
      await menu.waitFor();
      assert.equal(await menu.getByText('내 한글 양식', { exact: true }).isVisible(), scenario.form, `${scenario.name}: personal form menu`);
      const render = menu.getByRole('button', { name: 'HWPX 만들기', exact: true });
      assert.equal(await render.isVisible(), scenario.hwpx, `${scenario.name}: built-in HWPX`);
      if (scenario.hwpx) assert.equal(await render.isEnabled(), !scenario.noVersion, `${scenario.name}: HWPX can render`);
      assert.equal(await menu.getByRole('link', { name: '회의록 (Markdown)', exact: true }).isVisible(), true, `${scenario.name}: Markdown export`);
    }
    console.log(`PASS: ${scenarios.length} export menu configurations`);
  } finally {
    if (browser) await browser.close();
    if (server) await server.close();
    fs.rmSync(owned, { recursive: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
