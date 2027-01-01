const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { keyPendingWorld, outboxCounts, until, assertCloudOrder, ORIGIN } = require('./key-pending-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, permissions: ['microphone'] });
    const { net, worker } = await keyPendingWorld(context, { originDown: true });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    await page.goto(ORIGIN + '/');
    await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
    await page.getByRole('button', { name: primaryFinish, exact: true }).waitFor({ timeout: 15000 });
    await until(page, async () => (await outboxCounts(page)).chunks >= 3, 20000, 'parts stored on the device');

    await page.reload();
    await page.waitForTimeout(3000);
    const kept = await outboxCounts(page);
    assert.ok(kept.chunks >= 3 && kept.jobs === 1, `the closed recording is still on the device: ${JSON.stringify(kept)}`);
    assert.deepEqual(worker.log, [], 'nothing reaches the cloud before a key exists');
    assert.equal(await page.getByText(/클라우드가 받지 않았습니다|운영자에게 전달하세요|cloud-refused/).count(), 0, 'the reopened recording is not refused');

    net.serverUp = true;
    await until(page, () => !!worker.seal, 90000, 'the resumed recording is sealed');
    assertCloudOrder(assert, worker.log, worker.seal);
    assert.equal(worker.seal.parts, worker.parts.size, 'the seal counts every part the cloud holds');
    assert.ok(worker.parts.size >= kept.chunks, 'every part kept on the device reached the cloud');
    await until(page, async () => (await outboxCounts(page)).jobs === 0, 60000, 'the job leaves the device outbox');
    assert.equal((await outboxCounts(page)).chunks, 0, 'the device copy is dropped after the cloud handed it over');
    assert.equal(net.starts, 0, 'the direct start route was never used');
    assert.deepEqual(errors, [], 'no page errors');
    console.log(`PASS key-pending recording closed mid-way while the cloud answered 503 for the server: resumed after reload, ${worker.parts.size} parts sealed once the key arrived`);
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
