const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const FILE = { name: 'agenda.txt', mimeType: 'text/plain', buffer: Buffer.from('Synthetic agenda.') };

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'materials-notice-'));
  const entry = path.join(owned, 'entry.tsx');
  const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
  fs.writeFileSync(entry, `import React from 'react';
import { createRoot } from 'react-dom/client';
import { Materials } from '../../src/features/workspace/Materials.tsx';
import { wsStore } from '../../src/features/workspace/workspace-store.ts';
import { BodyNotices } from '../../src/features/past/MeetingNotices.tsx';
import { pastStore } from '../../src/features/past/past-store.ts';
import '../../src/app.css';
const root = createRoot(document.getElementById('app'));
Object.assign(window, {
  show: (sid) => {
    pastStore.set({ selected: { session_id: sid, title: 'Example meeting', status: 'completed', minutes_current_version: 1 }, viewSid: sid });
    wsStore().set({ sid, currentVersion: 1 });
  },
  renderMaterials: () => root.render(<><BodyNotices /><Materials /></>),
});`);
  const { createServer } = await import('vite');
  const server = await createServer({ root, server: { host: '127.0.0.1', port: 0 } });
  let browser;
  try {
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage({ viewport: { width: 800, height: 800 } });
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    let release;
    let held = null;
    await page.route('**/api/meetings/**', async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.endsWith('/attachment') && route.request().method() === 'POST') {
        if (held) await held;
        return route.fulfill({ json: { ok: true, attachments: ['inputs/attachments/agenda.txt'] } });
      }
      if (url.pathname.endsWith('/attachments')) return route.fulfill({ json: { ok: true, attachments: [] } });
      if (url.pathname.endsWith('/photos')) return route.fulfill({ json: { ok: true, photos: [] } });
      return route.fulfill({ json: { ok: true } });
    });
    await page.route(`${base}/materials-notice`, async (route) => route.fulfill({ contentType: 'text/html', body:
      await server.transformIndexHtml('/materials-notice', `<html><body><main id="app"></main><script type="module" src="${entryUrl}"></script></body></html>`) }));
    await page.goto(`${base}/materials-notice`, { timeout: 30000 });
    await page.evaluate(() => { window.show('meeting-a'); window.renderMaterials(); });
    const notice = page.locator('section[data-notice]').filter({ has: page.getByText('자료가 추가됐습니다', { exact: true }) });

    await page.getByLabel('첨부 파일 선택').setInputFiles(FILE);
    await notice.waitFor();
    await notice.getByRole('status').filter({ hasText: '자료가 추가됐습니다' }).waitFor();
    assert.equal(await notice.locator('[data-notice-description]').innerText(), '회의록을 다시 만들면 추가한 자료가 반영됩니다.');

    await page.evaluate(() => window.show('meeting-b'));
    await page.waitForTimeout(300);
    assert.equal(await notice.count(), 0, 'the notice does not follow a meeting switch');

    held = new Promise((resolve) => { release = resolve; });
    await page.getByLabel('첨부 파일 선택').setInputFiles(FILE);
    await page.evaluate(() => window.show('meeting-a'));
    release();
    await page.waitForTimeout(600);
    assert.equal(await notice.count(), 0, 'a late upload result does not notify another meeting');
    assert.deepEqual(errors, []);
    console.log('PASS materials-notice-858: the added-materials notice stays with its own meeting');
  } finally {
    if (browser) await browser.close();
    await server.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exit(1); });
