const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');
const { memoRead } = require('./memo-wire.cjs');
const { readInfo } = require('./info-wire.cjs');

const PEER = 'Demo Peer';
const SID = 'demo-coedit';
const session = {
  session_id: SID, title: 'Demo coedit meeting', status: 'completed', review_stage: 'review_pending',
  minutes_current_version: 1, minutes_versions: [1], meeting_date: '2026-10-15', created_at: '2026-10-15T09:00:00',
  duration_seconds: 600, transcribe_status: 'completed', project: 'Demo project',
};
const ME = { id: 'owner@example.com', name: 'Example Owner', screen: 'screen-1' };
const withPeer = {
  online: [], people: [],
  editing: { [SID]: [PEER] },
  editing_screens: { [SID]: [{ screen: 'screen-peer', who: 'peer', name: PEER }] },
};
const nobody = { online: [], editing: {}, people: [], editing_screens: {} };

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    const world = meetingWorld({ finished: [] });
    await world.install(context);
    let socket = null;
    await context.routeWebSocket('**/api/meetings/ws**', (ws) => {
      socket = ws;
      ws.send(JSON.stringify({ t: 'hello', me: ME, sessions: [], presence: withPeer }));
    });
    await context.route('**/*', async (route) => {
      const url = new URL(route.request().url()), p = url.pathname;
      if (url.origin !== ORIGIN || p === '/' || p.startsWith('/meetings-app.')) return route.fallback();
      const json = (data, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
      if (p.endsWith('/sessions')) return json({ ok: true, sessions: [session], total: 1 });
      const sid = url.searchParams.get('id') || url.searchParams.get('session_id') || '';
      if (sid !== SID) return route.fallback();
      if (p.endsWith('/audio')) return json({ ok: false, error: 'No audio' }, 404);
      if (p.endsWith('/session')) return json({ ok: true, session });
      if (p.endsWith('/inputs')) return json({ ok: true, memo_blocks: [], ...memoRead([]), ...readInfo({ session, participants: '' }) });
      if (p.endsWith('/versions')) return json({ ok: true, index: { current_version: 1, versions: [{ version: 1, stage: 'review_pending', files: [{ name: 'minutes.md', kind: 'main' }] }] } });
      if (p.endsWith('/html')) return json({ ok: true, version: 1, html: '<h1>Demo coedit meeting</h1><p>Synthetic body.</p>' });
      if (p.endsWith('/minutes')) return json({ ok: true, version: 1, minutes: '# Demo coedit meeting\n\nSynthetic body.' });
      if (p.endsWith('/chat')) return json({ ok: true, messages: [], stage: 'review_pending' });
      return route.fallback();
    });

    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));
    await page.goto(ORIGIN + '/');
    await page.getByText('Demo coedit meeting', { exact: true }).first().click();

    const reason = `${PEER}님이 회의록을 고치는 중입니다. 끝난 뒤에 열어 주세요.`;
    const card = page.locator('section[data-notice]').filter({ hasText: `${PEER}님이 회의록을 고치는 중입니다` });
    await card.waitFor({ timeout: 10000 });
    const status = card.getByRole('status');
    assert.match(await status.innerText(), new RegExp(`${PEER}님이 회의록을 고치는 중입니다`), 'card title names the editor');
    assert.equal((await card.locator('[data-notice-description]').innerText()).trim(), '끝난 뒤에 열어 주세요.', 'card description says when to open');

    const edit = page.getByRole('button', { name: '편집', exact: true });
    await edit.waitFor({ timeout: 10000 });
    assert.ok(await edit.isDisabled(), '편집 is disabled while another screen edits');
    assert.equal(await edit.getAttribute('title'), reason, '편집 carries the same reason');

    assert.ok(socket, 'live socket connected');
    socket.send(JSON.stringify({ t: 'presence', presence: nobody }));
    await card.waitFor({ state: 'detached', timeout: 10000 });
    await page.waitForFunction(() => {
      const b = document.querySelector('button[aria-label="편집"]');
      return b && !b.disabled;
    }, null, { timeout: 10000 });
    assert.equal(await edit.getAttribute('title'), '편집', '편집 drops the reason once the editor leaves');

    assert.deepEqual(errors, []);
    await context.close();
    console.log('PASS coedit-reason: notice card and disabled 편집 name the other editor, and both clear when presence drops them.');
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e); process.exit(1); });
