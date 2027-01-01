const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { keyPendingWorld, outboxCounts, ORIGIN } = require('./key-pending-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, permissions: ['microphone'] });
    const { net, worker } = await keyPendingWorld(context, { keyReply: () => ({ ok: true, enabled: false }) });
    net.serverUp = true;
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    await page.goto(ORIGIN + '/');
    await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
    await page.getByRole('button', { name: primaryFinish, exact: true }).waitFor({ timeout: 15000 });
    await page.waitForTimeout(2500);
    assert.ok(net.keyCalls >= 1, 'the server was asked for a key');
    assert.equal(net.starts, 1, 'a server that turned recording intake off gets the direct start');
    assert.deepEqual((await outboxCounts(page)).routes, ['direct'], 'the recording job is on the direct route');
    assert.deepEqual(worker.log, [], 'nothing goes to the cloud');
    assert.deepEqual(errors, [], 'no page errors');
    console.log('PASS intake turned off by the server: the recording starts on the direct route');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
