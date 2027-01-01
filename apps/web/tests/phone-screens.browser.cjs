const assert = require('node:assert/strict');
const { chromium, devices, webkit } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const engine = process.env.REALMINUTE_PHONE_BROWSER === 'webkit' ? webkit : chromium;
const shell = '<!doctype html><html lang="ko"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>';

(async () => {
  const browser = await engine.launch();
  try {
    const context = await browser.newContext({ ...devices['iPhone 13'], viewport: { width: 320, height: 568 } });
    const longTitle = '합성 물류 거점 후보지 검토와 협력업체 선정 기준을 정하는 관계 부서 합동 회의';
    const world = meetingWorld({ finished: [longTitle] });
    await world.install(context);
    let holdScript = false;
    await context.route(`${ORIGIN}/meetings`, (route) => route.fulfill({ contentType: 'text/html', body: shell }));
    await context.route(`${ORIGIN}/meetings-app.js`, (route) => (holdScript ? undefined : route.fallback()));
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    await page.goto(`${ORIGIN}/meetings`);
    await page.getByRole('button', { name: /^필터/ }).waitFor();

    const small = () => page.evaluate(() => [...document.querySelectorAll('input:not([type=checkbox]):not([type=radio]):not([type=file]),textarea,select,[contenteditable=true]')]
      .filter((el) => el.getClientRects().length && parseFloat(getComputedStyle(el).fontSize) < 16)
      .map((el) => el.getAttribute('aria-label') || el.tagName));
    assert.deepEqual(await small(), [], 'iOS zooms a focused field under 16px');

    await page.getByRole('button', { name: /^필터/ }).click();
    assert.deepEqual(await small(), [], 'filter fields under 16px');
    const reset = page.getByRole('button', { name: '필터 초기화' });
    await reset.scrollIntoViewIfNeeded();
    const box = await reset.boundingBox();
    assert.ok(box.y >= 0 && box.y + box.height <= 568, `filter reset stays off screen at y=${Math.round(box.y)}`);
    await page.keyboard.press('Escape');

    await page.getByRole('button', { name: new RegExp(longTitle.slice(0, 10)) }).first().click();
    await page.waitForFunction(() => document.activeElement?.id === 'note-title', null, { timeout: 8000 });
    const scrolled = await page.evaluate(() => { let el = document.getElementById('note-title'); let most = 0; while (el) { most = Math.max(most, el.scrollLeft); el = el.parentElement; } return most; });
    assert.equal(scrolled, 0, 'a long title opens scrolled to its end');

    // Playwright stops answering during a navigation, so the check keeps the click from leaving.
    await page.evaluate(() => window.addEventListener('click', (event) => event.preventDefault(), { once: true }));
    await page.getByRole('link', { name: /처음 화면/ }).click();
    await page.getByRole('status', { name: '불러오는 중' }).waitFor({ timeout: 2000 });

    holdScript = true;
    const fresh = await context.newPage();
    await fresh.goto(`${ORIGIN}/meetings`, { waitUntil: 'commit' });
    await fresh.waitForFunction(() => {
      const app = document.getElementById('app');
      return app && getComputedStyle(app, '::before').animationName === 'rm-skeleton';
    }, null, { timeout: 4000 });

    const admin = await browser.newContext({ ...devices['iPhone 13'], viewport: { width: 320, height: 568 } });
    await meetingWorld().install(admin);
    await admin.route(`${ORIGIN}/admin`, (route) => route.fulfill({ contentType: 'text/html', body: shell.replace('practice-run"', 'practice-run wiki" data-admin="1" data-auth-mode="local"') }));
    await admin.route('**/api/meetings/access', (route) => route.fulfill({ json: { ok: true, me: 'local:synthetic-admin', meetings: [
      { session_id: 'example-finished-1', owner: 'local:synthetic-admin', owner_name: '합성 관리자', created_at: '2026-10-20T01:00:00Z' },
      { session_id: '20261224_110000_meeting', owner: 'local:synthetic-other', owner_name: null, created_at: '2026-10-21T01:00:00Z' },
    ] } }));
    await admin.route('**/auth/users', (route) => route.fulfill({ json: { ok: true, users: [] } }));
    await admin.route('**/api/meetings/projects/manage', (route) => route.fulfill({ json: { ok: true, me: 'local:synthetic-admin', admin: true, projects: [], people: [], creators: [] } }));
    const screen = await admin.newPage();
    screen.setDefaultTimeout(8000);
    await screen.goto(`${ORIGIN}/admin`);
    await screen.getByRole('button', { name: '계정 메뉴' }).click();
    await screen.getByRole('menuitem', { name: '접근 권한 관리' }).click();
    const dialog = screen.getByRole('dialog', { name: '접근 권한 관리' });
    await dialog.getByText('제목을 볼 수 없는 회의').waitFor();
    await dialog.getByText('Example finished meeting A').waitFor();
    assert.doesNotMatch(await dialog.innerText(), /local:|\d{8}_\d{6}|example-finished/, 'identifiers on the access screen');
  } finally {
    await browser.close();
  }
  console.log('phone screens ok');
})().catch((error) => { console.error(error); process.exit(1); });
