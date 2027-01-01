const assert = require('node:assert/strict');
const { memoRead, memoStore } = require('./memo-wire.cjs');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');
const { readInfo } = require('./info-wire.cjs');

const base = { status: 'completed', meeting_date: '2026-10-15', created_at: '2026-10-15T09:00:00', duration_seconds: 600, transcribe_status: 'completed', project: 'Demo project' };
const sessions = [
  { ...base, session_id: 'demo-edit', title: 'Demo edit meeting', review_stage: 'review_pending', minutes_current_version: 1, minutes_versions: [1] },
  { ...base, session_id: 'demo-idle', title: 'Demo idle meeting', review_stage: 'idle', minutes_current_version: 2, minutes_versions: [2] },
  { ...base, session_id: 'demo-failed', title: 'Demo failed meeting', review_stage: 'failed', minutes_current_version: 2, minutes_versions: [2] },
];
const longHtml = '<h1>Demo</h1><p>Started at 13:30 sharp.</p>' + '<p>Filler line number.</p>'.repeat(200);
const segments = Array.from({ length: 10 }, (_, i) => ({ speaker: 'spk_1', start_sec: i, end_sec: i + 1, text: `Synthetic line ${i}` }));

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] });
  try {
    const context = await browser.newContext({ viewport: { width: 393, height: 844 }, permissions: ['microphone'], isMobile: true, hasTouch: true });
    const world = meetingWorld({ finished: [] });
    await world.install(context);
    await context.routeWebSocket('**/api/meetings/ws**', (ws) => ws.close());
    const mine = (sid) => sessions.find((s) => s.session_id === sid);
    const revises = [];
    await context.route('**/*', async (route) => {
      const request = route.request(), url = new URL(request.url()), p = url.pathname;
      if (p === '/') return route.fulfill({ contentType: 'text/html', body: '<!doctype html><html lang="ko"><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
      if (url.origin !== ORIGIN || p.startsWith('/meetings-app.')) return route.fallback();
      if (request.method() === 'POST' && p.endsWith('/revise')) {
        revises.push(request.postDataJSON());
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true, job_id: 'j-synth' }) });
      }
      if (request.method() === 'POST' && p.endsWith('/preview')) {
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ ok: true, html: '<p>Synthetic preview</p>', errors: [] }) });
      }
      const sid = url.searchParams.get('id') || url.searchParams.get('session_id') || '';
      const one = mine(sid);
      const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
      if (p.endsWith('/sessions')) {
        const live = [...world.sessions.values()].filter((s) => s.status === 'preparing' || s.status === 'recording');
        return json({ ok: true, sessions: [...live, ...sessions], total: live.length + sessions.length });
      }
      if (!one && !p.endsWith('/transcript/segments')) return route.fallback();
      if (p.endsWith('/audio')) return json({ ok: false, error: 'No audio' }, 404);
      if (p.endsWith('/session')) return json({ ok: true, session: one });
      if (p.endsWith('/inputs')) return json({ ok: true, memo_blocks: [], ...memoRead([]), ...readInfo({ session: one, participants: '' }) });
      if (p.endsWith('/versions')) return json({ ok: true, index: { current_version: one.minutes_current_version, versions: one.minutes_versions.map((v) => ({ version: v, stage: 'review_pending', files: [{ name: 'minutes.md', kind: 'main' }] })) } });
      if (p.endsWith('/html')) return json({ ok: true, version: one.minutes_current_version, html: one.session_id === 'demo-edit' ? longHtml : '<h1>Demo</h1>' });
      if (p.endsWith('/minutes')) return json({ ok: true, version: one.minutes_current_version, minutes: '# Demo\n\nSynthetic body.' });
      if (p.endsWith('/chat')) return json({ ok: true, messages: [], stage: one.review_stage || 'idle' });
      if (p.endsWith('/transcript/segments')) return json({ ok: true, segments, count: segments.length, total: segments.length, next_offset: null });
      return route.fallback();
    });
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    const abandonedAudio = (r) => new URL(r.url()).pathname === '/api/meetings/audio' && r.failure()?.errorText === 'net::ERR_ABORTED';
    page.on('requestfailed', (r) => { if (!abandonedAudio(r)) errors.push(`reqfail ${r.url()} ${r.failure()?.errorText}`); });
    await page.goto(ORIGIN + '/');

    await page.getByText('Demo edit meeting', { exact: true }).first().click();
    const toolbar = page.getByRole('toolbar', { name: '회의록 동작' });
    await toolbar.waitFor({ timeout: 10000 });
    assert.equal(await toolbar.evaluate((el) => getComputedStyle(el).position), 'static', 'phone toolbar flows with the document');
    await page.getByRole('button', { name: '편집' }).click();
    const source = page.getByRole('textbox', { name: '원문', exact: true });
    await source.waitFor({ timeout: 10000 });
    await source.fill(`${await source.inputValue()}\n- Synthetic edit line.`);
    const save = page.getByRole('button', { name: '저장' });
    await save.scrollIntoViewIfNeeded();
    assert.ok(await save.isVisible(), 'save is reachable');
    assert.ok(await save.isEnabled(), 'save enables after a change');
    assert.ok(await page.getByRole('button', { name: /취소|닫기/ }).first().isVisible(), 'close stays reachable');
    await page.getByRole('radio', { name: '미리보기', exact: true }).click();
    await page.getByText('Synthetic preview').waitFor({ timeout: 10000 });
    await page.getByRole('radio', { name: '원문', exact: true }).click();
    await source.waitFor({ timeout: 10000 });
    const topBefore = await toolbar.evaluate((el) => el.getBoundingClientRect().top);
    await page.evaluate(() => window.scrollTo(0, 1500));
    await page.waitForTimeout(400);
    const scrolled = await page.evaluate(() => {
      const bar = document.querySelector('[role="toolbar"][aria-label="회의록 동작"]');
      const box = bar.getBoundingClientRect();
      const mid = document.elementFromPoint(window.innerWidth / 2, window.innerHeight / 2);
      return {
        toolbarTop: box.top,
        centerInDoc: !!mid?.closest('.minutes-doc, textarea'),
        overflow: document.documentElement.scrollWidth - window.innerWidth,
      };
    });
    assert.ok(scrolled.toolbarTop < topBefore, `editing toolbar flows with the doc (${topBefore} -> ${scrolled.toolbarTop})`);
    assert.ok(scrolled.centerInDoc, 'viewport center shows document content, not a floating bar');
    assert.ok(scrolled.overflow <= 1, `no horizontal overflow (${scrolled.overflow})`);
    await save.scrollIntoViewIfNeeded();
    assert.ok(await save.isEnabled(), 'save stays reachable after scrolling');

    for (const [title, sid, text] of [
      ['Demo idle meeting', 'demo-idle', 'Synthetic idle follow-up'],
      ['Demo failed meeting', 'demo-failed', 'Synthetic failed follow-up'],
    ]) {
      await page.getByRole('button', { name: '목록으로' }).click();
      await page.getByText(title, { exact: true }).first().click();
      await page.getByRole('radio', { name: '대화' }).first().click();
      const input = page.locator('#ws-chat-input-past');
      await input.waitFor({ timeout: 10000 });
      await input.fill(text);
      await page.getByRole('button', { name: '보내기', exact: true }).click();
      await page.waitForTimeout(800);
    }
    assert.equal(revises.length, 2, `two revise sends captured (${revises.length})`);
    assert.equal(revises[0].session_id, 'demo-idle');
    assert.match(revises[0].request_text, /Synthetic idle follow-up/);
    assert.equal(revises[1].session_id, 'demo-failed');
    assert.match(revises[1].request_text, /Synthetic failed follow-up/);

    assert.deepEqual(errors, []);
    await context.close();
    console.log('PASS doc-toolbar: phone editing flows without overlap; idle/failed chat sends hit /revise.');
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
