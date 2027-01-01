const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

async function open(browser, { saved = false } = {}) {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  await context.addInitScript(() => {
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
      enumerateDevices: async () => [],
      getUserMedia: async () => ({ getTracks: () => [{ stop() {} }], getAudioTracks: () => [] }),
    } });
    window.AudioContext = class {
      createMediaStreamSource() { return { connect() {} }; }
      createAnalyser() { return { fftSize: 256, frequencyBinCount: 128, getByteTimeDomainData(values) { values.fill(128); } }; }
      close() { return Promise.resolve(); }
    };
    window.MediaRecorder = class {
      static isTypeSupported() { return true; }
      state = 'inactive';
      start() {
        this.state = 'recording';
        queueMicrotask(() => this.ondataavailable?.({ data: new Blob(['synthetic audio'], { type: 'audio/webm' }) }));
      }
      stop() { this.state = 'inactive'; queueMicrotask(() => this.onstop?.()); }
    };
    window.Audio = class extends EventTarget {
      duration = 5;
      set src(_value) { queueMicrotask(() => this.dispatchEvent(new Event('loadedmetadata'))); }
    };
  });
  const world = meetingWorld({ finished: saved ? ['Example short recording'] : [] });
  if (saved) world.sessions.get('example-finished-1').duration_seconds = 5;
  await world.install(context);
  const requests = [];
  await context.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><html lang="ko"><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
    if (url.pathname.endsWith('/profile-options')) return route.fulfill({ json: { ok: true, audiences: [], short_confirm_sec: 60 } });
    if (url.pathname.endsWith('/upload')) return route.fulfill({ json: { ok: true, session_id: url.searchParams.get('prepared_session_id') } });
    if (url.pathname.endsWith('/transcribe')) {
      const body = route.request().postDataJSON();
      requests.push(body);
      return route.fulfill({ status: body.force_short ? 400 : 422, json: {
        ok: false, block: body.force_short ? 'test-blocked' : 'recording-too-short', error: 'Synthetic host blocks transcription',
      } });
    }
    return route.fallback();
  });
  const page = await context.newPage();
  const errors = [], dialogs = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('dialog', async (dialog) => { dialogs.push(dialog.message()); await dialog.dismiss(); });
  await page.goto(ORIGIN + (saved ? '/#past-example-finished-1' : '/'));
  return { context, page, world, requests, errors, dialogs };
}

async function recordShort(page) {
  await page.getByRole('button', { name: '새 회의', exact: true }).click();
  await page.locator('#note-title').waitFor();
  await page.getByRole('button', { name: /^(새 )?녹음 시작$/ }).click();
  await page.getByRole('button', { name: primaryFinish, exact: true }).click();
  await page.getByRole('dialog').getByRole('button', { name: primaryFinish }).click();
  await page.getByRole('group', { name: '짧은 녹음 확인', exact: true }).waitFor();
  return page.locator('[data-note-sid]').getAttribute('data-note-sid');
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const a = await open(browser);
    const sids = [];
    for (let i = 0; i < 2; i++) {
      sids.push(await recordShort(a.page));
      assert.deepEqual((await a.page.getByRole('group', { name: '짧은 녹음 확인', exact: true })
        .getByRole('button').allTextContents()).map((label) => label.trim()), ['회의록 만들기', '녹음만 보관', '삭제']);
      await a.page.getByRole('group', { name: '짧은 녹음 확인', exact: true }).getByRole('button', { name: '회의록 만들기', exact: true }).click();
      await a.page.getByText(/작업을 시작하지 못했습니다.*Synthetic host blocks transcription/).waitFor();
      assert.equal(await a.page.getByRole('dialog', { name: '짧은 녹음 확인' }).count(), 0);
      assert.equal(a.requests.length, i + 1);
      assert.equal(a.requests[i].session_id, sids[i]);
      assert.equal(a.requests[i].force_short, true);
      await a.page.getByRole('button', { name: '목록으로', exact: true }).first().click();
    }
    assert.notEqual(sids[0], sids[1]);
    assert.ok(sids.every((sid) => a.world.sessions.get(sid)?.status === 'completed'));
    assert.deepEqual(a.dialogs, []);
    assert.deepEqual(a.errors, []);
    await a.context.close();

    const b = await open(browser, { saved: true });
    await b.page.locator('[data-make-minutes]').click();
    const dialog = b.page.getByRole('dialog', { name: '짧은 녹음 확인', exact: true });
    await dialog.getByRole('button', { name: '돌아가기', exact: true }).click();
    await dialog.waitFor({ state: 'detached' });
    await b.page.getByText('진행하지 않았습니다. 짧은 녹음과 입력은 보관했습니다.', { exact: true }).waitFor();
    assert.equal(b.requests.length, 1);
    assert.equal(b.world.sessions.get('example-finished-1')?.status, 'completed');
    await b.page.locator('[data-make-minutes]').click();
    await dialog.getByRole('button', { name: '그래도 만들기', exact: true }).click();
    await b.page.getByText(/다시 (만들기를|작성을) 시작하지 못했습니다.*Synthetic host blocks transcription/).waitFor();
    assert.equal(b.requests.length, 3);
    assert.deepEqual(b.requests[2], { ...b.requests[1], force_short: true });
    assert.deepEqual(b.dialogs, []);
    assert.deepEqual(b.errors, []);
    await b.context.close();

    const c = await open(browser);
    await c.page.getByRole('button', { name: '새 회의', exact: true }).click();
    await c.page.locator('#note-title').waitFor();
    await c.page.locator('#mtg-file').setInputFiles({ name: 'short.wav', mimeType: 'audio/wav', buffer: Buffer.from('synthetic audio') });
    await c.page.getByRole('button', { name: '회의록 만들기', exact: true }).click();
    await c.page.getByRole('group', { name: '짧은 파일 확인', exact: true }).waitFor();
    assert.deepEqual((await c.page.getByRole('group', { name: '짧은 파일 확인', exact: true })
      .getByRole('button').allTextContents()).map((label) => label.trim()), ['회의록 만들기', '나중에 만들기', '선택 취소']);
    await c.page.getByRole('group', { name: '짧은 파일 확인', exact: true }).getByRole('button', { name: '회의록 만들기', exact: true }).click();
    await c.page.getByText(/작업을 시작하지 못했습니다.*Synthetic host blocks transcription/).waitFor();
    assert.equal(c.requests.length, 1);
    assert.equal(c.requests[0].force_short, true);
    assert.equal(await c.page.getByRole('dialog', { name: '짧은 녹음 확인' }).count(), 0);
    assert.deepEqual(c.dialogs, []);
    assert.deepEqual(c.errors, []);
    await c.context.close();
    console.log('PASS short recording confirmation: one gate click, server error, next recording, saved document cancellation and retry, upload');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
