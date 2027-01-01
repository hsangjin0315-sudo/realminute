const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const { readInfo } = require('./info-wire.cjs');
const root = path.resolve(__dirname, '../dist');
const ORIGIN = 'https://review.realminute.example';

const session = {
  session_id: 'demo-highlight', title: 'Synthetic highlight meeting', status: 'completed',
  review_stage: 'review_pending', minutes_current_version: 1, minutes_versions: [1],
  meeting_date: '2026-10-15', duration_seconds: 60, transcribe_status: 'completed',
};
const segments = [
  { speaker: 'spk_1', start_sec: 1, end_sec: 4, text: 'Synthetic first sentence' },
  { speaker: 'spk_2', start_sec: 4, end_sec: 8, text: 'Synthetic second sentence' },
];

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    let highlights = [];
    await context.route('**/*', async (route) => {
      const request = route.request(), p = new URL(request.url()).pathname;
      if (p === '/') {
        return route.fulfill({ contentType: 'text/html', body: '<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
      }
      if (p.startsWith('/meetings-app.')) {
        return route.fulfill({ contentType: p.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(root + p) });
      }
      let body = null;
      try { body = request.postDataJSON(); } catch {}
      let data = { ok: true };
      if (p.endsWith('/sessions')) data = { ok: true, sessions: [session], total: 1 };
      if (p.endsWith('/session')) data = { ok: true, session };
      if (p.endsWith('/profile-options')) data = { ok: true, audiences: [] };
      if (p.endsWith('/projects')) data = { ok: true, projects: [] };
      if (p.endsWith('/inputs')) data = { ok: true, ...readInfo({ session, participants: '' }), memo_rev: 0, memo_lines: [] };
      if (p.endsWith('/versions')) data = { ok: true, index: { current_version: 1, versions: [{ version: 1, stage: 'review_pending', files: [{ name: 'minutes.md', kind: 'main' }] }] } };
      if (p.endsWith('/minutes')) data = { ok: true, version: 1, minutes: '# Synthetic highlight meeting' };
      if (p.endsWith('/chat')) data = { ok: true, messages: [], stage: 'review_pending' };
      if (p.endsWith('/transcript/segments')) data = { ok: true, segments, count: segments.length, total: segments.length, next_offset: null, highlights };
      if (p.endsWith('/transcript/highlight')) {
        const idx = body?.index, on = body?.highlight;
        assert.equal(body?.session_id, session.session_id);
        assert.ok(Number.isInteger(idx) && idx >= 0 && idx < segments.length && typeof on === 'boolean');
        const held = new Set(highlights);
        if (on) held.add(idx); else held.delete(idx);
        highlights = [...held].sort((a, b) => a - b);
        data = { ok: true, session_id: session.session_id, index: idx, highlight: on, highlights };
      }
      return route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (error) => errors.push(error.message));
    await page.goto(`${ORIGIN}/`);
    await page.getByText('Synthetic highlight meeting', { exact: true }).first().click();
    const line = page.getByRole('button', { name: '00:00:04 화자 2: Synthetic second sentence' });
    await line.waitFor({ timeout: 15000 });
    const toggle = () => page.locator('[data-seg="1"] [data-highlight-toggle]');
    assert.equal(await toggle().getAttribute('aria-pressed'), 'false', 'nothing is highlighted before a person marks it');

    await toggle().click();
    await page.waitForFunction(() => document.querySelector('[data-seg="1"] [data-highlight-toggle]')?.getAttribute('aria-pressed') === 'true');
    assert.equal(await toggle().getAttribute('aria-label'), '하이라이트 해제');
    await page.reload();
    await line.waitFor({ timeout: 15000 });
    assert.equal(await toggle().getAttribute('aria-pressed'), 'true', 'the mark survives a reload');

    await toggle().click();
    await page.waitForFunction(() => document.querySelector('[data-seg="1"] [data-highlight-toggle]')?.getAttribute('aria-pressed') === 'false');
    await page.reload();
    await line.waitFor({ timeout: 15000 });
    assert.equal(await toggle().getAttribute('aria-pressed'), 'false', 'the cleared mark survives a reload');
    assert.deepEqual(errors, []);
    console.log('transcript highlight: a person marks, reloads, clears and reloads');
  } finally {
    await browser.close();
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
