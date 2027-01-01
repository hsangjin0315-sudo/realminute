const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { chromium } = require('playwright');
const root = path.resolve(__dirname, '../dist');

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-chat-dock-'));
const audioBody = (() => {
  const file = path.join(tmp, 'dock.webm');
  execFileSync('ffmpeg', ['-y', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
    'sine=frequency=330:duration=60', '-c:a', 'libopus', '-f', 'webm', file]);
  return fs.readFileSync(file);
})();

const session = {
  session_id: 'demo-chat', title: 'Demo chat meeting', status: 'completed', review_stage: 'review_pending',
  minutes_current_version: 1, meeting_date: '2026-10-15', created_at: '2026-10-15T09:00:00',
  duration_seconds: 60, transcribe_status: 'completed',
};
const messages = Array.from({ length: 40 }, (_, i) => ({
  id: `m-${i}`, ts: Date.now() - (40 - i) * 1000,
  role: i % 2 ? 'user' : 'agent', kind: 'stage', text: `Synthetic chat line number ${i}`,
}));
const html = '<h1>Demo chat meeting</h1><p>Budget decision recorded.</p>';

async function open(browser, width, height) {
  const context = await browser.newContext({ viewport: { width, height } });
  await context.route('**/*', async (route) => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname;
    if (p === '/') return route.fulfill({ contentType: 'text/html', body: `<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>` });
    if (p.startsWith('/meetings-app.')) return route.fulfill({ contentType: p.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(root + p) });
    if (p.endsWith('/audio')) {
      const range = request.headers().range;
      const m = range && /bytes=(\d*)-(\d*)/.exec(range);
      if (m) {
        const start = m[1] === '' ? 0 : Number(m[1]);
        const end = Math.min(m[2] === '' ? audioBody.length - 1 : Number(m[2]), audioBody.length - 1);
        return route.fulfill({ status: 206, contentType: 'audio/webm', headers: { 'Accept-Ranges': 'bytes', 'Content-Range': `bytes ${start}-${end}/${audioBody.length}` }, body: audioBody.subarray(start, end + 1) });
      }
      return route.fulfill({ status: 200, contentType: 'audio/webm', headers: { 'Accept-Ranges': 'bytes' }, body: audioBody });
    }
    let data = { ok: true };
    if (p.endsWith('/sessions')) data = { ok: true, sessions: [session], total: 1 };
    if (p.endsWith('/session')) data = { ok: true, session };
    if (p.endsWith('/profile-options')) data = { ok: true, audiences: [] };
    if (p.endsWith('/projects')) data = { ok: true, projects: [] };
    if (p.endsWith('/inputs')) data = { ok: true, memo_blocks: [], participants_text: '' };
    if (p.endsWith('/versions')) data = { ok: true, index: { current_version: 1, versions: [{ version: 1, stage: 'review_pending', files: [{ name: 'minutes.md', kind: 'main' }] }] } };
    if (p.endsWith('/html')) data = { ok: true, version: 1, html };
    if (p.endsWith('/minutes')) data = { ok: true, version: 1, minutes: '# Demo chat meeting' };
    if (p.endsWith('/chat')) data = { ok: true, messages, stage: 'review_pending' };
    if (p.endsWith('/segments')) data = { ok: true, segments: [], count: 0, total: 0, next_offset: null };
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
  });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await page.goto('https://review.realminute.example/');
  await page.getByText('Demo chat meeting', { exact: true }).first().click();
  return { context, page, errors };
}

async function composerAboveDock(page, tag) {
  await page.getByRole('radio', { name: '대화' }).click();
  const input = page.locator('#ws-chat-input-past');
  await input.waitFor();
  await input.fill('첫 줄\n둘째 줄\n셋째 줄\n넷째 줄\n다섯째 줄\n여섯째 줄');
  const send = page.getByRole('button', { name: '보내기', exact: true });
  await send.waitFor();
  const measured = await send.evaluate((btn) => {
    const player = document.querySelector('[aria-label="재생기"]');
    const ta = document.getElementById('ws-chat-input-past');
    const aside = ta.closest('aside');
    const log = [...aside.querySelectorAll('div')].find((d) => getComputedStyle(d).overflowY === 'auto');
    const r = btn.getBoundingClientRect(), pr = player.getBoundingClientRect();
    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    const hit = document.elementFromPoint(cx, cy);
    return {
      sendBottom: r.bottom, playerTop: pr.top, overlap: r.bottom - pr.top,
      hitIsSend: !!(hit && hit.closest && hit.closest('button') === btn),
      logScrollable: log.scrollHeight > log.clientHeight + 1,
      inputLines: ta.value.split('\n').length,
    };
  });
  assert.ok(measured.inputLines >= 6, `${tag}: multiline input lost (${measured.inputLines})`);
  assert.ok(measured.logScrollable, `${tag}: chat log does not scroll`);
  assert.ok(measured.overlap <= 0, `${tag}: send button covered by dock (${measured.overlap}px)`);
  assert.ok(measured.hitIsSend, `${tag}: send button not hittable`);
  return measured;
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--autoplay-policy=no-user-gesture-required'] });
  try {
    for (const [width, height, tag] of [[393, 852, '393x852'], [393, 640, 'short'], [1280, 900, 'desktop']]) {
      const { context, page, errors } = await open(browser, width, height);
      try {
        const m = await composerAboveDock(page, tag);
        console.log(`PASS ${tag}: overlap ${m.overlap.toFixed(1)}px, log scrolls, multiline, hit-test ok`);
        assert.deepEqual(errors, []);
      } finally {
        await context.close();
      }
    }
    console.log('Chat dock browser checks passed: send above player, scrolling log, multiline input, desktop.');
  } finally {
    await browser.close();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
