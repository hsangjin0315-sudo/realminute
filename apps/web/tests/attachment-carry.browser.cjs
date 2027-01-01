const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, permissions: ['microphone'] });
    const page = await context.newPage();
    const dialogs = [];
    page.on('dialog', async (dialog) => { dialogs.push(dialog.message()); await dialog.dismiss(); });
    let requested;
    const transcribeSeen = new Promise((resolve) => { requested = resolve; });
    const uploads = [];
    await meetingWorld().install(context);
    await context.route('**/api/meetings/profile-options', (route) => route.fulfill({ json: { ok: true, audiences: [], short_confirm_sec: 1 } }));
    await context.route('**/api/meetings/attachment?*', (route) => {
      const params = new URL(route.request().url()).searchParams;
      uploads.push({ sid: params.get('session_id'), filename: params.get('filename') });
      return route.fulfill({ json: { ok: true, attachment_id: 'inputs/attachments/agenda.txt', attachments: ['inputs/attachments/agenda.txt'] } });
    });
    await context.route('**/api/meetings/attachments?*', (route) => route.fulfill({ json: { ok: true, attachments: [] } }));
    await context.route('**/api/meetings/transcribe', (route) => { requested(route.request().postDataJSON()); return route.fallback(); });
    await page.goto(`${ORIGIN}/`);

    await page.getByRole('button', { name: '올리기', exact: true }).click();
    const attachmentPicker = page.getByRole('dialog', { name: '첨부할 자료 고르기' });
    const [chooser] = await Promise.all([
      page.waitForEvent('filechooser'),
      attachmentPicker.getByRole('button', { name: '관련 자료' }).click(),
    ]);
    await chooser.setFiles({ name: 'agenda.txt', mimeType: 'text/plain', buffer: Buffer.from('Synthetic agenda.') });
    for (let i = 0; i < 100 && !uploads.length; i++) await page.waitForTimeout(100);
    await attachmentPicker.waitFor({ state: 'detached' });

    await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
    await page.getByRole('button', { name: primaryFinish, exact: true }).waitFor({ timeout: 10000 });
    await page.waitForTimeout(2500);
    await page.getByRole('button', { name: primaryFinish, exact: true }).click();
    await page.getByRole('dialog').getByRole('button', { name: primaryFinish }).click();

    const body = await transcribeSeen;
    assert.deepEqual(dialogs, [], 'a file picked before the recording needs no confirmation');
    assert.deepEqual(uploads.map((u) => u.filename), ['agenda.txt'], 'the picked file is uploaded once');
    assert.equal(uploads[0].sid, body.session_id, 'the file belongs to the meeting that was recorded');
    console.log('PASS attachment-carry: a file uploaded before recording belongs to the recorded meeting without a prompt');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
