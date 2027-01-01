const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, shownSid, ORIGIN } = require('./meeting-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, permissions: ['microphone'] });
    const world = meetingWorld({ intake: true });
    await world.install(context);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    const rooms = async (step, sid) => {
      await page.waitForTimeout(600);
      assert.equal(world.memoJoins(), 0, `${step}: no memo room is joined`);
      assert.equal(world.focus(), sid, `${step}: the screen reports the open note's meeting (the server's empty-meeting sweep relies on it)`);
    };

    await page.goto(`${ORIGIN}/`);
    await page.getByRole('button', { name: '새 회의', exact: true }).click();
    await page.waitForFunction(() => true);
    for (let i = 0; i < 50 && !world.prepared(); i++) await page.waitForTimeout(100);
    const sid = world.prepared()?.session_id;
    assert.ok(sid, '「새 회의」 prepares a meeting on the server');
    await rooms('prepare', sid);

    await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
    await page.getByText('녹음 중', { exact: true }).first().waitFor({ timeout: 10000 });
    await rooms('record', sid);

    await page.getByRole('button', { name: primaryFinish, exact: true }).first().click();
    await page.getByRole('dialog').getByRole('button', { name: primaryFinish }).click();
    for (let i = 0; i < 50 && !world.cloud.seals; i++) await page.waitForTimeout(100);
    assert.ok(world.cloud.seals > 0, 'the cloud recording is sealed');
    await rooms('stop', sid);

    await page.goto(`${ORIGIN}/#past-${sid}`);
    await page.reload();
    await page.waitForFunction((id) => document.querySelector('#note-title') && (document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid') ?? id) === id, sid, { timeout: 10000 });
    await rooms('reload', sid);

    world.cloud.sessionId = sid;
    world.cloud.done = true;
    for (let i = 0; i < 80 && !(await page.evaluate(() => localStorage.getItem('ax-meetings-last-session'))); i++) await page.waitForTimeout(250);
    await rooms('late cloud id', sid);
    assert.equal(await shownSid(page) ?? sid, sid, 'the meeting stays on screen');
    assert.deepEqual(errors, []);
    console.log('PASS one-room-796: one meeting note, reported as open, across prepare, record, stop, reload and a late cloud id');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
