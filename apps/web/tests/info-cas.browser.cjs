const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { memoRead, memoStore } = require('./memo-wire.cjs');
const { chromium } = require('playwright');
const { applyCas, compose, readInfo } = require('./info-wire.cjs');

const ORIGIN = 'https://info-cas.realminute.example';
const sid = 'demo-info-cas';
const session = { session_id: sid, title: 'Demo weekly', venue: 'Room 3', agenda: 'Budget review', status: 'completed', status_bucket: 'active', note_revision: 'r1' };
const record = { session, participants: 'Example Org: Kim' };
const sockets = [];
const posts = [];
const reads = { A: 0, B: 0 };
let hold = null;

async function openScreen(browser, name) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  await context.route('**/*', async (route) => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname;
    if (p === '/') return route.fulfill({ contentType: 'text/html', body: '<html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
    if (p.startsWith('/meetings-app.')) return route.fulfill({ contentType: p.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(path.join(__dirname, '../dist', p.slice(1))) });
    const json = (data) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
    if (p.endsWith('/inputs')) {
      if (url.searchParams.get('part') === 'info') { reads[name]++; return json({ ok: true, ...readInfo(record) }); }
      return json({ ok: true, memo_blocks: [], ...memoRead([]), ...readInfo(record) });
    }
    if (p.endsWith('/memo') && request.method() === 'POST') {
      const body = request.postDataJSON();
      posts.push({ name, body, revision: request.headers()['x-meeting-revision'] });
      if (!body.info_cas) return json({ ok: true });
      if (hold?.name === name) { const held = hold; hold = null; held.arrived(); await held.release; }
      const saved = applyCas(record, body);
      for (const socket of sockets) socket.send(JSON.stringify({ t: 'session', session: { ...session, info_rev: saved.info_rev } }));
      return json(saved);
    }
    if (p.endsWith('/sessions')) return json({ ok: true, sessions: [{ ...session }], total: 1 });
    if (p.endsWith('/session')) return json({ ok: true, session: { ...session } });
    if (p.endsWith('/profile-options')) return json({ ok: true, audiences: [], short_confirm_sec: 60 });
    if (p.endsWith('/projects')) return json({ ok: true, projects: [] });
    if (p.endsWith('/versions')) return json({ ok: true, versions: [], current_version: null });
    if (p.endsWith('/chat')) return json({ ok: true, messages: [] });
    return json({ ok: true });
  });
  await context.routeWebSocket('**/api/meetings/ws**', (ws) => {
    sockets.push(ws);
    ws.onMessage((raw) => {
      const msg = JSON.parse(String(raw));
    });
    ws.send(JSON.stringify({ t: 'hello', me: { id: `${name}@example.com`, name: `Example ${name}`, screen: `screen-${name}` }, sessions: [], presence: { online: [], editing: {}, people: [] } }));
  });
  await page.goto(`${ORIGIN}/#past-${sid}`);
  await page.locator('#note-venue:enabled').waitFor();
  return { context, page, errors };
}

const value = (page, id) => page.locator(id).inputValue();
const settled = (page, id, want) => page.waitForFunction(([sel, v]) => document.querySelector(sel)?.value === v, [id, want]);

async function restoreOffer(page) {
  const title = '이 기기에 보관한 회의 정보를 다시 넣을까요?';
  const offer = page.locator('section[data-notice]').filter({ has: page.getByText(title, { exact: true }) });
  await offer.waitFor();
  await offer.getByRole('status').filter({ hasText: title }).waitFor();
  await offer.locator('[data-notice-description]').getByText('현재 메모는 그대로 둡니다.', { exact: true }).waitFor();
}

