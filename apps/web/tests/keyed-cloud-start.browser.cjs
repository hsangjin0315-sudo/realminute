const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { keyPendingWorld, until, ORIGIN } = require('./key-pending-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, permissions: ['microphone'] });
    const { net, worker } = await keyPendingWorld(context);
    net.serverUp = true;
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    await page.goto(ORIGIN + '/');
    await page.waitForFunction(() => !!localStorage.getItem('realminute-intake'), null, { timeout: 30000 });
    await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
    await page.getByRole('button', { name: primaryFinish, exact: true }).waitFor({ timeout: 15000 });
    await until(page, () => worker.parts.size >= 3, 20000, 'parts reach the cloud while recording');
    await page.getByRole('button', { name: primaryFinish, exact: true }).click();
    const confirm = page.getByRole('dialog').getByRole('button', { name: primaryFinish });
    if (await confirm.isVisible().catch(() => false)) await confirm.click();
    await until(page, () => !!worker.seal, 60000, 'the seal reaches the cloud');
    assert.ok(worker.start?.start?.recording_started_at, 'the start info reached the cloud');
    assert.equal(worker.start.start.anonymous, undefined, 'a recording started with a key is not marked anonymous');
    assert.equal(worker.seal.meta.start.anonymous, undefined, 'nor is its seal');
    assert.deepEqual(errors, [], 'no page errors');
    console.log('PASS a cloud recording started with a key keeps its owner: no anonymous mark in the start info or the seal');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
