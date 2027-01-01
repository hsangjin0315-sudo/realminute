const { primaryFinish } = require('./recording-finish-labels.cjs');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

async function open(browser, viewport) {
  const context = await browser.newContext({ viewport });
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
  const world = meetingWorld();
  await world.install(context);
  await context.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><html lang="ko"><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
    if (url.pathname.endsWith('/profile-options')) return route.fulfill({ json: { ok: true, audiences: [], short_confirm_sec: 60 } });
    if (url.pathname.endsWith('/upload')) return route.fulfill({ json: { ok: true, session_id: url.searchParams.get('prepared_session_id') } });
    return route.fallback();
  });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await page.goto(`${ORIGIN}/`);
  return { context, page, errors };
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const { context, page, errors } = await open(browser, { width: 1240, height: 500 });
    await page.getByRole('button', { name: '새 회의', exact: true }).click();
    await page.locator('#note-title').waitFor();
    await page.getByRole('button', { name: /^(새 )?녹음 시작$/ }).click();
    await page.getByRole('button', { name: primaryFinish, exact: true }).click();
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.getByRole('dialog').getByRole('button', { name: primaryFinish }).click();
    const keep = page.getByRole('group', { name: '짧은 녹음 확인', exact: true }).getByRole('button', { name: '녹음만 보관', exact: true });
    await keep.waitFor();
    assert.ok(await page.evaluate(() => document.documentElement.scrollHeight > window.innerHeight), 'the note is long enough to scroll');
    assert.equal(await page.evaluate(() => window.scrollY), 0);
    assert.equal(await keep.evaluate((button) => button === document.activeElement), true);
    assert.deepEqual(errors, []);
    await context.close();
    console.log('PASS short recording confirmation keeps the page where it was');
  } finally { await browser.close(); }
})().catch((error) => { console.error(error); process.exit(1); });
