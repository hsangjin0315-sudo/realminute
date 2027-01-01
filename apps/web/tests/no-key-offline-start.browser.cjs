const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { keyPendingWorld, outboxCounts, until, assertCloudOrder, ORIGIN } = require('./key-pending-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, permissions: ['microphone'] });
    const { net, worker } = await keyPendingWorld(context);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    await page.goto(ORIGIN + '/');
    await page.getByText('오프라인 모드', { exact: true }).first().waitFor({ timeout: 20000 });
    assert.equal(await page.getByText('녹음을 시작할 수 없습니다').count(), 0, 'the banner no longer says recording cannot start');

    await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
    await page.getByRole('button', { name: primaryFinish, exact: true }).waitFor({ timeout: 15000 });
    await until(page, async () => (await outboxCounts(page)).chunks >= 3, 20000, 'parts stored on the device');
    assert.equal(await page.getByText('녹음을 시작할 수 없습니다').count(), 0, 'no start refusal');
    assert.equal(await page.getByText('접수하지 못했습니다').count(), 0, 'no intake refusal');
    assert.deepEqual(worker.log, [], 'nothing reaches the cloud before a key exists');
    assert.equal(net.starts, 0, 'no start request reached a server that is down');
    assert.equal(await page.evaluate(() => localStorage.getItem('realminute-intake')), null, 'no key while the server is down');

    await page.getByRole('button', { name: primaryFinish, exact: true }).click();
    const confirm = page.getByRole('dialog').getByRole('button', { name: primaryFinish });
    if (await confirm.isVisible().catch(() => false)) await confirm.click();
    await page.getByText('이 기기에 저장돼 있습니다. 보낼 수 있게 되면 자동으로 보냅니다.').first().waitFor({ timeout: 20000 });
    const stored = await outboxCounts(page);
    assert.ok(stored.chunks >= 3 && stored.jobs === 1, `the stopped recording waits on the device: ${JSON.stringify(stored)}`);
    assert.equal(worker.seal, null, 'no seal before the key');
    assert.equal(await page.getByText(/클라우드가 받지 않았습니다|운영자에게 전달하세요/).count(), 0, 'no refused parts while waiting for the key');

    net.serverUp = true;
    await page.waitForFunction(() => !!localStorage.getItem('realminute-intake'), null, { timeout: 30000 });
    assert.ok(net.keyCalls >= 1, 'the key is fetched when the link comes back');
    await until(page, () => !!worker.seal, 90000, 'the seal reaches the cloud');
    assertCloudOrder(assert, worker.log, worker.seal);
    assert.equal(worker.seal.parts, worker.parts.size, 'the seal counts every part the cloud holds');
    assert.ok(worker.parts.size >= stored.chunks, 'every part stored on the device reached the cloud');
    assert.ok(worker.start?.start?.recording_started_at, 'the start info carries the recording start');
    assert.equal(worker.start.start.anonymous, true, 'a recording started without a key is marked anonymous in its start info');
    assert.equal(worker.seal.meta.start.anonymous, true, 'the mark survives the key arriving and travels in the seal');
    await until(page, async () => (await outboxCounts(page)).jobs === 0, 60000, 'the job leaves the device outbox');
    assert.equal((await outboxCounts(page)).chunks, 0, 'the device copy is dropped after the cloud handed it over');
    assert.equal(net.starts, 0, 'the direct start route was never used');
    assert.deepEqual(errors, [], 'no page errors');
    console.log(`PASS keyless start with the server down: recorded ${worker.parts.size} parts on the device, sent start, parts and seal in order once the key arrived`);
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
