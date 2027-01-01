const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { keyPendingWorld, outboxCounts, until, KEY, ORIGIN } = require('./key-pending-world.cjs');

async function refusedAfterKeylessStart(browser, name, reply, { watchPolling = false, storedKey = null, retryAfterReenable = false } = {}) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, permissions: ['microphone'] });
  let keyReply = reply;
  const { net, worker } = await keyPendingWorld(context, { keyReply: () => keyReply });
  if (storedKey) {
    await context.addInitScript((cfg) => {
      if (!localStorage.getItem('realminute-intake')) localStorage.setItem('realminute-intake', JSON.stringify({ ...cfg, expiresAt: Date.now() / 1000 + 600 }));
    }, storedKey);
  }
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await page.goto(ORIGIN + '/');
  await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
  await page.getByRole('button', { name: primaryFinish, exact: true }).waitFor({ timeout: 15000 });
  await until(page, async () => (await outboxCounts(page)).chunks >= 3, 20000, `${name}: parts stored on the device`);
  await page.getByRole('button', { name: primaryFinish, exact: true }).click();
  const confirm = page.getByRole('dialog').getByRole('button', { name: primaryFinish });
  if (await confirm.isVisible().catch(() => false)) await confirm.click();
  await page.getByText('이 기기에 저장돼 있습니다. 보낼 수 있게 되면 자동으로 보냅니다.').first().waitFor({ timeout: 20000 });
  const stored = await outboxCounts(page);

  net.serverUp = true;
  const refusedTitle = '보내지 못했습니다: 서버가 녹음을 클라우드로 받지 않아 보내지 않았습니다';
  const refused = page.locator('section[data-notice]').filter({ has: page.getByText(refusedTitle, { exact: true }) });
  await refused.first().waitFor({ timeout: 90000 });
  await refused.first().locator('[role="alert"], [role="status"]').filter({ hasText: refusedTitle }).first().waitFor();
  await refused.first().locator('[data-notice-description]').filter({ hasText: /음성은 이 기기에 있습니다\.$/ }).waitFor();
  await page.getByRole('button', { name: '음성 파일 저장' }).first().waitFor({ timeout: 10000 });
  const kept = await outboxCounts(page);
  assert.equal(kept.jobs, 1, `${name}: the job stays on the device`);
  assert.ok(kept.chunks >= stored.chunks, `${name}: every stored part stays on the device: ${JSON.stringify({ stored, kept })}`);
  assert.deepEqual(worker.log, [], `${name}: nothing was sent to the cloud`);
  if (watchPolling) {
    await page.waitForTimeout(16000);
    const asked = net.keyCalls;
    await page.waitForTimeout(32000);
    assert.equal(net.keyCalls, asked, `${name}: the refused job stops asking for a key`);
  }
  if (retryAfterReenable) {
    keyReply = KEY;
    await page.getByRole('button', { name: '다시 보내기' }).first().click();
    await until(page, () => !!worker.seal, 90000, `${name}: the retried recording is sealed once recording is turned on again`);
    await until(page, async () => (await outboxCounts(page)).jobs === 0, 60000, `${name}: the retried job leaves the device outbox`);
  }
  assert.deepEqual(errors, [], `${name}: no page errors`);
  await context.close();
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    await refusedAfterKeylessStart(browser, 'intake turned off', { ok: true, enabled: false }, { watchPolling: true, retryAfterReenable: true });
    await refusedAfterKeylessStart(browser, 'a key without recording, with an expiring one kept on the device', { ...KEY, key: 'example-plain-key', record: false },
      { storedKey: { url: ORIGIN, key: 'example-plain-key', record: false } });
    console.log('PASS a keyless recording whose key request is answered without a recording key is refused and kept on the device');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
