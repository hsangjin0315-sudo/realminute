const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext();
  await meetingWorld().install(context);
  await context.route(`${ORIGIN}/`, (route) => route.fulfill({ contentType: 'text/html', body: '<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run wiki" data-admin="1" data-auth-mode="local" data-user-id="owner@example.com" data-logout-csrf="example"></div><script type="module" src="/meetings-app.js"></script></html>' }));
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  await context.route('**/auth/users', async (route) => {
    await held;
    await route.fulfill({ status: 500, json: { ok: false, error: '합성 실패' } });
  });
  await context.route('**/auth/invites', (route) => route.fulfill({ json: { ok: true, invites: [] } }));
  const page = await context.newPage();
  await page.goto(`${ORIGIN}/`);
  await page.getByRole('button', { name: '계정 메뉴' }).click();
  await page.getByRole('menuitem', { name: '접근 권한 관리' }).click();
  await page.getByText('계정·초대', { exact: true }).click();
  const empty = page.getByText('등록된 계정이 없습니다');
  await page.getByText('계정 정보를 불러오는 중입니다.').waitFor();
  assert.equal(await empty.count(), 0, 'empty list shown before the first answer');
  release();
  await page.getByText('합성 실패').waitFor();
  assert.equal(await empty.count(), 0, 'empty list shown after a failed load');
  await browser.close();
})().catch((error) => { console.error(error); process.exit(1); });
