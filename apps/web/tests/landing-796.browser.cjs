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
    const starts = [];
    page.on('request', (r) => { if (new URL(r.url()).pathname.endsWith('/api/meetings/start')) starts.push(r.postDataJSON()); });
    const recordButton = page.getByRole('button', { name: '녹음 시작', exact: true });

    await page.goto(`${ORIGIN}/`);
    await page.getByText('회의를 고르세요', { exact: true }).waitFor();
    await recordButton.waitFor();
    await page.waitForTimeout(800);
    assert.equal(starts.length, 0, 'loading the page creates no meeting');
    assert.equal(await page.locator('[data-note-view="none"]').count(), 1);

    await page.getByRole('button', { name: '계정 메뉴', exact: true }).click();
    await page.getByRole('menuitem', { name: '녹음 설정', exact: true }).click();
    const sheet = page.getByRole('dialog', { name: '녹음 설정' });
    await sheet.waitFor();
    assert.ok(await sheet.getByText('대화 언어', { exact: true }).count() > 0, 'the sheet holds the recording-only fields');
    assert.ok(await sheet.getByText('공유 대상', { exact: true }).count() > 0);
    await sheet.getByRole('button', { name: '닫기', exact: true }).click();

    await page.getByRole('button', { name: '새 회의', exact: true }).click();
    await page.waitForFunction(() => !!document.querySelector('[data-note-sid]'));
    const prepared = world.prepared()?.session_id;
    assert.ok(prepared, '「+ 새 회의」 prepares a meeting');
    assert.equal(await shownSid(page), prepared, 'the prepared meeting opens in the one note screen');
    assert.equal(starts.filter((b) => b?.prepare).length, 1);
    await page.locator('#note-title:enabled').waitFor();
    await recordButton.waitFor();

    await page.getByRole('button', { name: /Example finished meeting A/ }).first().click();
    await page.waitForFunction(() => document.querySelector('[data-note-sid]')?.getAttribute('data-note-sid')?.startsWith('example-finished-'));
    assert.equal(await recordButton.count(), 0, 'another meeting carries no recording dock');
    assert.deepEqual(errors, []);
    console.log('PASS landing-796: empty landing with the dock, recording settings sheet, 「+ 새 회의」 opens the prepared meeting, no dock on other meetings');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
