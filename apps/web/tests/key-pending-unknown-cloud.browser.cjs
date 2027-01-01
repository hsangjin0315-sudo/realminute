const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { keyPendingWorld, outboxCounts, ORIGIN } = require('./key-pending-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, permissions: ['microphone'] });
    const { world, net, worker } = await keyPendingWorld(context, { keyReply: () => ({ ok: true, enabled: false }), cloudShellWhileDown: false });
    net.serverUp = true;
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    await page.goto(ORIGIN + '/');
    await page.getByRole('button', { name: '녹음 시작', exact: true }).waitFor();
    await page.waitForTimeout(1000);
    net.serverUp = false;
    for (const ws of world.sockets) ws.close();
    await page.getByText('오프라인 모드', { exact: true }).first().waitFor({ timeout: 20000 });
    assert.equal(await page.getByText('녹음은 이 기기에 저장해 두었다가 연결되면 보냅니다.').count(), 0, 'no device-storage promise without cloud recording');

    await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
    await page.getByText('서버에 연결되지 않아 녹음을 시작할 수 없습니다. 연결된 뒤 다시 눌러 주세요.').first().waitFor({ timeout: 15000 });
    assert.equal(await page.getByRole('button', { name: primaryFinish, exact: true }).count(), 0, 'no recording started');
    assert.equal((await outboxCounts(page)).jobs, 0, 'no job waits on the device');
    assert.deepEqual(worker.log, [], 'nothing goes to the cloud');
    assert.deepEqual(errors, [], 'no page errors');
    console.log('PASS without evidence of cloud recording a keyless start keeps the direct route and says plainly it cannot start');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
