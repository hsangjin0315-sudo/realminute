const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { memoStore } = require('./memo-wire.cjs');
const { chromium } = require('playwright');
const { applyCas, compose, readInfo } = require('./info-wire.cjs');

const ORIGIN = 'https://memo-lcas.realminute.example';
const sid = 'demo-memo-lcas';
const session = { session_id: sid, title: 'Demo weekly', venue: 'Room 3', agenda: 'Budget review', status: 'completed', status_bucket: 'active', note_revision: 'r1' };
const record = { session, participants: 'Example Org: Kim' };
const store = memoStore([{ id: 'm1', text: 'Alpha example line' }, { id: 'm2', text: 'Beta example line' }]);
const screens = {};
const posts = [];
let connects = 0;
const oneWayMs = Number(process.env.MEMO_LCAS_DELAY ?? 100);
assert.ok(Number.isFinite(oneWayMs) && oneWayMs >= 0);
const pause = () => new Promise((resolve) => setTimeout(resolve, oneWayMs));

const identity = (name) => ({ screen: `screen-${name}`, who: `who-${name}`, name: `Example ${name}`, color: name === 'A' ? 1 : 2 });
const presence = () => ({ online: [], editing: {}, people: Object.entries(screens).filter(([, s]) => s.ws).map(([name, s]) => ({ ...identity(name), sid: s.focus.sid, field: s.focus.field })) });
const sendTo = (s, msg) => {
  const ws = s.ws;
  if (ws) setTimeout(() => { try { ws.send(JSON.stringify(msg)); } catch {} }, oneWayMs);
};
const broadcastPresence = () => { for (const s of Object.values(screens)) sendTo(s, { t: 'presence', presence: presence() }); };

function relayTyping(from, msg) {
  for (const [name, s] of Object.entries(screens)) {
    if (name !== from && s.ws && s.focus.sid === msg.sid) sendTo(s, { t: 'typing', sid: msg.sid, field: msg.field, on: msg.on, ...identity(from) });
  }
}

function broadcastMemo() {
  for (const event of store.takeEvents()) for (const s of Object.values(screens)) sendTo(s, { ...event, sid });
}

async function openScreen(browser, name) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const screen = (screens[name] = { ws: null, focus: { sid: '', field: '' }, errors: [], page, context });
  page.on('pageerror', (error) => screen.errors.push(error.message));
  await context.route('**/*', async (route) => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname;
    if (p === '/') return route.fulfill({ contentType: 'text/html', body: '<html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run"></div><script type="module" src="/meetings-app.js"></script></html>' });
    if (p.startsWith('/meetings-app.')) return route.fulfill({ contentType: p.endsWith('.js') ? 'text/javascript' : 'text/css', body: fs.readFileSync(path.join(__dirname, '../dist', p.slice(1))) });
    await pause();
    const json = async (data, status = 200) => {
      await pause();
      return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(data) });
    };
    if (p.endsWith('/inputs')) {
      if (url.searchParams.get('part') === 'info') return json({ ok: true, ...readInfo(record) });
      if (url.searchParams.get('part') === 'memo') return json({ ok: true, session_id: sid, ...store.read() });
      return json({ ok: true, memo_blocks: store.blocks(), ...readInfo(record) });
    }
    if (p.endsWith('/memo') && request.method() === 'POST') {
      const body = request.postDataJSON();
      if (body.info_cas) {
        const saved = applyCas(record, body);
        for (const s of Object.values(screens)) sendTo(s, { t: 'session', session: { ...session, info_rev: saved.info_rev } });
        return json(saved);
      }
      if (body.memo_lines) {
        posts.push({ name, body });
        const out = store.post(body);
        broadcastMemo();
        return json(out.data, out.status);
      }
      return json({ ok: true });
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
    connects++;
    screen.ws = ws;
    screen.focus = { sid: '', field: '' };
    let typingOn = null;
    ws.onMessage((raw) => {
      setTimeout(() => {
        if (screen.ws !== ws) return;
        const msg = JSON.parse(String(raw));
        if (msg.t === 'focus') { screen.focus = { sid: msg.sid, field: msg.field }; broadcastPresence(); }
        else if (msg.t === 'typing') {
          typingOn = msg.on ? msg : null;
          relayTyping(name, msg);
        }
      }, oneWayMs);
    });
    ws.onClose(() => {
      setTimeout(() => {
        if (screen.ws !== ws) return;
        if (typingOn) relayTyping(name, { ...typingOn, on: false });
        screen.ws = null;
        screen.focus = { sid: '', field: '' };
        broadcastPresence();
      }, oneWayMs);
    });
    sendTo(screen, { t: 'hello', me: { id: `${name}@example.com`, ...identity(name) }, sessions: [], presence: presence(), screen: 3 });
    broadcastPresence();
  });
  await page.goto(`${ORIGIN}/#past-${sid}`);
  await page.locator('textarea[data-block]').first().waitFor();
  return screen;
}

