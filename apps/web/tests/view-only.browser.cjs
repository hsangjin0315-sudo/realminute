const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const SID = 'example-finished-1';

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 850 } });
    const world = meetingWorld();
    await world.install(context);
    await context.route('**/api/meetings/live', (route) => route.fulfill({ json: { ok: true, screens: 1, editing: 0 } }));
    await context.route(`${ORIGIN}/api/meetings/access`, (route) => route.fulfill({ status: 403, json: { ok: false } }));
    world.sessions.get(SID).can_edit = false;

    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.goto(`${ORIGIN}/#past-${SID}`);
    await page.getByText('열람 권한만 있어 이 회의는 고칠 수 없습니다.').waitFor({ timeout: 15000 });
    assert.equal(await page.getByRole('textbox', { name: '회의명' }).isEditable(), false, 'a view-only reader cannot type a title');
    assert.equal(await page.getByRole('textbox', { name: '장소' }).count(), 0, 'no information boxes');
    assert.deepEqual(errors, []);
    console.log('view-only reader: the meeting opens read only');
  } finally {
    await browser.close();
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
