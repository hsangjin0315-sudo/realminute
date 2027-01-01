const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, shownSid, ORIGIN } = require('./meeting-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, permissions: ['microphone'] });
    const world = meetingWorld();
    await world.install(context);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.goto(`${ORIGIN}/`);
    await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
    await page.getByText('녹음 중', { exact: true }).first().waitFor({ timeout: 10000 });
    const recording = world.prepared()?.session_id;
    assert.ok(recording, 'the server holds the recording meeting');

    const cancel = page.locator('[data-note-sid]').getByRole('button', { name: '녹음 취소', exact: true });
    const paths = {};
    await page.waitForFunction(() => !!document.querySelector('[data-note-sid]'), null, { timeout: 5000 }).catch(() => {});
    paths.start = { sid: await shownSid(page) };
    assert.equal(paths.start.sid, recording, 'starting a recording shows that meeting\'s note');
    paths.start.canCancel = await cancel.isVisible();

    await page.getByRole('button', { name: /Example recording meeting/ }).first().click();
    await page.waitForFunction((sid) => document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid') === sid, recording);
    paths.list = { sid: await shownSid(page), canCancel: await cancel.isVisible() };

    await page.getByRole('button', { name: /Example finished meeting A/ }).first().click();
    await page.waitForFunction(() => document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid')?.startsWith('example-finished-'));
    await page.getByRole('button', { name: /돌아가기/ }).first().click();
    await page.waitForFunction((sid) => document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid') === sid, recording);
    paths.pill = { sid: await shownSid(page), canCancel: await cancel.isVisible() };

    for (const [name, seen] of Object.entries(paths)) {
      assert.equal(seen.sid, recording, `${name}: the same meeting screen`);
      assert.ok(seen.canCancel, `${name}: the recording screen has a visible cancel button`);
    }
    assert.deepEqual(errors, []);
    console.log('PASS one-screen-796: start, list click and pill all show the recording meeting with a cancel entry');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
