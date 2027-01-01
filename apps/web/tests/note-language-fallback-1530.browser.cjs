const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const { readInfo } = require('./info-wire.cjs');
const root = path.resolve(__dirname, '../dist');

const session = {
  session_id: 'demo-review', title: 'Demo review meeting', status: 'completed', review_stage: 'review_pending',
  minutes_current_version: 1, minutes_versions: [1], meeting_date: '2026-10-15', created_at: '2026-10-15T09:00:00',
  duration_seconds: 60, transcribe_status: 'completed', project: 'Demo project',
};
const segments = Array.from({ length: 5 }, (_, i) => ({
  speaker: i % 2 ? 'spk_2' : 'spk_1', start_sec: i, end_sec: i + 1, text: `Synthetic line number ${i}`,
}));
const html = '<h1>Demo review meeting</h1><p>Budget decision recorded.</p>';

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await context.route('**/*', async (route) => {
      const request = route.request(), url = new URL(request.url()), p = url.pathname;
      if (p === '/') return route.fulfill({ contentType: 'text/html', body: `<!doctype html><html lang="ko"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>` });
      if (p.startsWith('/meetings-app.')) return route.fulfill({ contentType: p.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(root + p) });
      let data = { ok: true };
      if (p.endsWith('/sessions')) data = { ok: true, sessions: [session], total: 1 };
      if (p.endsWith('/session')) data = {
        ok: true, session: {
          ...session,
          rebuild_recommendations: {
            can_retranscribe: true, can_rewrite: true,
            speech_language_changed: false, transcript_changed: false, meeting_info_changed: false,
          },
        },
      };
      if (p.endsWith('/profile-options')) data = { ok: true, audiences: [] };
      if (p.endsWith('/projects')) data = { ok: true, projects: [] };
      if (p.endsWith('/inputs')) {
        const inputs = readInfo({ session, participants: '' });
        data = { ok: true, ...inputs, memo_rev: 0, memo_lines: [] };
      }
      if (p.endsWith('/versions')) data = { ok: true, index: { current_version: 1, versions: [{ version: 1, stage: 'review_pending', files: [{ name: 'minutes.md', kind: 'main' }], trace: {} }] } };
      if (p.endsWith('/html')) data = { ok: true, version: 1, html };
      if (p.endsWith('/minutes')) data = { ok: true, version: 1, minutes: '# Demo review meeting' };
      if (p.endsWith('/chat')) data = { ok: true, messages: [], stage: 'review_pending' };
      if (p.endsWith('/transcript/segments')) data = { ok: true, segments, count: segments.length, total: segments.length, next_offset: null };
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    try {
      await page.goto('https://review.realminute.example/');
      await page.getByText('Demo review meeting', { exact: true }).first().click();
      await page.locator('section[aria-label="녹취"]').waitFor({ state: 'attached' });
      const speech = page.getByRole('button', { name: '대화 언어 한국어', exact: true });
      await speech.waitFor();
      assert.equal(await speech.isDisabled(), false, 'language button must stay usable without a stored language');
      await speech.click();
      await page.getByRole('dialog').getByText('대화 언어', { exact: true }).waitFor();
      await page.keyboard.press('Escape');
      await page.getByRole('dialog').waitFor({ state: 'detached' });
      await speech.and(page.locator(':focus')).waitFor();
      await page.getByRole('button', { name: '00:00:01 화자 2: Synthetic line number 1', exact: true }).waitFor();
      assert.equal(await page.getByRole('button', { name: '00:00:01 화자 2Synthetic line number 1', exact: true }).count(), 0, 'speaker and sentence must not be glued');
      assert.deepEqual(errors, []);
      console.log('PASS note-language-fallback-1530: usable language fallback and separated transcript names without a stored language');
    } finally {
      await context.close();
    }
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
