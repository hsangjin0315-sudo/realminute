const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

const SETTINGS = { personal: false, readable: true, default: 'spark', items: [
  { id: 'spark', builtin: 'Spark', alias: '', on: true, connected: true, excerpts: true },
  { id: 'gemini', builtin: 'Gemini', alias: '', on: false, connected: true, excerpts: true },
  { id: 'local', builtin: '로컬(보안)', alias: '', on: false, connected: false, url: '', model: '' },
] };
const LISTING = { ok: true, default: 'spark', voice: [], choices: [], settings: SETTINGS };

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'browser-choice-settings-'));
  let server;
  let browser;
  try {
    const entry = path.join(owned, 'entry.tsx');
    const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
    fs.writeFileSync(entry, `import { createRoot } from 'react-dom/client';
import { useState } from 'react';
import '../../src/app.css';
import { ChoiceSettingsDialog } from '../../src/features/note/ChoiceSettingsDialog.tsx';
import { optionsStore } from '../../src/features/note/options.ts';
Object.assign(window, { optionsStore });
function App() {
  const [open, setOpen] = useState(true);
  return <ChoiceSettingsDialog open={open} onOpenChange={setOpen} />;
}
createRoot(document.getElementById('app')).render(<App />);`);
    const { createServer } = await import('vite');
    server = await createServer({ root, cacheDir: path.join(owned, 'vite'), server: { host: '127.0.0.1', port: 0 } });
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    const saved = [];
    const errors = [];
    let refuse = '로컬 AI 주소와 모델 이름을 적어 주세요.';
    page.on('pageerror', (error) => errors.push(error.message));
    await page.route('**/*', async (route) => {
      const { pathname } = new URL(route.request().url());
      if (pathname === '/choice-settings') return route.fulfill({ contentType: 'text/html', body: await server.transformIndexHtml(pathname,
        `<html><body><div id="app"></div><script type="module" src="${entryUrl}"></script></body></html>`) });
      if (!pathname.startsWith('/api/')) return route.continue();
      const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
      if (pathname.endsWith('/authoring-choices') && route.request().method() === 'POST') {
        saved.push(route.request().postDataJSON());
        if (refuse) return json({ ok: false, error: refuse }, 400);
        return json(LISTING);
      }
      if (pathname.endsWith('/authoring-choices')) return json(LISTING);
      return json({ ok: true });
    });
    await page.goto(`${base}/choice-settings`);
    await page.waitForFunction(() => !!window.optionsStore);
    await page.evaluate((listing) => window.optionsStore.set({ authorListing: listing }), LISTING);

    const dialog = page.getByRole('dialog', { name: '작성 AI 관리' });
    const gemini = dialog.getByRole('region', { name: 'Gemini' });
    const local = dialog.getByRole('region', { name: '로컬(보안)' });
    await gemini.getByRole('checkbox', { name: '목록에 보이기' }).check();
    await gemini.getByLabel('목록에 보일 이름').fill('빠른 작성');
    await dialog.getByLabel('기본값').selectOption('gemini');
    await local.getByRole('checkbox', { name: '목록에 보이기' }).check();
    assert.equal(await local.getByRole('checkbox', { name: /발췌문/ }).count(), 0, 'local AI takes no source switch');

    await dialog.getByRole('button', { name: '저장' }).click();
    await dialog.getByText(refuse).waitFor();
    refuse = '';
    await local.getByLabel('로컬 AI 주소').fill('http://127.0.0.1:11434');
    await local.getByLabel('모델 이름').fill('demo-model');
    await dialog.getByRole('button', { name: '저장' }).click();
    await dialog.waitFor({ state: 'detached' });

    const sent = saved.at(-1);
    assert.equal(sent.default, 'gemini');
    assert.deepEqual(sent.items.find((i) => i.id === 'gemini'), { id: 'gemini', alias: '빠른 작성', on: true, excerpts: true });
    assert.deepEqual(sent.items.find((i) => i.id === 'local'),
      { id: 'local', alias: '', on: true, url: 'http://127.0.0.1:11434', model: 'demo-model' });
    assert.deepEqual(errors, []);
    console.log('choice settings: ok');
  } finally {
    await browser?.close();
    await server?.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