const boxes = (page) => page.locator('textarea[data-block]');
const box = (page, id) => page.locator(`textarea[data-block="${id}"]`);
const readOnly = (page, id) => box(page, id).evaluate((el) => el.readOnly);
const settledLine = (page, id, want) => page.waitForFunction(([sel, v]) => document.querySelector(sel)?.value === v, [`textarea[data-block="${id}"]`, want]);
const serverTexts = () => store.blocks().map((b) => b.text);
const serverIds = () => store.blocks().map((b) => b.id);
const waitFor = async (fn, ms, label) => {
  const end = Date.now() + ms;
  while (Date.now() < end) { if (await fn()) return; await new Promise((r) => setTimeout(r, 50)); }
  assert.fail(label);
};

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    const a = await openScreen(browser, 'A');
    const b = await openScreen(browser, 'B');
    await settledLine(a.page, 'm1', 'Alpha example line');
    await settledLine(b.page, 'm2', 'Beta example line');

    await box(a.page, 'm1').click();
    await a.page.keyboard.press('End');
    await a.page.keyboard.type('A', { delay: 120 });
    await waitFor(async () => readOnly(b.page, 'm1'), 5000, 'B sees the first-keystroke lock on the line A types in');
    assert.equal(await readOnly(b.page, 'm2'), false, 'another line still takes input while one line is locked');
    await box(b.page, 'm2').click();
    await b.page.keyboard.press('End');
    await b.page.keyboard.type('b', { delay: 120 });
    await waitFor(async () => !(await readOnly(b.page, 'm1')), 8000, 'the lock releases after A stops');
    await settledLine(a.page, 'm1', 'Alpha example lineA');
    await settledLine(b.page, 'm2', 'Beta example lineb');
    assert.deepEqual(serverTexts(), ['Alpha example lineA', 'Beta example lineb']);
    console.log('per-line first-keystroke locks, other lines stay editable, locks release: passed');

    await box(a.page, 'm1').click();
    await a.page.keyboard.press('End');
    await box(b.page, 'm2').click();
    await b.page.keyboard.press('End');
    await Promise.all([a.page.keyboard.type(' one', { delay: 120 }), b.page.keyboard.type(' two', { delay: 120 })]);
    await settledLine(a.page, 'm1', 'Alpha example lineA one');
    await settledLine(a.page, 'm2', 'Beta example lineb two');
    await settledLine(b.page, 'm1', 'Alpha example lineA one');
    await settledLine(b.page, 'm2', 'Beta example lineb two');
    assert.deepEqual(serverTexts(), ['Alpha example lineA one', 'Beta example lineb two']);
    console.log('concurrent different lines converge on both screens and the server: passed');

    await box(a.page, 'm1').click();
    await a.page.keyboard.press('ControlOrMeta+A');
    await a.page.keyboard.press('ControlOrMeta+X');
    await a.page.keyboard.press('Enter');
    await a.page.waitForTimeout(300);
    await a.page.keyboard.press('ControlOrMeta+V');
    const movedId = await boxes(a.page).nth(1).getAttribute('data-block');
    await settledLine(b.page, movedId, 'Alpha example lineA one');
    await settledLine(b.page, 'm1', '');
    assert.deepEqual(store.read().memo_lines.map((l) => l.value.text), ['', 'Alpha example lineA one', 'Beta example lineb two']);
    assert.deepEqual(store.read().memo_lines.map((l) => l.id), ['m1', movedId, 'm2']);
    const movePost = posts.map((p) => p.body).filter((body) => body.memo_lines?.some((op) => op.after === 'm1')).at(-1);
    assert.ok(movePost, 'the cut and paste travel together');
    assert.equal(new Set(movePost.memo_lines.filter((op) => op.id === movedId || op.id === 'm1').map((op) => op.group)).size, 1, 'the moved rows share one group');
    console.log('cut and paste across a new row moves as one group: passed');

    await box(b.page, 'm2').click();
    await b.page.keyboard.press('ControlOrMeta+A');
    await b.page.keyboard.press('ControlOrMeta+C');
    await waitFor(async () => !await readOnly(b.page, 'm1'), 5000, 'B waits for the previous editor to release the paste target');
    await box(b.page, 'm1').click();
    await b.page.keyboard.press('End');
    await b.page.keyboard.press('ControlOrMeta+V');
    await settledLine(a.page, 'm1', 'Beta example lineb two');
    await box(b.page, 'm2').click();
    await b.page.keyboard.press('ControlOrMeta+A');
    await b.page.keyboard.press('Backspace');
    await settledLine(a.page, 'm2', '');
    await b.page.keyboard.press('Backspace');
    await waitFor(async () => (await boxes(a.page).count()) === 2, 8000, 'the emptied source row is removed everywhere');
    assert.deepEqual(serverTexts(), ['Beta example lineb two', 'Alpha example lineA one']);
    assert.deepEqual(serverIds()[0], 'm1');
    console.log('copy, paste, empty source and Backspace converge: passed');

    await box(a.page, movedId).click();
    await a.page.keyboard.press('End');
    await a.page.evaluate(([srcId, dstId, text]) => {
      const src = document.querySelector(`textarea[data-block="${srcId}"]`);
      const dst = document.querySelector(`textarea[data-block="${dstId}"]`);
      src.setSelectionRange(0, text.length);
      const dt = new DataTransfer();
      dt.setData('text/plain', text);
      src.dispatchEvent(new DragEvent('dragstart', { bubbles: true, cancelable: true, dataTransfer: dt }));
      dst.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
      dst.dispatchEvent(new InputEvent('beforeinput', { bubbles: true, cancelable: true, inputType: 'insertFromDrop', dataTransfer: dt }));
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(dst), 'value').set.call(dst, `${dst.value}${text}`);
      dst.dispatchEvent(new InputEvent('input', { bubbles: true, cancelable: true, inputType: 'insertFromDrop', data: text }));
    }, [movedId, 'm1', 'Alpha']);
    await settledLine(b.page, 'm1', 'Beta example lineb twoAlpha');
    assert.ok(serverTexts()[0].endsWith('Alpha'), 'the dropped text lands through the native event order');
    console.log('drag and drop with the native event order lands: passed');

    await box(a.page, movedId).click();
    await a.page.keyboard.press('End');
    await compose(a.page, 'start', '한');
    await waitFor(async () => readOnly(b.page, movedId), 5000, 'B sees the lock while A composes');
    await box(b.page, 'm1').click();
    await b.page.keyboard.press('End');
    await b.page.keyboard.type(' b', { delay: 120 });
    await settledLine(a.page, 'm1', 'Beta example lineb twoAlpha b');
    assert.equal(await box(a.page, movedId).inputValue(), 'Alpha example lineA one한', 'an incoming value does not touch the composing line');
    await box(b.page, 'm1').click();
    await b.page.keyboard.press('End');
    await b.page.keyboard.press('Enter');
    await b.page.waitForTimeout(300);
    await b.page.keyboard.type('tmp', { delay: 80 });
    await waitFor(async () => (await boxes(a.page).count()) === 3, 8000, 'the new row arrives on the other screen');
    assert.equal(await box(a.page, movedId).inputValue(), 'Alpha example lineA one한', 'an incoming value does not touch the composing line');
    const tmpId = await boxes(b.page).nth(1).getAttribute('data-block');
    await boxes(b.page).nth(1).click();
    await b.page.keyboard.press('ControlOrMeta+A');
    await b.page.keyboard.press('Backspace');
    await settledLine(a.page, tmpId, '');
    await b.page.keyboard.press('Backspace');
    await waitFor(async () => (await boxes(a.page).count()) === 2, 8000, 'an incoming deletion removes only its own row');
    assert.equal(await box(a.page, movedId).inputValue(), 'Alpha example lineA one한', 'an incoming deletion does not touch the composing line');
    await compose(a.page, 'end', '한');
    await settledLine(b.page, movedId, 'Alpha example lineA one한');
    await waitFor(async () => serverTexts().includes('Alpha example lineA one한'), 8000, 'the composed line saves after compositionend');
    console.log('page-owned Korean composition survives incoming values and deletions: passed');

    const beforeClose = serverTexts();
    await box(a.page, 'm1').click();
    await a.page.keyboard.press('End');
    await a.page.keyboard.type(' close', { delay: 60 });
    await a.page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
    await waitFor(() => posts.some((p) => JSON.stringify(p.body).includes('close')), 8000, 'the closing page sends its last lines with keepalive');
    await a.page.reload();
    await a.page.locator('textarea[data-block]').first().waitFor();
    await settledLine(a.page, 'm1', 'Beta example lineb twoAlpha b close');
    await settledLine(b.page, 'm1', 'Beta example lineb twoAlpha b close');
    assert.deepEqual(serverTexts().length, beforeClose.length, 'reopening does not duplicate rows');
    console.log('pagehide keepalive and reopen converge without duplication: passed');

    const known = connects;
    for (const s of Object.values(screens)) { try { s.ws?.close(); } catch {} }
    await waitFor(() => connects >= known + 2, 15000, 'both screens reconnect their sockets');
    await box(a.page, 'm1').click();
    await a.page.keyboard.press('End');
    await a.page.keyboard.type(' again', { delay: 120 });
    await settledLine(b.page, 'm1', 'Beta example lineb twoAlpha b close again');
    assert.ok(serverTexts()[0].endsWith('again'));
    console.log('socket-only reconnect resynchronizes: passed');

    assert.deepEqual(a.errors, []);
    assert.deepEqual(b.errors, []);
    console.log('PASS memo-lcas: per-line locks, concurrent lines, cut/copy/paste, drag-drop, IME, pagehide and reconnect');
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exit(1); });
