const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');

(async () => {
  const root = path.resolve(__dirname, '..');
  const scratch = path.join(root, '.rmh');
  fs.mkdirSync(scratch, { recursive: true });
  const owned = fs.mkdtempSync(path.join(scratch, 'wiki-twoway-'));
  const entry = path.join(owned, 'entry.tsx');
  const entryUrl = '/' + path.relative(root, entry).split(path.sep).join('/');
  fs.writeFileSync(entry, `import { createRoot } from 'react-dom/client';
import { BodyNotices } from '../../src/features/past/MeetingNotices.tsx';
import { pastStore } from '../../src/features/past/past-store.ts';
import { uploadNotice } from '../../src/features/past/notice-host.ts';
import { wsOp, wsStore } from '../../src/features/workspace/workspace-store.ts';
import '../../src/app.css';
Object.assign(window, {
  setup: () => {
    pastStore.set({ selected: { session_id: 'meeting-a', title: '예시 회의', status: 'completed', minutes_current_version: 1 }, viewSid: 'meeting-a', detailError: '회의 정보를 다시 불러오지 못했습니다.' });
    wsStore().set({ sid: 'meeting-a', currentVersion: 1 });
    uploadNotice.set({ sid: 'meeting-a', tone: 'warn', text: '첨부 파일을 올리지 못했습니다.' });
  },
  loadNotices: () => Promise.all([wsOp().refreshRecoveryStatus(), wsOp().refreshWikiStatus()]),
  clearOther: () => { pastStore.set({ detailError: '' }); uploadNotice.set({ sid: null, tone: 'warn', text: '' }); },
  tryPublish: () => wsOp().onWikiReflect(),
  render: () => createRoot(document.getElementById('app')).render(<BodyNotices />),
});`);
  const { createServer } = await import('vite');
  const server = await createServer({ root, server: { host: '127.0.0.1', port: 0 } });
  let browser;
  try {
    await server.listen();
    const base = `http://127.0.0.1:${server.httpServer.address().port}`;
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage({ viewport: { width: 900, height: 800 } });
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    const directions = { reference: { connected: true }, publish: { connected: false, state: 'off' } };
    let publishTried = false;
    await page.route('**/api/meetings/**', async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.endsWith('/recovery/status')) {
        return route.fulfill({ json: { ok: true, phase: 'ingest_unknown', reason_code: 'ingest_backend_missing',
          action: 'none', action_detail: '위키 등록이 연결되지 않았습니다. 회의록은 저장돼 있으니 내려받기·복사로 이용하세요.',
          wiki_directions: directions } });
      }
      if (url.pathname.endsWith('/wiki/status')) {
        return route.fulfill({ status: 503, json: { ok: false, block: 'wiki-unconnected',
          error: '위키 등록이 연결되지 않았습니다.', wiki_directions: directions } });
      }
      if (url.pathname.endsWith('/wiki/request')) {
        publishTried = true;
        return route.fulfill({ status: 503, json: { ok: false, block: 'wiki-publish-off',
          error: '자료 참고(읽기): 연결됨 · 위키 올리기(쓰기): 꺼짐. 회의록은 내려받기·복사로 이용하세요.',
          wiki_directions: directions } });
      }
      return route.fulfill({ json: { ok: true } });
    });
    await page.route(`${base}/wiki-twoway`, async (route) => route.fulfill({ contentType: 'text/html', body:
      await server.transformIndexHtml('/wiki-twoway', `<html><body><main id="app" data-features="wiki"></main><script type="module" src="${entryUrl}"></script></body></html>`) }));
    await page.goto(`${base}/wiki-twoway`);
    await page.evaluate(() => { window.setup(); });
    await page.evaluate(() => window.loadNotices());
    await page.evaluate(() => window.render());

    const lead = page.locator('[data-notice]').first();
    await lead.waitFor();
    assert.equal(await lead.textContent().then((t) => t.includes('위키')), false, 'lead notice must not warn about wiki');
    const more = page.getByRole('button', { name: /그 밖의 알림 \d+건 보기/ });
    await more.click();
    const popover = page.getByText(/그 밖의 알림 \d+건/).last().locator('..').locator('..');
    await popover.waitFor();
    assert.equal(await popover.textContent().then((t) => t.includes('위키')), false, 'other notices must not warn about wiki');
    assert.equal(publishTried, false, 'reading status must not attempt publishing');

    await page.keyboard.press('Escape');
    await page.evaluate(() => window.clearOther());
    await page.evaluate(() => window.tryPublish());
    const guidance = page.locator('[data-notice]').filter({ hasText: '자료 참고(읽기)' });
    await guidance.waitFor();
    const text = await guidance.textContent();
    assert.match(text, /연결됨/);
    assert.match(text, /위키 올리기\(쓰기\): 꺼짐/);
    assert.equal(await guidance.getByRole('button', { name: '다시 시도' }).count(), 0);
    assert.deepEqual(errors, []);
    console.log('PASS wiki-twoway-notices: no passive wiki warning, direction-specific guidance on publish');
  } finally {
    if (browser) await browser.close();
    await server.close();
    fs.rmSync(owned, { recursive: true, force: true });
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
