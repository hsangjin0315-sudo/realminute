const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const FILE = { name: 'agenda.txt', mimeType: 'text/plain', buffer: Buffer.from('Synthetic agenda.') };

async function open(browser, opts = {}) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, permissions: ['microphone'] });
  const world = meetingWorld(opts);
  await world.install(context);
  const calls = [];
  await context.route('**/api/meetings/profile-options', (route) => route.fulfill({ json: { ok: true, audiences: [], short_confirm_sec: 60 } }));
  await context.route('**/api/meetings/attachments?*', (route) => route.fulfill({ json: { ok: true, attachments: [] } }));
  await context.route('**/api/meetings/photos?*', (route) => route.fulfill({ json: { ok: true, photos: [] } }));
  await context.route('**/api/meetings/versions?*', (route) => route.fulfill({ json: { ok: true, versions: [], current_version: 1 } }));
  await context.route('**/api/meetings/attachment?*', async (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    const params = new URL(route.request().url()).searchParams;
    calls.push({ kind: 'attachment', sid: params.get('session_id') });
    return route.fulfill({ json: { ok: true, attachment_id: 'inputs/attachments/agenda.txt', attachments: ['inputs/attachments/agenda.txt'] } });
  });
  await context.route('**/api/meetings/photo?*', (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    calls.push({ kind: 'photo', sid: new URL(route.request().url()).searchParams.get('session_id') });
    return route.fulfill({ json: { ok: true, photos: ['001.jpg'] } });
  });
  return { context, world, calls, page: await context.newPage() };
}

async function pickMaterial(page) {
  await page.getByRole('button', { name: '올리기', exact: true }).click();
  const [chooser] = await Promise.all([
    page.waitForEvent('filechooser'),
    page.getByRole('dialog', { name: '첨부할 자료 고르기' }).getByRole('button', { name: '관련 자료' }).click(),
  ]);
  await chooser.setFiles(FILE);
}

async function staleRecordingSid(browser) {
  const { context, world, calls, page } = await open(browser);
  await context.addInitScript(() => {
    try { localStorage.setItem('ax-meetings-last-session', 'example-finished-1'); } catch {}
  });
  await page.goto(`${ORIGIN}/`);
  await page.getByRole('button', { name: '녹음 시작', exact: true }).waitFor();
  await pickMaterial(page);
  for (let i = 0; i < 50 && !calls.length; i++) await page.waitForTimeout(100);
  assert.notEqual(calls[0]?.sid, 'example-finished-1', 'the material does not go to the previous meeting');
  await page.getByRole('button', { name: '녹음 시작', exact: true }).waitFor({ timeout: 5000 });
  const prepared = world.prepared()?.session_id;
  assert.ok(prepared, 'picking a material prepares a new meeting');
  assert.deepEqual(calls.map((c) => c.sid), [prepared], 'the material goes to the prepared meeting, not the previous one');
  await context.close();
}

async function cloudFiles(context) {
  const seen = { started: [], files: [] };
  const done = new Set();
  await context.route('**/intake/v1/items/**', async (route) => {
    const request = route.request();
    const rest = new URL(request.url()).pathname.split('/intake/v1/items/')[1].split('/');
    if (rest[1] === 'start') seen.started.push(rest[0]);
    if (rest[1] === 'seal') {
      const meta = request.postDataJSON()?.meta;
      if (meta?.kind === 'photo' || meta?.kind === 'attachment') {
        seen.files.push({ id: rest[0], ...meta });
        done.add(rest[0]);
        return route.fulfill({ json: { ok: true, sealed: true } });
      }
    }
    if (request.method() === 'GET' && rest.length === 1 && done.has(rest[0])) {
      return route.fulfill({ json: { ok: true, parts: [0], sealed: true, done: true, session_id: 'example-cloud-meeting' } });
    }
    return route.fallback();
  });
  return seen;
}