const lineStart = process.platform === 'darwin' ? 'Meta+ArrowLeft' : 'Home';
const lineEnd = process.platform === 'darwin' ? 'Meta+ArrowRight' : 'End';

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const a = await openScreen(browser, 'A');
    const b = await openScreen(browser, 'B');
    await settled(a.page, '#note-venue', 'Room 3');

    await a.page.locator('#note-venue').click();
    await a.page.keyboard.press(lineEnd);
    await a.page.keyboard.type(' east');
    await settled(b.page, '#note-venue', 'Room 3 east');
    assert.equal(session.venue, 'Room 3 east');
    const first = posts.find((post) => post.body.info_cas);
    assert.deepEqual(Object.keys(first.body).sort(), ['info_cas', 'session_id'], 'an info save carries only the unit changes');
    assert.deepEqual(Object.keys(first.body.info_cas), ['venue']);
    assert.deepEqual(Object.keys(first.body.info_cas.venue).sort(), ['base', 'value', 'write']);
    assert.equal(first.revision, 'r1');
    assert.equal(posts.filter((post) => !post.body.info_cas && ('title' in post.body || 'venue' in post.body)).length, 0, 'memo saves carry no info fields');
    await a.page.waitForTimeout(500);
    assert.equal(reads.A, 0, 'a screen does not read its own save back');
    console.log('one screen saves venue as info_cas and the other screen follows: passed');

    await a.page.locator('#note-agenda').click();
    await a.page.keyboard.press(lineEnd);
    await b.page.locator('#note-participants').click();
    await b.page.keyboard.press(lineEnd);
    await Promise.all([a.page.keyboard.type(' and staffing'), b.page.keyboard.type(', Lee')]);
    await settled(b.page, '#note-agenda', 'Budget review and staffing');
    await settled(a.page, '#note-participants', 'Example Org: Kim, Lee');
    assert.equal(session.agenda, 'Budget review and staffing');
    assert.equal(record.participants, 'Example Org: Kim, Lee');
    console.log('two screens typing in different fields converge: passed');

    await b.page.locator('#note-title').click();
    await b.page.keyboard.press(lineEnd);
    await b.page.keyboard.press('ArrowLeft');
    await b.page.keyboard.press('ArrowLeft');
    await b.page.keyboard.type('X');
    await a.page.locator('#note-title').click();
    await a.page.keyboard.press(lineStart);
    await a.page.keyboard.type('[Q4] ');
    await settled(b.page, '#note-title', '[Q4] Demo weekXly');
    await settled(a.page, '#note-title', '[Q4] Demo weekXly');
    const caret = await b.page.locator('#note-title').evaluate((el) => [el.selectionStart, el.selectionEnd]);
    assert.deepEqual(caret, [15, 15], 'the merged value keeps the caret after the typed X');
    assert.equal(session.title, '[Q4] Demo weekXly');
    console.log('the same field typed on two screens merges and keeps the caret: passed');

    let arrived, release;
    const held = new Promise((done) => { arrived = done; });
    hold = { name: 'A', arrived, release: new Promise((done) => { release = done; }) };
    await a.page.locator('#note-agenda').fill('Alpha agenda');
    await held;
    await b.page.locator('#note-agenda').fill('Beta agenda');
    await settled(a.page, '#note-agenda', 'Alpha agenda');
    await b.page.waitForTimeout(600);
    assert.equal(session.agenda, 'Beta agenda');
    release();
    await settled(a.page, '#note-agenda', 'Beta agenda');
    await restoreOffer(a.page);
    assert.equal(session.agenda, 'Beta agenda', 'the overlapping later save does not overwrite the saved one');
    console.log('an overlapping edit shows the saved value and offers my text back: passed');

    await b.page.locator('#note-venue').click();
    await b.page.locator('#note-venue').evaluate((el) => el.setSelectionRange(4, 4));
    await compose(b.page, 'start', 'ㄱ');
    await compose(b.page, 'update', '가');
    await a.page.locator('#note-venue').click();
    await a.page.keyboard.press(lineEnd);
    await a.page.keyboard.type(' north');
    await b.page.waitForTimeout(800);
    assert.equal(session.venue, 'Room 3 east north');
    assert.equal(await value(b.page, '#note-venue'), 'Room가 3 east', 'a composing field is not changed under the composition');
    await compose(b.page, 'end', '가');
    await settled(b.page, '#note-venue', 'Room가 3 east north');
    const composed = await b.page.locator('#note-venue').evaluate((el) => [el.selectionStart, el.selectionEnd]);
    assert.deepEqual(composed, [5, 5], 'the caret stays after the composed letter');
    await settled(a.page, '#note-venue', 'Room가 3 east north');
    assert.equal(session.venue, 'Room가 3 east north');
    console.log('a peer save during Korean composition lands after the composition and keeps the caret: passed');

    await a.page.locator('#note-venue').fill('Hall [v1] north [v2]');
    await settled(b.page, '#note-venue', 'Hall [v1] north [v2]');
    let bArrived, bRelease;
    const bHeld = new Promise((done) => { bArrived = done; });
    hold = { name: 'B', arrived: bArrived, release: new Promise((done) => { bRelease = done; }) };
    await b.page.locator('#note-venue').click();
    await b.page.locator('#note-venue').evaluate((el) => el.setSelectionRange(5, 5));
    await b.page.keyboard.type('[b2] ');
    await bHeld;
    await a.page.locator('#note-venue').click();
    await a.page.keyboard.press('ControlOrMeta+A');
    await a.page.keyboard.type('[a7]');
    for (let i = 0; session.venue !== '[a7]' && i < 100; i++) await a.page.waitForTimeout(50);
    assert.equal(session.venue, '[a7]');
    bRelease();
    await settled(b.page, '#note-venue', '[a7]');
    assert.equal(await b.page.evaluate(() => document.activeElement?.id), 'note-venue', 'the field I was typing in keeps focus');
    await b.page.keyboard.type('zz');
    await settled(b.page, '#note-venue', '[a7]zz');
    for (let i = 0; session.venue !== '[a7]zz' && i < 100; i++) await b.page.waitForTimeout(50);
    assert.equal(session.venue, '[a7]zz', "my next keys land after the teammate's text, which stays whole");
    await b.page.waitForTimeout(500);
    assert.ok((await b.page.locator('body').innerText()).includes('이 기기에 보관한 회의 정보가 있습니다'), 'the notice that my text was kept stays after the next save');
    await restoreOffer(b.page);
    console.log('my text sent to retention while I type: the next keys land at the end and the notice says my text was kept: passed');

    assert.deepEqual(a.errors, []);
    assert.deepEqual(b.errors, []);
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
