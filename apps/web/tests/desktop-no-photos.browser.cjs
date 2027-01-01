const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'desktop-no-photos-'));
  const entry = path.join(owned, 'entry.tsx');
  const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
  fs.writeFileSync(entry, `import React from 'react';
import { createRoot } from 'react-dom/client';
import { Materials } from '../../src/features/workspace/Materials.tsx';
import { wsStore } from '../../src/features/workspace/workspace-store.ts';
import { UploadMenu } from '../../src/features/new/UploadMenu.tsx';
import '../../src/app.css';
wsStore().set({ sid: 'meeting-a', currentVersion: 1 });
createRoot(document.getElementById('app')).render(<><UploadMenu recording triggerClassName="" /><Materials /></>);`);
  const { createServer } = await import('vite');
  const server = await createServer({ root, server: { host: '127.0.0.1', port: 0 } });
  let browser;
  try {
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const open = async (name, attributes) => {
      const page = await browser.newPage({ viewport: { width: 800, height: 800 } });
      page.setDefaultTimeout(8000);
      const errors = [];
      page.on('pageerror', (error) => errors.push(error.message));
      await page.route('**/api/meetings/**', (route) => route.fulfill({ json: { ok: true, photos: [], attachments: [] } }));
      await page.route(`${base}/${name}`, async (route) => route.fulfill({ contentType: 'text/html', body:
        await server.transformIndexHtml(`/${name}`, `<html><body><main id="app" ${attributes}></main><script type="module" src="${entryUrl}"></script></body></html>`) }));
      await page.goto(`${base}/${name}`, { timeout: 30000 });
      await page.getByRole('button', { name: '첨부 파일 올리기' }).waitFor();
      await page.getByRole('button', { name: '올리기', exact: true }).click();
      const menu = page.getByRole('dialog', { name: '첨부할 자료 고르기' });
      await menu.getByRole('button', { name: '관련 자료' }).waitFor();
      const seen = {
        add: await page.getByRole('button', { name: '사진 추가' }).count(),
        heading: await page.getByRole('heading', { name: '사진', exact: true }).count(),
        menu: await menu.getByRole('button').allInnerTexts(),
      };
      assert.deepEqual(errors, []);
      await page.close();
      return seen;
    };
    assert.deepEqual(await open('desktop', 'data-features="app-header accounts upload-90mb"'),
      { add: 0, heading: 0, menu: ['관련 자료'] });
    assert.deepEqual(await open('team', 'data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"'),
      { add: 1, heading: 1, menu: ['카메라', '사진', '관련 자료'] });
    console.log('PASS desktop-no-photos: the desktop screen offers no photo upload');
  } finally {
    await browser?.close();
    await server.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