async function cloudRecording(browser) {
  const { context, calls, page } = await open(browser, { finished: [], intake: true });
  const seen = await cloudFiles(context);
  await context.route('**/api/meetings/start', (route) => route.abort('connectionrefused'));
  await page.goto(`${ORIGIN}/`);
  await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
  await page.getByText('서버가 녹음을 받으면 이 노트를 그 회의로 옮깁니다').waitFor({ timeout: 10000 });
  await page.getByRole('button', { name: '올리기', exact: true }).click();
  assert.ok(!(await page.getByRole('dialog', { name: '첨부할 자료 고르기' }).getByRole('button', { name: '사진' }).isDisabled()), 'photos can be added during a cloud recording');
  assert.ok(!(await page.getByRole('dialog', { name: '첨부할 자료 고르기' }).getByRole('button', { name: '관련 자료' }).isDisabled()), 'materials can be added during a cloud recording');
  await page.keyboard.press('Escape');
  const toasts = page.getByRole('region', { name: /^알림/ });
  await page.getByLabel('관련 자료 선택').setInputFiles(FILE);
  await toasts.getByText('관련 자료를 자료 묶음에 올렸습니다.').waitFor({ timeout: 15000 });
  assert.equal(await toasts.getByText('관련 자료를 회의에 넣는 중입니다.').count(), 0, 'the result replaces the in-progress notice');
  await page.getByLabel('사진 선택').setInputFiles({ name: 'photo.png', mimeType: 'image/png', buffer: Buffer.from('synthetic') });
  await toasts.getByText('사진을 자료 묶음에 올렸습니다.').waitFor({ timeout: 15000 });
  assert.ok(await page.getByText('녹음 중', { exact: true }).first().isVisible(), 'the results show while the recording goes on');
  assert.equal(seen.started.length, 1, 'one cloud recording');
  assert.deepEqual(seen.files.map((f) => [f.kind, f.item, f.session_id]), [
    ['attachment', seen.started[0], undefined], ['photo', seen.started[0], undefined],
  ], 'both files follow the cloud recording, not a meeting the device guessed');
  assert.deepEqual(calls, [], 'nothing goes to the meeting server directly');
  await context.close();
}

async function cloudPrepared(browser) {
  const { context, world, calls, page } = await open(browser, { finished: [], intake: true });
  const seen = await cloudFiles(context);
  await page.goto(`${ORIGIN}/`);
  await page.getByRole('button', { name: '녹음 시작', exact: true }).waitFor();
  await pickMaterial(page);
  await page.getByRole('region', { name: /^알림/ }).getByText('관련 자료를 자료 묶음에 올렸습니다.').waitFor({ timeout: 15000 });
  const prepared = world.prepared()?.session_id;
  assert.ok(prepared, 'picking a material prepares a new meeting');
  assert.deepEqual(seen.files.map((f) => [f.kind, f.session_id, f.filename]), [['attachment', prepared, 'agenda.txt']]);
  assert.deepEqual(calls, [], 'with an intake key the material goes through the cloud');
  await context.close();
}

async function finishingHold(browser) {
  const { context, page } = await open(browser, { finished: [] });
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  await context.route('**/api/meetings/stop', async (route) => { await gate; await route.fallback(); });
  await page.goto(`${ORIGIN}/`);
  await page.getByRole('button', { name: '올리기', exact: true }).waitFor();
  await page.getByRole('button', { name: '녹음 시작', exact: true }).click();
  await page.getByText('녹음 중', { exact: true }).first().waitFor({ timeout: 10000 });
  await page.getByRole('button', { name: primaryFinish, exact: true }).first().click();
  const confirm = page.getByRole('dialog').getByRole('button', { name: primaryFinish });
  if (await confirm.count()) await confirm.click();
  await page.locator('[data-record-start]').waitFor({ timeout: 10000 });
  await page.waitForTimeout(500);
  assert.equal(await page.getByRole('button', { name: '올리기', exact: true }).count(), 0, 'no upload trigger while the finished meeting is held');
  release();
  await page.getByRole('button', { name: '녹음만 보관', exact: true }).click();
  await page.getByRole('button', { name: '새 회의', exact: true }).click();
  await page.locator('[data-record-start]').waitFor({ timeout: 10000 });
  await page.getByRole('button', { name: '올리기', exact: true }).waitFor({ timeout: 10000 });
  await context.close();
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const only = process.argv[2];
    if (!only || only === 'A') await staleRecordingSid(browser);
    if (!only || only === 'B') await cloudRecording(browser);
    if (!only || only === 'C') await finishingHold(browser);
    if (!only || only === 'D') await cloudPrepared(browser);
    console.log('PASS upload-menu-858: uploads follow the device meeting, files go through the cloud when a key exists, including during a cloud recording');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
