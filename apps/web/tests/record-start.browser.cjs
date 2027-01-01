const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const fs = require('node:fs');
const root = require('node:path').resolve(__dirname, '../dist');
(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, permissions: ['microphone'] });
    const page = await context.newPage();
    let starts = 0;
    let discarded;
    const discardSeen = new Promise((resolve) => { discarded = resolve; });
    let release;
    const delayed = new Promise((resolve) => { release = resolve; });
    let requested;
    const requestSeen = new Promise((resolve) => { requested = resolve; });
    await context.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname;
      if (path === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
      if (path.startsWith('/meetings-app.')) return route.fulfill({ contentType: path.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(root + path) });
      let data = { ok: true };
      if (path.endsWith('profile-options')) data = { ok: true, audiences: [], short_confirm_sec: 60 };
      if (path.endsWith('projects')) data = { ok: true, projects: [] };
      if (path.endsWith('/sessions')) data = { ok: true, sessions: [] };
      if (path.endsWith('/start')) {
        starts++;
        const ordinal = starts;
        requested();
        await delayed;
        data = { ok: true, session_id: `synthetic-start-${ordinal}` };
      }
      if (path.endsWith('/discard')) discarded(route.request().postDataJSON().session_id);
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
    });
    await page.goto('https://realminute.example/');
    const start = await page.getByRole('button', { name: '녹음 시작', exact: true }).elementHandle();
    await start.click();
    await requestSeen;
    const disabled = await start.isDisabled();
    const status = await page.getByText('녹음 준비 중…', { exact: true }).count();
    await start.dispatchEvent('click');
    await page.waitForTimeout(400);
    assert.equal(starts, 1, 'one start request while the first response is delayed');
    assert.equal(disabled, true, 'start is disabled before server acceptance');
    assert.ok(status > 0, 'the dock shows the Korean starting state');
    await page.getByRole('button', { name: '녹음 시작 취소', exact: true }).click();
    await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
    await page.waitForTimeout(400);
    assert.equal(starts, 2, 'one fresh request after explicit cancellation');
    release();
    await page.getByText('녹음 중', { exact: true }).first().waitFor({ timeout: 10000 });
    assert.equal(await discardSeen, 'synthetic-start-1', 'cancelled acceptance is discarded');
    console.log('PASS delayed start, repeated click, disabled control, Korean starting state, cancellation, fresh retry, stale acceptance cleanup, recording success');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
